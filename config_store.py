"""Runtime-editable configuration backed by SQLite.

Three tables share the orders DB:
  config_menu_items   — pizza specialties (key/name/price/image_url/position/enabled)
  config_templates    — SMS reply templates (name/body)
  config_settings     — scalar settings (key/value as text)

All access goes through `init()`, which:
  - Creates the tables if missing
  - Seeds defaults from in-code constants the first time it sees an empty table

The SMS handler / menu_sms / lifecycle tick reload from these tables on every
request, so admin-panel edits take effect on the next inbound SMS without a
restart.
"""

import datetime
import json
import logging
import os
import sqlite3
import threading
import time

log = logging.getLogger(__name__)

DB_PATH = os.environ.get("ORDERS_DB_PATH", "/data/orders.sqlite3")
_init_lock = threading.Lock()
_initialized = False

# ---------------------------------------------------------------------------
# Defaults — used for the first-run seed only. Operator edits in the admin
# panel override these going forward (changes persisted in SQLite).
# ---------------------------------------------------------------------------

DEFAULT_TEMPLATES = {
    "help_text": (
        "Gino's Pizza SMS:\n"
        "MENU — show menu (with pictures)\n"
        "ORDER <#> — place order (try 1+3, 2 x2)\n"
        "  add PICKUP for carryout, or DELIVERY <address>\n"
        "STATUS — check your order\n"
        "CANCEL — cancel pending order\n"
        "AGAIN — re-order your last\n"
        "HOURS — current open hours\n"
        "PROMO — get a discount code\n"
        "CALL — call us instead\n"
        "AGENT — talk to a human\n"
        "STOP — unsubscribe (START to opt back in)"
    ),
    "stop_text":   "You've been unsubscribed. Reply START to opt back in.",
    "start_text":  "Welcome back! You're subscribed. Reply MENU to see what's hot.",
    "promo_text":  "Active promos: {promos}. Add the code to your ORDER message to apply.",
    "agent_fallback": (
        "A team member will follow up shortly. Reply CALL for the direct number, "
        "or just call us during open hours."
    ),
    "closed_text": "We're closed right now. {hours} Reply STATUS to check an existing order.",
    "voicemail_text": (
        "Hi, this is Gino's Pizza calling you back about your order. "
        "Please reply to our text or call us during open hours to place your order. "
        "Thanks!"
    ),
}

DEFAULT_SETTINGS = {
    "promo_code":               "PIZZA10",
    "store_open_hour":          str(os.environ.get("STORE_OPEN_HOUR", "11")),
    "store_close_hour":         str(os.environ.get("STORE_CLOSE_HOUR", "23")),
    "lifecycle_prep_seconds":   str(os.environ.get("LIFECYCLE_PREP_SECONDS", "30")),
    "lifecycle_ready_seconds":  str(os.environ.get("LIFECYCLE_READY_SECONDS", "120")),
    "lifecycle_deliver_seconds":str(os.environ.get("LIFECYCLE_DELIVER_SECONDS", "180")),
    "menu_mms_cooldown_s":      str(os.environ.get("MENU_MMS_COOLDOWN_S", "7200")),
    "amd_initial_timeout":      str(os.environ.get("AMD_INITIAL_TIMEOUT", "4.5")),
    "amd_end_silence_timeout":  str(os.environ.get("AMD_END_SILENCE_TIMEOUT", "1.0")),
    "amd_machine_voice_threshold": str(os.environ.get("AMD_MACHINE_VOICE_THRESHOLD", "1.25")),
}

# Default menu items pulled from menu.py SPECIALTIES at first-run only.
def _default_menu_items():
    try:
        from menu import SPECIALTIES, SIZES
    except Exception:
        return []
    base_price = SIZES["medium"]["price"]
    image_base = (os.environ.get("MENU_IMAGE_BASE")
                  or os.environ.get("PUBLIC_BASE_URL", "")).rstrip("/")
    items = []
    for i, (key, spec) in enumerate(SPECIALTIES.items()):
        items.append({
            "key": key,
            "name": spec["name"],
            "price": round(base_price - spec.get("discount", 0), 2),
            "image_url": (f"{image_base}/images/{key}.jpg"
                          if image_base else ""),
            "position": i + 1,
            "enabled": 1,
        })
    return items


