"""SQLite-backed persistence shared by the voice agent and SMS webhook.

Adds beyond v1:
- `opt_outs` table for STOP/START compliance (gates both inbound and outbound).
- `lifecycle` column on orders, advanced by the background ticker in app.py.
- `idempotency_key` column on orders, dedupes rapid duplicate ORDER texts.
- Items stored with quantity so a single order can have multi-pizza.
- Schema migration runs at startup — backwards-compatible with v1 data.

Stored at $ORDERS_DB_PATH (defaults to /data/orders.sqlite3). Thread-safe
via per-call connections.
"""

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

# Lifecycle states ordered chronologically.
LIFECYCLE = ("placed", "preparing", "ready", "delivered")
TERMINAL_STATUSES = ("delivered", "cancelled")


def _connect():
    conn = sqlite3.connect(DB_PATH, timeout=5.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def _column_exists(conn, table, column):
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return any(r[1] == column for r in rows)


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
                CREATE TABLE IF NOT EXISTS orders (
                    id             INTEGER PRIMARY KEY AUTOINCREMENT,
                    order_number   INTEGER NOT NULL,
                    phone          TEXT,
                    channel        TEXT NOT NULL,
                    status         TEXT NOT NULL DEFAULT 'placed',
                    total          REAL NOT NULL DEFAULT 0,
                    items_json     TEXT NOT NULL DEFAULT '[]',
                    created_at     INTEGER NOT NULL,
                    updated_at     INTEGER NOT NULL
                )
            """)
            # Additive migrations — `ALTER TABLE … ADD COLUMN` is idempotent
            # only if we guard with column-exists checks.
            if not _column_exists(c, "orders", "idempotency_key"):
                c.execute("ALTER TABLE orders ADD COLUMN idempotency_key TEXT")
            if not _column_exists(c, "orders", "next_advance_at"):
                # Unix epoch seconds — when the lifecycle ticker should advance
                # this order to the next state. NULL means "not scheduled".
                c.execute("ALTER TABLE orders ADD COLUMN next_advance_at INTEGER")
            if not _column_exists(c, "orders", "fulfillment"):
                # 'carryout' or 'delivery' — drives reply text + lifecycle wording.
                c.execute("ALTER TABLE orders ADD COLUMN fulfillment TEXT NOT NULL DEFAULT 'carryout'")
            if not _column_exists(c, "orders", "address"):
                c.execute("ALTER TABLE orders ADD COLUMN address TEXT")

            c.execute("CREATE INDEX IF NOT EXISTS idx_orders_phone ON orders(phone)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_orders_order_number ON orders(order_number)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_orders_idem ON orders(idempotency_key)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_orders_advance ON orders(next_advance_at) WHERE next_advance_at IS NOT NULL")

            c.execute("""
                CREATE TABLE IF NOT EXISTS opt_outs (
                    phone       TEXT PRIMARY KEY,
                    opted_out_at INTEGER NOT NULL,
                    reason      TEXT
                )
            """)
        _initialized = True


# ---------------------------------------------------------------------------
# STOP / START opt-out
# ---------------------------------------------------------------------------

def is_opted_out(phone):
    """Return True if this phone has texted STOP and not since texted START."""
    init()
    if not phone:
        return False
    with _connect() as c:
        row = c.execute(
            "SELECT 1 FROM opt_outs WHERE phone = ? LIMIT 1", (phone,)
        ).fetchone()
        return row is not None


def opt_out(phone, reason="STOP"):
    init()
    if not phone:
        return
    with _connect() as c:
        c.execute(
            "INSERT OR REPLACE INTO opt_outs (phone, opted_out_at, reason) "
            "VALUES (?, ?, ?)",
            (phone, int(time.time()), reason),
        )


def opt_in(phone):
    init()
    if not phone:
        return
    with _connect() as c:
        c.execute("DELETE FROM opt_outs WHERE phone = ?", (phone,))


# ---------------------------------------------------------------------------
# Orders
# ---------------------------------------------------------------------------

def record_order(order_number, phone, items, total, channel,
                 idempotency_key=None, next_advance_at=None,
                 fulfillment="carryout", address=None):
    """Persist a new order. items: list of dicts with at least name/price (qty optional)."""
    init()
    now = int(time.time())
    fulfillment = (fulfillment or "carryout").lower()
    if fulfillment not in ("carryout", "delivery"):
        fulfillment = "carryout"
    with _connect() as c:
        # Idempotency: if this key was already used by this phone within the
        # last 60 seconds, return the existing order instead of inserting.
        if idempotency_key:
            existing = c.execute(
                "SELECT * FROM orders WHERE idempotency_key = ? AND phone = ? "
                "AND created_at > ? ORDER BY id DESC LIMIT 1",
                (idempotency_key, phone, now - 60),
            ).fetchone()
            if existing:
                d = dict(existing)
                d["_idempotent_replay"] = True
                return d
        cur = c.execute(
            "INSERT INTO orders "
            "(order_number, phone, channel, status, total, items_json, "
            " created_at, updated_at, idempotency_key, next_advance_at, "
            " fulfillment, address) "
            "VALUES (?, ?, ?, 'placed', ?, ?, ?, ?, ?, ?, ?, ?)",
            (order_number, phone, channel, float(total or 0),
             json.dumps(items or []), now, now,
             idempotency_key, next_advance_at,
             fulfillment, address),
        )
        row_id = cur.lastrowid
        row = c.execute("SELECT * FROM orders WHERE id = ?", (row_id,)).fetchone()
        return dict(row)


def latest_for_phone(phone):
    init()
    if not phone:
        return None
    with _connect() as c:
        row = c.execute(
            "SELECT * FROM orders WHERE phone = ? ORDER BY id DESC LIMIT 1",
            (phone,),
        ).fetchone()
        return dict(row) if row else None


def latest_active_for_phone(phone):
    """Latest non-terminal order for this phone, or None.

    Used by AGAIN to decide if a re-order is welcome (no active order) and by
    CANCEL to find what to cancel.
    """
    init()
    if not phone:
        return None
    with _connect() as c:
        row = c.execute(
            "SELECT * FROM orders WHERE phone = ? AND status NOT IN ('delivered','cancelled') "
            "ORDER BY id DESC LIMIT 1",
            (phone,),
        ).fetchone()
        return dict(row) if row else None


def cancel_latest_for_phone(phone):
    init()
    latest = latest_active_for_phone(phone)
    if not latest:
        return None
    now = int(time.time())
    with _connect() as c:
        c.execute(
            "UPDATE orders SET status = 'cancelled', updated_at = ?, "
            "next_advance_at = NULL WHERE id = ?",
            (now, latest["id"]),
        )
    latest["status"] = "cancelled"
    latest["updated_at"] = now
    latest["next_advance_at"] = None
    return latest


def by_order_number(order_number):
    init()
    try:
        n = int(order_number)
    except (TypeError, ValueError):
        return None
    with _connect() as c:
        row = c.execute(
            "SELECT * FROM orders WHERE order_number = ? ORDER BY id DESC LIMIT 1",
            (n,),
        ).fetchone()
        return dict(row) if row else None


# ---------------------------------------------------------------------------
# Lifecycle ticker support
# ---------------------------------------------------------------------------

def due_for_advance(now=None):
    """Return all non-terminal orders whose next_advance_at is in the past."""
    init()
    if now is None:
        now = int(time.time())
    with _connect() as c:
        rows = c.execute(
            "SELECT * FROM orders WHERE next_advance_at IS NOT NULL "
            "AND next_advance_at <= ? AND status NOT IN ('delivered','cancelled') "
            "ORDER BY id ASC",
            (now,),
        ).fetchall()
    return [dict(r) for r in rows]


def advance_lifecycle(order_id, new_status, next_advance_at=None):
    """Atomically move an order to its next lifecycle state."""
    init()
    now = int(time.time())
    with _connect() as c:
        c.execute(
            "UPDATE orders SET status = ?, updated_at = ?, next_advance_at = ? "
            "WHERE id = ? AND status NOT IN ('delivered','cancelled')",
            (new_status, now, next_advance_at, order_id),
        )
        row = c.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        return dict(row) if row else None
