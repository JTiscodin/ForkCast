"""Swiggy MCP rules (mcp.swiggy.com/builders/docs): call volume, Retry-After, orders sent once, totals, token refresh."""
import base64
import io
import json
import time
import urllib.error
from types import SimpleNamespace

import pytest

import app
import catalog_fetcher as CF
import daily
import db
import instamart
import swiggy_auth
import swiggy_mcp
from catalog import mock_catalog
from order_executor import OrderExecutor
from swiggy_mcp import SwiggyMCPClient, SwiggyMCPError
from test_orders_audit import DAHI, FOOD, _card, _db, _statuses

OK = b'{"jsonrpc":"2.0","id":1,"result":{"structuredContent":{"ok":1}}}'


def jwt(seconds_left):
    claims = base64.urlsafe_b64encode(json.dumps({"exp": time.time() + seconds_left}).encode()).decode().rstrip("=")
    return f"h.{claims}.s"


def http_error(code, headers=None, body=b"busy"):
    return urllib.error.HTTPError("https://x", code, "err", headers or {}, io.BytesIO(body))


@pytest.fixture
def net(monkeypatch):
    """Swiggy's side of the wire: answers `net.script` in order (the last one repeats); records what was sent."""
    class Net:
        script, sent, slept = [OK], [], []

        def urlopen(self, req, timeout):
            self.sent.append(req)
            answer = self.script.pop(0) if len(self.script) > 1 else self.script[0]
            if isinstance(answer, Exception):
                raise answer
            return io.BytesIO(answer)
    n = Net()
    n.script, n.sent, n.slept = [OK], [], []
    monkeypatch.setattr(swiggy_mcp, "_blocked_until", 0.0, raising=False)
    monkeypatch.setattr(swiggy_mcp.urllib.request, "urlopen", n.urlopen)
    monkeypatch.setattr(swiggy_mcp.time, "sleep", n.slept.append)
    return n


def test_a_403_page_is_left_alone_and_never_shown(net):
    """Live 2026-12-24: Swiggy's gateway answered every call with a 403 web page; it was printed whole and re-asked on every load."""
    net.script = [http_error(403, body=b"<html>We'll be back shortly, this link has expired</html>")]
    a, b = SwiggyMCPClient(token="t"), SwiggyMCPClient(token="t")
    with pytest.raises(SwiggyMCPError) as e:
        a.call("search_menu", {})
    assert "<" not in str(e.value) and "403" in str(e.value) and not e.value.expired
    with pytest.raises(SwiggyMCPError, match="try again"):
        b.call("search_menu", {})
    assert len(net.sent) == 1
    swiggy_mcp._blocked_until = 0.0
    net.script = [http_error(403, body=b'{"error":"insufficient_scope"}')]   # the MCP server's own answer keeps its text
    with pytest.raises(SwiggyMCPError, match="insufficient_scope"):
        a.call("search_menu", {})
    assert swiggy_mcp._blocked_until == 0.0


# ---- 1. catalogue call volume ---------------------------------------------

class Menu:
    """Every search finds one dish the rules can't classify and always offers another page: the most calls a build can make."""
    def __init__(self):
        self.calls = []

    def call(self, tool, args):
        self.calls.append((tool, args.get("query")))
        if tool != "search_menu":
            return {"data": {"categories": [], "hasMore": True}}
        n = len(self.calls)
        return {"items": [{"menu_item_id": f"m{n}", "name": f"Zorblax Special {n}", "price": 200, "isVeg": True,
                           "restaurant_id": f"r{n}", "restaurant_name": "R"}], "nextOffset": n}


@pytest.mark.parametrize("veg,protein,most", [(True, False, 27), (False, False, 28), (True, True, 29), (False, True, 31)])
def test_one_catalogue_build_stays_small(veg, protein, most):
    m = Menu()
    CF.CatalogFetcher(mode="mcp", mcp_client=m, address_id="a").fetch(veg_only=veg, high_protein=protein)
    searches = [q for t, q in m.calls if t == "search_menu"]
    assert len(searches) == len(set(searches)) and len(m.calls) <= most


