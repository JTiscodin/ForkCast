"""Follow-ups from the first audit wave: build/order locking, money states, clocks, caches."""
import json
import threading
import time
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import app as app_mod
import daily
import db
import gemini
import nutrition
from catalog import mock_catalog
from swiggy_mcp import SwiggyMCPError
from test_daily import DAY, NOW, conn, dishes_fn, im_fn, view  # noqa: F401  (conn is a fixture)

REMOTE = ("203.0.113.9", 5000)


@pytest.fixture
def remote():
    c = TestClient(app_mod.app, client=REMOTE)
    u = c.post("/user", json={"name": "Followup"}).json()
    h = {"Authorization": "Bearer " + u["token"]}
    yield c, u["user_id"], h
    c.delete(f"/daily/{u['user_id']}", headers=h)


def _menu(uid, slot, status=None):
    """Today's menu for a slot with one card, plus an order record when status is given -> (menu id, card id)."""
    c = db.get_conn()
    try:
        mid = c.execute("INSERT INTO daily_menu (user_id, date, slot) VALUES (?,?,?)",
                        (uid, daily.local_now().date().isoformat(), slot)).lastrowid
        items = [{"source": "food", "id": "m1", "name": "Rajma Chawal", "restaurant_id": "r1",
                  "restaurant_name": "R", "price": 150, "image_url": "", "veg": True}]
        cid = c.execute("INSERT INTO menu_card (menu_id, role, position, items, price) VALUES (?, 'usual', 0, ?, 150)",
                        (mid, json.dumps(items))).lastrowid
        if status:
            c.execute("INSERT INTO order_record (card_id, platform, status, mode) VALUES (?, 'food', ?, 'live')",
                      (cid, status))
        c.commit()
        return mid, cid
    finally:
        c.close()


def test_build_makes_its_network_calls_before_it_writes(conn, monkeypatch):
    """Instamart add-ons and Gemini nutrient estimates ran inside the menu rewrite's open write
    transaction: every other write (an order, a tap) waited on the network, then "database is locked"."""
    inside = []

    def im(q):
        inside.append(conn.in_transaction)
        return im_fn(q)
    monkeypatch.setattr(nutrition, "_llm_estimate", lambda name: inside.append(conn.in_transaction))
    daily.build_day(conn, 1, DAY, dishes_fn, im)
    assert inside and not any(inside)


def test_nightly_token_refresh_keeps_the_address_the_user_picked(monkeypatch):
    import swiggy_auth
    for k in ("mode", "client", "fetcher", "needs_auth", "token_expired", "address_id"):
        monkeypatch.setitem(app_mod.STATE, k, app_mod.STATE[k])
    monkeypatch.setitem(app_mod.STATE, "mode", "mcp")
    monkeypatch.setitem(app_mod.STATE, "address_id", "picked-at-onboarding")
    monkeypatch.setattr(swiggy_auth, "refresh", lambda: "new-token")
    monkeypatch.setattr(app_mod, "_build_client", lambda: None)
    monkeypatch.setattr(daily, "nightly", lambda *a, **k: 0)
    app_mod.run_nightly()
    assert app_mod.STATE["address_id"] == "picked-at-onboarding"


def test_unknown_order_closes_the_meal_to_edits_and_counts_as_spent(conn):
    card, other = view(conn)["slots"][1]["cards"][:2]
    daily.save_profile(conn, 1, {"mode": "live"})

    class NoAnswer:   # Swiggy timed out after the order was sent: it may have been placed
        def place(self, *a, **k):
            raise SwiggyMCPError("read timed out", unknown=True)
    assert daily.order(conn, 1, card["id"], NoAnswer(), None, "a1", confirm=True)["orders"][0]["status"] == "unknown"
    food = daily._total([i for i in card["items"] if i["source"] == "food"])
    assert daily.budget(conn, 1, daily.get_profile(conn, 1), DAY)["spent"] == pytest.approx(food)
    with pytest.raises(ValueError, match="already ordered"):
        daily.edit_card(conn, 1, other["id"], [], [], dishes_fn, im_fn)


