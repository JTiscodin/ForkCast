"""Free-text meal logging and nutrition lookups: Hinglish names, quantities, wrong matches, absurd kcal."""
from datetime import date, timedelta

import pytest

import daily
import db
import gemini
import nutrition

DAY = date(2026, 11, 4)


@pytest.fixture
def conn(monkeypatch, tmp_path):
    monkeypatch.setattr(gemini, "has_key", lambda: False)
    monkeypatch.setattr(daily, "MEMORY_DIR", tmp_path)
    c = db.get_conn(":memory:")
    c.executescript(db.SCHEMA)
    c.execute("INSERT INTO users (id, name) VALUES (1, 'T')")
    daily.save_profile(c, 1, {"diet_type": "nonveg"})
    return c


def say(conn, text, slot="lunch"):
    return daily.log_food(conn, 1, DAY, slot, "chat_log", daily.parse_food_text(text))["nutrients"]["kcal"]


def eaten(conn, day=DAY):
    return daily.nutrition_state(conn, 1, daily.get_profile(conn, 1), day)


def look(name, **kw):
    return nutrition.lookup(None, name, llm=False, **kw)


# ---------------------------------------------------------------- what the text says

@pytest.mark.parametrize("text, names", [
    ("do roti", ["roti", "roti"]),
    ("teen chapati aur aadhi katori chawal", ["chapati"] * 3 + ["half chawal"]),
    ("half plate rice", ["half rice"]),
    ("1.5 roti", ["roti", "half roti"]),
    ("one and a half roti", ["roti", "half roti"]),
    ("2roti", ["roti", "roti"]),
    ("roti x2", ["roti", "roti"]),
    ("idli 4 with sambar", ["idli"] * 4 + ["sambar"]),
    ("dal 2 roti 1 sabzi", ["dal", "roti", "roti", "sabzi"]),
    ("2 roti sabzi", ["roti", "roti", "sabzi"]),
    ("1 katori dal", ["dal"]),
    ("a glass of milk", ["milk"]),
    ("maine dal aur chawal khaya", ["dal", "chawal"]),
])
def test_quantities_and_hinglish_are_read(text, names):
    assert daily.parse_food_text(text) == names


@pytest.mark.parametrize("text, names", [
    ("I've eaten 2 roti", ["roti", "roti"]),
    ("was hungry so i ate 3 samosas", ["samosas"] * 3),
    ("had pizza with friends", ["pizza"]),
    ("2 pm had dal", ["dal"]),
    ("chicken 65", ["chicken 65"]),
    ("7up", ["soft drink"]),
])
def test_words_and_numbers_that_are_not_food_or_quantity(text, names):
    assert daily.parse_food_text(text) == names


def test_nothing_eaten_is_a_skip_but_unreadable_text_is_an_error():
    for text in ("I ate nothing", "skipped lunch", "kuch nahi", "no lunch today"):
        assert daily.parse_food_text(text) == []
    for text in ("", "   ", "!!!", "123", "at home"):   # used to be saved as a 0 kcal skip or a 450 kcal "123"
        with pytest.raises(ValueError):
            daily.parse_food_text(text)


def test_weights_and_plates_are_not_multiplied_as_servings(conn):
    assert say(conn, "100 gm rice") == 130          # was 6 plates, 1560 kcal
    assert say(conn, "500 ml milk", "snack") == 375
    assert say(conn, "6 momos", "dinner") == 300    # one plate, was 1800
    assert say(conn, "2 egg omelette", "breakfast") == 190


# ---------------------------------------------------------------- what the food is

@pytest.mark.parametrize("name, low, high", [
    ("chai", 30, 120), ("doodh", 100, 200), ("anda", 60, 90), ("banana", 80, 130), ("papad", 30, 80),
    ("chapatis", 60, 100), ("bread", 60, 100), ("puri", 80, 130), ("water", 0, 0)])
def test_everyday_food_is_not_a_450_kcal_meal(name, low, high):
    assert low <= look(name)["nutrients"]["kcal"] <= high


def test_an_unknown_food_is_one_guess_not_one_per_piece(conn):
    assert say(conn, "10 zorblats") == 450           # was 6 x 450
    assert say(conn, "dal and zorblat", "dinner") == 230 + 250   # a side, not a second whole meal


@pytest.mark.parametrize("name, wrong", [
    ("dalia", "dal"), ("ice cream", "rice"), ("Classic Egg Roll", "lassi"), ("glass of water", "lassi"),
    ("Button Mushroom Curry", "mutton curry"), ("Rotisserie Chicken", "roti"), ("Dalgona Coffee", "dal"),
    ("Aloo Gobi", "gobi 65"), ("Masala Chaap", "chaas"), ("buttermilk", "milk")])
def test_look_alike_names_do_not_match(name, wrong):
    assert look(name)["canonical"] != wrong


@pytest.mark.parametrize("name, parts", [
    ("dal chawal", "rice + dal"), ("Rajma Chawal", "rajma + rice"), ("roti sabzi", "mix veg + roti"),
    ("Chole Bhature", "bhature + chole"), ("dal tadka with yellow dal and roti", "dal tadka + roti")])