def _live_app(monkeypatch, tmp_path, fetcher):
    for k, v in (("mode", "mcp"), ("client", object()), ("fetcher", fetcher), ("address_id", "A")):
        monkeypatch.setitem(app.STATE, k, v)
    monkeypatch.setattr(app, "_CATALOG_CACHE", {})
    monkeypatch.setattr(app, "_CATALOG_AT", {})
    monkeypatch.setattr(app, "get_conn", lambda: db.get_conn(tmp_path / "t.db"))


class Fetcher:
    def __init__(self, incomplete=False):
        self.builds, self.incomplete = 0, incomplete

    def fetch(self, **k):
        self.builds += 1
        return mock_catalog()


def test_a_restart_reuses_the_days_catalogue(monkeypatch, tmp_path):
    f = Fetcher()
    _live_app(monkeypatch, tmp_path, f)
    pool = app.get_catalog(True)
    assert app.CATALOG_TTL_S == 86400
    app._CATALOG_CACHE.clear()   # the restart
    app._CATALOG_AT.clear()
    assert app.get_catalog(True) == pool and f.builds == 1
    app._CATALOG_AT["veg@A"] -= app.CATALOG_TTL_S + 1   # a day later it is rebuilt
    app.get_catalog(True)
    assert f.builds == 2


def test_half_fetched_pool_is_not_kept_all_day(monkeypatch, tmp_path):
    f = Fetcher(incomplete=True)
    _live_app(monkeypatch, tmp_path, f)
    app.get_catalog(True)
    app._CATALOG_AT["veg@A"] -= app.CATALOG_PARTIAL_S + 1
    app.get_catalog(True)
    assert f.builds == 2


def test_restaurant_menu_is_not_kept_all_day(monkeypatch, tmp_path):
    asked = []
    menu = {"data": {"categories": [{"title": "Breads", "items": [{"name": "Roti", "inStock": 1}]}]}}
    f = Fetcher()
    f.mcp = SimpleNamespace(call=lambda *a: asked.append(a) or menu)
    _live_app(monkeypatch, tmp_path, f)
    monkeypatch.setattr(app, "_im_client", lambda: None)
    monkeypatch.setattr(app, "_MENU_CACHE", {})
    menu_fn = app._daily_deps()["menu_fn"]
    assert menu_fn("r1") == menu_fn("r1") and len(asked) == 1
    at, rows = app._MENU_CACHE[("A", "r1")]
    app._MENU_CACHE[("A", "r1")] = (at - 1801, rows)   # half an hour later a side may be sold out
    menu_fn("r1")
    assert len(asked) == 2


def test_sold_out_dish_leaves_the_days_pool(monkeypatch, tmp_path):
    """With a pool that lives a day, the rebuild after a sold-out check picked the same dish again."""
    _live_app(monkeypatch, tmp_path, Fetcher())
    gone = app.get_catalog(True)[0]

    class Swiggy:
        def call(self, tool, args):
            return {"items": [{"menu_item_id": gone.dish_id, "inStock": 0}]}
    monkeypatch.setitem(app.STATE, "client", Swiggy())
    assert app._stock({"id": gone.dish_id, "name": gone.name}) is False
    assert gone.dish_id not in {d.dish_id for d in app.get_catalog(True)}


# ---- 2. Retry-After and backoff --------------------------------------------

def test_long_retry_after_stops_every_client_until_it_is_over(net, monkeypatch):
    net.script = [http_error(429, {"Retry-After": "60"})]
    with pytest.raises(SwiggyMCPError, match="try again in 60s"):
        SwiggyMCPClient(token="t").call("search_menu", {})
    with pytest.raises(SwiggyMCPError, match="limiting our requests"):
        instamart.InstamartClient(token="t").call("search_products", {})   # another client, another server
    assert len(net.sent) == 1
    monkeypatch.setattr(swiggy_mcp, "_blocked_until", time.monotonic() - 1)
    net.script = [OK]
    assert SwiggyMCPClient(token="t").call("search_menu", {}) == {"ok": 1}


