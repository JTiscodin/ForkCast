"""Learning/budget/date audit regressions (Forget, re-rating, fan-out, IST day)."""
from datetime import date, datetime, timedelta, timezone

import pytest

import daily
import db


@pytest.fixture
def conn(monkeypatch, tmp_path):
    monkeypatch.setattr(daily, "MEMORY_DIR", tmp_path)
    c = db.get_conn(":memory:")
    c.executescript(db.SCHEMA)
    c.execute("INSERT INTO users (id, name) VALUES (1, 'T')")
    daily.save_profile(c, 1, {"diet_type": "veg"})
    return c


def _later(days):
    return datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=days)


def test_forget_stays_neutral_as_old_signals_fade(conn):
    daily.record(conn, 1, "up", "dish", "rajma chawal")
    daily.edit_memory(conn, 1, "dish", "rajma chawal", delete=True)
    daily.recompute(conn, 1, now=_later(60))
    assert daily.weights(conn, 1)[0].get(("dish", "rajma chawal"), 0) == 0
    assert not daily.memory(conn, 1)["bullets"]
    daily.record(conn, 1, "up", "dish", "rajma chawal")      # new evidence still counts, old reasons stay forgotten
    b = daily.memory(conn, 1)["bullets"][0]
    assert b["weight"] == pytest.approx(3) and b["why"] == "You liked it"


def test_show_less_on_a_like_never_drifts_into_a_dislike(conn):
    daily.record(conn, 1, "up", "dish", "poha")
    daily.edit_memory(conn, 1, "dish", "poha", weight=1)
    daily.recompute(conn, 1, now=_later(60))
    assert daily.weights(conn, 1)[0][("dish", "poha")] == pytest.approx(1)


def test_forget_on_a_blocked_dish_allows_it_again(conn):
    daily.record(conn, 1, "never", "dish", "upma", value=0)
    daily.edit_memory(conn, 1, "dish", "upma", delete=True)
    assert ("dish", "upma") not in daily.weights(conn, 1)[1]


def _card(conn):
    conn.execute("INSERT INTO daily_menu (id, user_id, date, slot) VALUES (1, 1, '2026-12-09', 'lunch')")
    item = {"name": "Paneer Tikka", "cuisine": "north_indian", "restaurant_name": "R1", "source": "food"}
    conn.execute("INSERT INTO menu_card (id, menu_id, role, items, price) VALUES (7, 1, 'usual', ?, 200)",
                 (__import__("json").dumps([item]),))
    return daily.get_card(conn, 7)


def test_double_tap_and_rerating_a_card_count_once(conn):
    card = _card(conn)
    for t in ("up", "up", "down"):
        daily.record_card(conn, 1, card, t)
    w = daily.weights(conn, 1)[0]
    assert w[("dish", "paneer tikka")] == pytest.approx(-3)           # the last opinion, not -3+3+3
    # fan-out is a third: one disliked dish doesn't sink its whole cuisine as hard as the dish
    assert w[("cuisine", "north_indian")] == pytest.approx(-1)


def test_local_day_is_ist_on_a_utc_server(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):   # 20:00 UTC on the 8th = 01:30 IST on the 9th
            return datetime(2026, 12, 8, 20, 0, tzinfo=timezone.utc).astimezone(tz)
    monkeypatch.setattr(daily, "datetime", Clock)
    assert daily.local_now() == datetime(2026, 12, 9, 1, 30)


def test_budget_month_starts_on_the_ist_signup_day(conn):
    conn.execute("UPDATE users SET created_at='2026-12-08 20:00:00' WHERE id=1")   # 01:30 IST on the 9th
    b = daily.budget(conn, 1, daily.get_profile(conn, 1), date(2026, 12, 20))
    assert b["cycle_start"] == "2026-12-09"