def test_a_combo_counts_every_part(name, parts):
    r = look(name)
    assert r["canonical"] == parts
    assert r["nutrients"]["kcal"] == sum(nutrition._T[p][0] for p in parts.split(" + "))


def test_a_thali_is_not_its_roti():
    for name in ("Veg Thali (2 Roti, Rice, Dal)", "Chur Chur Naan Thali"):
        assert look(name, menu=True)["canonical"] == "thali"
    assert look("Paneer Masala with Naan", menu=True)["canonical"] == "paneer"


def test_frying_oil_whole_birds_and_whole_pots_are_not_a_serving():
    for name in ("Paneer Pulao", "Chilli Paneer", "Boondi Raita", "Dum Aloo", "Poori", "Tandoori Chicken",
                 "Veg Manchurian", "Aloo Gobi"):
        assert 90 <= look(name, menu=True)["nutrients"]["kcal"] <= 700, name   # 921 to 4,876 before
    soup = look("Chicken Sweet Corn Soup")["nutrients"]
    assert 4 * (soup["protein"] + soup["carbs"]) + 9 * soup["fat"] <= 1.3 * soup["kcal"]   # 35 g protein in 68 kcal


def test_menu_plates_and_packs_are_one_persons_serving(conn):
    kcal = lambda name: daily._card_nutrition(conn, [{"name": name}], llm=False)[0]["kcal"]
    assert kcal("Idli") == kcal("Ghee Podi Idli") == 240      # a plate; 34 kcal hid idli from breakfast
    assert kcal("Idli Sambar") > kcal("Idli Sambar (2 Pcs)") > 200
    assert kcal("Eggs 6pc") == 140 and kcal("Brown Bread 400 g") == 150
    one = look("Paneer Paratha")["nutrients"]["kcal"]
    assert kcal("Paneer Paratha (2 Pcs)") == pytest.approx(2 * one, abs=0.1)
    assert kcal("Boiled Eggs (3 pcs)") == pytest.approx(3 * look("boiled egg")["nutrients"]["kcal"], abs=0.1)


def test_a_broken_model_estimate_is_not_cached(monkeypatch):
    monkeypatch.setattr(gemini, "has_key", lambda: True)
    row = lambda kcal: "{" + ", ".join(f'"{k}": {kcal if k == "kcal" else 1}' for k in nutrition.KEYS) + "}"
    for bad in ("9000", "-50", "NaN"):
        monkeypatch.setattr(gemini, "chat", lambda *a, _b=bad, **k: row(_b))
        assert nutrition.lookup(None, "zorblat")["source"] == "default"
    monkeypatch.setattr(gemini, "chat", lambda *a, **k: row("300"))
    assert nutrition.lookup(None, "zorblat")["nutrients"]["kcal"] == 300


# ---------------------------------------------------------------- the same meal, once

def test_the_same_meal_is_logged_once(conn):
    first = say(conn, "dal and 2 roti")
    assert say(conn, "dal and 2 roti") == first and eaten(conn)["today"]["kcal"] == first
    conn.execute("UPDATE consumption_log SET created_at=datetime('now', '-2 hours')")
    say(conn, "dal and 2 roti")   # hours later it is a second helping
    assert eaten(conn)["today"]["kcal"] == pytest.approx(2 * first, abs=0.2)


def test_saying_what_the_home_meal_was_replaces_the_guess(conn):
    daily.log_food(conn, 1, DAY, "lunch", "nudge", ["home meal"])
    kcal = say(conn, "I had dal and 2 roti at home")
    assert eaten(conn)["today"]["kcal"] == kcal
    assert ("dish", "home meal") not in daily.weights(conn, 1)[0]


def test_telling_us_about_the_ordered_meal_adds_only_what_is_new(conn):
    daily.log_food_items(conn, 1, {"date": DAY.isoformat(), "slot": "lunch", "items": [{"name": "Hyderabadi Chicken Biryani"}],
                                   "nutrients": {"kcal": 650}})
    assert say(conn, "had the biryani") == 650 and eaten(conn)["today"]["kcal"] == 650
    say(conn, "had the biryani and 1 coke")
    assert eaten(conn)["today"]["kcal"] == 650 + 130


def test_six_roti_are_one_vote_for_roti(conn):
    say(conn, "6 roti")
    assert conn.execute("SELECT COUNT(*) FROM feedback_event WHERE key='roti'").fetchone()[0] == 1


def test_a_skipped_meal_does_not_halve_the_weekly_average(conn):
    daily.log_food(conn, 1, DAY - timedelta(days=1), "lunch", "chat_log", ["rajma"])
    before = eaten(conn)
    daily.log_food(conn, 1, DAY, "lunch", "nudge", [])
    after = eaten(conn)
    assert after["week_avg"] == before["week_avg"] and after["days_logged"] == 1
    assert "lunch" not in after["remaining_slots"]
