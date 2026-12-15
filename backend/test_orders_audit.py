"""Ordering-path audit: money-side guarantees of daily.order and the Swiggy MCP client."""
import base64
import json
import time
import urllib.error
from datetime import date, datetime

import pytest

import daily
import db
import swiggy_mcp
from swiggy_mcp import SwiggyMCPClient, SwiggyMCPError

DAY = date(2026, 11, 4)
FOOD = {"source": "food", "id": "m1", "name": "Rajma Chawal", "restaurant_id": "r1", "restaurant_name": "R",
        "price": 150, "image_url": "", "veg": True}
DAHI = {"source": "instamart", "id": "c1", "name": "Dahi 400g", "restaurant_id": "instamart",
        "restaurant_name": "Instamart", "price": 35, "image_url": "", "veg": True, "addon": True}


def _db(path=":memory:", mode="live"):
    c = db.get_conn(path)
    c.executescript(db.SCHEMA)
    c.execute("INSERT INTO users (id, name) VALUES (1, 'T')")
    daily.save_profile(c, 1, {"diet_type": "veg", "slots": ["lunch"], "mode": mode})
    return c


def _card(c, items, pos=0):
    c.execute("INSERT OR IGNORE INTO daily_menu (user_id, date, slot) VALUES (1, ?, 'lunch')", (DAY.isoformat(),))
    mid = c.execute("SELECT id FROM daily_menu WHERE date=? AND slot='lunch'", (DAY.isoformat(),)).fetchone()[0]
    cid = c.execute("INSERT INTO menu_card (menu_id, role, position, items, price) VALUES (?,?,?,?,?)",
                    (mid, "usual", pos, json.dumps(items), daily._total(items))).lastrowid
    c.commit()
    return cid


class Swiggy:
    """Food executor fake: accepts, or raises `fail`; `during` runs while the order is in flight."""
    def __init__(self, fail=None, during=None):
        self.fail, self.during, self.calls = fail, during, 0

    def place(self, *a, **k):
        self.calls += 1
        if self.during:
            self.during()
        if self.fail:
            raise self.fail
        return {"order_id": "SWG-1", "status": "confirmed", "amount": 150, "eta_min": 30}


def _statuses(c):
    return [r[0] for r in c.execute("SELECT status FROM order_record ORDER BY id")]


def test_order_swiggy_accepted_is_never_saved_as_failed_while_the_db_is_locked(tmp_path):
    """A menu build held the write lock past busy_timeout: the INSERT after place_food_order
    raised, the order came back failed (or 500) and the meal stayed open for a second order."""
    path = tmp_path / "t.db"
    c = _db(path)
    c.execute("PRAGMA busy_timeout=100")
    cid = _card(c, [FOOD])
    build = db.get_conn(path)
    r = daily.order(c, 1, cid, Swiggy(during=lambda: build.execute("BEGIN IMMEDIATE")), None, "a1", confirm=True)
    assert [(o["status"], o["order_id"]) for o in r["orders"]] == [("placed", "SWG-1")]
    build.rollback()
    assert _statuses(c) == ["unknown"]          # the write-ahead row: the meal stays closed
    with pytest.raises(ValueError, match="already ordered"):
        daily.order(c, 1, cid, Swiggy(), None, "a1", confirm=True)


def test_db_busy_before_sending_orders_nothing(tmp_path):
    path = tmp_path / "t.db"
    c = _db(path)
    c.execute("PRAGMA busy_timeout=100")
    cid = _card(c, [FOOD])
    build = db.get_conn(path)
    build.execute("BEGIN IMMEDIATE")
    sw = Swiggy()
    r = daily.order(c, 1, cid, sw, None, "a1", confirm=True)
    build.rollback()
    assert sw.calls == 0 and r["orders"][0]["status"] == "failed" and _statuses(c) == []


def test_no_answer_to_place_is_unknown_and_closes_the_meal(monkeypatch):
    monkeypatch.setattr(daily, "weather", lambda city, day: {})
    c = _db()
    cid = _card(c, [FOOD])
    other = _card(c, [dict(FOOD, id="m2", name="Chole Rice")], pos=1)
    r = daily.order(c, 1, cid, Swiggy(fail=SwiggyMCPError("no answer", unknown=True)), None, "a1", confirm=True)
    assert r["orders"][0]["status"] == "unknown" and r["orders"][0]["fallback_url"] is None
    slot = daily.today(c, 1, DAY, datetime(2026, 11, 4, 9), lambda v: [], lambda q: [])["slots"][0]
    assert slot["ordered"]["status"] == "unknown" and slot["ordered"]["card_id"] == cid
    for card in (cid, other):
        with pytest.raises(ValueError, match="already ordered"):
            daily.order(c, 1, card, Swiggy(), None, "a1", confirm=True)
    assert daily._ordered(c, 1, DAY, "lunch")   # so build_day / reminders leave this meal alone


def test_addon_is_not_checked_out_alone_when_the_restaurant_order_failed():
    class IM:
        checkouts = 0
        def update_cart(self, *a): pass
        def checkout(self, *a):
            IM.checkouts += 1
            return {"data": {"orderId": "IM1"}}
    c = _db()
    cid = _card(c, [FOOD, DAHI])
    r = daily.order(c, 1, cid, Swiggy(fail=ValueError("restaurant closed")), IM(), "a1", confirm=True)
    assert IM.checkouts == 0 and [o["status"] for o in r["orders"]] == ["failed", "failed"]
    assert not daily._ordered(c, 1, DAY, "lunch", daily.CLOSED)     # the meal can still be ordered


def test_place_is_unknown_only_when_it_may_have_reached_swiggy(monkeypatch):
    client = SwiggyMCPClient(token="t")
    for err, unknown in ((TimeoutError("read timed out"), True), (ConnectionResetError(), True),
                         (urllib.error.URLError("connection refused"), False)):
        def boom(*a, **k):
            raise err
        monkeypatch.setattr(swiggy_mcp.urllib.request, "urlopen", boom)
        with pytest.raises(SwiggyMCPError) as e:
            client.call("place_food_order", {"addressId": "a1"})
        assert e.value.unknown is unknown, err


def test_mcp_iserror_result_is_raised(monkeypatch):
    client = SwiggyMCPClient(token="t")
    monkeypatch.setattr(client, "_rpc", lambda *a, **k: {
        "isError": True, "content": [{"type": "text", "text": "Item not available"}]})
    with pytest.raises(SwiggyMCPError, match="Item not available"):
        client.call("update_food_cart", {})


def test_expired_token_mid_session_asks_for_login_instead_of_500(monkeypatch):
    import app
    claims = base64.urlsafe_b64encode(json.dumps({"exp": time.time() - 60}).encode()).decode().rstrip("=")
    class Dead:
        token = f"h.{claims}.s"
    for k in ("mode", "client", "fetcher", "needs_auth", "token_expired"):
        monkeypatch.setitem(app.STATE, k, app.STATE[k])
    monkeypatch.setitem(app.STATE, "mode", "mcp")
    monkeypatch.setitem(app.STATE, "client", Dead())
    assert app._im_client() is None
    assert app.STATE["token_expired"] and app.STATE["needs_auth"] and not app._live()