def test_live_profile_cant_order_live_remotely_once_live_is_switched_off(remote, monkeypatch):
    """FORKCAST_ALLOW_LIVE was checked only when the mode was saved: a profile set live while it was
    on kept placing real orders on the server's one Swiggy login after it was turned off."""
    client, uid, h = remote
    c = db.get_conn()
    try:
        daily.save_profile(c, uid, {"slots": ["lunch"], "mode": "live"})   # saved while FORKCAST_ALLOW_LIVE=1
    finally:
        c.close()
    _, cid = _menu(uid, "lunch")
    monkeypatch.delenv("FORKCAST_ALLOW_LIVE", raising=False)
    sent = []

    class Swiggy:
        def place(self, *a, dry_run=False, **k):
            sent.append(dry_run)
            return {"order_id": "SWG-1", "status": "dry_run" if dry_run else "confirmed", "amount": 150}
    monkeypatch.setattr(app_mod, "_live", lambda: True)
    monkeypatch.setattr(app_mod, "_daily_deps", lambda: {"food_exec": Swiggy(), "im_client": None, "address_id": "a1"})
    r = client.post(f"/daily/{uid}/order/{cid}", headers=h)
    assert r.status_code == 400 and "switched off" in r.json()["detail"] and sent == []


def test_empty_slot_is_rebuilt_but_at_most_every_recheck(conn):
    """A slot built while the catalogue was empty was saved with no cards and stayed empty all day."""
    daily.today(conn, 1, DAY, NOW, lambda veg: [], lambda q: [])
    assert not any(s["cards"] for s in view(conn)["slots"])        # not rebuilt on every open
    conn.execute(f"UPDATE daily_menu SET generated_at=datetime('now','-{daily.RECHECK_MIN + 1} minutes')")
    assert all(s["cards"] for s in view(conn)["slots"])


def test_profile_change_purges_a_slot_whose_only_order_failed(remote):
    """Every menu with any order record survived a profile change, failed ones too, so a newly
    added allergy left that slot's old cards up all day."""
    client, uid, h = remote
    failed, failed_card = _menu(uid, "lunch", "failed")
    carted, _ = _menu(uid, "dinner", "dry_run")
    r = client.post(f"/daily/{uid}/profile", json={"slots": ["lunch", "dinner"], "allergies": ["peanut"]}, headers=h)
    c = db.get_conn()
    try:
        left = {row[0] for row in c.execute("SELECT id FROM daily_menu WHERE user_id=?", (uid,))}
        c.execute("DELETE FROM order_record WHERE card_id=?", (failed_card,))   # its card is gone: account deletion can't find it
        c.commit()
    finally:
        c.close()
    assert r.status_code == 200 and failed not in left and carted in left


def test_regenerate_never_deletes_the_card_of_an_order_in_flight(tmp_path, monkeypatch):
    """A Never tap regenerates the slot; build_day and order held different locks, so while Swiggy was
    building a dry-run cart (no order row yet) the rebuild deleted the card being ordered."""
    monkeypatch.setattr(gemini, "has_key", lambda: False)
    monkeypatch.setattr(daily, "weather", lambda city, day: {})
    path = tmp_path / "t.db"
    c = db.get_conn(path)
    c.executescript(db.SCHEMA)
    c.execute("INSERT INTO users (id, name) VALUES (1, 'T')")
    daily.save_profile(c, 1, {"diet_type": "nonveg", "slots": ["lunch"]})
    daily.build_day(c, 1, DAY, dishes_fn, im_fn)
    cid = c.execute("SELECT id FROM menu_card ORDER BY position LIMIT 1").fetchone()[0]
    sent, answer, errors = threading.Event(), threading.Event(), []

    class Slow:
        def place(self, *a, **k):
            sent.set()
            answer.wait(10)
            return {"order_id": None, "status": "dry_run", "amount": 150, "eta_min": 30}

    def run(fn):
        def go():
            c2 = db.get_conn(path)
            try:
                fn(c2)
            except Exception as e:  # noqa: BLE001 — surfaced by the assert below
                errors.append(e)
            finally:
                c2.close()
        t = threading.Thread(target=go)
        t.start()
        return t

    ordering = run(lambda c2: daily.order(c2, 1, cid, Slow(), None, "a1", confirm=True))
    assert sent.wait(10)
    regen = run(lambda c2: daily.build_day(c2, 1, DAY, dishes_fn, im_fn, slots=["lunch"]))
    regen.join(1)   # the old build was done by now, and had deleted the card
    answer.set()
    ordering.join(10)
    regen.join(10)
    assert not errors and daily.get_card(c, cid) and daily._ordered(c, 1, DAY, "lunch")


def test_nightly_runs_at_its_hour_in_india_on_a_utc_server(monkeypatch):
    ran = []

    class Stop(BaseException):
        pass

    def stop(_seconds):
        raise Stop
    monkeypatch.setattr(daily, "local_now", lambda: datetime(2026, 11, 4, app_mod.NIGHTLY_HOUR, 5))
    monkeypatch.setattr(app_mod, "run_nightly", lambda: ran.append(1) or 0)
    monkeypatch.setattr(app_mod, "_time", SimpleNamespace(sleep=stop))
    with pytest.raises(Stop):
        app_mod._scheduler()
    assert ran == [1]


