"""Daily personalized meals — docs/SPEC-daily-personalization.md.

One module, plain functions over a sqlite3 connection. app.py injects the two
live dependencies so this stays testable with fakes:
  dishes_fn(veg_only) -> [catalog.Dish]        restaurant candidates
  im_fn(query)        -> [normalized IM rows]  Instamart search (instamart.search)

Pipeline per slot (§3.2): candidates -> hard filters (weekday diet, allergies ->
excluded bucket, never-show, guardrail price, repetition) -> weighted score ->
role picks (usual / gap / new / budget, restaurant once per day) -> Instamart
gap add-on -> persist daily_menu + menu_card + excluded_card.
"""
import calendar
import json
import math
import re
import sqlite3
import threading
import urllib.parse
import urllib.request
from collections import Counter
from datetime import date as _date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import dish_profile
import nutrition
import taste_profile as tp
from instamart import payable
from swiggy_mcp import SwiggyMCPError

_BUILD_LOCK = threading.RLock()   # re-entrant: today() holds it while calling build_day

SLOTS = ("breakfast", "lunch", "snack", "dinner")
DIETS = ("veg", "eggetarian", "nonveg", "jain", "vegan")
GOALS = ("lose", "maintain", "gain", "high_protein")
DEFAULT_WINDOWS = {"breakfast": ["07:00", "10:00"], "lunch": ["12:00", "15:00"],
                   "snack": ["16:30", "18:30"], "dinner": ["19:30", "22:30"]}
ROLES = ("usual", "gap", "new", "budget")
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
MAX_ORDER = 1000          # Swiggy guardrail: cart total must stay below this
REPEAT_DAYS = 3
HALF_LIFE_DAYS = 14       # signals fade over ~4 weeks
MOOD_HALF_LIFE_DAYS = 2   # "not today" is a mood, not a taste
# score = a*preference + b*gap_fit + c*weather_season + d*budget_fit + e*novelty
WEIGHTS = {"pref": 0.35, "gap": 0.25, "weather": 0.10, "budget": 0.15, "novelty": 0.15}
MEMORY_DIR = Path(__file__).parent / "data" / "taste"
LOCAL_TZ = ZoneInfo("Asia/Kolkata")


def local_now():
    """Naive wall-clock time for our (Indian) users: a UTC server is a day behind until 05:30 IST."""
    return datetime.now(LOCAL_TZ).replace(tzinfo=None)

# §3.4 starting values
EVENT_DELTAS = {"ordered": 3, "up": 3, "down": -3, "skip": -0.3,
                "not_today": -0.5, "off_plan": 2, "quiz": 3, "history": 2,
                "no_reorder": -0.5}   # passed over a dish you ordered before (spec 1.7 implicit)

# ---------------------------------------------------------------- profile

def _j(v, default):
    try:
        return json.loads(v) if isinstance(v, str) else (v if v is not None else default)
    except ValueError:
        return default


def get_profile(conn, user_id):
    r = conn.execute("SELECT * FROM user_profile WHERE user_id=?", (user_id,)).fetchone()
    if not r:
        return None
    p = dict(r)
    p["weekday_overrides"] = _j(p["weekday_overrides"], {})
    p["allergies"] = _j(p["allergies"], [])
    p["slots"] = _j(p["slots"], ["breakfast", "lunch", "dinner"])
    p["windows"] = {**DEFAULT_WINDOWS, **_j(p["windows"], {})}
    return p


def save_profile(conn, user_id, data):
    """Validate + upsert. Unknown values are rejected (trust boundary)."""
    cur = get_profile(conn, user_id) or {}
    p = {**{"diet_type": "veg", "weekday_overrides": {}, "allergies": [],
            "goal": "maintain", "slots": ["breakfast", "lunch", "dinner"],
            "windows": {}, "monthly_budget": 6000, "city": None, "mode": "dry_run"},
         **{k: v for k, v in cur.items() if k != "windows"},
         **{k: v for k, v in data.items() if v is not None}}
    if p["diet_type"] not in DIETS:
        raise ValueError(f"diet_type must be one of {DIETS}")
    if any(str(k) not in "0123456" or len(str(k)) != 1 or v not in DIETS
           for k, v in p["weekday_overrides"].items()):
        raise ValueError("weekday_overrides: {'0'..'6': diet_type}")
    if p["goal"] not in GOALS:
        raise ValueError(f"goal must be one of {GOALS}")
    if not p["slots"] or any(s not in SLOTS for s in p["slots"]):
        raise ValueError(f"slots must be a non-empty subset of {SLOTS}")
    if p["mode"] not in ("live", "dry_run"):
        raise ValueError("mode must be live or dry_run")
    if float(p["monthly_budget"]) <= 0:
        raise ValueError("monthly_budget must be positive")
    allergies = []
    for a in p["allergies"]:
        a = a if isinstance(a, dict) else {"name": str(a)}
        name = str(a.get("name", "")).strip().lower()
        if name:
            allergies.append({"name": name, "severe": bool(a.get("severe"))})
    windows = {k: list(v) for k, v in {**(cur.get("windows") or {}), **(data.get("windows") or {})}.items()
               if k in SLOTS and DEFAULT_WINDOWS.get(k) != list(v)}
    for k, v in windows.items():
        if not (len(v) == 2 and all(isinstance(t, str) and re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", t) for t in v)
                and v[0] < v[1]):
            raise ValueError(f"{k} time must be two HH:MM times, start before end")
    conn.execute(
        "INSERT OR REPLACE INTO user_profile (user_id, diet_type, weekday_overrides, "
        "allergies, goal, slots, windows, monthly_budget, city, mode, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,datetime('now'))",
        (user_id, p["diet_type"], json.dumps({str(k): v for k, v in p["weekday_overrides"].items()}),
         json.dumps(allergies), p["goal"],
         json.dumps([s for s in SLOTS if s in p["slots"]]), json.dumps(windows),
         float(p["monthly_budget"]), p["city"], p["mode"]))
    conn.commit()
    return get_profile(conn, user_id)


def diet_on(profile, day):
    return profile["weekday_overrides"].get(str(day.weekday()), profile["diet_type"])


def _taste(profile, day, with_allergies):
    return tp.build_profile(profile["user_id"], {
        "veg_level": diet_on(profile, day),
        # goal is NOT a health_goal here: that hard-requires tags most dishes lack;
        # the goal steers through nutrient targets / gap_fit instead
        "allergies": [a["name"] for a in profile["allergies"]] if with_allergies else [],
    })

# ---------------------------------------------------------------- learning

def record(conn, user_id, type_, dimension, key, card_id=None, position=None, value=None):
    """Store one feedback event and apply it to pref_weight instantly."""
    if value is None:
        value = EVENT_DELTAS.get(type_, 0)
    conn.execute("INSERT INTO feedback_event (user_id, type, dimension, key, card_id, "
                 "position, value) VALUES (?,?,?,?,?,?,?)",
                 (user_id, type_, dimension, _norm(key), card_id, position, value))
    conn.commit()
    recompute(conn, user_id)


def record_card(conn, user_id, card, type_, position=None):
    """Fan a card-level signal out to dish (+full), cuisine + restaurant (+1/3)."""
    main = card["items"][0]
    base = EVENT_DELTAS.get(type_, 0)
    small = base / 3   # one disliked dish must not sink its whole cuisine as hard as the dish
    if type_ in ("up", "down", "not_today"):   # one opinion per card: a double tap or re-rating replaces, never adds
        conn.execute("DELETE FROM feedback_event WHERE user_id=? AND card_id=? AND type IN ('up','down','not_today')",
                     (user_id, card["id"]))
    # learn on the standard dish name so one restaurant's rajma chawal teaches all of them
    record(conn, user_id, type_, "dish", main.get("canonical") or main["name"], card["id"], position, base)
    if type_ in ("ordered", "up", "down", "off_plan"):
        if main.get("cuisine"):
            record(conn, user_id, type_, "cuisine", main["cuisine"], card["id"], position, small)
        record(conn, user_id, type_, "restaurant", main.get("restaurant_name", ""),
               card["id"], position, small)


def recompute(conn, user_id, now=None):
    """Rebuild pref_weight from the event log with exponential decay.

    'never' is a permanent hard block; memory edits are explicit and don't decay;
    'forget' wipes everything learned about its key before it.
    """
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)  # sqlite stores naive UTC
    acc, blocks = {}, set()
    for e in conn.execute("SELECT * FROM feedback_event WHERE user_id=? ORDER BY id", (user_id,)):
        k = (e["dimension"], e["key"])
        if e["type"] == "forget":
            acc.pop(k, None)
            continue
        if e["type"] == "never":
            blocks.add(k)
            continue
        if e["type"] == "unblock":
            blocks.discard(k)
            continue
        age = (now - datetime.fromisoformat(e["ts"])).total_seconds() / 86400
        hl = MOOD_HALF_LIFE_DAYS if e["type"] == "not_today" else HALF_LIFE_DAYS
        decay = 1.0 if e["type"] == "memory_edit" else 0.5 ** (max(0.0, age) / hl)
        acc[k] = acc.get(k, 0.0) + e["value"] * decay
    conn.execute("DELETE FROM pref_weight WHERE user_id=?", (user_id,))
    for k in set(acc) | blocks:
        conn.execute("INSERT INTO pref_weight VALUES (?,?,?,?,datetime('now'),?)",
                     (user_id, k[0], k[1], round(acc.get(k, 0.0), 3), int(k in blocks)))
    conn.commit()


def weights(conn, user_id):
    w, blocks = {}, set()
    for r in conn.execute("SELECT * FROM pref_weight WHERE user_id=?", (user_id,)):
        w[(r["dimension"], r["key"])] = r["weight"]
        if r["hard_block"]:
            blocks.add((r["dimension"], r["key"]))
    return w, blocks


def _norm(s):
    return re.sub(r"\s+", " ", (s or "").lower()).strip()

# ---------------------------------------------------------------- memory

MEMORY_WHY = (("never", "You said never"), ("diet_plan", "From your diet plan"), ("memory_edit", "You set this"), ("ordered", "You ordered it here"),
              ("up", "You liked it"), ("down", "You disliked it"), ("quiz", "You picked it at setup"),
              ("history", "From your Swiggy orders"), ("off_plan", "You logged eating it"),
              ("not_today", "You said not today"), ("no_reorder", "You stopped ordering it"),
              ("skip", "You skipped it"))


def memory(conn, user_id):
    """'What we know about you' bullets, strongest first."""
    p = get_profile(conn, user_id)
    w, blocks = weights(conn, user_id)
    out = []
    # why we think so, in the user's terms (strongest source first)
    seen = {}
    for e in conn.execute("SELECT dimension, key, type FROM feedback_event WHERE user_id=? ORDER BY id", (user_id,)):
        if e["type"] == "forget":   # a forgotten reason is never quoted back
            seen.pop((e["dimension"], e["key"]), None)
        else:
            seen.setdefault((e["dimension"], e["key"]), set()).add(e["type"])
    for (dim, key), val in sorted(w.items(), key=lambda kv: -abs(kv[1])):
        if (dim, key) in blocks:
            text = f"Never show {key} ({dim})"
        elif abs(val) < 0.5:
            continue
        else:
            text = f"{'Likes' if val > 0 else 'Not keen on'} {key} ({dim})"
        out.append({"id": f"{dim}:{key}", "dimension": dim, "key": key,
                    "weight": round(val, 2), "blocked": (dim, key) in blocks, "text": text,
                    "why": next((label for t, label in MEMORY_WHY if t in seen.get((dim, key), ())), "")})
    facts = []
    if p:
        facts.append(f"Diet: {p['diet_type']}" + (
            " with weekday overrides " + ", ".join(
                f"{WEEKDAYS[int(d)]}={v}" for d, v in sorted(p["weekday_overrides"].items()))
            if p["weekday_overrides"] else ""))
        if p["allergies"]:
            facts.append("Allergies: " + ", ".join(
                a["name"] + (" (severe)" if a["severe"] else "") for a in p["allergies"]))
        facts.append(f"Goal: {p['goal']}; budget Rs {p['monthly_budget']:.0f}/month")
    return {"facts": facts, "bullets": out[:40]}


