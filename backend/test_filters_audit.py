"""Hard-rule audit regressions: diet, allergies on sides, never-blocks, edit_card bounds, quality gate."""
from dataclasses import replace

import pytest

import daily
import plan_quality
from catalog import mock_catalog
from test_daily import DAY, conn, dishes_fn, im_fn, view  # noqa: F401  (conn is a fixture)

BASE = next(x for x in mock_catalog() if x.veg and x.meal_type == "lunch" and x.course == "complete")


def _kept(conn, diet, names, veg, allergies=()):
    daily.save_profile(conn, 1, {"diet_type": diet, "allergies": list(allergies)})
    p = daily.get_profile(conn, 1)
    drafts = [{"items": [daily._dish_item(replace(BASE, dish_id=f"x{i}", name=n, restaurant_id=f"r{i}", veg=veg,
                                                  price=200))], "price": 200} for i, n in enumerate(names)]
    kept, _ = daily.filter_and_score(conn, 1, p, DAY, "lunch", drafts, daily.context(conn, 1, p, DAY))
    return [c["items"][0]["name"] for c in kept]


def test_eggetarian_gets_egg_but_no_meat(conn):
    assert _kept(conn, "eggetarian", ["Lamb Rogan Josh Rice", "Murgh Biryani", "Gosht Biryani", "Egg Biryani"],
                 veg=False) == ["Egg Biryani"]


def test_vegan_gets_no_dairy_and_word_starts_dont_overblock(conn):
    assert _kept(conn, "vegan", ["Dal Makhani Rice Combo", "Malai Kofta Thali", "Veggie Burger Meal",
                                 "Classic Veg Thali"], veg=True) == ["Veggie Burger Meal", "Classic Veg Thali"]
    item = {"name": "Veg Thali", "veg": True, "allergens": [{"name": "dairy", "how": "removable"}]}
    assert not daily._item_safe(item, "vegan") and daily._item_safe(item, "veg")   # the profile knows the ghee


def test_breads_and_chai_carry_their_allergens():
    gluten, dairy = [{"name": "gluten", "severe": True}], [{"name": "dairy", "severe": True}]
    for n in ("Chole Bhature", "Phulka", "Poori", "Rumali Roti", "Amritsari Kulche", "Tawa Rotis"):
        assert daily._name_allergen(n, gluten), n
    assert daily._name_allergen("Masala Chai", dairy) and not daily._name_allergen("Makhana", dairy)


def test_rain_chai_and_curry_carb_must_pass_the_rules(conn, monkeypatch):
    monkeypatch.setattr(daily, "weather", lambda city, day: {"rain": True})
    snack = [replace(BASE, dish_id="p1", name="Onion Pakoda", restaurant_id="r1", price=90, dish_kind="snack"),
             replace(BASE, dish_id="t1", name="Masala Tea", restaurant_id="r1", price=30, dish_kind="beverage")]
    for prof in ({"diet_type": "veg", "allergies": [{"name": "dairy", "severe": True}]},
                 {"diet_type": "vegan", "allergies": []}):
        daily.save_profile(conn, 1, prof)
        drafts = daily.candidates("snack", DAY, daily.get_profile(conn, 1), lambda v: snack, lambda q: [], conn)
        assert ["Masala Tea"] not in [[i["name"] for i in d["items"][1:]] for d in drafts]
    # gluten allergy: the curry comes with rice, not the cheaper roti (and isn't lost)
    daily.save_profile(conn, 1, {"diet_type": "veg", "allergies": [{"name": "gluten", "severe": True}]})
    curry = next(x for x in mock_catalog() if x.name == "Dal Tadka")
    pool = [curry, replace(curry, dish_id="rt", name="Tawa Roti", price=12, course="bread"),
            replace(curry, dish_id="sr", name="Steamed Rice", price=60, course="staple")]
    drafts = daily.candidates("dinner", DAY, daily.get_profile(conn, 1), lambda v: pool, lambda q: [], conn)
    assert [[i["name"] for i in d["items"]] for d in drafts] == [["Dal Tadka", "Steamed Rice"]]


def test_change_sides_reads_the_missing_veg_mark_and_caps_repeats(conn):
    daily.save_profile(conn, 1, {"diet_type": "veg", "allergies": [{"name": "gluten", "severe": True}]})
    card = next(c for s in view(conn)["slots"] for c in s["cards"] if c["items"][0]["source"] == "food")
    menu = [{"id": "g1", "name": "Gosht Pulao", "price": 150, "category": "Rice"},      # no isVeg = non-veg
            {"id": "a1", "name": "Anda Paratha", "price": 60, "category": "Breads"},
            {"id": "p1", "name": "Phulka", "price": 15, "isVeg": True, "category": "Breads"},
            {"id": "r1", "name": "Jeera Rice", "price": 90, "isVeg": True, "category": "Rice"}]
    menu_fn = lambda rid: menu  # noqa: E731
    opts = daily.card_options(conn, 1, card["id"], dishes_fn, im_fn, menu_fn=menu_fn)
    assert [o["id"] for o in opts["sides"]] == ["r1"]
    with pytest.raises(ValueError):   # 6 + 6 of one side would beat the 1-6 cap
        daily.edit_card(conn, 1, card["id"], [{"id": "r1", "quantity": 6}, {"id": "r1", "quantity": 6}], None,
                        dishes_fn, im_fn, menu_fn=menu_fn)


def test_never_blocks_every_version_of_the_dish():
    blocks = {("dish", "rajma chawal")}
    assert daily._blocked({"name": "Kadchi Plain Rajma-Chawal", "restaurant_name": "B"}, blocks)
    assert not daily._blocked({"name": "Rajma Masala", "restaurant_name": "B"}, blocks)


def test_quality_gate_flags_diet_and_allergen(conn):
    v = {"diet": "veg", "profile": {"allergies": [{"name": "peanut", "severe": True}]}, "slots": [
        {"slot": "snack", "cards": [{"id": 1, "items": [{"source": "food", "name": "Chicken Momos", "veg": False}]},
                                    {"id": 2, "items": [{"source": "instamart", "name": "Peanut Chikki"}]}]}]}
    rules = {(i["card_id"], i["rule"]) for i in plan_quality.check_day(conn, v)}
    assert {(1, "diet"), (2, "allergen")} <= rules


@pytest.mark.parametrize("typed, dish, allergen", [
    ("nuts", "Peanut Chaat", "peanut"), ("nuts", "Kaju Curry", "tree_nut"),
    ("seafood", "Prawn Curry", "shellfish"), ("seafood", "Fish Fry", "fish")])
def test_nuts_and_seafood_cover_both_allergens(typed, dish, allergen):
    mine = [{"name": typed, "severe": False}]
    assert daily._name_allergen(dish, mine) == typed and not daily._name_allergen("Dal Fry", mine)
    chutney = {"name": "Chef Special", "source": "food", "allergens": [{"name": allergen, "how": "core"}]}
    assert daily._allergy_check([chutney], mine)[0] == typed
