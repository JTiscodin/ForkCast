"""Catalogue-layer regressions: diet flags, slot assignment, menu descriptions, cache builds."""
import threading
import time

import catalog_fetcher as CF


def test_string_and_egg_veg_flags_are_not_veg():
    assert CF._is_veg({"name": "Egg Curry Special", "isVeg": "0"}) is False
    assert CF._is_veg({"name": "Akuri", "isVeg": "false"}) is False
    assert CF._is_veg({"name": "Akuri", "isVeg": True, "vegClassifier": "EGG"}) is False
    assert CF._is_veg({"name": "Dal Tadka", "isVeg": "1"}) is True
    assert CF._is_veg({"name": "Dal Tadka", "vegClassifier": "VEG"}) is True


def _item(i, name):
    return {"menu_item_id": i, "name": name, "price": 200, "isVeg": True,
            "restaurant_id": "r1", "restaurant_name": "R"}


def test_slot_comes_from_the_dish_not_the_breakfast_seed():
    f = CF.CatalogFetcher(mode="mcp", mcp_client=object(), address_id="a")
    assert f._map_item(_item("e1", "Egg Biryani"), "breakfast").meal_type == "lunch"
    assert f._map_item(_item("s1", "Veg Grilled Sandwich"), "breakfast").meal_type == "breakfast"
    assert f._map_item(_item("d1", "Masala Dosa"), "dinner").meal_type == "breakfast"
    assert f._map_item(_item("k1", "Kadai Paneer"), "dinner").meal_type == "dinner"


def test_descriptions_read_the_live_data_wrapped_menu():
    class Menu:
        def call(self, tool, args):
            return {"data": {"hasMore": False, "categories": [
                {"items": [{"name": "Raj Kachori", "description": "Crispy kachori"}],
                 "subcategories": [{"items": [{"name": "Dal Bati", "description": "Baked wheat balls"}]}]}]}}
    descs = CF.CatalogFetcher(mode="mcp", mcp_client=Menu(), address_id="a")._fetch_descriptions("r1", "a")
    assert descs == {"raj kachori": "Crispy kachori", "dal bati": "Baked wheat balls"}


class _Fetcher:
    def __init__(self, fail=False):
        self.calls, self.fail = 0, fail

    def fetch(self, **kw):
        self.calls += 1
        time.sleep(0.2)
        if self.fail:
            raise RuntimeError("429")
        return [object()]


def _live_app(monkeypatch, fetcher):
    import app
    monkeypatch.setitem(app.STATE, "mode", "mcp")
    monkeypatch.setitem(app.STATE, "client", object())
    monkeypatch.setitem(app.STATE, "fetcher", fetcher)
    monkeypatch.setitem(app.STATE, "address_id", "A")
    monkeypatch.setattr(app, "_CATALOG_CACHE", {})
    monkeypatch.setattr(app, "_CATALOG_AT", {})
    return app


def test_concurrent_cold_requests_build_the_catalogue_once(monkeypatch):
    f = _Fetcher()
    app = _live_app(monkeypatch, f)
    ts = [threading.Thread(target=app.get_catalog, args=(True,)) for _ in range(3)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert f.calls == 1


def test_failed_refresh_keeps_old_pool_and_backs_off(monkeypatch):
    f = _Fetcher(fail=True)
    app = _live_app(monkeypatch, f)
    app._CATALOG_CACHE["veg@A"] = ["old"]
    app._CATALOG_AT["veg@A"] = 0          # past the TTL
    for _ in range(3):
        assert app.get_catalog(True) == ["old"]
    assert f.calls == 1