def edit_memory(conn, user_id, dimension, key, weight=None, delete=False, block=None):
    """Edits reset the key, then set it as a non-decaying value, so they round-trip.

    A delta against the decaying total would outlive what it cancelled: Forget on a
    like (-3 forever) turned it into a dislike as the like faded.
    """
    _, blocks = weights(conn, user_id)
    k = (dimension, _norm(key))
    if delete:
        if k in blocks:
            record(conn, user_id, "unblock", *k, value=0)
        record(conn, user_id, "forget", *k, value=0)
    elif block is True:
        record(conn, user_id, "never", *k, value=0)
    elif block is False:
        record(conn, user_id, "unblock", *k, value=0)
    elif weight is not None:
        record(conn, user_id, "forget", *k, value=0)
        record(conn, user_id, "memory_edit", *k, value=float(weight))
    write_memory_md(conn, user_id)
    return memory(conn, user_id)


def write_memory_md(conn, user_id):
    m = memory(conn, user_id)
    MEMORY_DIR.mkdir(parents=True, exist_ok=True)
    lines = [f"# Taste memory — user {user_id}", ""] + [f"- {f}" for f in m["facts"]]
    lines += [f"- {b['text']} [{b['weight']:+}]" for b in m["bullets"]]
    path = MEMORY_DIR / f"{int(user_id)}.md"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path

# ---------------------------------------------------------------- weather & season

COOLING = ("curd", "dahi", "raita", "lassi", "chaas", "buttermilk", "coconut", "cucumber",
           "kulfi", "fruit", "sattu", "salad")
WARM = ("soup", "dal", "khichdi", "paratha", "halwa", "biryani", "curry", "rasam",
        "thukpa", "makki", "tea", "pongal")
RAW_STREET = ("salad", "chaat", "pani puri", "golgappa", "bhel", "sev puri", "cut fruit")
# Rainy-day cravings: chai-pakora weather. Fried, hot, eaten with tea.
RAINY = ("pakora", "pakoda", "pakode", "bhajiya", "bhajji", "bhaji", "fritter", "samosa", "kachori", "vada",
         "bonda", "maggi", "momo", "soup", "bhutta", "corn", "chai", "tea")
_WEATHER_CACHE = {}


def _has(name, words):
    n = name.lower()
    return any(re.search(rf"\b{re.escape(w)}", n) for w in words)


def weather_reason(name, day, wx):
    """Plain-words reason shown on the card when the weather is why it ranks high."""
    s = season(day)
    if wx.get("rain") and _has(name, RAINY):
        return "Raining today: chai and pakora weather"
    if s == "monsoon" and _has(name, RAINY):
        return "Monsoon favourite, served hot"
    if (wx.get("hot") or s == "summer") and _has(name, COOLING):
        return "Hot day: something cooling"
    if s == "winter" and _has(name, WARM):
        return "Cold day: warm and filling"
    return None


def season(day):
    m = day.month
    return ("summer" if 3 <= m <= 6 else "monsoon" if 7 <= m <= 9
            else "winter" if m in (12, 1, 2) else "mild")


def weather(city, day):
    """{'hot': bool, 'rain': bool} from open-meteo (free, no key). {} on any failure."""
    if not city:
        return {}
    ck = (city.lower(), day.isoformat())
    if ck in _WEATHER_CACHE:
        return _WEATHER_CACHE[ck]
    out = {}
    try:
        g = _get("https://geocoding-api.open-meteo.com/v1/search?count=1&name="
                 + urllib.parse.quote(city))["results"][0]
        f = _get("https://api.open-meteo.com/v1/forecast?daily=temperature_2m_max,"
                 f"precipitation_sum&timezone=auto&latitude={g['latitude']}"
                 f"&longitude={g['longitude']}&start_date={day}&end_date={day}")["daily"]
        out = {"hot": f["temperature_2m_max"][0] >= 38, "rain": f["precipitation_sum"][0] >= 5}
    except Exception as e:  # noqa: BLE001 — weather is a soft signal only
        print(f"[daily] weather unavailable for {city}: {e}")
    _WEATHER_CACHE[ck] = out
    return out


def _get(url):
    with urllib.request.urlopen(url, timeout=6) as r:
        return json.loads(r.read())


def weather_score(name, day, wx):
    """-1..1 soft re-rank. Never a hard filter."""
    n = name.lower()
    s = season(day)
    cool, warm, raw = (any(w in n for w in ws) for ws in (COOLING, WARM, RAW_STREET))
    x = 0.0
    if s == "summer" or wx.get("hot"):
        x += cool - 0.5 * warm
    if s == "monsoon" or wx.get("rain"):
        x += 0.5 * warm - raw + (1.0 if _has(n, RAINY) else 0.0)
    if s == "winter":
        x += warm - 0.5 * cool
    return max(-1.0, min(1.0, x))

# ---------------------------------------------------------------- budget

def budget_cycle(day, anchor):
    """[start, end) of the budget month holding `day`. It renews on the day of the month the
    user signed up (joined on the 25th: 25 Nov - 24 Dec), not on the 1st, so a mid-month
    signup gets a whole month for its budget. Clamped: joined on the 31st -> renews 28 Feb."""
    def on(y, m):
        return _date(y, m, min(anchor, calendar.monthrange(y, m)[1]))

    def shift(y, m, k):
        y, m = divmod(y * 12 + m - 1 + k, 12)
        return y, m + 1
    start = on(day.year, day.month)
    if start > day:
        start = on(*shift(day.year, day.month, -1))
    return start, on(*shift(start.year, start.month, 1))


def budget(conn, user_id, profile, day):
    """Daily soft cap = (monthly budget + last cycle's rollover - spent) / days left in the cycle.

    Rollover: whatever the last budget month didn't spend carries into this one, if the user
    was on Forkcast then. A virtual ledger: no money is held.
    """
    def spent_in(a, b):   # an "unknown" order may have been placed, so its money counts as spent
        return conn.execute(
            "SELECT COALESCE(SUM(o.amount),0) FROM order_record o JOIN menu_card c ON c.id=o.card_id "
            "JOIN daily_menu m ON m.id=c.menu_id WHERE m.user_id=? AND m.date>=? AND m.date<? "
            f"AND o.status IN ({','.join('?' * len(CLOSED))})",
            (user_id, a.isoformat(), b.isoformat(), *CLOSED)).fetchone()[0]

    monthly = profile["monthly_budget"]
    row = conn.execute("SELECT created_at FROM users WHERE id=?", (user_id,)).fetchone()
    # created_at is naive UTC: a 01:00 IST signup is still yesterday there
    joined = (datetime.fromisoformat(row[0]).replace(tzinfo=timezone.utc).astimezone(LOCAL_TZ).date()
              if row and row[0] else day)
    start, end = budget_cycle(day, joined.day)
    prev, _ = budget_cycle(start - timedelta(days=1), joined.day)
    spent = spent_in(start, end)
    was_here = conn.execute("SELECT 1 FROM daily_menu WHERE user_id=? AND date>=? AND date<? LIMIT 1",
                            (user_id, prev.isoformat(), start.isoformat())).fetchone()
    rollover = max(0.0, monthly - spent_in(prev, start)) if was_here else 0.0
    days_left = (end - day).days
    remaining = monthly + rollover - spent
    # "unspent so far" only counts days this person has actually been on Forkcast
    days_here = max(0, (day - max(start, joined)).days)
    return {"monthly": monthly, "spent": round(spent, 2), "rollover": round(rollover, 2),
            "remaining": round(remaining, 2), "days_left": days_left,
            "cycle_start": start.isoformat(), "cycle_end": (end - timedelta(days=1)).isoformat(),
            # unspent so far = budget for the days already gone, minus what was spent
            "saved_so_far": round(max(0.0, monthly / (end - start).days * days_here - spent), 2),
            "daily_cap": round(max(0.0, remaining) / days_left, 2)}

# ---------------------------------------------------------------- nutrition state

def _logs(conn, user_id, start, end):
    return conn.execute("SELECT * FROM consumption_log WHERE user_id=? AND date>=? AND date<=?",
                        (user_id, start.isoformat(), end.isoformat())).fetchall()


def nutrition_state(conn, user_id, profile, day):
    today = nutrition.add(*[_j(r["nutrients"], {}) for r in _logs(conn, user_id, day, day)])
    week_rows = _logs(conn, user_id, day - timedelta(days=6), day)
    by_day = {}
    for r in week_rows:
        if not _j(r["items"], []):
            continue   # "Skipped" says nothing about the rest of that day
        by_day.setdefault(r["date"], []).append(_j(r["nutrients"], {}))
    # unlogged days are unknown, not zero: average over logged days only
    week_avg = {k: round(sum(nutrition.add(*v)[k] for v in by_day.values()) / len(by_day), 1)
                for k in nutrition.KEYS} if by_day else {}
    logged = {r["slot"] for r in _logs(conn, user_id, day, day)}
    remaining = [s for s in profile["slots"] if s not in logged]
    gap = nutrition.gaps(today, week_avg, profile["goal"], len(remaining))
    return {"today": today, "week_avg": week_avg, "days_logged": len(by_day),
            "targets": nutrition.targets(profile["goal"]), "gap": gap,
            "remaining_slots": remaining}

# ---------------------------------------------------------------- candidates

IM_BUNDLES = {"breakfast": [("curd", "banana"), ("eggs", "bread"), ("poha", "fruit")],
              "snack": [("makhana", "chaas"), ("fruit", "curd"), ("sprouts", "lassi")]}
# What actually goes WITH a meal, per slot. An Indian lunch/dinner takes dahi or a
# kachumber salad on the side, never a milk carton; a gap no sensible side can
# close (vitamin D at dinner) gets no add-on rather than an odd one.
GAP_ADDON = {
    "breakfast": {"protein": "eggs", "calcium": "milk", "vitd": "milk", "b12": "milk",
                  "fibre": "banana", "iron": "dates"},
    "lunch": {"protein": "curd", "calcium": "curd", "b12": "curd", "fibre": "cucumber"},
    "dinner": {"protein": "curd", "calcium": "curd", "b12": "curd", "fibre": "cucumber"},
    "snack": {"fibre": "fruit", "iron": "dates", "protein": "roasted chana"},
}
GAP_LABEL = {"protein": "protein", "calcium": "calcium", "b12": "vitamin B12", "vitd": "vitamin D",
             "fibre": "fibre", "iron": "iron"}
ADDON_LABEL = {"curd": "dahi", "cucumber": "cucumber for a salad", "roasted chana": "roasted chana"}
# matched as word starts (_has): "egg" must not hit "Veggie", "lassi" must not hit "Classic"
_EGG_WORDS = ("egg", "anda", "omelette", "omelet")
_MEAT_WORDS = ("chicken", "murg", "kodi", "mutton", "gosht", "lamb", "goat", "keema", "kheema", "meat",
               "beef", "pork", "ham", "bacon", "sausage", "salami", "pepperoni", "turkey", "duck", "tangdi",
               "kaleji", "nalli", "nihari", "haleem", "fish", "machli", "machhi", "macher", "meen",
               "pomfret", "surmai", "rohu", "bangda", "tuna", "salmon", "prawn", "shrimp", "jhinga",
               "crab", "lobster", "squid", "calamari")
_NON_VEG_WORDS = _MEAT_WORDS + _EGG_WORDS


def _dish_item(d):
    return {"source": "food", "id": d.dish_id, "name": d.name,
            "restaurant_id": d.restaurant_id, "restaurant_name": d.restaurant_name,
            "price": float(d.price), "image_url": d.image_url, "veg": bool(d.veg),
            "cuisine": d.cuisine, "kind": d.dish_kind, "rating": d.rating,
            "raw_variant": (d.variants or {}).get("_raw")}


def _im_item(r):
    name = r.get("name") or ""
    return {"source": "instamart", "id": r["id"], "name": name,
            "restaurant_id": "instamart", "restaurant_name": "Instamart",
            "price": float(r.get("price") or 0), "image_url": r.get("image_url") or "",
            "veg": _im_safe(name, "veg"),
            "cuisine": "grocery", "kind": "snack", "rating": r.get("rating") or 4.0,
            "raw_variant": None}


ACC_QTY = {"bread": 2, "staple": 1}   # a curry comes with 2 roti or 1 rice (course.py)


def _qty(i):
    return i.get("quantity", 1)


def _total(items):
    return round(sum(i["price"] * _qty(i) for i in items), 2)