def test_retry_after_reads_dates_and_junk():
    from email.utils import format_datetime
    from datetime import datetime, timedelta, timezone
    at = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=90))
    assert 85 < swiggy_mcp._retry_after(at) <= 90
    assert [swiggy_mcp._retry_after(v) for v in ("7", None, "soon")] == [7.0, 2.0, 2.0]


@pytest.mark.parametrize("err", [ConnectionResetError(), http_error(503)])
def test_reads_back_off_from_half_a_second_to_eight_at_most_five_times(net, err):
    net.script = [err]
    with pytest.raises(SwiggyMCPError):
        SwiggyMCPClient(token="t").call("search_menu", {})
    assert len(net.sent) == 6 and len(net.slept) == 5
    assert all(low <= s <= min(8, low * 1.25) for s, low in zip(net.slept, (0.5, 1, 2, 4, 8)))


def test_a_build_stops_asking_once_swiggy_stops_answering():
    """Every failed search used to be re-sent at once, straight into the rate limit."""
    class Down:
        calls = 0

        def call(self, tool, args):
            Down.calls += 1
            raise SwiggyMCPError("HTTP 429")
    f = CF.CatalogFetcher(mode="mcp", mcp_client=Down(), address_id="a")
    with pytest.raises(RuntimeError):
        f.fetch(veg_only=True)
    assert f.incomplete and Down.calls <= CF.GIVE_UP_AFTER + CF.SEARCH_WORKERS


# ---- 3. an order is sent once, and a doubtful answer is "unknown" ------------

@pytest.mark.parametrize("tool", ["place_food_order", "checkout"])
@pytest.mark.parametrize("answer,unknown", [
    (http_error(500), True), (http_error(502), True), (http_error(503), True), (http_error(504), True),
    (b"<html>gateway</html>", True),
    (b'{"error":{"code":-32603,"message":"internal"}}', True),
    (b'{"result":{"structuredContent":{"success":false,"error":{"message":"upstream timeout"}}}}', True),
    (b'{"result":{"structuredContent":{"success":false,"error":{"message":"Restaurant is closed"}}}}', False),
    (http_error(400), False), (http_error(429, {"Retry-After": "1"}), False)])
def test_doubtful_order_answers_are_unknown_and_never_resent(net, tool, answer, unknown):
    net.script = [answer]
    with pytest.raises(SwiggyMCPError) as e:
        SwiggyMCPClient(token="t").call(tool, {"addressId": "a"})
    assert e.value.unknown is unknown and len(net.sent) == 1


def test_a_failed_read_is_never_unknown(net):
    net.script = [b"<html>gateway</html>"]   # an unknown cart update would close the meal with nothing ordered
    with pytest.raises(SwiggyMCPError) as e:
        SwiggyMCPClient(token="t").call("update_food_cart", {})
    assert e.value.unknown is False


# ---- 4 & 5. the total ------------------------------------------------------

class FoodMCP:
    def __init__(self, cart):
        self.cart, self.placed = cart, 0

    def call(self, tool, args):
        if tool == "place_food_order":
            self.placed += 1
            return {"data": {"order_id": "F1"}}
        return self.cart if tool == "get_food_cart" else {}


def docs_cart(to_pay, methods=("Cash",)):   # structuredContent as the docs show it
    return {"data": {"data": {"pricing": {"to_pay": to_pay}}, "availablePaymentMethods": list(methods)}}