@pytest.mark.parametrize("err", [ValueError("no saved Swiggy addresses"), SwiggyMCPError("401", expired=True)])
def test_swap_catalog_falls_back_to_cached_pools_when_the_fetch_fails(monkeypatch, err):
    for k in ("needs_auth", "client", "fetcher"):
        monkeypatch.setitem(app_mod.STATE, k, app_mod.STATE[k])
    monkeypatch.setitem(app_mod.STATE, "token_expired", False)
    dish = mock_catalog()[0]
    monkeypatch.setattr(app_mod, "_CATALOG_CACHE", {"veg@a1": [dish]})

    def fail(*a, **k):
        raise err
    monkeypatch.setattr(app_mod, "get_catalog", fail)
    assert app_mod._swap_catalog() == [dish]
    assert app_mod.STATE["token_expired"] is getattr(err, "expired", False)   # a dead login still asks to reconnect


def test_query_caches_stay_bounded():
    t = time.time()
    cache = {("a1", f"q{i}"): (t - i / 1000, []) for i in range(app_mod._CACHE_MAX)}   # q499 is the oldest
    cache[("a1", "q7")] = (t - app_mod.LOOKUP_TTL_S - 1, [])                           # expired
    app_mod._cache_put(cache, ("a1", "new"), ["row"])
    assert len(cache) == app_mod._CACHE_MAX and ("a1", "q7") not in cache and cache[("a1", "new")][1] == ["row"]
    app_mod._cache_put(cache, ("a1", "newer"), [])
    assert len(cache) == app_mod._CACHE_MAX and ("a1", "q499") not in cache


def test_vegan_keeps_dishes_whose_dairy_can_be_left_out(conn):
    """Removable ghee (jeera rice, rajma chawal) blocked ~70% of vegan meals; a dairy allergy got them with a note."""
    daily.save_profile(conn, 1, {"diet_type": "vegan"})
    p = daily.get_profile(conn, 1)
    base = next(x for x in mock_catalog() if x.veg and x.meal_type == "lunch" and x.course == "complete")

    def draft(i, name, how):
        item = daily._dish_item(replace(base, dish_id=f"v{i}", name=name, restaurant_id=f"rv{i}", price=200))
        return {"items": [{**item, "allergens": [{"name": "dairy", "how": how}]}], "price": 200}
    kept, _ = daily.filter_and_score(conn, 1, p, DAY, "lunch", [draft(0, "Rajma Chawal", "removable"),
                                                                 draft(1, "Veg Korma Rice", "core")],
                                     daily.context(conn, 1, p, DAY))
    assert [(c["items"][0]["name"], c["items"][0]["note"]) for c in kept] == [
        ("Rajma Chawal", "No ghee, butter or cream please, vegan")]


def test_goat_cheese_is_veg_but_goat_is_not():
    assert daily._im_safe("Goat Cheese Salad", "veg") and not daily._im_safe("Goat Curry", "veg")
    assert daily._im_item({"id": "g", "name": "Goat Cheese 100g", "price": 250})["veg"]


def test_one_slow_catalogue_does_not_hold_up_another(monkeypatch):
    """One global lock: a non-veg user's first open waited behind the ~80 s veg warm-up."""
    monkeypatch.setattr(app_mod, "_CATALOG_CACHE", {})
    monkeypatch.setitem(app_mod.STATE, "address_id", "a1")
    veg_started, release = threading.Event(), threading.Event()

    def refresh(key, addr, veg_only, high_protein):
        if veg_only:
            veg_started.set()
            release.wait(10)
        app_mod._CATALOG_CACHE[key] = [key]
    monkeypatch.setattr(app_mod, "_refresh_catalog", refresh)
    veg = threading.Thread(target=app_mod.get_catalog, args=(True,))
    veg.start()
    assert veg_started.wait(10)
    other = threading.Thread(target=app_mod.get_catalog, args=(False,))
    other.start()
    other.join(1)
    early = not other.is_alive()
    release.set()
    veg.join(10)
    other.join(10)
    assert early


def test_addon_skipped_after_an_unknown_restaurant_order_says_so(conn):
    card = next(c for s in view(conn)["slots"] for c in s["cards"] if c["deliveries"] == 2)
    daily.save_profile(conn, 1, {"mode": "live"})

    class NoAnswer:
        def place(self, *a, **k):
            raise SwiggyMCPError("read timed out", unknown=True)
    orders = daily.order(conn, 1, card["id"], NoAnswer(), None, "a1", confirm=True)["orders"]
    assert [o["status"] for o in orders] == ["unknown", "failed"] and "couldn't confirm" in orders[1]["error"]