def _card_nutrition(conn, items, llm=True):
    """-> (nutrients, min confidence, sources) for a card, quantity-scaled."""
    def look(i):   # raw name keeps the piece count; the profiled standard name rescues odd menu names
        r = nutrition.lookup(conn, i["name"], i.get("kind", "meal"), llm=False, menu=True)
        if r["source"] == "default" and i.get("canonical"):
            r = nutrition.lookup(conn, i["canonical"], i.get("kind", "meal"), llm=False, menu=True)
        return (r if r["source"] != "default" or not llm
                else nutrition.lookup(conn, i["name"], i.get("kind", "meal"), menu=True))
    looks = [(look(i), _qty(i)) for i in items]
    nut = nutrition.add(*[{k: v * q for k, v in l["nutrients"].items()} for l, q in looks])
    return nut, min(l["confidence"] for l, _ in looks), sorted({l["source"] for l, _ in looks})


# live menus list sides as their own items (a Rs 9 "Biryani Raita"); never a card
SIDE_WORDS = ("raita", "salan", "chutney", "papad", "pickle", "achar", "extra ", "add on", "add-on",
              "addon", "dip", "sauce", "mayo", "plain curd", "onion salad", "green salad")
MIN_PRICE = {"snack": 30}   # meal slots default to MEAL_MIN_PRICE
MEAL_MIN_PRICE = 60


MIN_MEAL_KCAL = {"breakfast": 150, "lunch": 250, "dinner": 250}   # INDB home servings run small
from course import _DRINK_WORDS as SODA_WORDS, _contains_word  # noqa: E402  (one shared soda list)

# Instant noodles are a snack in an Indian day, never lunch or dinner.
SNACK_ONLY_WORDS = ("maggi", "instant noodles", "cup noodles")
# What an Indian breakfast usually is; nudged ahead of sandwiches/pastries.
INDIAN_BREAKFAST_WORDS = ("poha", "upma", "paratha", "idli", "dosa", "uttapam", "chilla", "cheela",
                          "thepla", "puri", "poori", "sabudana", "dhokla", "pongal", "appam",
                          "vada", "aloo", "bhurji", "omelette", "chole kulche", "besan")
INDIAN_BREAKFAST_BONUS = 0.12
# Restaurant gravies/masalas almost always carry onion and garlic, which names
# rarely mention. On a Jain day a restaurant main must be labelled "Jain" or be
# naturally Jain-safe; the roti/rice side is fine either way.
# (no "sabudana": its vada and khichdi are made with potato)
JAIN_SAFE_WORDS = ("jain", "idli", "plain dosa", "curd rice", "dahi chawal", "steamed rice",
                   "plain rice", "khakhra", "dhokla")
# onion/garlic/root spellings taste_profile's Jain list misses ("Alu Tikki", "Batata Vada", "Pyaaz Kachori")
JAIN_ROOT_WORDS = ("alu", "batata", "pyaaz", "pyaj", "lahsun", "arbi", "suran", "jimikand", "shalgam", "beet",
                   "yam", "sakarkand")
JAIN_LABEL_BONUS = 0.15
# a safe word doesn't vouch for a gravy riding along ("Rajma [Steamed Rice] Bowl")
GRAVY_WORDS = ("rajma", "chole", "chhole", "chana", "dal", "masala", "curry", "gravy", "makhani",
               "kadai", "kadhai", "paneer", "sabzi", "biryani", "kofta", "korma", "manchurian", "sambar")


_ALLERGY_ALIASES = {"tree nut": "tree_nut", "tree nuts": "tree_nut", "dry fruits": "tree_nut",
                    "cashew": "tree_nut", "cashews": "tree_nut", "almond": "tree_nut", "almonds": "tree_nut",
                    "peanuts": "peanut", "groundnut": "peanut", "milk": "dairy", "lactose": "dairy",
                    "wheat": "gluten", "prawn": "shellfish", "prawns": "shellfish", "shrimp": "shellfish",
                    "eggs": "egg", "soya": "soy"}
# everyday words that cover more than one allergen: hide both, since we can't tell which was meant
_ALLERGY_GROUPS = {"nut": ("tree_nut", "peanut"), "nuts": ("tree_nut", "peanut"),
                   "seafood": ("fish", "shellfish"), "sea food": ("fish", "shellfish")}


def _allergy_keys(name):
    """Allergen names (dish_profile.ALLERGENS) behind what the user typed."""
    return _ALLERGY_GROUPS.get(name) or (_ALLERGY_ALIASES.get(name, name.replace(" ", "_")),)


# Name words that mean an allergen is in the food. Used for anything without a dish
# profile: Instamart products, add-ons, and dishes the classifier hasn't seen yet.
# Matched as word starts (_has), so "Rotis", "Bhature", "Kulche" and "Creamy" count.
ALLERGEN_WORDS = {
    # chai, shakes and coffee drinks are made with milk in India
    "dairy": ("milk", "curd", "dahi", "paneer", "cheese", "butter", "ghee", "lassi", "chaas", "chaach", "chhach",
              "yogurt", "yoghurt", "cream", "kheer", "raita", "makhani", "makkhan", "malai", "khoya", "mawa",
              "rabri", "rabdi", "kulfi", "shrikhand", "basundi", "payasam", "rasmalai", "rasgulla", "rosogolla",
              "sandesh", "chhena", "chena", "chenna", "kalakand", "peda", "pedha", "barfi", "burfi", "falooda",
              "thandai", "custard", "chai", "shake", "latte", "cappuccino", "mocha", "frappe"),
    "peanut": ("peanut", "groundnut", "moongfali", "mungfali", "moongphali", "mungphali", "chikki"),
    "tree_nut": ("cashew", "kaju", "almond", "badam", "pista", "walnut", "akhrot", "hazelnut", "pecan", "nuts",
                 "dry fruit"),
    "gluten": ("wheat", "atta", "maida", "roti", "chapati", "chapathi", "phulka", "naan", "bread", "parath",
               "paranth", "porotta", "parotta", "rumali", "roomali", "laccha", "lachha", "kulch", "bhatur",
               "bhatoor", "puri", "poori", "pav", "bun", "thepla", "khakhra", "mathri", "pasta", "noodle",
               "chowmein", "chow mein", "momo", "samosa", "kachori", "suji", "sooji", "semolina", "rava", "upma",
               "dalia", "daliya", "seviyan", "vermicelli", "sandwich", "burger", "pizza", "maggi", "wrap", "roll",
               "frankie", "toast", "rusk", "biscuit", "cookie", "cake", "pancake", "pastry", "puff"),
    "egg": ("egg", "omelette", "omelet", "anda"),
    "soy": ("soy", "tofu", "edamame"),
    "fish": ("fish", "surmai", "pomfret", "rohu", "tuna", "salmon", "machli", "machhi", "macher", "meen",
             "bangda", "hilsa", "ilish", "seafood", "sea food"),
    "shellfish": ("prawn", "shrimp", "jhinga", "crab", "lobster", "squid", "calamari", "seafood", "sea food"),
    "sesame": ("sesame", "til", "tahini", "gajak", "revdi", "rewri"),
}
_ANIMAL = ALLERGEN_WORDS["dairy"] + ("honey",)   # vegan: no dairy or honey (egg and meat go by _im_safe)


def _name_allergen(name, allergies):
    """The user's allergy that this product NAME points to, or None."""
    for a in allergies:
        words = [w for key in _allergy_keys(a["name"]) for w in ALLERGEN_WORDS.get(key, ())]
        if _has(name or "", words) or a["name"].lower() in (name or "").lower():
            return a["name"]
    return None


def _allergy_check(items, allergies):
    """Profiled allergens vs the user's: (blocking allergen, note to restaurant).

    core -> blocked; removable -> kept with a "leave it out" note for the restaurant.
    """
    notes = []
    for a in allergies:
        want = _allergy_keys(a["name"])
        for i in items:
            for x in i.get("allergens") or ():
                if x["name"] in want:
                    if x["how"] == "core" or i["source"] == "instamart":   # packaged food can't be altered
                        return a["name"], None
                    notes.append(f"No {a['name']} please, {'severe ' if a['severe'] else ''}allergy")
    return None, "; ".join(dict.fromkeys(notes)) or None


def _jain_ok(item):
    n = item["name"].lower()
    if "jain" in n:
        return True
    if "onion_garlic" in item:
        return not item["onion_garlic"]
    return "jain" in n or (any(w in n for w in JAIN_SAFE_WORDS) and not any(w in n for w in GRAVY_WORDS))


def _fits_slot(d, slot):
    n = f" {d.name.lower()} "
    if any(w in n for w in SNACK_ONLY_WORDS):
        return slot == "snack" and d.price >= MIN_PRICE["snack"]
    if any(w in n for w in SIDE_WORDS) or d.price < MIN_PRICE.get(slot, MEAL_MIN_PRICE):
        return False
    if re.search(r"serves\s*[2-9]|\bfor\s*[2-9]\b|family|party pack|bucket", n):
        return False   # single-person plan (spec 1.9): no sharing portions
    # bread/rice/sides never headline; a curry only with its accompaniment (see candidates)
    if d.course in ("bread", "staple", "side"):
        return False
    if slot == "snack":
        return d.dish_kind in ("snack", "beverage") or (d.meal_type == "breakfast" and d.price < 200)
    if d.course not in ("complete", "curry"):
        return False
    return d.dish_kind == "meal" and getattr(d, "main_meal_eligible", True) and (
        d.meal_type == slot or (slot != "breakfast" and d.meal_type in ("lunch", "dinner")))


# Not something you eat as it comes: cooking ingredients, raw produce for cooking, non-food.
_IM_NOT_READY = ("batter", "atta", "flour", "maida", "besan", "dough", "premix", "ready to cook", "raw ",
                 "kachha", "kaccha", "frozen", "oil", "ghee", "masala", "powder", "spice", "seeds", "dal ",
                 "rice ", "sugar", "salt", "detergent", "soap", "shampoo", "cleaner", "tissue", "toothpaste")


def _im_ready(name):
    """Instamart product you can eat as it comes (restaurant dishes never go through this)."""
    return not any(w in f"{name.lower()} " for w in _IM_NOT_READY)


def _im_safe(name, diet, veg=True):
    """Diet rule for one item by its name and veg mark (False = Swiggy's non-veg mark or a non-veg profile)."""
    n = name.lower().replace("goat cheese", "cheese")   # goat's-milk cheese is veg; "goat" alone is meat
    if diet == "nonveg":
        return True
    if _has(n, _MEAT_WORDS):
        return False
    if diet == "eggetarian":   # a non-veg mark covers meat too: only a dish named as egg is egg
        return veg or _has(n, _EGG_WORDS)
    if not veg or _has(n, _EGG_WORDS) or (diet == "vegan" and _has(n, _ANIMAL)):
        return False
    return not (diet == "jain" and (any(w in n for w in tp._JAIN_BLOCKED_KEYWORDS) or _has(n, JAIN_ROOT_WORDS)))


def _item_safe(i, diet, leave_out=False):
    """Diet rule for a card item: name, veg mark and, when profiled, its diet and allergens.
    leave_out: removable dairy/egg passes, for a caller that asks the restaurant to leave it out."""
    # the profile knows the ghee, cream and curd a name hides
    if diet == "vegan" and any(x["name"] in ("dairy", "egg") and not (
            leave_out and x["how"] != "core" and i.get("source") == "food") for x in i.get("allergens") or ()):
        return False
    return _im_safe(i["name"], diet, i.get("veg", True) and i.get("diet") in (None, "veg"))


def _fits_profile(d, slot, prof):
    """Slot fit from the dish profile (what the dish IS), plus the hard price/portion bars."""
    if d.price < MIN_PRICE.get(slot, MEAL_MIN_PRICE) or prof["serves"] > 1 or slot not in prof["slots"]:
        return False
    if slot == "snack":
        return prof["kind"] in ("snack", "meal")   # chai-time namkeen/tiffin, not dessert
    return prof["kind"] in ("meal", "curry")


def _side_qty(name, q):
    """How many of this roti/rice item one person needs with a curry (0 = don't use it).

    q is the per-piece default (2 roti, 1 rice). A pack already holds several
    pieces, so it is ordered once; a sharing pack (more than 4 pieces, or a
    tub/basket/family size) is never a one-person side.
    """
    n = name.lower()
    if not q or re.search(r"\b(tub|basket|bucket|family|party|jumbo|platter)\b", n):
        return 0
    m = (re.search(r"pack of\s*(\d+)", n) or re.search(r"(\d+)\s*[- ]?\s*(?:pcs|pc|pieces|piece|nos)\b", n)
         or re.search(r"\((\d+)\)", n))
    pieces = int(m.group(1)) if m else 1
    return 0 if pieces > 4 else 1 if pieces > 1 else q