# ---------------------------------------------------------------------------

def _connect():
    conn = sqlite3.connect(DB_PATH, timeout=5.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def init():
    global _initialized
    if _initialized:
        return
    with _init_lock:
        if _initialized:
            return
        os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
        with _connect() as c:
            c.execute("""
                CREATE TABLE IF NOT EXISTS config_menu_items (
                    key        TEXT PRIMARY KEY,
                    name       TEXT NOT NULL,
                    price      REAL NOT NULL,
                    image_url  TEXT,
                    position   INTEGER NOT NULL DEFAULT 0,
                    enabled    INTEGER NOT NULL DEFAULT 1,
                    updated_at INTEGER NOT NULL
                )
            """)
            c.execute("""
                CREATE TABLE IF NOT EXISTS config_templates (
                    name       TEXT PRIMARY KEY,
                    body       TEXT NOT NULL,
                    updated_at INTEGER NOT NULL
                )
            """)
            c.execute("""
                CREATE TABLE IF NOT EXISTS config_settings (
                    key        TEXT PRIMARY KEY,
                    value      TEXT NOT NULL,
                    updated_at INTEGER NOT NULL
                )
            """)
            c.execute("""
                CREATE TABLE IF NOT EXISTS config_promos (
                    code           TEXT PRIMARY KEY,
                    discount_type  TEXT NOT NULL DEFAULT 'percent',
                    discount_value REAL NOT NULL DEFAULT 0,
                    label          TEXT,
                    enabled        INTEGER NOT NULL DEFAULT 1,
                    updated_at     INTEGER NOT NULL
                )
            """)
            _migrate(c)
            _seed_if_empty(c)
        _initialized = True


def _migrate(c):
    cols = {r["name"] for r in c.execute("PRAGMA table_info(config_menu_items)")}
    if "pricing_rules" not in cols:
        c.execute("ALTER TABLE config_menu_items ADD COLUMN pricing_rules TEXT")
        log.info("migrated: added pricing_rules column")
    if "image_enabled" not in cols:
        c.execute(
            "ALTER TABLE config_menu_items ADD COLUMN image_enabled "
            "INTEGER NOT NULL DEFAULT 1")
        log.info("migrated: added image_enabled column")
    row = c.execute(
        "SELECT MIN(position) AS m, COUNT(*) AS n FROM config_menu_items"
    ).fetchone()
    if row and row["n"] and row["m"] == 0:
        c.execute("UPDATE config_menu_items SET position = position + 1")
        log.info("migrated: shifted menu positions to 1-indexed")


def _seed_if_empty(c):
    """First-run seed + seed missing-keys.

    Runs on every init: any default template/setting whose key is not yet
    in the DB is inserted (operator-edited values are preserved). New
    defaults added in code thus appear in the admin panel after a restart.
    """
    now = int(time.time())
    added_t = 0
    for name, body in DEFAULT_TEMPLATES.items():
        if c.execute("INSERT OR IGNORE INTO config_templates "
                     "(name, body, updated_at) VALUES (?, ?, ?)",
                     (name, body, now)).rowcount:
            added_t += 1
    if added_t:
        log.info("seeded %d new templates", added_t)
    added_s = 0
    for key, val in DEFAULT_SETTINGS.items():
        if c.execute("INSERT OR IGNORE INTO config_settings "
                     "(key, value, updated_at) VALUES (?, ?, ?)",
                     (key, val, now)).rowcount:
            added_s += 1
    if added_s:
        log.info("seeded %d new settings", added_s)
    # Seed at least one promo on first run. If a legacy `promo_code`
    # setting was already saved, use that as the seed code.
    n = c.execute("SELECT COUNT(*) FROM config_promos").fetchone()[0]
    if n == 0:
        legacy = c.execute(
            "SELECT value FROM config_settings WHERE key = 'promo_code'"
        ).fetchone()
        seed_code = (legacy["value"].strip().upper() if legacy else "PIZZA10")[:40]
        c.execute(
            "INSERT INTO config_promos "
            "(code, discount_type, discount_value, label, enabled, updated_at) "
            "VALUES (?, 'percent', 10, '10% off any large pizza', 1, ?)",
            (seed_code, now))
        log.info("seeded promo code %s", seed_code)
    n = c.execute("SELECT COUNT(*) FROM config_menu_items").fetchone()[0]
    if n == 0:
        items = _default_menu_items()
        for it in items:
            c.execute(
                "INSERT INTO config_menu_items "
                "(key, name, price, image_url, position, enabled, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (it["key"], it["name"], it["price"], it["image_url"],
                 it["position"], it["enabled"], now))
        log.info("seeded %d menu_items", len(items))