def test_profile_save_keeps_the_card_of_a_cart_being_built(remote):
    client, uid, h = remote
    mid, cid = _menu(uid, "lunch")
    done = []
    save = threading.Thread(target=lambda: done.append(
        client.post(f"/daily/{uid}/profile", json={"allergies": ["peanut"]}, headers=h).status_code))
    with daily._ORDER_LOCK:   # Swiggy is still answering
        save.start()
        save.join(2)
        assert not done
        c = db.get_conn()
        c.execute("INSERT INTO order_record (card_id, platform, status, mode) VALUES (?, 'food', 'dry_run', 'dry_run')", (cid,))
        c.commit()
    save.join(20)
    left = c.execute("SELECT 1 FROM daily_menu WHERE id=?", (mid,)).fetchone()
    c.close()
    assert done == [200] and left


def test_today_survives_swiggy_being_down(conn, remote, monkeypatch):
    def down(veg_only):
        raise SwiggyMCPError("Swiggy isn't accepting our requests right now (HTTP 403)")
    daily.save_profile(conn, 1, {"slots": ["lunch"]})
    view(conn)                                                    # lunch is built, then Swiggy goes down
    daily.save_profile(conn, 1, {"slots": ["lunch", "dinner"]})
    slots = daily.today(conn, 1, DAY, NOW, down, im_fn)["slots"]
    assert slots[0]["cards"] and not slots[1]["cards"]            # dinner can't be built; lunch still shows
    client, uid, h = remote
    monkeypatch.setattr(app_mod, "get_catalog", down)
    client.post(f"/daily/{uid}/profile", json={"slots": ["lunch"]}, headers=h)
    r = client.get(f"/daily/{uid}/today", headers=h)
    assert r.status_code == 503 and "isn't answering" in r.json()["detail"] and "403" not in r.text


def test_remote_order_to_another_address_is_refused_not_redirected(remote, monkeypatch):
    client, uid, h = remote
    _, cid = _menu(uid, "lunch")
    sent = []
    monkeypatch.setattr(app_mod.daily, "order", lambda *a, **k: sent.append(a[5]) or {})
    monkeypatch.setitem(app_mod.STATE, "address_id", "home")
    r = client.post(f"/daily/{uid}/order/{cid}?address_id=office", headers=h)
    assert r.status_code == 400 and "address" in r.json()["detail"] and not sent
    assert client.post(f"/daily/{uid}/order/{cid}?address_id=home", headers=h).status_code == 200 and sent == ["home"]


def test_not_today_really_leaves_the_day(conn):
    """Browser test 2026-12-25: "Swapped Rajma Chawal out for today" and the dish came back in another spot."""
    today = daily.local_now().date()
    names = lambda: [c["items"][0]["name"] for c in daily.today(conn, 1, today, NOW, dishes_fn, im_fn)["slots"][0]["cards"]]  # noqa: E731
    daily.save_profile(conn, 1, {"slots": ["lunch"]})
    dish = names()[0]
    card = daily.today(conn, 1, today, NOW, dishes_fn, im_fn)["slots"][0]["cards"][0]
    daily.record_card(conn, 1, daily.get_card(conn, card["id"]), "not_today", 0)
    daily.build_day(conn, 1, today, dishes_fn, im_fn, slots=["lunch"])
    assert names() and dish not in names()
    conn.execute("UPDATE feedback_event SET ts=datetime(ts, '-1 day')")   # tomorrow it may come back
    daily.build_day(conn, 1, today, dishes_fn, im_fn, slots=["lunch"])
    assert dish in names()


def test_never_removes_the_card_even_when_the_meal_has_a_cart(remote):
    client, uid, h = remote
    mid, carted = _menu(uid, "lunch", "dry_run")
    c = db.get_conn()
    items = c.execute("SELECT items FROM menu_card WHERE id=?", (carted,)).fetchone()[0].replace("Rajma Chawal", "Poha")
    other = c.execute("INSERT INTO menu_card (menu_id, role, position, items, price) VALUES (?, 'new', 1, ?, 90)",
                      (mid, items)).lastrowid
    c.commit()
    for card in (other, carted):   # the card in the cart stays: it is what the user is about to pay for
        assert client.post(f"/daily/{uid}/feedback", json={"card_id": card, "type": "never"}, headers=h).status_code == 200
    left = [r[0] for r in c.execute("SELECT id FROM menu_card WHERE menu_id=?", (mid,))]
    c.close()
    assert left == [carted]