def candidates(slot, day, profile, dishes_fn, im_fn, conn=None):
    """-> list of card drafts {items, price, kind} before filtering.

    With a connection, every rule reads the dish profile (dish_profile.py); without
    one (or for names never profiled) the keyword rules decide.
    """
    diet = diet_on(profile, day)
    pool = dishes_fn(diet in ("veg", "jain", "vegan"))
    profs = dish_profile.profiles(conn, [d.name for d in pool]) if conn is not None else {}

    def carb_qty(d):   # 2 roti or 1 rice per curry; 0 = not an accompaniment
        p = profs.get(d.name)
        if p and p.get("source") != "rules":
            q = {"bread": 2, "rice": 1}.get(p["kind"], 0)
        else:
            q = ACC_QTY.get(d.course, 0) if d.dish_kind == "meal" else 0
        return _side_qty(d.name, q)

    def as_item(d, **extra):   # with what its dish profile knows (rule guesses must not override the Jain safe-list)
        p = profs.get(d.name)
        known = {"canonical": p.get("canonical"), "onion_garlic": p["onion_garlic"], "allergens": p.get("allergens"),
                 "diet": p.get("diet")} if p and p.get("source") != "rules" else {}
        return {**_dish_item(d), **known, **extra}

    allergies = profile.get("allergies") or []

    def side_ok(d, what=""):   # a side breaking a hard rule would sink its dish; what = what it is beyond its name
        i = as_item(d, side=True)
        n = f"{what} {d.name}"
        return (_item_safe({**i, "name": n}, diet) and not _name_allergen(n, allergies)
                and _allergy_check([i], allergies)[0] is None
                and not (diet == "jain" and i.get("onion_garlic") and "jain" not in n.lower()))

    acc = {}   # restaurant -> cheapest roti/rice serving this user may eat, so a curry is a whole meal
    for d in pool:
        q = carb_qty(d)
        if q and side_ok(d):
            cur = acc.get(d.restaurant_id)
            if cur is None or d.price * q < cur.price * carb_qty(cur):
                acc[d.restaurant_id] = d
    rainy = season(day) == "monsoon" or bool(weather(profile.get("city"), day).get("rain"))
    tea = {}   # restaurant -> cheapest plain chai (milk tea, whatever the menu calls it)
    if rainy and slot == "snack":
        for d in pool:
            if _has(d.name, ("chai", "tea")) and not _has(d.name, ("iced", "cold", "lemon")) and d.price <= 80 \
                    and side_ok(d, "chai"):
                if d.restaurant_id not in tea or d.price < tea[d.restaurant_id].price:
                    tea[d.restaurant_id] = d
    out = []
    for d in pool:
        p = profs.get(d.name)
        if p and p.get("source") != "rules":
            fits, needs_carb = _fits_profile(d, slot, p), p["kind"] == "curry"
        else:
            fits, needs_carb = _fits_slot(d, slot), d.course == "curry"
        if not fits:
            continue
        items = [as_item(d)]
        if slot == "snack" and rainy and _has(d.name, RAINY) and not _has(d.name, ("chai", "tea", "soup")):
            cup = tea.get(d.restaurant_id)
            if cup is not None:
                items.append(as_item(cup, quantity=1, side=True))
        if needs_carb:
            side = acc.get(d.restaurant_id)
            if side is None:
                continue
            items.append(as_item(side, quantity=carb_qty(side), side=True))
        out.append({"items": items})
    for qa, qb in IM_BUNDLES.get(slot, ()):
        picked = []
        for q in (qa, qb):
            try:
                rows = [r for r in im_fn(q) if r.get("price") and _im_safe(r.get("name") or "", diet)
                        and _im_ready(r.get("name") or "")
                        and not _name_allergen(f"{q} {r.get('name') or ''}", profile.get("allergies") or [])]
            except Exception as e:  # noqa: BLE001 — Instamart outage = restaurant-only cards
                print(f"[daily] instamart '{q}' failed: {e}")
                rows = []
            if rows:
                picked.append(_im_item(min(rows, key=lambda r: r["price"])))
        if len(picked) == 2:
            out.append({"items": picked})
    for c in out:
        c["price"] = _total(c["items"])
    return out

# ---------------------------------------------------------------- ranking

def _recent_names(conn, user_id, day, days):
    rows = conn.execute(
        "SELECT c.items FROM menu_card c JOIN daily_menu m ON m.id=c.menu_id "
        "WHERE m.user_id=? AND m.date>=? AND m.date<?",
        (user_id, (day - timedelta(days=days)).isoformat(), day.isoformat()))
    return {_norm(i["name"]) for r in rows for i in _j(r["items"], [])}


def _pref(item, w):
    n = _norm(item["name"])
    dish = _norm(item.get("canonical") or item["name"])
    s = (w.get(("dish", dish), 0) + (w.get(("dish", n), 0) if dish != n else 0) + w.get(("cuisine", _norm(item.get("cuisine"))), 0)
         + w.get(("restaurant", _norm(item.get("restaurant_name"))), 0)
         + w.get(("grocery", n), 0)
         + sum(v for (dim, k), v in w.items() if dim == "ingredient" and k and k in n))
    return s


def _blocked(item, blocks):
    n = _norm(item["name"])
    # every version of a never-dish: "rajma chawal" blocks "Kadchi Plain Rajma-Chawal" (2+ words, like _same_dish)
    return any((dim == "dish" and (k in (n, _norm(item.get("canonical")))
                                   or len(_dish_words(k)) >= 2 and _dish_words(k) <= _dish_words(n)))
               or (dim == "ingredient" and k in n)
               or (dim == "restaurant" and k == _norm(item.get("restaurant_name")))
               or (dim == "cuisine" and k == _norm(item.get("cuisine")))
               for dim, k in blocks)


def filter_and_score(conn, user_id, profile, day, slot, drafts, ctx):
    """Hard filters + score. Returns (kept, excluded). Shared with the chat agent."""
    diet_only = _taste(profile, day, with_allergies=False)
    with_allergy = _taste(profile, day, with_allergies=True)
    kept, excluded = [], []
    for c in drafts:
        if c["price"] >= MAX_ORDER:
            continue
        items = c["items"]
        if any(_blocked(i, ctx["blocks"]) for i in items):
            continue
        food = [i for i in items if i["source"] == "food"]
        if any(not tp.adheres_to_diet(_as_dish(i), diet_only) for i in food):
            continue
        if diet_on(profile, day) == "jain" and any(not _jain_ok(i) for i in food if not i.get("side")):
            continue
        if any(not _item_safe(i, diet_on(profile, day), leave_out=True) for i in items):
            continue
        if any(i["source"] == "instamart" and not _im_ready(i["name"]) for i in items):
            continue
        hit, note = _allergy_check(items, profile["allergies"])
        if hit is None:   # by name on every item: a profile only knows 9 allergens, not a typed "paneer"
            bare = [i for i in items if i.get("allergens") is None]
            hit = next((a for a in (_name_allergen(i["name"], profile["allergies"]) for i in items) if a), None) \
                or next((a for a in (tp.allergy_blocked(_as_dish(i), with_allergy) for i in bare) if a), None)
        if diet_on(profile, day) == "vegan":   # dairy/egg the kitchen can leave out (ghee on jeera rice): ask, like an allergy
            vegan = [f"No {'ghee, butter or cream' if x['name'] == 'dairy' else 'egg'} please, vegan"
                     for i in items for x in i.get("allergens") or () if x["name"] in ("dairy", "egg")]
            note = "; ".join(dict.fromkeys(([note] if note else []) + vegan)) or None
        if note:
            items = [{**items[0], "note": note}] + items[1:]
            c = {**c, "items": items}
        # llm=False: hundreds of candidates; only the few persisted cards get an estimate
        nut, conf, _ = _card_nutrition(conn, items, llm=False)
        c = {**c, "nutrients": {**nut, "confidence": conf}}
        # a meal must be a meal: one idli is not lunch (measured, not guessed from the name)
        if nut.get("kcal", 0) < MIN_MEAL_KCAL.get(slot, 0):
            continue
        # soft-drink combos ("Nachos + Coke") are junk for a health-aware planner
        if any(_contains_word(i["name"].lower(), w) for i in items for w in SODA_WORDS):
            continue
        if hit:
            excluded.append({**c, "allergen_hit": hit})
            continue
        main = items[0]
        pref_raw = _pref(main, ctx["w"])
        parts = {
            "pref": math.tanh(pref_raw / 3) * 0.5 + 0.5,
            "gap": nutrition.gap_fit(nut, ctx["gap"], profile["goal"], ctx["remaining"]),
            "weather": (weather_score(" ".join(i["name"] for i in items), day, ctx["wx"]) + 1) / 2,
            "budget": 1.0 if c["price"] <= ctx["cap"] else max(0.0, 1 - (c["price"] - ctx["cap"]) / max(ctx["cap"], 1)),
            "novelty": 0.0 if _norm(main["name"]) in ctx["seen14"] else 1.0,
        }
        c["parts"] = parts
        c["pref_raw"] = pref_raw
        c["score"] = round(sum(WEIGHTS[k] * v for k, v in parts.items()), 4)
        if slot == "breakfast" and any(w in main["name"].lower() for w in INDIAN_BREAKFAST_WORDS):
            c["score"] = round(c["score"] + INDIAN_BREAKFAST_BONUS, 4)
        if "jain" in main["name"].lower() and diet_on(profile, day) == "jain":
            c["score"] = round(c["score"] + JAIN_LABEL_BONUS, 4)
        c["repeat"] = _norm(main["name"]) in ctx["recent"]
        c["over_cap"] = c["price"] > ctx["cap"]
        kept.append(c)
    return kept, excluded


def _as_dish(i):
    from types import SimpleNamespace
    return SimpleNamespace(name=i["name"], veg=i["veg"], dish_kind=i.get("kind", "meal"),
                           health_tags=(), satiety=None)


def context(conn, user_id, profile, day):
    w, blocks = weights(conn, user_id)
    ns = nutrition_state(conn, user_id, profile, day)
    return {"w": w, "blocks": blocks, "gap": ns["gap"], "remaining": len(ns["remaining_slots"]) or 1,
            "wx": weather(profile.get("city"), day),
            "cap": budget(conn, user_id, profile, day)["daily_cap"] or 1,
            "recent": _recent_names(conn, user_id, day, REPEAT_DAYS),
            "seen14": _recent_names(conn, user_id, day, 14)}


_NOISE_WORDS = {"plain", "special", "classic", "regular", "full", "half", "pcs", "pc", "the", "and", "with"}


def _dish_words(name):
    return set(re.findall(r"[a-z]+", name.lower())) - _NOISE_WORDS


def _same_dish(name, used_names):
    """Live menus rename one dish many ways ("Rajma chawal" / "Kadchi Plain Rajma-Chawal",
    "Chole Bhature" / "Chole Bhature(2 Pcs)"): same dish when one name's words all
    appear in the other. Needs 2+ words so a bare "Paneer" can't swallow everything."""
    w = _dish_words(name)
    for u in used_names:
        small, big = sorted((w, _dish_words(u)), key=len)
        if small == big or (len(small) >= 2 and small <= big):
            return True
    return False


def _main_name(items):
    """Dedupe key: the headline dish; an Instamart bundle is all its items (no restaurant main)."""
    if items and items[0]["source"] == "instamart":
        return _norm(" + ".join(i["name"] for i in items if not i.get("addon")))
    return _norm(items[0].get("canonical") or items[0]["name"]) if items else ""


