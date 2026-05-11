"""Small security helpers used across the SMS handler.

Keeps the cross-cutting concerns in one file so the audit story is clear:
- Phone-number masking for logs.
- Strict E.164 validation at every boundary.
- Output sanitisation (strip control chars, cap length).
- HTTP Basic Auth dependency for internal /api routes called from the
  SignalWire executor (auth is embedded in the URLs we put in the SWML doc).
- Per-phone token-bucket rate limiter with millisecond resolution.
"""

import logging
import os
import re
import secrets
import threading
import time

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPBasic, HTTPBasicCredentials

log = logging.getLogger(__name__)

E164_RE = re.compile(r"^\+\d{8,15}$")
ORDER_TOKEN_RE = re.compile(r"^[a-zA-Z0-9 ,+xX_-]{1,64}$")
SAFE_REPLY_RE = re.compile(r"[\x00-\x1f\x7f]+")  # control chars to strip

BASIC_AUTH_USER = os.environ.get("SWML_BASIC_AUTH_USER", "signalwire")
BASIC_AUTH_PASS = os.environ.get("SWML_BASIC_AUTH_PASSWORD", "")

_basic = HTTPBasic(auto_error=False)


def mask_phone(phone):
    """+1 (412) 555-1234 → +1******1234 — last 4 digits only."""
    if not phone:
        return "(none)"
    p = re.sub(r"\D", "", str(phone))
    if len(p) <= 4:
        return "*" * len(p)
    return "+" + ("*" * (len(p) - 4)) + p[-4:]


def is_e164(phone):
    return bool(phone) and bool(E164_RE.match(phone))


def require_e164(phone):
    """Return a clean E.164 string, or None if invalid."""
    if not phone:
        return None
    p = phone.strip()
    return p if E164_RE.match(p) else None


def safe_text(s, limit=160):
    """Strip control chars, collapse whitespace, cap length."""
    if not s:
        return ""
    s = SAFE_REPLY_RE.sub(" ", str(s))
    s = " ".join(s.split())
    return s[:limit]


def safe_pick(s):
    """Validate a free-text 'pick' string (digits, names, +, x, comma)."""
    if not s:
        return None
    s = str(s).strip()
    return s if ORDER_TOKEN_RE.match(s) else None


# ---------------------------------------------------------------------------
# HTTP Basic Auth on internal /api/* endpoints
# ---------------------------------------------------------------------------

def basic_auth_required(creds: HTTPBasicCredentials = Depends(_basic)):
    """FastAPI dependency: require correct HTTP Basic on the request.

    Used on /api/parse, /api/orders, /api/orders/latest, /api/orders/cancel.
    The SignalWire executor passes the credentials embedded in the URLs we
    put in the SWML doc (see sms_handler._auth_url()).
    """
    if not BASIC_AUTH_PASS:
        # Dev-mode fallback: if no password is configured we accept all
        # requests but log loudly so this doesn't go unnoticed in prod.
        log.warning("basic_auth_required: SWML_BASIC_AUTH_PASSWORD is empty — "
                    "internal /api routes are unauthenticated!")
        return True
    if (creds is None
            or not secrets.compare_digest(creds.username, BASIC_AUTH_USER)
            or not secrets.compare_digest(creds.password, BASIC_AUTH_PASS)):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid_credentials",
            headers={"WWW-Authenticate": "Basic"},
        )
    return True


# ---------------------------------------------------------------------------
# Per-phone rate limiter (token bucket)
# ---------------------------------------------------------------------------

_rl_lock = threading.Lock()
_rl_buckets = {}  # phone → (tokens, last_refill_ms)


def rate_limit(phone, capacity=10, refill_per_minute=10):
    """Return True if request is allowed, False if rate-limited.

    Token bucket per phone. Default: 10 req/min steady state, burst of 10.
    """
    if not phone:
        return True  # nothing to limit if we have no key
    refill_per_ms = refill_per_minute / 60_000.0
    now_ms = int(time.time() * 1000)
    with _rl_lock:
        tokens, last = _rl_buckets.get(phone, (capacity, now_ms))
        # Refill since last check
        elapsed = now_ms - last
        tokens = min(capacity, tokens + elapsed * refill_per_ms)
        if tokens < 1:
            _rl_buckets[phone] = (tokens, now_ms)
            return False
        tokens -= 1
        _rl_buckets[phone] = (tokens, now_ms)
        return True


# ---------------------------------------------------------------------------
# Hours gating
# ---------------------------------------------------------------------------

def _hours_window():
    """Return (open_hour, close_hour) tuple, integers 0..23 in local TZ."""
    open_h = int(os.environ.get("STORE_OPEN_HOUR", "11"))   # default 11 AM
    close_h = int(os.environ.get("STORE_CLOSE_HOUR", "23"))  # default 11 PM
    return open_h, close_h


def is_open(now=None):
    open_h, close_h = _hours_window()
    if now is None:
        now = time.localtime()
    h = now.tm_hour
    if open_h <= close_h:
        return open_h <= h < close_h
    # Wraps midnight (e.g. 18..2 = 6 PM to 2 AM)
    return h >= open_h or h < close_h


def hours_text():
    open_h, close_h = _hours_window()
    fmt = lambda h: f"{(h % 12) or 12} {'AM' if h < 12 else 'PM'}"
    return f"Open {fmt(open_h)} to {fmt(close_h)} every day."