# ---------------------------------------------------------------------------
# Reads — return Python dicts/lists, used by SMS handler at request time
# ---------------------------------------------------------------------------

def get_menu_items(enabled_only=True):
    init()
    with _connect() as c:
        if enabled_only:
            rows = c.execute(
                "SELECT * FROM config_menu_items WHERE enabled = 1 "
                "ORDER BY position, key").fetchall()
        else:
            rows = c.execute(
                "SELECT * FROM config_menu_items ORDER BY position, key"
            ).fetchall()
    return [dict(r) for r in rows]


def get_templates():
    init()
    with _connect() as c:
        rows = c.execute("SELECT name, body FROM config_templates").fetchall()
    return {r["name"]: r["body"] for r in rows}


def get_template(name, default=""):
    init()
    with _connect() as c:
        row = c.execute(
            "SELECT body FROM config_templates WHERE name = ?", (name,)
        ).fetchone()
    return row["body"] if row else default


def get_settings():
    init()
    with _connect() as c:
        rows = c.execute("SELECT key, value FROM config_settings").fetchall()
    return {r["key"]: r["value"] for r in rows}


def get_setting(key, default=None):
    init()
    with _connect() as c:
        row = c.execute(
            "SELECT value FROM config_settings WHERE key = ?", (key,)
        ).fetchone()
    return row["value"] if row else default


def get_setting_int(key, default):
    try:
        return int(get_setting(key, default))
    except (TypeError, ValueError):
        return int(default)


# ---------------------------------------------------------------------------
# Writes — used by the admin API
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Date/time-based pricing
#
# A menu item's pricing_rules column holds a JSON array of rule objects:
#   { "days":  [0..6],     // optional; Mon=0..Sun=6; missing = every day
#     "start": "HH:MM",    // optional; missing = "from 00:00"
#     "end":   "HH:MM",    // optional; missing = "until 24:00" (exclusive)
#     "price": 8.99,
#     "label": "Lunch" }   // optional; shown in MENU reply when rule active
# Rules are evaluated top-to-bottom; first match wins.  Missing rules / no
# match fall back to the item's base price.  Times are local (container TZ).
# ---------------------------------------------------------------------------

def _parse_rules(raw):
    if not raw:
        return []
    try:
        rules = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return rules if isinstance(rules, list) else []


def _rule_active(rule, now):
    days = rule.get("days")
    if days and now.weekday() not in days:
        return False
    hm = now.strftime("%H:%M")
    start = rule.get("start")
    end = rule.get("end")
    if start and hm < start:
        return False
    if end and hm >= end:
        return False
    return True


def effective_price(item, now=None):
    """Return (price, label). Label is "" when no rule applies."""
    base = float(item.get("price", 0) or 0)
    rules = _parse_rules(item.get("pricing_rules"))
    if not rules:
        return base, ""
    if now is None:
        now = datetime.datetime.now()
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        if _rule_active(rule, now):
            try:
                price = float(rule.get("price", base))
            except (TypeError, ValueError):
                continue
            label = str(rule.get("label", "") or "")
            return price, label
    return base, ""


def upsert_menu_item(key, name, price, image_url=None, position=0,
                     enabled=1, image_enabled=1):
    init()
    now = int(time.time())
    with _connect() as c:
        c.execute(
            "INSERT INTO config_menu_items "
            "(key, name, price, image_url, position, enabled, image_enabled, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET "
            "name=excluded.name, price=excluded.price, "
            "image_url=excluded.image_url, position=excluded.position, "
            "enabled=excluded.enabled, image_enabled=excluded.image_enabled, "
            "updated_at=excluded.updated_at",
            (key, name, float(price), image_url, int(position),
             int(enabled), int(image_enabled), now))


def delete_menu_item(key):
    init()
    with _connect() as c:
        c.execute("DELETE FROM config_menu_items WHERE key = ?", (key,))