def assign_roles(kept, used_restaurants, used_names=None):
    """Best card per role; a restaurant appears at most once per day (all slots).

    The spec says once per day, but an empty slot is worse: only when a slot would
    get fewer than 3 cards do remaining roles reuse a restaurant, and the card says so.
    """
    picks = []
    used_names = set() if used_names is None else used_names

    def take(role, pool, key, reason, reuse=False):
        if any(r == role for _, (r, _w) in picks):
            return
        for c in sorted(pool, key=key):
            rid = c["items"][0]["restaurant_id"]
            repeat = rid != "instamart" and rid in used_restaurants
            name = _main_name(c["items"])
            if (repeat and not reuse) or any(c is p for p, _ in picks) or _same_dish(name, used_names):
                continue
            used_names.add(name)
            if rid != "instamart":
                used_restaurants.add(rid)
            why = reason(c) + (" (restaurant repeats today: few options nearby)" if repeat else "")
            picks.append((c, (role, why)))
            return

    fresh = [c for c in kept if not c["repeat"]]
    liked = [c for c in kept if c["pref_raw"] > 0] or fresh   # cold start: best overall
    roles = [
        ("usual", liked, lambda c: -(c["pref_raw"] + c["score"]),
         lambda c: "You've liked this before" if c["pref_raw"] > 0 else "Top match for your taste"),
        ("gap", fresh, lambda c: -c["parts"]["gap"], lambda c: "Closes today's nutrient gap"),
        ("new", [c for c in fresh if c["parts"]["novelty"]], lambda c: -c["score"],
         lambda c: "Something you haven't had lately"),
        ("budget", [c for c in fresh if (c["items"][0].get("rating") or 4) >= 3.8],
         lambda c: c["price"], lambda c: "Cheapest that still rates well"),
    ]
    for r in roles:
        take(*r)
    if len(picks) < 3:
        for r in roles:
            take(*r, reuse=True)
    # breakfast/snack: a role nothing else filled goes to the best Instamart bundle (spec 1.1)
    bundles = [c for c in fresh if c["items"][0]["source"] == "instamart"]
    if bundles and not any(c["items"][0]["source"] == "instamart" for c, _ in picks):
        for role, _pool, key, reason in roles:
            take(role, bundles, key, reason)
    order_ = [r[0] for r in roles]
    picks.sort(key=lambda p: order_.index(p[1][0]))
    return picks


def _addon(conn, profile, day, slot, card, gap, im_fn, cache):
    """Instamart side that suits the slot and closes the biggest remaining gap it can."""
    if any(i["source"] == "instamart" for i in card["items"]):
        return None
    targets = nutrition.targets(profile["goal"])
    after = {k: max(0.0, g - card["nutrients"].get(k, 0) / targets[k]) for k, g in gap.items()}
    diet = diet_on(profile, day)
    names = " ".join(i["name"].lower() for i in card["items"])
    for g in sorted((k for k in after if after[k] > 0.25 and k != "kcal"), key=lambda k: -after[k]):
        q = GAP_ADDON.get(slot, {}).get(g)
        if not q:
            continue
        if diet == "vegan" and q in ("curd", "milk", "eggs"):
            q = "tofu" if g == "protein" else None
        elif diet in ("veg", "jain") and q == "eggs":
            q = "paneer"
        if not q or q in names or (q == "curd" and any(w in names for w in ("dahi", "raita", "curd", "lassi"))):
            continue   # already on the plate (curd rice + dahi) or no fit for this diet
        if q not in cache:
            try:
                rows = [r for r in im_fn(q) if r.get("price") and _im_safe(r.get("name") or "", diet)
                        and _im_ready(r.get("name") or "")
                        and not _name_allergen(f"{q} {r.get('name') or ''}", profile.get("allergies") or [])]
            except Exception:  # noqa: BLE001 — add-on is optional
                rows = []
            cache[q] = _im_item(min(rows, key=lambda r: r["price"])) if rows else None
        if cache[q]:
            return {**cache[q], "addon": True,
                    "addon_reason": f"add {ADDON_LABEL.get(q, q)} for {GAP_LABEL.get(g, g)}"}
    return None


def build_day(*args, **kwargs):
    """Serialised: every path that builds menus (today, regenerate, nightly) takes the same lock."""
    with _BUILD_LOCK:
        return _build_day(*args, **kwargs)


def _build_day(conn, user_id, day, dishes_fn, im_fn, slots=None):
    """Generate (or regenerate) menus for every active slot of `day`.

    The slow part (Instamart add-ons, nutrient estimates that may ask Gemini) runs before the first
    write; the old menus are then swapped for the new in one short transaction, so an order or a tap
    never waits on the network for the database.
    """
    profile = get_profile(conn, user_id)
    if not profile:
        raise ValueError("no profile — finish onboarding first")
    # the slots being rebuilt don't count as "used": their old cards are about to go
    used, used_names = _used_today(conn, user_id, day, exclude_slots=slots or profile["slots"])
    addon_cache = {}
    severe = [a["name"] for a in profile["allergies"] if a["severe"]]
    # "Not today" means gone for the day, not just ranked lower (ts is UTC, `day` is India's)
    not_today = {("dish", r["key"]) for r in conn.execute(
        "SELECT key FROM feedback_event WHERE user_id=? AND type='not_today' AND dimension='dish' "
        "AND date(ts, '+330 minutes')=?", (user_id, day.isoformat()))}
    built = []   # (slot, menu_card rows, excluded_card rows)
    for slot in slots or profile["slots"]:
        if _ordered(conn, user_id, day, slot):
            continue   # never replace a slot the user already ordered
        ctx = context(conn, user_id, profile, day)
        ctx["blocks"] = ctx["blocks"] | not_today
        drafts = candidates(slot, day, profile, dishes_fn, im_fn, conn)
        kept, excluded = filter_and_score(conn, user_id, profile, day, slot, drafts, ctx)
        picks = assign_roles(kept, used, used_names)
        # keep old cards only when NOTHING was fetched (outage); if the rules
        # removed everything, stale cards would break them (e.g. a Jain day)
        if not dishes_fn(diet_on(profile, day) in ("veg", "jain", "vegan")) and conn.execute(
                "SELECT 1 FROM menu_card c JOIN daily_menu m ON m.id=c.menu_id "
                "WHERE m.user_id=? AND m.date=? AND m.slot=?", (user_id, day.isoformat(), slot)).fetchone():
            continue
        # one add-on per slot, offered on the gap card first: on every card it's noise
        addon_for = next((c for c, (r, _) in picks if r == "gap"), picks[0][0] if picks else None)
        cards = []
        for pos, (c, (role, why)) in enumerate(picks):
            wr = weather_reason(" ".join(i["name"] for i in c["items"]), day, ctx["wx"])
            reasons = [wr, why] if wr else [why]
            add = _addon(conn, profile, day, slot, c, ctx["gap"], im_fn, addon_cache) if c is addon_for else None
            items = list(c["items"])
            if add and c["price"] + add["price"] < MAX_ORDER:
                items.append(add)
                reasons.append(add["addon_reason"])
            if c["over_cap"]:
                reasons.append(f"Above today's soft cap of ₹{ctx['cap']:.0f}")
            if items[0].get("note"):
                reasons.append(f"We'll ask the restaurant: {items[0]['note']}")
            elif severe and items[0].get("allergens") is None:   # unprofiled: can't tell, so ask
                reasons.append("Severe allergy: check the pack label" if items[0]["source"] == "instamart"
                               else "Severe allergy: confirm with restaurant")
            nut, conf, sources = _card_nutrition(conn, items)
            cards.append((role, pos, json.dumps(items), _total(items),
                          json.dumps({**nut, "confidence": conf, "source": sources}), c["score"], json.dumps(reasons)))
        # one row per dish: the same poha from five restaurants is one hidden item, not five
        hidden = {}
        for c in sorted(excluded, key=lambda c: -c.get("score", 0)):
            hidden.setdefault(_norm(c["items"][0].get("canonical") or c["items"][0]["name"]), c)
        built.append((slot, cards, [(json.dumps(c["items"]), c["allergen_hit"]) for c in list(hidden.values())[:5]]))
    # An order holds _ORDER_LOCK while Swiggy answers: one in flight lands first, then its meal is
    # skipped here instead of its card being deleted. `with conn`: one transaction, rolled back on error.
    with _ORDER_LOCK, conn:
        for slot, cards, hidden in built:
            if _ordered(conn, user_id, day, slot):
                continue
            conn.execute("DELETE FROM daily_menu WHERE user_id=? AND date=? AND slot=?",
                         (user_id, day.isoformat(), slot))
            mid = conn.execute("INSERT INTO daily_menu (user_id, date, slot) VALUES (?,?,?)",
                               (user_id, day.isoformat(), slot)).lastrowid
            conn.executemany("INSERT INTO menu_card (menu_id, role, position, items, price, nutrients, score, "
                             "reasons) VALUES (?,?,?,?,?,?,?,?)", [(mid, *r) for r in cards])
            conn.executemany("INSERT INTO excluded_card (menu_id, items, allergen_hit) VALUES (?,?,?)",
                             [(mid, *r) for r in hidden])


def _used_today(conn, user_id, day, exclude_slots=None):
    """(restaurant ids, dish names) already on other slots' cards today."""
    rids, names = set(), set()
    for r in conn.execute("SELECT m.slot, c.items FROM menu_card c JOIN daily_menu m ON m.id=c.menu_id "
                          "WHERE m.user_id=? AND m.date=?", (user_id, day.isoformat())):
        if exclude_slots and r["slot"] in exclude_slots:
            continue
        items = _j(r["items"], [])
        if items and items[0]["restaurant_id"] != "instamart":
            rids.add(items[0]["restaurant_id"])
        names.add(_main_name(items))
    return rids, names


CLOSED = ("placed", "unknown")   # "unknown": sent to Swiggy, no answer; it may have been placed


def _ordered(conn, user_id, day, slot, statuses=("placed", "dry_run", "unknown")):
    return conn.execute(
        "SELECT 1 FROM order_record o JOIN menu_card c ON c.id=o.card_id JOIN daily_menu m ON "
        f"m.id=c.menu_id WHERE m.user_id=? AND m.date=? AND m.slot=? AND o.status IN ({','.join('?' * len(statuses))})",
        (user_id, day.isoformat(), slot, *statuses)).fetchone() is not None


def drop_card(conn, card):
    """Take a rejected card off a meal that already has an order or cart (such a meal is never rebuilt)."""
    with _ORDER_LOCK, conn:   # this very card may be on its way into the cart
        if _ordered(conn, card["user_id"], _date.fromisoformat(card["date"]), card["slot"]):
            conn.execute("DELETE FROM menu_card WHERE id=? AND id NOT IN (SELECT card_id FROM order_record)", (card["id"],))


def _carted(conn, card_id):
    """This card is the meal's dry-run Swiggy cart."""
    return conn.execute("SELECT 1 FROM order_record WHERE card_id=? AND status='dry_run'",
                        (card_id,)).fetchone() is not None

# ---------------------------------------------------------------- view

def _card(r):
    c = dict(r)
    for k, d in (("items", []), ("nutrients", {}), ("reasons", [])):
        c[k] = _j(c[k], d)
    c["deliveries"] = len({i["source"] for i in c["items"]})
    return c


def get_card(conn, card_id):
    r = conn.execute("SELECT c.*, m.user_id, m.slot, m.date FROM menu_card c JOIN daily_menu m "
                     "ON m.id=c.menu_id WHERE c.id=?", (card_id,)).fetchone()
    return _card(r) if r else None


