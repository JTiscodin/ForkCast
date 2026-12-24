"""Real Swiggy MCP client (Food vertical).

Endpoint: https://mcp.swiggy.com/food  (HTTP, OAuth)
Tools (verified from mcp.swiggy.com/builders/docs/reference/food):
    get_addresses()
    search_restaurants(addressId, query, offset?)
    search_menu(addressId, query, restaurantIdOfAddedItem?, vegFilter?, offset?)
    update_food_cart(restaurantId, cartItems[], addressId, restaurantName?)
    get_food_cart()
    place_food_order(addressId, paymentMethod?)
    track_food_order(...)

Transport = MCP Streamable HTTP (JSON-RPC 2.0 over POST). Standard MCP method
"tools/call" with {name, arguments}. Auth = Bearer OAuth token.

The rest of the app depends only on .call(tool, args) -> dict. Swapping this for a
mock (MockMCPClient) needs no changes upstream. That's why catalog_fetcher /
order_executor take an injected client.
"""
import os
import re
import time
import math
import json
import random
import http.client
from email.utils import parsedate_to_datetime
import urllib.request
import urllib.error

SWIGGY_MCP_URL = os.environ.get("SWIGGY_MCP_URL", "https://mcp.swiggy.com/food")

# Swiggy food ordering hard guardrails (from docs).
MAX_CART_TOTAL = 1000          # ₹ — place_food_order refuses above this
COD_ONLY = True               # only COD supported currently

# Swiggy never de-duplicates these: a second send can be a second order (docs: reference/errors).
ORDER_TOOLS = ("place_food_order", "checkout")
MAX_RETRIES = 5         # docs: 500 ms doubling to 8 s, at most 5 retries
RETRY_BUDGET_S = 30     # stop retrying sooner when each try hangs: a person may be waiting
MAX_WAIT_S = 10         # a Retry-After up to this long is waited out, a longer one refuses calls until it is over
REFUSED_WAIT_S = 300    # Swiggy's gateway turned us away (403 page): leave it alone this long instead of asking on every page load
_blocked_until = 0.0    # time.monotonic() Swiggy's last Retry-After runs to; shared by every client in this process


def blocked():
    """True while Swiggy has told us to stay away: calls are refused here without being sent."""
    return time.monotonic() < _blocked_until


class SwiggyMCPError(Exception):
    """MCP transport/tool failure. `expired=True` marks a dead access token
    (HTTP 401 / invalid_token / expired JWT) that a token refresh couldn't fix —
    the caller should prompt for a re-login rather than retry.
    `unknown=True`: an order was sent but no clear answer came back, so it may have gone through."""
    def __init__(self, message, expired=False, unknown=False):
        super().__init__(message)
        self.expired = expired
        self.unknown = unknown


def money(v):
    """99 / "99.0" / "₹1,234.50" -> float; None when there is no amount to read."""
    m = re.search(r"\d[\d,]*(?:\.\d+)?", str(v)) if isinstance(v, (int, float, str)) else None
    return float(m.group().replace(",", "")) if m else None


def _retry_after(value):
    """Retry-After in seconds: a number or an HTTP date; 2 s when missing or unreadable."""
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        pass
    try:
        return max(0.0, parsedate_to_datetime(value).timestamp() - time.time())
    except (TypeError, ValueError):
        return 2.0


