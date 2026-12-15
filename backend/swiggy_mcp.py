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
import time
import json
import http.client
import urllib.request
import urllib.error

SWIGGY_MCP_URL = os.environ.get("SWIGGY_MCP_URL", "https://mcp.swiggy.com/food")

# Swiggy food ordering hard guardrails (from docs).
MAX_CART_TOTAL = 1000          # ₹ — place_food_order refuses above this
COD_ONLY = True               # only COD supported currently


class SwiggyMCPError(Exception):
    """MCP transport/tool failure. `expired=True` marks a dead access token
    (HTTP 401 / invalid_token / expired JWT) — the caller should prompt for a
    re-login rather than retry, since no refresh token is persisted.
    `unknown=True`: the request was sent but no answer came back, so it may have gone through."""
    def __init__(self, message, expired=False, unknown=False):
        super().__init__(message)
        self.expired = expired
        self.unknown = unknown


def token_expired(token):
    """True when the JWT's `exp` claim is in the past (bad padding tolerated)."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        import base64 as _b64, json as _json
        claims = _json.loads(_b64.urlsafe_b64decode(payload))
        import time as _time
        return float(claims.get("exp", 0)) < _time.time()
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
        # Shorter timeout + one retry: Swiggy occasionally stalls a request;
        # a fresh connection usually succeeds, and we'd rather fail a single
        # query fast than hang the whole catalog build.
        last_err = None
        for attempt in range(2):
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    raw = resp.read().decode()
                return _parse_mcp_response(raw)
            except urllib.error.HTTPError as e:
                body = e.read().decode(errors="replace")
                # Swiggy's gateway: honour Retry-After on 429 (builders guidelines), once
                if e.code == 429 and attempt == 0:
                    try:
                        wait = float(e.headers.get("Retry-After") or 2)
                    except ValueError:
                        wait = 2.0
                    if wait <= 10:   # longer waits fail fast instead of stalling a request
                        time.sleep(wait)
                        continue
                    raise SwiggyMCPError(f"HTTP 429: rate limited, retry after {wait:.0f}s") from e
                # 401 with an invalid/expired token is NOT transient — mark it so
                # the app can prompt for a fresh login instead of hammering Swiggy
                # with a dead JWT. (No refresh token is persisted; a full browser
                # re-login is the only recovery path.)
                expired = (e.code == 401 or "invalid_token" in body
                           or "expired" in body.lower())
                # a gateway 502/504 on an unrepeatable call: the order may have gone through behind it
                raise SwiggyMCPError(f"HTTP {e.code}: {body}", expired=expired,
                                     unknown=not retry and e.code in (502, 504)) from e
            except (TimeoutError, OSError, http.client.HTTPException) as e:
                last_err = e
                if not retry:   # it may have gone through: a resend could order twice
                    # URLError = connect/send failed, so Swiggy never got it; anything later may have been processed
                    raise SwiggyMCPError(f"no answer from Swiggy ({e}); check the Swiggy app before trying again",
                                         unknown=not isinstance(e, urllib.error.URLError)) from e
                continue
        raise SwiggyMCPError(f"request failed after retry: {last_err}")

    def call(self, tool, arguments):
        """Standard MCP tools/call. Returns the tool result payload (dict).

        Swiggy reports tool failures in-band as {"success": false, "error": {...}};
        raise those so a failed cart update can't pass as a built cart.
        """
        raw = self._rpc("tools/call", {"name": tool, "arguments": arguments},
                        retry=tool not in ("place_food_order", "checkout"))
        result = _unwrap_tool_result(raw)
        # two in-band shapes seen live: {success:false,error:{message}} and
        # {successful:false,statusMessage,errorCodes:[...]}
        if isinstance(result, dict) and (result.get("success") is False
                                         or result.get("successful") is False):
            err = result.get("error") or {}
            msg = (err.get("message") if isinstance(err, dict) else str(err)) or \
                result.get("statusMessage") or result.get("message") or "failed"
            codes = result.get("errorCodes")
            raise SwiggyMCPError(f"{tool}: {msg}" + (f" {codes}" if codes else ""))
        # MCP's own failure flag: unwrapping drops it, and a failed update_food_cart would
        # then pass as built, leaving the previous card's items in the cart to be ordered
        if isinstance(raw, dict) and raw.get("isError"):
            text = result.get("text") if isinstance(result, dict) else None
            raise SwiggyMCPError(f"{tool}: {text or str(result)[:300]}")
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


def _parse_mcp_response(raw):
    """MCP HTTP may return plain JSON or SSE (text/event-stream). Handle both."""
    raw = raw.strip()
    if raw.startswith("{"):
        obj = json.loads(raw)
    else:
        # SSE: pull last 'data:' line
        data_lines = [ln[5:].strip() for ln in raw.splitlines()
                      if ln.startswith("data:")]
        if not data_lines:
            raise SwiggyMCPError(f"unparseable MCP response: {raw[:200]}")
        obj = json.loads(data_lines[-1])
    if "error" in obj:
        raise SwiggyMCPError(f"RPC error: {obj['error']}")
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