def today(conn, user_id, day, now, dishes_fn, im_fn, stock_fn=None):
    """Today screen. Builds missing menus; replaces slots whose cards went out of stock.

    stock_fn(item) -> True (orderable) | False (sold out / closed) | None (unknown).
    Rechecked at most every RECHECK_MIN per slot; unknown never triggers a rebuild.
    """
    profile = get_profile(conn, user_id)
    if not profile:
        return None
    # One build at a time: the page asks for today twice on load, and two builds
    # writing at once ended in "database is locked". The second caller waits, then
    # finds the menus fresh and builds nothing.
    with _BUILD_LOCK:
        stale = [s for s in profile["slots"]
                 if not _menu_fresh(conn, user_id, day, s)
                 or (stock_fn and not _ordered(conn, user_id, day, s)
                     and _gone(conn, user_id, day, s, stock_fn))]
        if stale:
            try:
                build_day(conn, user_id, day, dishes_fn, im_fn, slots=stale)
            except (SwiggyMCPError, RuntimeError) as e:   # Swiggy is down: still show the meals already picked
                if getattr(e, "expired", False) or not conn.execute(
                        "SELECT 1 FROM daily_menu m JOIN menu_card c ON c.menu_id=m.id WHERE m.user_id=? AND m.date=?",
                        (user_id, day.isoformat())).fetchone():
                    raise
                print(f"[daily] kept today's cards, couldn't rebuild {stale}: {e}")
    slots = []
    for s in profile["slots"]:
        m = conn.execute("SELECT * FROM daily_menu WHERE user_id=? AND date=? AND slot=?",
                         (user_id, day.isoformat(), s)).fetchone()
        cards = [_card(r) for r in conn.execute(
            "SELECT * FROM menu_card WHERE menu_id=? ORDER BY position", (m["id"],))] if m else []
        exc = [{"items": _j(r["items"], []), "allergen_hit": r["allergen_hit"], "id": r["id"]}
               for r in conn.execute("SELECT * FROM excluded_card WHERE menu_id=?", (m["id"],))] if m else []
        order = conn.execute(
            "SELECT o.* FROM order_record o JOIN menu_card c ON c.id=o.card_id WHERE c.menu_id=? "
            "AND o.status IN ('placed','dry_run','unknown') ORDER BY o.id DESC LIMIT 1",
            (m["id"],)).fetchone() if m else None
        logged = conn.execute("SELECT 1 FROM consumption_log WHERE user_id=? AND date=? AND slot=?",
                              (user_id, day.isoformat(), s)).fetchone()
        end = profile["windows"][s][1]
        slots.append({"slot": s, "window": profile["windows"][s], "cards": cards,
                      "excluded": exc, "ordered": dict(order) if order else None,
                      "nudge": bool(now.strftime("%H:%M") > end and not logged
                                    and day == now.date())})
    return {"date": day.isoformat(), "diet": diet_on(profile, day), "season": season(day),
            "weather": weather(profile.get("city"), day), "profile": profile,
            "budget": budget(conn, user_id, profile, day),
            "nutrition": nutrition_state(conn, user_id, profile, day), "slots": slots}


RECHECK_MIN = 30


def _gone(conn, user_id, day, slot, stock_fn):
    """True when a card's main dish is confirmed unorderable. Throttled per slot.

    Not "missing from today's search pool": live search results vary per fetch, so
    absence proves nothing — only an explicit sold-out/closed answer counts.
    """
    m = conn.execute("SELECT * FROM daily_menu WHERE user_id=? AND date=? AND slot=?",
                     (user_id, day.isoformat(), slot)).fetchone()
    last = datetime.fromisoformat(m["refreshed_at"] or m["generated_at"])
    # generated_at/refreshed_at are naive UTC (sqlite datetime('now'))
    if (datetime.now(timezone.utc).replace(tzinfo=None) - last).total_seconds() < RECHECK_MIN * 60:
        return False
    conn.execute("UPDATE daily_menu SET refreshed_at=datetime('now') WHERE id=?", (m["id"],))
    conn.commit()
    for r in conn.execute("SELECT items FROM menu_card WHERE menu_id=? AND role!='chat'", (m["id"],)):
        main = _j(r["items"], [{}])[0]
        if main.get("source") == "food" and stock_fn(main) is False:
            return True
    return False


def _menu_fresh(conn, user_id, day, slot):
    # a menu with no cards (built from an empty or half-fetched catalogue) is retried every RECHECK_MIN
    return conn.execute(
        "SELECT 1 FROM daily_menu m WHERE m.user_id=? AND m.date=? AND m.slot=? AND (m.generated_at > "
        "datetime('now', ?) OR EXISTS (SELECT 1 FROM menu_card c WHERE c.menu_id=m.id))",
        (user_id, day.isoformat(), slot, f"-{RECHECK_MIN} minutes")).fetchone() is not None

# ---------------------------------------------------------------- consumption

_UNNAMED = ("home meal", "outside meal")   # what "Ate at home" logs when no dish was typed
# eaten by the piece, counted by the plate: "6 momos" is one plate, not six
_BITES = {"momo": 6, "dhokla": 4, "tikka": 6, "pakor": 6, "pakod": 6, "golgapp": 6, "pani puri": 6,
          "almond": 10, "badam": 10, "egg omelet": 2, "egg omlet": 2}


def _per_plate(name):
    """Pieces on a plate: 6 for "chicken momos", None for "dal" or "paneer tikka masala"."""
    return next((n for b, n in _BITES.items() if re.search(rf"\b{b}\w*$", name)), None)


def _portion(name):
    """'half rice' -> ('rice', 0.5), '6 momos' -> ('momos', 1.0), 'dal' -> ('dal', 1)."""
    m = re.match(r"(half|\d+) (.+)", name)
    if not m:
        return name, 1
    return m[2], 0.5 if m[1] == "half" else min(int(m[1]) / (_per_plate(m[2]) or 1), 4)


def log_food(conn, user_id, day, slot, source, names):
    """Off-app food / nudge answer -> consumption_log (+ off_plan signal per dish)."""
    if slot not in SLOTS:
        raise ValueError(f"slot must be one of {SLOTS}")
    at = (user_id, day.isoformat(), slot)
    rows = conn.execute("SELECT *, created_at > datetime('now', '-10 minutes') AS recent FROM consumption_log "
                        "WHERE user_id=? AND date=? AND slot=?", at).fetchall()
    # the same meal told twice counts once: a resend, or food from the order we already logged
    repeat = next((r for r in rows if names and r["recent"] and _j(r["items"], []) == names), None)
    ordered = [(r, nutrition._words(i)) for r in rows if r["source"] == "app_order" for i in _j(r["items"], [])]
    fresh = [n for n in names for w in [nutrition._words(_portion(n)[0])] if not any(w and w <= o for _, o in ordered)]
    if names and not fresh:
        repeat = ordered[0][0]
    if repeat:
        return {"nutrients": nutrition.add(_j(repeat["nutrients"], {})), "confidence": repeat["confidence"]}
    names = fresh
    foods = Counter(names)
    looks = []
    for n, count in foods.items():
        food, servings = _portion(n)
        l = nutrition.lookup(conn, food, "snack" if len(foods) > 1 else "meal")   # one unknown side isn't a meal
        looks.append((l, 1 if l["source"] == "default" else count * servings))   # nor is a guess worth multiplying
    nut = nutrition.add(*[{k: v * q for k, v in l["nutrients"].items()} for l, q in looks])
    conf = min((l["confidence"] for l, _ in looks), default=1.0)
    if names and names[0] not in _UNNAMED:   # now we know what the "home meal" was
        conn.execute("DELETE FROM consumption_log WHERE user_id=? AND date=? AND slot=? AND items IN (?,?)",
                     (*at, *(json.dumps([u]) for u in _UNNAMED)))
    conn.execute("INSERT INTO consumption_log (user_id, date, slot, source, items, nutrients, "
                 "confidence) VALUES (?,?,?,?,?,?,?)",
                 (*at, source, json.dumps(names), json.dumps(nut), conf))
    conn.commit()
    for food in dict.fromkeys(_portion(n)[0] for n in names):   # once per dish: 6 roti is not 6 votes for roti
        if food not in _UNNAMED:
            record(conn, user_id, "off_plan", "dish", food)
    return {"nutrients": nut, "confidence": conf}


_NUMS = {"ek": 1, "do": 2, "teen": 3, "char": 4, "chaar": 4, "paanch": 5, "panch": 5, "one": 1, "two": 2, "three": 3,
         "four": 4, "five": 5, "six": 6, "couple": 2, "half": 0.5, "aadha": 0.5, "aadhi": 0.5, "adha": 0.5,
         "dedh": 1.5, "dhai": 2.5}
_NUM = rf"(?:\d+(?:\.\d+)?|(?:{'|'.join(_NUMS)})\b)"
_WEIGHT = {"g": 1 / 200, "gm": 1 / 200, "gms": 1 / 200, "gram": 1 / 200, "grams": 1 / 200, "ml": 1 / 200,
           "kg": 5, "l": 5, "litre": 5, "liter": 5}   # shortcut: 200 g/ml is one serving of anything
_ITEM = re.compile(rf"({_NUM})?\s*(?:(?:x|\*)\s*)?(?:({'|'.join(_WEIGHT)}|(?:katori|bowl|plate|cup|slice|piece|serving|"
                   r"spoon|tablespoon|teaspoon|handful|glasse?)s?|pcs?|tb?sp)\b)?\s*(?:of\b)?\s*(.*)")
_BREAD = r"(?:roti|chapati|chapathi|phulka|puri|poori|paratha|parantha|naan|idli|dosa)s?"
_NOISE = re.compile(
    r"\b(?:i|we|had|ate|eaten|eat|have|having|drank|at|home|for|my|some|a|an|the|just|only|also|today|tonight|this|"
    r"morning|afternoon|evening|night|breakfast|lunch|dinner|snacks?|was|is|it'?s|it|what|very|so|"
    r"really|big|small|large|heavy|light|good|nice|tasty|delicious|friends?|family|office|outside|please|log|"
    r"maine|mene|humne|aaj|abhi|subah|dopahar|raat|shaam|ghar|(?<!chow )mein|me|pe|ko|khaya|khayi|khaye|khai|"
    r"piya|pi|liya|li|tha|thi|the|hai)\b")
_NO_FOOD = re.compile(r"(?:nothing|none|no$|skip(?:ped)?|no food|didn'?t|did not|not|kuch(?:h)? (?:nahi|nahin|nai|nhi))\b")


def parse_food_text(text):
    """'had dal and 2 roti at home' -> ['dal', 'roti', 'roti']; '1.5 roti' -> ['roti', 'half roti'].

    [] means the user says they ate nothing; text with no food in it is an error, not a skipped meal."""
    t = re.sub(r"(\d) ?(?:1/2|½)", r"\1.5 ", (text or "").lower()[:500])
    t = re.sub(r"1/2|½", "half ", t)
    t = re.sub(r"\bi'?ve\b", "", re.sub(r"\b7 ?up\b", "soft drink", t))
    t = re.sub(rf"({_NUM}) and (?:a )?half\b", lambda m: str((_NUMS.get(m[1]) or float(m[1])) + 0.5), t)
    # a clock time is not a quantity
    t = re.sub(r"\b(?:at|around|by)\s+\d{1,2}(?:[:.]\d\d)?\b(?!\s*[a-z])|\b\d{1,2}(?:[:.]\d\d)?\s*(?:am|pm|baje)\b", " ", t)
    # "was hungry so i ate 3 samosas": the food follows the verb, unless nothing does ("dal is what I had")
    after = re.sub(r"^.*?\b(?:had|ate|eaten|drank)\b", "", t, count=1, flags=re.S)
    out, none = _foods(after)
    if not out and not none:
        out, none = _foods(t)
    if not out and not none:
        raise ValueError("couldn't read any dish names")
    return out