def token_expired(token, within=0):
    """True when the JWT's `exp` claim is past, or less than `within` seconds away (bad padding tolerated)."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        import base64 as _b64, json as _json
        claims = _json.loads(_b64.urlsafe_b64decode(payload))
        import time as _time
        return float(claims.get("exp", 0)) < _time.time() + within
    except Exception:  # noqa: BLE001 — unreadable token = don't guess
        return False


class SwiggyMCPClient:
    """JSON-RPC 2.0 client over MCP Streamable HTTP.

    token: OAuth access token. Obtain via the OAuth flow (linking Swiggy account).
           For local dev, set SWIGGY_MCP_TOKEN env var after linking in the
           MCP inspector / Claude / Postman (localhost redirect is whitelisted).
    """

    def __init__(self, token=None, url=SWIGGY_MCP_URL, timeout=12):
        self.url = url
        self.token = token or os.environ.get("SWIGGY_MCP_TOKEN")
        if not self.token:
            raise SwiggyMCPError(
                "No OAuth token. Link Swiggy account and set SWIGGY_MCP_TOKEN.")
        # A structurally-present but already-expired JWT still "builds" fine and
        # then 401s on the first real call, deep inside plan builds where the
        # user just sees a generic 502. Checking the exp claim HERE means the
        # app can refuse to boot live and ask for a login immediately.
        if token_expired(self.token):
            raise SwiggyMCPError("JWT has expired", expired=True)
        self._id = 0
        self.timeout = timeout

    def _rpc(self, method, params, retry=True):
        if token_expired(self.token, within=60):   # docs: refresh at 60 s left; an expired token can't be refreshed
            self._renew()
        try:
            return self._send(method, params, retry)
        except SwiggyMCPError as e:
            # docs: on a 401 try one refresh before asking for a new login (an order is never sent twice, even then)
            if not (e.expired and retry and self._renew()):
                raise
            return self._send(method, params, retry)

    def _renew(self):
        import swiggy_auth
        token = swiggy_auth.refresh(self.token)
        if token:
            self.token = token
        return bool(token)

    def _send(self, method, params, retry):
        global _blocked_until
        self._id += 1
        payload = {"jsonrpc": "2.0", "id": self._id, "method": method, "params": params}
        req = urllib.request.Request(
            self.url,
            data=json.dumps(payload).encode(),
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "Authorization": f"Bearer {self.token}",
            },
            method="POST",
        )
        last_err = None
        start = time.monotonic()
        for attempt in range(MAX_RETRIES + 1):
            left = _blocked_until - time.monotonic()
            if left > MAX_WAIT_S:   # longer waits fail fast instead of stalling a request
                raise SwiggyMCPError(f"Swiggy is limiting our requests; try again in {math.ceil(left)}s")
            if left > 0:
                time.sleep(math.ceil(left))
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    raw = resp.read().decode()
                return _parse_mcp_response(raw)
            except SwiggyMCPError as e:
                e.unknown = e.unknown and not retry   # only an order can be "maybe placed"
                raise
            except urllib.error.HTTPError as e:
                body = e.read().decode(errors="replace")
                # Swiggy's gateway: honour Retry-After on 429 (builders guidelines), then ask once more
                if e.code == 429:
                    wait = _retry_after(e.headers.get("Retry-After"))
                    _blocked_until = max(_blocked_until, time.monotonic() + wait)
                    if retry and attempt == 0:
                        continue
                    raise SwiggyMCPError(f"Swiggy is limiting our requests; try again in {math.ceil(wait)}s") from e
                if e.code >= 500 and not retry:   # the order may have gone through behind the error
                    raise SwiggyMCPError(f"no clear answer from Swiggy (HTTP {e.code}); check the Swiggy app "
                                         "before trying again", unknown=True) from e
                if e.code < 500 and body.lstrip().startswith("<"):   # a web page: the gateway answered, not the MCP server
                    if e.code == 403:
                        _blocked_until = max(_blocked_until, time.monotonic() + REFUSED_WAIT_S)
                    raise SwiggyMCPError(f"Swiggy isn't accepting our requests right now (HTTP {e.code}); "
                                         "try again in a few minutes", expired=e.code == 401) from e
                if e.code not in (502, 503, 504):
                    # 401 with an invalid/expired token is NOT transient — mark it so
                    # _rpc refreshes the token, or the app prompts for a fresh login,
                    # instead of hammering Swiggy with a dead JWT.
                    expired = (e.code == 401 or "invalid_token" in body
                               or "expired" in body.lower())
                    raise SwiggyMCPError(f"HTTP {e.code}: {body}", expired=expired) from e
                last_err = e
            except (TimeoutError, OSError, http.client.HTTPException) as e:
                last_err = e
                if not retry:   # it may have gone through: a resend could order twice
                    # URLError = connect/send failed, so Swiggy never got it; anything later may have been processed
                    raise SwiggyMCPError(f"no answer from Swiggy ({e}); check the Swiggy app before trying again",
                                         unknown=not isinstance(e, urllib.error.URLError)) from e
            delay = min(8, 0.5 * 2 ** attempt * random.uniform(1, 1.25))
            if attempt == MAX_RETRIES or time.monotonic() - start + delay > RETRY_BUDGET_S:
                break
            time.sleep(delay)
        raise SwiggyMCPError(f"request failed after retry: {last_err}")

    def call(self, tool, arguments):
        """Standard MCP tools/call. Returns the tool result payload (dict).

        Swiggy reports tool failures in-band as {"success": false, "error": {...}};
        raise those so a failed cart update can't pass as a built cart.
        """
        raw = self._rpc("tools/call", {"name": tool, "arguments": arguments},
                        retry=tool not in ORDER_TOOLS)
        result = _unwrap_tool_result(raw)
        # two in-band shapes seen live: {success:false,error:{message}} and
        # {successful:false,statusMessage,errorCodes:[...]}
        if isinstance(result, dict) and (result.get("success") is False
                                         or result.get("successful") is False):
            err = result.get("error") or {}
            msg = (err.get("message") if isinstance(err, dict) else str(err)) or \
                result.get("statusMessage") or result.get("message") or "failed"
            codes = result.get("errorCodes")
            raise SwiggyMCPError(f"{tool}: {msg}" + (f" {codes}" if codes else ""), unknown=_maybe_placed(tool, msg))
        # MCP's own failure flag: unwrapping drops it, and a failed update_food_cart would
        # then pass as built, leaving the previous card's items in the cart to be ordered
        if isinstance(raw, dict) and raw.get("isError"):
            text = (result.get("text") if isinstance(result, dict) else None) or str(result)[:300]
            raise SwiggyMCPError(f"{tool}: {text}", unknown=_maybe_placed(tool, text))
        return result

    def list_tools(self):
        return self._rpc("tools/list", {})

    # ---- thin typed wrappers (exact param names from docs) ----
    def get_addresses(self):
        return self.call("get_addresses", {})

    def search_restaurants(self, address_id, query, offset=0):
        return self.call("search_restaurants",
                         {"addressId": address_id, "query": query, "offset": offset})

    def search_menu(self, address_id, query, restaurant_id=None, veg_only=False, offset=0):
        args = {"addressId": address_id, "query": query, "offset": offset}
        if restaurant_id:
            args["restaurantIdOfAddedItem"] = restaurant_id
        if veg_only:
            args["vegFilter"] = 1
        return self.call("search_menu", args)

    def update_food_cart(self, restaurant_id, cart_items, address_id, restaurant_name=None):
        args = {"restaurantId": restaurant_id, "cartItems": cart_items,
                "addressId": address_id}
        if restaurant_name:
            args["restaurantName"] = restaurant_name
        return self.call("update_food_cart", args)

    def get_food_cart(self, address_id):
        return self.call("get_food_cart", {"addressId": address_id})

    def place_food_order(self, address_id, payment_method=None):
        args = {"addressId": address_id}
        if payment_method:
            args["paymentMethod"] = payment_method
        return self.call("place_food_order", args)

    def track_food_order(self, order_id=None):
        args = {"orderId": order_id} if order_id else {}
        return self.call("track_food_order", args)


def _maybe_placed(tool, message):
    """Docs: a failure whose message says "timeout" is an upstream 504, so an order may have gone through behind it."""
    return tool in ORDER_TOOLS and bool(re.search(r"timed?[ -]?out", str(message), re.I))


def _parse_mcp_response(raw):
    """MCP HTTP may return plain JSON or SSE (text/event-stream). Handle both."""
    raw = raw.strip()
    # SSE: pull last 'data:' line
    text = raw if raw.startswith("{") else next(
        (ln[5:].strip() for ln in reversed(raw.splitlines()) if ln.startswith("data:")), "")
    try:
        obj = json.loads(text)
    except ValueError as e:
        raise SwiggyMCPError(f"unparseable MCP response: {raw[:200]}", unknown=True) from e
    if "error" in obj:
        code = obj["error"].get("code") if isinstance(obj["error"], dict) else None
        # docs: -32001 is the JSON-RPC form of a 401, -32603 of a 500
        raise SwiggyMCPError(f"RPC error: {obj['error']}", expired=code == -32001, unknown=code == -32603)
    return obj.get("result", obj)


def _unwrap_tool_result(result):
    """MCP tools/call result -> {content:[{type:'text',text:...}], structuredContent?}.
    Prefer structuredContent; else parse the first text block as JSON; else raw text."""
    if isinstance(result, dict):
        if "structuredContent" in result:
            return result["structuredContent"]
        content = result.get("content")
        if isinstance(content, list) and content:
            block = content[0]
            text = block.get("text", "")
            try:
                return json.loads(text)
            except (json.JSONDecodeError, TypeError):
                return {"text": text}
    return result


# ---- mock client for demo/tests (same .call interface) ----
class MockMCPClient:
    """Stand-in with the same .call(tool, args) contract. Returns canned shapes."""
    def call(self, tool, arguments):
        if tool == "get_addresses":
            return {"addresses": [{"id": "addr1", "label": "Home"}]}
        if tool == "search_restaurants":
            return {"restaurants": [
                {"id": "r1", "name": "Sri Udupi", "availabilityStatus": "OPEN",
                 "distanceKm": 1.2, "cuisine": "south_indian"}]}
        if tool == "search_menu":
            return {"items": [
                {"id": "m1", "name": "Masala Dosa", "price": 90, "is_veg": True,
                 "rating": 4.4, "category": "breakfast"}]}
        if tool == "get_food_cart":
            return {"cart": {"total": 90}, "availablePaymentMethods": ["COD"]}
        if tool == "update_food_cart":
            return {"success": True, "cart": {"total": 90}}
        if tool == "place_food_order":
            return {"success": True, "data": {"order_id": "SWG-MOCK-1"},
                    "message": "ordered"}
        if tool == "track_food_order":
            return {"status": "on_the_way", "eta_min": 20}
        return {"success": True}