# ---------------------------------------------------------------------------
# Promo codes
# ---------------------------------------------------------------------------

def get_promos(enabled_only=True):
    init()
    with _connect() as c:
        if enabled_only:
            rows = c.execute(
                "SELECT * FROM config_promos WHERE enabled = 1 "
                "ORDER BY code").fetchall()
        else:
            rows = c.execute(
                "SELECT * FROM config_promos ORDER BY code").fetchall()
    return [dict(r) for r in rows]


def find_promo(code):
    """Look up an active promo by its code (case-insensitive). None if missing."""
    if not code:
        return None
    init()
    with _connect() as c:
        row = c.execute(
            "SELECT * FROM config_promos WHERE code = ? AND enabled = 1",
            (str(code).strip().upper(),)).fetchone()
    return dict(row) if row else None


def upsert_promo(code, discount_type, discount_value,
                 label=None, enabled=1):
    init()
    code = str(code).strip().upper()[:40]
    discount_type = "flat" if str(discount_type).lower() == "flat" else "percent"
    now = int(time.time())
    with _connect() as c:
        c.execute(
            "INSERT INTO config_promos "
            "(code, discount_type, discount_value, label, enabled, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(code) DO UPDATE SET "
            "discount_type=excluded.discount_type, "
            "discount_value=excluded.discount_value, "
            "label=excluded.label, enabled=excluded.enabled, "
            "updated_at=excluded.updated_at",
            (code, discount_type, float(discount_value),
             label, int(enabled), now))


def delete_promo(code):
    init()
    with _connect() as c:
        c.execute("DELETE FROM config_promos WHERE code = ?",
                  (str(code).strip().upper(),))


def apply_promo(total, promo):
    """Compute (discount_amount, final_total) for a numeric `total` and
    a promo dict from find_promo(). Discount is clamped to never produce
    a negative final_total. Returns (0.0, total) when promo is None.
    """
    if not promo or total <= 0:
        return 0.0, float(total)
    val = float(promo.get("discount_value", 0) or 0)
    if val <= 0:
        return 0.0, float(total)
    if (promo.get("discount_type") or "percent") == "flat":
        discount = min(val, float(total))
    else:
        discount = float(total) * min(val, 100) / 100.0
    discount = round(min(discount, float(total)), 2)
    return discount, round(float(total) - discount, 2)


def detect_promo_in_text(text):
    """Find an active promo code referenced in `text`. Match is whole-word
    case-insensitive. Returns the promo dict or None."""
    if not text:
        return None
    promos = get_promos(enabled_only=True)
    if not promos:
        return None
    upper = (text or "").upper()
    import re as _re
    for p in promos:
        code = p["code"]
        if _re.search(r"\b" + _re.escape(code) + r"\b", upper):
            return p
    return None


def format_promo_amount(promo):
    """Human-readable discount string for an active promo."""
    if not promo:
        return ""
    val = float(promo.get("discount_value", 0) or 0)
    if (promo.get("discount_type") or "percent") == "flat":
        return f"${val:.2f} off"
    return f"{val:g}% off"


def get_menu_rules(key):
    init()
    with _connect() as c:
        row = c.execute(
            "SELECT pricing_rules FROM config_menu_items WHERE key = ?",
            (key,)).fetchone()
    return _parse_rules(row["pricing_rules"]) if row else []


def set_menu_rules(key, rules):
    init()
    payload = json.dumps(rules) if rules else None
    now = int(time.time())
    with _connect() as c:
        c.execute(
            "UPDATE config_menu_items SET pricing_rules = ?, updated_at = ? "
            "WHERE key = ?", (payload, now, key))


def upsert_template(name, body):
    init()
    now = int(time.time())
    with _connect() as c:
        c.execute(
            "INSERT INTO config_templates (name, body, updated_at) "
            "VALUES (?, ?, ?) "
            "ON CONFLICT(name) DO UPDATE SET "
            "body=excluded.body, updated_at=excluded.updated_at",
            (name, body, now))


def upsert_setting(key, value):
    init()
    now = int(time.time())
    with _connect() as c:
        c.execute(
            "INSERT INTO config_settings (key, value, updated_at) "
            "VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET "
            "value=excluded.value, updated_at=excluded.updated_at",
            (key, str(value), now))