def test_no_order_without_a_readable_total_under_the_cap():
    for cart, why in (({"data": {"items": []}}, "didn't return a total"), (docs_cart(1200), "1000"),
                      ({"data": {"pricing": {"to_pay": "₹1,050.00"}}}, "1000"),
                      (docs_cart(200, ["UPI"]), "only cash")):
        m = FoodMCP(cart)
        with pytest.raises(ValueError, match=why):
            OrderExecutor(mode="mcp", mcp_client=m, address_id="a").place("d", "r", 150)
        assert m.placed == 0
    m = FoodMCP(docs_cart(212.5))
    assert OrderExecutor(mode="mcp", mcp_client=m, address_id="a").place("d", "r", 150)["amount"] == 212.5 and m.placed


class IM:
    def __init__(self, cart):
        self.cart, self.checkouts = cart, 0

    def update_cart(self, *a): pass

    def get_cart(self):
        return self.cart

    def checkout(self, *a):
        self.checkouts += 1
        return {"data": {"orderId": "IM1"}}


def im_cart(total):
    return {"data": {"cartTotalAmount": "₹1", "billBreakdown": {"toPay": {"label": "To Pay", "value": f"₹{total}"}}}}


def _order(items, food_total, im_total, **kw):
    c = _db()
    cid = _card(c, items)
    food, im = FoodMCP(docs_cart(food_total)), IM(im_cart(im_total))
    r = daily.order(c, 1, cid, OrderExecutor(mode="mcp", mcp_client=food, address_id="a"), im, "a", confirm=True, **kw)
    return r["orders"], food.placed, im.checkouts, _statuses(c)


def test_changed_total_is_not_ordered():
    orders, placed, _, saved = _order([FOOD], 240, 0, expected_total=200)
    assert not placed and saved == ["failed"] and orders[0]["status"] == "failed"
    assert orders[0]["error"] == "The total changed from ₹200 to ₹240. Please review and confirm again."
    assert _order([FOOD], 200.9, 0, expected_total=200)[1] == 1      # rounding
    assert _order([FOOD], 240, 0)[1] == 1                            # an older client sends nothing
    assert _order([FOOD], 240, 0, expected_total=float("nan"))[1] == 0


def test_food_and_instamart_are_checked_together_before_either_is_ordered():
    orders, placed, checkouts, _ = _order([FOOD, DAHI], 200, 120, expected_total=320)
    assert (placed, checkouts) == (1, 1) and [o["amount"] for o in orders] == [200, 120]
    orders, placed, checkouts, _ = _order([FOOD, DAHI], 200, 150, expected_total=320)
    assert (placed, checkouts) == (0, 0) and "from ₹320 to ₹350" in orders[0]["error"]
    # previewed with the add-on already refused (under ₹99): the user agreed to the food alone
    orders, placed, checkouts, _ = _order([FOOD, DAHI], 200, 60, expected_total=200)
    assert (placed, checkouts) == (1, 0) and "at least ₹99" in orders[1]["error"]


def test_instamart_preview_shows_swiggys_total_not_our_estimate():
    orders, _, checkouts, saved = _order([DAHI], 0, 131, preview=True)
    assert orders[0]["amount"] == 131 and orders[0]["status"] == "dry_run" and not checkouts and saved == []
    orders = _order([DAHI], 0, 60, preview=True)[0]
    assert orders[0]["status"] == "failed" and "at least ₹99" in orders[0]["error"]
    with pytest.raises(ValueError, match="didn't return a total"):
        instamart.payable({"data": {"items": []}})


def test_cart_only_keeps_a_small_instamart_cart(monkeypatch):
    # nothing is ordered in this mode, and the user can still add to the cart in the Swiggy app
    profile = daily.get_profile
    monkeypatch.setattr(daily, "get_profile", lambda *a: (p := profile(*a)) and {**p, "mode": "dry_run"})
    orders, placed, checkouts, _ = _order([FOOD, DAHI], 200, 60)
    assert [o["status"] for o in orders] == ["dry_run", "dry_run"] and orders[1]["amount"] == 60
    assert (placed, checkouts) == (0, 0)