def _foods(t):
    """-> (dish names, one per serving; whether the text says "nothing")."""
    t = re.sub(r"\s+", " ", _NOISE.sub(" ", t.replace("\n", ",").replace("-", " ")))
    t = re.sub(rf"({_NUM}\s*(?:[a-z]+ ){{0,2}}?{_BREAD}) (?=[a-z])", r"\1, ", t)   # "2 roti sabzi": 2 roti, 1 sabzi
    out, none = [], False
    parts = [p.strip(" .!?:") for p in re.split(r"[,&+;/]|\b(?:and|with|aur|plus|but|then)\b", t)]
    # "roti x2", "roti 4 pieces" -> "2 roti", "4 pieces roti"; "dal 2 roti" -> "dal", "2 roti"; "chicken 65" stays
    parts = [re.sub(r"^([a-z][a-z ]*?) ?(?:[x*] ?)?(\d|1[0-2])(?: ?(pieces?|pcs?|plates?|bowls?|katoris?|cups?|slices?))?$",
                    r"\2 \3 \1", p) for p in parts]
    for part in (q for p in parts for q in re.split(rf"(?<=[a-z]) (?=(?!65\b){_NUM}\s*[a-z])", p)):
        if _NO_FOOD.match(part):
            none = True
            continue
        num, unit, name = _ITEM.fullmatch(part).groups()
        name = name.strip(" .!?")[:60]
        if not re.search(r"[^\W\d_]", name):
            continue
        qty = (_NUMS.get(num) or float(num)) if num else 1
        if qty >= 2 and unit in (None, "piece", "pieces", "pc", "pcs") and _per_plate(name):
            out.append(f"{min(int(qty), 99)} {name}")
            continue
        if num and unit in _WEIGHT:
            qty *= _WEIGHT[unit]
        if qty > 0:
            halves = max(1, round(min(qty, 6) * 2))
            out += [name] * (halves // 2) + [f"half {name}"] * (halves % 2)
    return out[:30], none

# ---------------------------------------------------------------- ordering

_ORDER_LOCK = threading.Lock()


def order(*a, **k):
    """Serialised so a double-tapped Confirm can't pass the already-ordered check twice."""
    # shortcut: one lock for all users; fine for a single small server, make it per-user if orders queue up
    with _ORDER_LOCK:
        return _order(*a, **k)


def _order(conn, user_id, card_id, food_exec, im_client, address_id, confirm=False, preview=False,
           expected_total=None):
    # confirm must come from a user click (the HTTP order endpoint), never from the agent
    """One tap -> one or two orders (restaurant + Instamart). Honours profile.mode.

    preview=True builds the real carts and returns Swiggy's payable totals without
    ordering or recording anything: the summary a live order is confirmed against.
    expected_total: that summary's total (food + Instamart); a real order is stopped when
    Swiggy's carts no longer add up to it, because the user agreed to another amount.
    """
    card = get_card(conn, card_id)
    if not card or card["user_id"] != user_id:
        raise ValueError("no such card")
    if not confirm:
        raise ValueError("confirm required")
    profile = get_profile(conn, user_id)
    dry = preview or profile["mode"] != "live"
    rec = (lambda *a, rid=None, **k: _result(*a, **k)) if preview else (lambda *a, **k: _rec(conn, *a, **k))
    if card["price"] >= MAX_ORDER:
        raise ValueError(f"order total must stay under Rs {MAX_ORDER}")
    # only a placed (or maybe-placed) order closes the meal; a dry-run cart is replaced by the next tap
    if _ordered(conn, user_id, _date.fromisoformat(card["date"]), card["slot"], CLOSED):
        raise ValueError("this meal is already ordered")
    again = _carted(conn, card_id)   # same card re-carted (double tap, new address): don't learn twice
    before = conn.execute("SELECT COALESCE(MAX(id), 0) FROM order_record").fetchone()[0]
    results = []
    food = [i for i in card["items"] if i["source"] == "food"]
    groc = [i for i in card["items"] if i["source"] == "instamart"]

    def agreed(total):
        if not dry and expected_total is not None and not abs(total - expected_total) <= 1:
            raise ValueError(f"The total changed from ₹{expected_total:g} to ₹{total:g}. "
                             "Please review and confirm again.")

    def groc_cart():
        if im_client is None:
            return _total(groc)
        im_client.update_cart(address_id, [{"spinId": i["id"], "quantity": _qty(i)} for i in groc])
        return payable(im_client.get_cart(), cart_only=dry and not preview)

    def attempt(platform, fallback, send, expected):
        # write-ahead: saved as "unknown" (at what it will cost) before Swiggy is asked, so a locked DB,
        # crash or restart after Swiggy accepts still leaves the meal closed and its money in the budget
        try:
            rid = None if dry else _pending(conn, card_id, platform, expected)
        except sqlite3.OperationalError as e:   # nothing was sent, so not ordering is safe
            conn.rollback()
            return _result(card_id, platform, None, "failed", dry, 0, None,
                           f"not ordered, the database was busy ({e}); try again", fallback)
        try:
            oid, st, amount, eta = send()
        except Exception as e:  # noqa: BLE001 — fall back to the Swiggy app
            st = "unknown" if getattr(e, "unknown", False) else "failed"
            return rec(card_id, platform, None, st, dry, expected if st == "unknown" else 0, None, str(e),
                       None if st == "unknown" else fallback, rid=rid)
        return rec(card_id, platform, oid, st, dry, amount, eta, rid=rid)

    if food:
        f = food[0]

        def send_food():
            groc_total = 0
            if groc and not dry and expected_total is not None:   # price both carts before ordering from either
                try:
                    groc_total = groc_cart()
                except Exception as e:  # noqa: BLE001 — it won't be ordered, so it isn't in the total either
                    print(f"[order] card {card_id}: Instamart cart: {e}")
            r = food_exec.place(f["id"], f["restaurant_id"], _total(food),
                                raw_variant=f.get("raw_variant"), dry_run=dry, note=f.get("note"), address_id=address_id,
                                extra_items=[{"id": i["id"], "quantity": _qty(i),
                                              "raw_variant": i.get("raw_variant")} for i in food[1:]],
                                check_total=lambda total: agreed(total + groc_total))
            return (r.get("order_id"), r["status"] if r["status"] != "confirmed" else "placed",
                    r.get("amount") or _total(food), r.get("eta_min"))
        results.append(attempt("food", "https://www.swiggy.com/search?query=" + urllib.parse.quote(f["name"]),
                               send_food, _total(food)))
    if groc:
        def send_groc():
            amt = groc_cart()
            if dry:
                return None, "dry_run", amt, 15
            agreed(amt + sum(r["amount"] for r in results))   # plus the restaurant order just placed
            if im_client is None:
                return f"IM-MOCK-{card_id}", "placed", amt, 15
            res = im_client.checkout(address_id)
            data = res.get("data") or res
            return str(data.get("orderId") or data.get("order_id") or "IM-?"), "placed", amt, 15
        if not dry and results and results[0]["status"] != "placed":
            # the add-on goes with the meal: a lone dahi would also close the meal with no food ordered
            results.append(rec(card_id, "instamart", None, "failed", dry, 0, None,
                               "Add-on not ordered: we couldn't confirm the restaurant order"
                               if results[0]["status"] == "unknown" else
                               "not ordered: the restaurant order didn't go through"))
        else:
            results.append(attempt("instamart", "https://www.swiggy.com/instamart", send_groc, _total(groc)))
    ok = [r for r in results if r["status"] != "failed"]
    if preview:
        return {"card_id": card_id, "mode": "preview", "orders": results, "logged": None}
    log = None
    if ok:
        try:
            # the earlier dry-run cart for this meal is superseded, with the meal it logged
            if conn.execute("DELETE FROM order_record WHERE id<=? AND status='dry_run' AND card_id IN "
                            "(SELECT id FROM menu_card WHERE menu_id=?)", (before, card["menu_id"])).rowcount:
                conn.execute("DELETE FROM consumption_log WHERE user_id=? AND date=? AND slot=? AND source='app_order'",
                             (user_id, card["date"], card["slot"]))
            log = log_food_items(conn, user_id, card)
            if again:
                return {"card_id": card_id, "mode": "dry_run" if dry else "live", "orders": results, "logged": log}
            record_card(conn, user_id, card, "ordered", card["position"])
            for other in conn.execute("SELECT * FROM menu_card WHERE menu_id=? AND id!=?",
                                      (card["menu_id"], card_id)).fetchall():
                oc = _card(other)
                record_card(conn, user_id, oc, "skip", other["position"])
                m = oc["items"][0]
                key = _norm(m.get("canonical") or m["name"])
                if conn.execute("SELECT 1 FROM feedback_event WHERE user_id=? AND type='ordered' AND dimension='dish' "
                                "AND key=?", (user_id, key)).fetchone():
                    record(conn, user_id, "no_reorder", "dish", key, other["id"], other["position"])
        except sqlite3.OperationalError as e:   # the orders are saved; never turn them into an error over the log
            conn.rollback()
            print(f"[order] card {card_id}: ordered, but logging/learning was skipped: {e}")
    return {"card_id": card_id, "mode": "dry_run" if dry else "live", "orders": results,
            "logged": log}


def log_food_items(conn, user_id, card):
    # dry-run orders also log consumption so the demo's rings move; flagged by source
    conn.execute("INSERT INTO consumption_log (user_id, date, slot, source, items, nutrients, "
                 "confidence) VALUES (?,?,?,?,?,?,?)",
                 (user_id, card["date"], card["slot"], "app_order",
                  json.dumps([i["name"] for i in card["items"]]),
                  json.dumps({k: v for k, v in card["nutrients"].items() if k in nutrition.KEYS}),
                  card["nutrients"].get("confidence", 0.5)))
    conn.commit()
    return True


def _pending(conn, card_id, platform, amount):
    rid = conn.execute("INSERT INTO order_record (card_id, platform, status, mode, amount) "
                       "VALUES (?,?,'unknown','live',?)", (card_id, platform, amount)).lastrowid
    conn.commit()
    return rid


def _rec(conn, card_id, platform, oid, status, dry, amount, eta, error=None, fallback=None, rid=None):
    try:
        if rid:
            conn.execute("UPDATE order_record SET order_id=?, status=?, amount=? WHERE id=?",
                         (oid, status, amount, rid))
        else:
            conn.execute("INSERT INTO order_record (card_id, platform, order_id, status, mode, amount) "
                         "VALUES (?,?,?,?,?,?)", (card_id, platform, oid, status,
                                                  "dry_run" if dry else "live", amount))
        conn.commit()
    except sqlite3.OperationalError as e:
        if not rid:
            raise
        # the write-ahead row stays "unknown" (meal closed); the answer returned is still Swiggy's
        conn.rollback()
        print(f"[order] card {card_id}: couldn't save {platform} {status} {oid}: {e}")
    return _result(card_id, platform, oid, status, dry, amount, eta, error, fallback)


def _result(card_id, platform, oid, status, dry, amount, eta, error=None, fallback=None):
    return {"platform": platform, "order_id": oid, "status": status, "amount": amount,
            "eta_min": eta, "error": error, "fallback_url": fallback}

# ---------------------------------------------------------------- onboarding

QUIZ = [("Masala Dosa", True), ("Idli Sambar", True), ("Poha", True), ("Aloo Paratha", True),
        ("Chole Bhature", True), ("Rajma Chawal", True), ("Dal Makhani", True),
        ("Paneer Butter Masala", True), ("Veg Biryani", True), ("Pav Bhaji", True),
        ("Khichdi", True), ("Curd Rice", True), ("Masala Oats", True), ("Veg Thali", True),
        ("Egg Bhurji", False), ("Chicken Biryani", False), ("Butter Chicken", False),
        ("Fish Curry", False)]


def quiz(diet):
    return [n for n, veg in QUIZ if veg or diet in ("nonveg", "eggetarian") and
            ("egg" in n.lower() or diet == "nonveg")]


def _order_item_name(item):
    """'Afghani Chaap (1)' / '2 x Butter Naan' -> the dish name without the quantity."""
    return re.sub(r"^\s*\d+\s*[x×]\s*|\s*[x×]\s*\d+\s*$|\s*\(\d+\)\s*$", "", item).strip()


def pull_food_orders(conn, user_id, food_client, address_id):
    """Swiggy Food order history (get_food_orders, docs: addressId + orderCount<=15) ->
    +2 per dish, +2/3 per restaurant, once per orderId. Also catches orders placed
    directly in the Swiggy app, the planner's old blind spot."""
    if food_client is None or not address_id:
        return 0
    try:
        resp = food_client.call("get_food_orders", {"addressId": str(address_id), "orderCount": 15})
    except Exception as e:  # noqa: BLE001 — history is a best-effort signal
        print(f"[daily] food order history failed: {e}")
        return 0
    orders = ((resp.get("data") or resp) if isinstance(resp, dict) else {}).get("orders") or []
    learned = 0
    for o in orders:
        oid = str(o.get("orderId") or "")
        if not oid or conn.execute("SELECT 1 FROM feedback_event WHERE user_id=? AND dimension='order' "
                                   "AND key=?", (user_id, _norm(oid))).fetchone():   # record() stores keys normalised
            continue
        record(conn, user_id, "history", "order", oid, value=0)   # seen-marker: learn each order once
        names = [n for n in (_order_item_name(i) for i in re.split(r",|\n", o.get("orderedItems") or "")) if n]
        # learn on the standard dish name, the same key the cards are scored on
        prof = dish_profile.profiles(conn, names)
        for name in names:
            record(conn, user_id, "history", "dish", (prof.get(name) or {}).get("canonical") or name)
        if o.get("restaurantName"):
            record(conn, user_id, "history", "restaurant", o["restaurantName"], value=EVENT_DELTAS["history"] / 3)
        learned += 1
    return learned


_IM_FOODS = ("curd", "dahi", "yogurt", "yoghurt", "banana", "fruit", "apple", "orange", "papaya", "egg", "bread",
             "poha", "makhana", "chaas", "chach", "buttermilk", "lassi", "sprout", "milk", "paneer", "tofu",
             "dates", "chana", "cucumber", "salad", "juice", "coconut water", "oats", "muesli", "nuts")


def pull_history(conn, user_id, im_client, address_id):
    """Instamart get_orders + your_go_to_items as cold-start grocery signal."""
    if im_client is None:
        return 0
    names = []
    for fn, args in ((im_client.get_orders, ()), (im_client.your_go_to_items, (address_id,))):
        try:
            names += _names(fn(*args))
        except Exception as e:  # noqa: BLE001 — cold start is best-effort
            print(f"[daily] history pull failed: {e}")
    # only things Forkcast would actually offer (curd, fruit, makhana...), not the whole basket
    names = [n for n in names if _im_ready(n) and any(w in n.lower() for w in _IM_FOODS)]
    for n in dict.fromkeys(names):
        # once per product: this runs on every profile save, and repeats used to pile up
        if not conn.execute("SELECT 1 FROM feedback_event WHERE user_id=? AND type='history' AND dimension='grocery' "
                            "AND key=?", (user_id, _norm(n))).fetchone():
            record(conn, user_id, "history", "grocery", n)
    return len(names)


def _names(obj, depth=0):
    """Collect product display names from an arbitrary Instamart payload."""
    if depth > 6:
        return []
    if isinstance(obj, list):
        return [n for x in obj for n in _names(x, depth + 1)]
    if isinstance(obj, dict):
        own = [obj[k] for k in ("displayName", "productName", "itemName") if isinstance(obj.get(k), str)]
        return own + [n for v in obj.values() if isinstance(v, (list, dict)) for n in _names(v, depth + 1)]
    return []

# ---------------------------------------------------------------- nightly

def nightly(conn, dishes_fn, im_fn, today_=None):
    """Recompute weights -> regenerate memory MD -> build tomorrow's menus, every user."""
    day = (today_ or local_now().date()) + timedelta(days=1)
    done = 0
    for r in conn.execute("SELECT user_id FROM user_profile").fetchall():
        uid = r["user_id"]
        recompute(conn, uid)
        write_memory_md(conn, uid)
        try:
            build_day(conn, uid, day, dishes_fn, im_fn)
            done += 1
            import plan_quality
            v = today(conn, uid, day, datetime.combine(day, datetime.min.time()), dishes_fn, im_fn)
            for issue in plan_quality.check_day(conn, v):
                print(f"[quality] user {uid} {day} {issue['slot']}: {issue['rule']} - {issue['detail']}")
        except Exception as e:  # noqa: BLE001 — one user's failure must not stop the batch
            print(f"[daily] nightly build failed for user {uid}: {e}")
    return done


def delete_user(conn, user_id):
    """Erase everything stored about a user (account deletion). Children first."""
    u = (int(user_id),)
    conn.execute("DELETE FROM order_record WHERE card_id IN (SELECT c.id FROM menu_card c JOIN daily_menu m ON c.menu_id = m.id WHERE m.user_id = ?)", u)
    conn.execute("DELETE FROM menu_card WHERE menu_id IN (SELECT id FROM daily_menu WHERE user_id = ?)", u)
    conn.execute("DELETE FROM excluded_card WHERE menu_id IN (SELECT id FROM daily_menu WHERE user_id = ?)", u)
    conn.execute("DELETE FROM notifications WHERE meal_slot_id IN (SELECT s.id FROM meal_slots s JOIN plans p ON s.plan_id = p.id WHERE p.user_id = ?)", u)
    conn.execute("DELETE FROM meal_slots WHERE plan_id IN (SELECT id FROM plans WHERE user_id = ?)", u)
    for t in ("daily_menu", "plans", "consumption_log", "feedback_event", "pref_weight", "ledger_transactions",
              "budget_cycles", "appetite_profiles", "user_profile", "push_subscription"):
        conn.execute(f"DELETE FROM {t} WHERE user_id = ?", u)
    conn.execute("DELETE FROM users WHERE id = ?", u)
    conn.commit()
    (MEMORY_DIR / f"{int(user_id)}.md").unlink(missing_ok=True)


# ---------------------------------------------------------------- customise a card

_BREADS = ("roti", "naan", "kulcha", "paratha", "chapati", "phulka", "bhatura", "puri", "poori", "rumali", "lachha")
_BREAD_RICE = _BREADS + ("rice", "pulao", "pulav")
# what counts as a side next to a dish; anything else on the menu (thalis, curries, combos) is a meal of its own
_SIDE_WORDS = ("raita", "salad", "papad", "dahi", "curd", "chaas", "buttermilk", "lassi", "pickle", "achar",
               "chutney", "soup", "fries", "gulab jamun", "jamun", "kheer", "halwa", "rasgulla", "rasmalai",
               "ice cream", "brownie", "cold drink", "coke", "pepsi", "sprite", "thums up", "water", "soda",
               "lemonade", "nimbu", "shikanji", "jaljeera", "boondi", "sweet", "mithai", "gajar", "phirni")
_NOT_SIDE = ("thali", "combo", "meal", "biryani", "platter", "family", "bucket", "feast", "box", "bowl",
             "fried rice", "khichdi", "pulao combo", "curry", "masala dosa")
SIDE_PRICE_CAP = 200   # a side costs less than the dish it goes with


def _is_side(name, price):
    n = name.lower()
    if _has(n, _NOT_SIDE) or price > SIDE_PRICE_CAP:
        return False
    return _has(n, _BREAD_RICE) or _has(n, _SIDE_WORDS)

def _addon_queries(slot, diet):
    """(query, gap) pairs of Instamart add-ons that suit this slot and diet."""
    out = []
    for g, q in GAP_ADDON.get(slot, {}).items():
        if diet == "vegan" and q in ("curd", "milk", "eggs"):
            q = "tofu" if g == "protein" else None
        elif diet in ("veg", "jain") and q == "eggs":
            q = "paneer"
        if q and q not in [x for x, _ in out]:
            out.append((q, g))
    return out


def card_options(conn, user_id, card_id, dishes_fn, im_fn, menu_fn=None):
    """What a card's sides and add-on can be swapped for: everything else the same
    restaurant sells (breads and rice first) and Instamart add-ons for the slot.
    Diet and allergy rules apply exactly as when the card was built."""
    card = get_card(conn, card_id)
    if not card or card["user_id"] != user_id:
        raise ValueError("card not found")
    profile = get_profile(conn, user_id)
    day = _date.fromisoformat(card["date"])
    diet = diet_on(profile, day)
    allergies = profile.get("allergies") or []
    main = card["items"][0]
    sides = []
    menu = None
    if main["source"] == "food" and menu_fn is not None:
        try:
            menu = menu_fn(main["restaurant_id"])
        except Exception as e:  # noqa: BLE001 — fall back to the dishes we already know
            print(f"[options] menu fetch failed: {e}")
    if menu:
        from catalog_fetcher import _is_veg   # Swiggy omits isVeg on non-veg items: a missing mark is not veg
        seen = set()
        for it in menu:
            iid, name, price = str(it.get("id") or ""), str(it.get("name") or ""), float(it.get("price") or 0)
            # items with variants need a variant pick we can't make here, so they're left out
            if (not iid or iid == str(main["id"]) or iid in seen or price <= 0 or it.get("hasVariants")
                    or not _is_side(name, price)
                    or str(it.get("inStock", 1)) in ("0", "False", "false")
                    or not _im_safe(name, diet, _is_veg(it))
                    or _name_allergen(name, allergies)):
                continue
            seen.add(iid)
            carb = _has(name, _BREAD_RICE)
            q = _side_qty(name, 2 if _has(name, _BREADS) else 1) if carb else 1
            sides.append({"source": "food", "id": iid, "name": name, "restaurant_id": main["restaurant_id"],
                          "restaurant_name": main["restaurant_name"], "price": price,
                          "image_url": it.get("imageUrl") or "", "veg": _is_veg(it),
                          "cuisine": main.get("cuisine"), "kind": "bread" if carb else "side",
                          "rating": None, "raw_variant": None, "quantity": q or 1, "side": True,
                          "group": "Breads and rice" if carb else (it.get("category") or "More from this restaurant")})
        sides.sort(key=lambda i: (i["group"] != "Breads and rice", i["group"], i["price"]))
    elif main["source"] == "food":
        pool = [d for d in dishes_fn(diet in ("veg", "jain", "vegan"))
                if d.restaurant_id == main["restaurant_id"] and d.dish_id != main["id"]]
        profs = dish_profile.profiles(conn, [d.name for d in pool])
        seen = set()
        for d in pool:
            p = profs.get(d.name)
            ruled = p and p.get("source") != "rules"
            kind = p["kind"] if ruled else ({"bread": "bread", "staple": "rice"}.get(d.course) if d.dish_kind == "meal" else d.dish_kind)
            item = {**_dish_item(d), **({"allergens": p.get("allergens"), "diet": p.get("diet")} if ruled else {})}
            if (diet == "jain" and ruled and p.get("onion_garlic")) or not _item_safe(item, diet) \
                    or _name_allergen(d.name, allergies) or _allergy_check([item], allergies)[0] \
                    or d.dish_id in seen or not d.price or not _is_side(d.name, float(d.price)):
                continue
            seen.add(d.dish_id)
            carb = kind in ("bread", "rice")
            q = _side_qty(d.name, 2 if kind == "bread" else 1) if carb else 1
            sides.append({**item, "quantity": q or 1, "side": True, "group": "Breads and rice" if carb else "More from this restaurant"})
        sides.sort(key=lambda i: (i["group"] != "Breads and rice", i["price"]))
    addons = []
    for q, g in _addon_queries(card["slot"], diet):
        try:
            rows = [r for r in im_fn(q) if r.get("price") and _im_safe(r.get("name") or "", diet)
                    and _im_ready(r.get("name") or "")
                    and not _name_allergen(f"{q} {r.get('name') or ''}", allergies)]
        except Exception:  # noqa: BLE001 — add-ons are optional
            rows = []
        for r in sorted(rows, key=lambda r: r["price"])[:3]:
            addons.append({**_im_item(r), "addon": True,
                           "addon_reason": f"add {ADDON_LABEL.get(q, q)} for {GAP_LABEL.get(g, g)}"})
    return {"sides": sides[:120], "addons": addons}


def edit_card(conn, user_id, card_id, sides, addons, dishes_fn, im_fn, menu_fn=None):
    """Replace a card's sides ([{id, quantity}], may be empty) and add-on (id or None).
    Only ids from card_options are accepted, so the client can't inject items or prices."""
    card = get_card(conn, card_id)
    if not card or card["user_id"] != user_id:
        raise ValueError("card not found")
    if _ordered(conn, user_id, _date.fromisoformat(card["date"]), card["slot"], CLOSED):
        raise ValueError("this meal is already ordered")
    if _carted(conn, card_id):
        raise ValueError("this card is in your Swiggy cart; pick another card to change the meal")
    opts = card_options(conn, user_id, card_id, dishes_fn, im_fn, menu_fn)
    by_id = {o["id"]: o for o in opts["sides"]}
    keep = [i for i in card["items"] if not i.get("side") and not i.get("addon")]
    items = list(keep)
    for s in sides or []:
        o = by_id.get(str(s.get("id")))
        qty = int(s.get("quantity") or 1)
        if o is None or not 1 <= qty <= 6 or any(i["id"] == o["id"] for i in items):   # a repeat id would beat the cap
            raise ValueError("that side isn't available from this restaurant")
        items.append({**{k: v for k, v in o.items() if k != "group"}, "quantity": qty})
    reasons = [r for r in card["reasons"] if not r.startswith("add ")]
    by_add = {a["id"]: a for a in opts["addons"]}
    for a in ([{"id": addons, "quantity": 1}] if isinstance(addons, str) else addons or []):
        add, qty = by_add.get(str(a.get("id"))), int(a.get("quantity") or 1)
        if add is None or not 1 <= qty <= 6 or any(i["id"] == add["id"] for i in items):
            raise ValueError("that add-on isn't available")
        items.append({**add, "quantity": qty})
        if add["addon_reason"] not in reasons:
            reasons.append(add["addon_reason"])
    price = _total(items)
    if price >= MAX_ORDER:
        raise ValueError(f"order total must stay under Rs {MAX_ORDER}")
    nut, conf, sources = _card_nutrition(conn, items, llm=False)
    conn.execute("UPDATE menu_card SET items=?, price=?, nutrients=?, reasons=? WHERE id=?",
                 (json.dumps(items), price, json.dumps({**nut, "confidence": conf, "source": sources}),
                  json.dumps(reasons), card_id))
    conn.commit()
    return get_card(conn, card_id)