def test_order_route_passes_the_agreed_total(monkeypatch):
    from fastapi.testclient import TestClient
    got = {}
    monkeypatch.setattr(app.daily, "order", lambda *a, **k: got.update(k) or {})
    monkeypatch.setattr(app.daily, "get_profile", lambda *a: {"mode": "dry_run"})
    c = TestClient(app.app)
    u = c.post("/user", json={"name": "T"}).json()
    h = {"Authorization": "Bearer " + u["token"]}
    try:
        assert c.post(f"/daily/{u['user_id']}/order/1?expected_total=249.5", headers=h).status_code == 200
        assert got["expected_total"] == 249.5
    finally:
        c.delete(f"/daily/{u['user_id']}", headers=h)


# ---- 6. token refresh ------------------------------------------------------

@pytest.fixture
def login(monkeypatch, tmp_path):
    """A saved Swiggy login whose token endpoint is faked; .env writes go to a temp file."""
    posts = []

    def post(url, data, form=False):
        assert form
        posts.append(data)
        return {"access_token": jwt(5 * 86400), "refresh_token": f"r{len(posts) + 1}"}
    for k, v in (("SWIGGY_MODE", "mcp"), ("SWIGGY_REFRESH_TOKEN", "r1"), ("SWIGGY_CLIENT_ID", "c"),
                 ("SWIGGY_MCP_TOKEN", "")):
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(swiggy_auth, "ENV_PATH", tmp_path / ".env")
    monkeypatch.setattr(swiggy_auth, "_get_json", lambda url: {"token_endpoint": "https://t"})
    monkeypatch.setattr(swiggy_auth, "_post_json", post)

    def use(token):
        monkeypatch.setenv("SWIGGY_MCP_TOKEN", token)
        return token
    return use, posts


def test_token_is_renewed_in_its_last_minute(net, login):
    use, posts = login
    c = SwiggyMCPClient(token=use(jwt(3600)))
    c.call("search_menu", {})
    assert posts == []
    c.token = use(jwt(30))
    c.call("search_menu", {})
    assert len(posts) == 1 and net.sent[-1].get_header("Authorization") == f"Bearer {c.token}"
    assert not swiggy_mcp.token_expired(c.token, within=86400)


def test_a_401_is_refreshed_once_before_the_login_counts_as_expired(net, login):
    use, posts = login
    old = use(jwt(3600))
    a, b = SwiggyMCPClient(token=old), SwiggyMCPClient(token=old)
    net.script = [http_error(401), OK]
    assert a.call("search_menu", {}) == {"ok": 1} and len(posts) == 1
    net.script = [http_error(401), OK]   # the second client was still on the old token: it takes the new one
    assert b.call("search_menu", {}) == {"ok": 1} and len(posts) == 1 and b.token == a.token
    net.script = [http_error(401)]
    with pytest.raises(SwiggyMCPError) as e:
        a.call("search_menu", {})
    assert e.value.expired and len(posts) == 2


def test_boot_renews_a_token_with_under_a_day_left(login):
    use, posts = login
    use(jwt(3600))
    assert app._build_client().token != jwt(3600) and len(posts) == 1
    use(jwt(3 * 86400))
    app._build_client()
    assert len(posts) == 1


def test_token_endpoint_gets_a_form_and_demo_mode_never_asks_it(monkeypatch):
    sent = []

    def urlopen(req, timeout):
        sent.append(req)
        return io.BytesIO(b"{}")
    monkeypatch.setattr(swiggy_auth.urllib.request, "urlopen", urlopen)
    swiggy_auth._post_json("https://t", {"grant_type": "refresh_token"}, form=True)
    assert sent[0].get_header("Content-type") == "application/x-www-form-urlencoded"
    assert sent[0].data == b"grant_type=refresh_token"
    monkeypatch.setenv("SWIGGY_REFRESH_TOKEN", "r")
    monkeypatch.setenv("SWIGGY_CLIENT_ID", "c")
    assert swiggy_auth.refresh() is None and len(sent) == 1   # SWIGGY_MODE=mock (conftest)
