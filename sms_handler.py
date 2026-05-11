"""SWML message-handler endpoint, internal order API, and outbound senders.

The SignalWire executor fetches /swml-message per inbound SMS, gets back a
full-mode SWML doc, and runs `switch`/`execute`/`request`/`reply` against
our internal /api/* endpoints (which are HTTP Basic Auth–protected since
they live behind the public tunnel).

Layered features beyond v1:
  - MENU now responds with MMS (text + media images, one per specialty).
  - STOP / START actually persist to the opt_outs table — STOP-flagged
    numbers are gated at /api/parse and never receive outbound SMS.
  - HOURS / PROMO / CALL / AGAIN / AGENT keyword paths.
  - Multi-pizza, quantity-aware ordering: "ORDER 1+3 x2".
  - Idempotency on /api/orders so a double-tap doesn't create duplicates.
  - Per-phone rate limiting at /api/orders.
  - Outbound notifications fire as orders advance lifecycle states.
"""

import logging
import os
import random
import re

from fastapi import Depends, Request
from fastapi.responses import JSONResponse, Response
import yaml


class _NoAliasDumper(yaml.SafeDumper):
    """SignalWire's SWML executor doesn't handle YAML anchors/aliases.
    Force the dumper to inline shared list/dict references instead of
    emitting `&id001` / `*id001` references.
    """
    pass


_NoAliasDumper.ignore_aliases = lambda self, data: True


def _swml_dump(doc):
    return yaml.dump(doc, Dumper=_NoAliasDumper, sort_keys=False)

import config_store
import menu_sms
import messaging
import orders_store
from security import (
    BASIC_AUTH_PASS,
    BASIC_AUTH_USER,
    basic_auth_required,
    hours_text,
    is_e164,
    is_open,
    mask_phone,
    rate_limit,
    require_e164,
    safe_pick,
    safe_text,
)

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

PUBLIC_BASE_URL = (os.environ.get("PUBLIC_BASE_URL")
                   or os.environ.get("SWML_PROXY_URL_BASE", "")).rstrip("/")
AGENT_PHONE = os.environ.get("AGENT_PHONE", "").strip()
# AGENT_TRANSFER_URL defaults to our own /agent-handoff doc when AGENT_PHONE
# is set — that doc bridges to the human and texts them context. An operator
# can override AGENT_TRANSFER_URL to a fully external escalation doc.
_default_agent_url = ""
if (os.environ.get("PUBLIC_BASE_URL") or os.environ.get("SWML_PROXY_URL_BASE")) and AGENT_PHONE:
    _base = (os.environ.get("PUBLIC_BASE_URL")
             or os.environ.get("SWML_PROXY_URL_BASE", "")).rstrip("/")
    _auth_user = os.environ.get("SWML_BASIC_AUTH_USER", "signalwire")
    _auth_pass = os.environ.get("SWML_BASIC_AUTH_PASSWORD", "")
    if _auth_pass and "://" in _base:
        _scheme, _rest = _base.split("://", 1)
        _default_agent_url = f"{_scheme}://{_auth_user}:{_auth_pass}@{_rest}/agent-handoff"
    else:
        _default_agent_url = f"{_base}/agent-handoff"
AGENT_TRANSFER_URL = os.environ.get("AGENT_TRANSFER_URL", _default_agent_url)
SMS_FROM_NUMBER = os.environ.get("SMS_FROM_NUMBER", "").strip()
# Lifecycle cadence is read at request time from config_store so the admin
# panel can tweak it without a restart. Plain functions; call sites use
# prep_seconds() etc. instead of the old PREP_SECONDS module constants.

def prep_seconds():
    return config_store.get_setting_int(
        "lifecycle_prep_seconds",
        os.environ.get("LIFECYCLE_PREP_SECONDS", "30"))


def ready_seconds():
    return config_store.get_setting_int(
        "lifecycle_ready_seconds",
        os.environ.get("LIFECYCLE_READY_SECONDS", "120"))


def deliver_seconds():
    return config_store.get_setting_int(
        "lifecycle_deliver_seconds",
        os.environ.get("LIFECYCLE_DELIVER_SECONDS", "180"))


def _promo_text():
    """Body for the PROMO keyword. Lists every active promo code with
    a human-readable amount, e.g. 'PIZZA10 (10% off), FRIENDS5 ($5 off)'.
    Falls back to the legacy single-code template if no promos are set.
    """
    promos = config_store.get_promos(enabled_only=True)
    if not promos:
        legacy = config_store.get_setting(
            "promo_code", os.environ.get("PROMO_CODE", "PIZZA10"))
        template = config_store.get_template(
            "promo_text",
            "Your code: {promo_code} for 10% off any large pizza, valid 7 days.")
        return template.format(promo_code=legacy)

    parts = []
    for p in promos:
        amt = config_store.format_promo_amount(p)
        label = (p.get("label") or "").strip()
        parts.append(f"{p['code']} ({amt}{' — ' + label if label else ''})")
    listing = ", ".join(parts)

    template = config_store.get_template("promo_text", "")
    if "{promos}" in template:
        return template.format(promos=listing)
    # Backwards-compat: insert listing as the {promo_code} field if the
    # operator hasn't migrated their template.
    if "{promo_code}" in template:
        return template.format(promo_code=listing)
    return f"Active promos: {listing}. Add the code to your ORDER message to apply."


def _help_text():
    return config_store.get_template("help_text", "Reply MENU for options.")


def _stop_text():
    return config_store.get_template(
        "stop_text", "You've been unsubscribed. Reply START to opt back in.")


def _start_text():
    return config_store.get_template(
        "start_text", "Welcome back! Reply MENU.")


def _closed_text():
    template = config_store.get_template(
        "closed_text",
        "We're closed right now. {hours} Reply STATUS to check an existing order.")
    return template.format(hours=hours_text())


def _agent_fallback_dynamic():
    body = config_store.get_template(
        "agent_fallback",
        "A team member will follow up shortly. Reply CALL for the direct number, "
        "or just call us during open hours.")
    if AGENT_PHONE:
        body = body + f" (Agent: {AGENT_PHONE}.)"
    return body


# ---------------------------------------------------------------------------
# URL builders — embed Basic Auth so the executor authenticates back to us
# ---------------------------------------------------------------------------

def _api(path):
    if PUBLIC_BASE_URL:
        return f"{PUBLIC_BASE_URL}{path}"
    return path


def _auth_url(path):
    """Build a URL with embedded basic auth for the SWML executor's `request` calls.

    Internal /api routes require basic auth; embedding it in the URL is how
    the executor passes credentials when fetching.
    """
    if not PUBLIC_BASE_URL:
        return path
    if not BASIC_AUTH_PASS:
        return _api(path)
    if "://" in PUBLIC_BASE_URL:
        scheme, rest = PUBLIC_BASE_URL.split("://", 1)
        return f"{scheme}://{BASIC_AUTH_USER}:{BASIC_AUTH_PASS}@{rest}{path}"
    return _api(path)


# ---------------------------------------------------------------------------
# Static reply text
# ---------------------------------------------------------------------------

# Reply texts now live in config_store / DB-backed templates so they can be
# edited from the admin panel. The helper functions above (_help_text,
# _stop_text, etc.) read at request time. The names below are kept only as
# fallback tags for the SWAIG path that doesn't have access to a request
# context — they're never actually emitted because every reply runs through
# the helpers.
STOP_TEXT_FALLBACK = "You've been unsubscribed. Reply START to opt back in."


# ---------------------------------------------------------------------------
# Build the SWML document the executor runs on each inbound SMS
# ---------------------------------------------------------------------------

def _reply(body, media=None):
    """Hash-form reply block with the pinned from-number (and optional MMS media)."""
    block = {"body": safe_text(body, limit=1500), "from": SMS_FROM_NUMBER}
    if media:
        block["media"] = list(media)[:8]  # MMS limit
    return {"reply": block}


def _swml_document():
    menu_text = menu_sms.format_menu_reply()
    menu_media = menu_sms.menu_media_urls()

    sections = {
        "main": [
            # First, opt-out gate. Even before we look at the body content,
            # check whether this number is in the opt_outs table — if so,
            # the only message we send back is the START re-subscribe path.
            {"request": {
                "url": _auth_url("/api/precheck"),
                "method": "POST",
                "body": {"phone": "%{message.from}", "body": "%{message.body}"},
                "save_variables": True,
                "timeout": 3,
            }},
            {"switch": {
                "variable": "request_response.gate",
                "case": {
                    "opted_out_silent": [],  # send no reply
                    "opted_out_start_only": [{"execute": "do_start"}],
                    "open": [{"execute": "dispatch"}],
                },
                "default": [{"execute": "dispatch"}],
            }},
        ],

        "dispatch": [
            {"switch": {
                "variable": "message.body",
                "transform": "lowercase_trim",
                "case": {
                    "menu":   [{"execute": "do_menu"}],
                    "photos": [_reply("Here are our pizzas:", media=menu_media)],
                    "help":   [_reply(_help_text())],
                    "stop":   [{"execute": "do_stop"}],
                    "start":  [{"execute": "do_start"}],
                    "hours":  [_reply(hours_text())],
                    "promo":  [_reply(_promo_text())],
                    "call":   [{"execute": "do_call_back"}],
                    "again":  [{"execute": "do_again"}],
                    "status": [{"execute": "do_status"}],
                    "cancel": [{"execute": "do_cancel"}],
                    "agent":  [{"execute": "do_agent"}],
                },
                "default": [{"execute": "do_dispatch_prefix"}],
            }},
        ],

        # MENU command. Carriers (T-Mobile/AT&T/Verizon) drop or rate-limit
        # repeated identical MMS to the same destination. Send images on the
        # first menu request per phone in a 2h window, plain text afterward.
        # Customers can always force images with the PHOTOS keyword.
        "do_menu": [
            {"request": {
                "url": _auth_url("/api/menu-decision"),
                "method": "POST",
                "body": {"phone": "%{message.from}"},
                "save_variables": True,
                "timeout": 3,
            }},
            {"switch": {
                "variable": "request_response.with_media",
                "case": {
                    "true": [_reply(menu_text, media=menu_media)],
                },
                "default": [_reply(
                    menu_text + "\n(Reply PHOTOS to see pictures.)"
                )],
            }},
        ],

        # Anything not a bare keyword — could be ORDER ... or noise.
        "do_dispatch_prefix": [
            {"request": {
                "url": _auth_url("/api/parse"),
                "method": "POST",
                "body": {"body": "%{message.body}"},
                "save_variables": True,
                "timeout": 3,
            }},
            {"switch": {
                "variable": "request_response.kind",
                "case": {
                    "order": [{"execute": "do_place_order"}],
                },
                # Fallback: text-only menu (no MMS) so unknown-input doesn't
                # spam media to the carrier on every miss.
                "default": [_reply(
                    menu_text + "\n(Reply PHOTOS to see pictures.)"
                )],
            }},
        ],

        "do_place_order": [
            {"request": {
                "url": _auth_url("/api/orders"),
                "method": "POST",
                "body": {
                    "phone": "%{message.from}",
                    "raw":   "%{message.body}",
                },
                "save_variables": True,
                "timeout": 6,
            }},
            {"switch": {
                "variable": "request_result",
                "case": {
                    "success": [{"execute": "after_place"}],
                },
                "default": [_reply("Sorry, we couldn't place your order. Reply MENU to retry.")],
            }},
        ],

        "after_place": [
            {"switch": {
                "variable": "request_response.outcome",
                "case": {
                    "placed": [{"execute": "after_place_mode"}],
                    "duplicate": [_reply(
                        "Looks like you just sent that — Order #%{request_response.order_number} "
                        "is already in. Reply STATUS for an update."
                    )],
                    "closed":     [_reply("%{request_response.message}")],
                    "rate_limited": [_reply("Whoa, slow down — too many orders. Try again in a minute.")],
                    "unknown_item": [_reply("I didn't recognise %{request_response.unknown}. Reply MENU.")],
                    "delivery_needs_address": [_reply(
                        "Delivery needs an address. Try: ORDER 1+3 DELIVERY 123 Main St."
                    )],
                },
                "default": [_reply("Sorry, we couldn't place your order. Reply MENU to see what's available.")],
            }},
        ],

        # Branch the placed-order reply on fulfillment so customers see the
        # right wording (pickup vs delivery + address echo).
        "after_place_mode": [
            {"switch": {
                "variable": "request_response.promo_present",
                "case": {
                    "true": [{"execute": "after_place_with_promo"}],
                },
                "default": [{"execute": "after_place_no_promo"}],
            }},
        ],

        "after_place_no_promo": [
            {"switch": {
                "variable": "request_response.fulfillment",
                "case": {
                    "delivery": [_reply(
                        "Order #%{request_response.order_number} placed for delivery to "
                        "%{request_response.address}: %{request_response.summary} "
                        "($%{request_response.total}). ETA ~%{request_response.eta_minutes} min. "
                        "We'll text you when it's out for delivery. Reply STATUS or CANCEL."
                    )],
                },
                "default": [_reply(
                    "Order #%{request_response.order_number} placed for pickup: "
                    "%{request_response.summary} ($%{request_response.total}). "
                    "Ready in ~%{request_response.eta_minutes} min. "
                    "We'll text you when it's ready. Reply STATUS or CANCEL."
                )],
            }},
        ],

        "after_place_with_promo": [
            {"switch": {
                "variable": "request_response.fulfillment",
                "case": {
                    "delivery": [_reply(
                        "Order #%{request_response.order_number} placed for delivery to "
                        "%{request_response.address}: %{request_response.summary}. "
                        "Subtotal $%{request_response.subtotal}, code %{request_response.promo_code} "
                        "(-$%{request_response.discount}). Total $%{request_response.total}. "
                        "ETA ~%{request_response.eta_minutes} min. "
                        "We'll text you when it's out for delivery. Reply STATUS or CANCEL."
                    )],
                },
                "default": [_reply(
                    "Order #%{request_response.order_number} placed for pickup: "
                    "%{request_response.summary}. "
                    "Subtotal $%{request_response.subtotal}, code %{request_response.promo_code} "
                    "(-$%{request_response.discount}). Total $%{request_response.total}. "
                    "Ready in ~%{request_response.eta_minutes} min. "
                    "We'll text you when it's ready. Reply STATUS or CANCEL."
                )],
            }},
        ],

        "do_status": [
            {"request": {
                "url": _auth_url("/api/orders/latest"),
                "method": "POST",
                "body": {"phone": "%{message.from}"},
                "save_variables": True,
                "timeout": 3,
            }},
            {"switch": {
                "variable": "request_response.found",
                "case": {
                    "true": [_reply(
                        "Order #%{request_response.order_number}: %{request_response.status_human}. "
                        "%{request_response.eta_text} Total $%{request_response.total}."
                    )],
                },
                "default": [_reply(
                    "No orders found for this number. Reply MENU to start one."
                )],
            }},
        ],

        "do_cancel": [
            {"request": {
                "url": _auth_url("/api/orders/cancel"),
                "method": "POST",
                "body": {"phone": "%{message.from}"},
                "save_variables": True,
                "timeout": 3,
            }},
            {"switch": {
                "variable": "request_response.cancelled",
                "case": {
                    "true": [_reply("Order #%{request_response.order_number} cancelled.")],
                },
                "default": [_reply(
                    "Nothing to cancel. Your latest order was already %{request_response.status}."
                )],
            }},
        ],

        "do_again": [
            {"request": {
                "url": _auth_url("/api/orders/again"),
                "method": "POST",
                "body": {"phone": "%{message.from}"},
                "save_variables": True,
                "timeout": 6,
            }},
            {"switch": {
                "variable": "request_response.outcome",
                "case": {
                    "placed": [_reply(
                        "Re-ordered: %{request_response.summary}. "
                        "Order #%{request_response.order_number}, ready in ~%{request_response.eta_minutes} min."
                    )],
                    "no_history": [_reply("No previous order on file. Reply MENU to start.")],
                    "active": [_reply(
                        "You already have order #%{request_response.order_number} active "
                        "(%{request_response.status}). Reply STATUS or CANCEL."
                    )],
                    "closed": [_reply("%{request_response.message}")],
                },
                "default": [_reply("Couldn't re-order. Reply MENU.")],
            }},
        ],

        "do_stop": [
            {"request": {
                "url": _auth_url("/api/optout"),
                "method": "POST",
                "body": {"phone": "%{message.from}", "reason": "STOP"},
                "save_variables": True,
                "timeout": 3,
            }},
            _reply(_stop_text()),
        ],

        "do_start": [
            {"request": {
                "url": _auth_url("/api/optin"),
                "method": "POST",
                "body": {"phone": "%{message.from}"},
                "save_variables": True,
                "timeout": 3,
            }},
            _reply(_start_text()),
        ],

        # Click-to-call: customer texts CALL → we originate an outbound voice
        # call back to their phone, voice-agent answers when they pick up.
        "do_call_back": [
            {"request": {
                "url": _auth_url("/api/place-call"),
                "method": "POST",
                "body": {"phone": "%{message.from}"},
                "save_variables": True,
                "timeout": 8,
            }},
            {"switch": {
                "variable": "request_response.outcome",
                "case": {
                    "queued": [_reply(
                        "Calling you back at %{request_response.to} now — pick up "
                        "to talk to our pizza assistant. (Or call %{request_response.from} directly.)"
                    )],
                    "opted_out": [_reply(_stop_text())],
                    "invalid_phone": [_reply(
                        "Couldn't read your number. Try CALL again, or dial %{request_response.from}."
                    )],
                    "rate_limited": [_reply(
                        "Too many call requests in the last minute. Try again shortly."
                    )],
                },
                "default": [_reply(_call_text())],
            }},
        ],

        "do_agent": (
            [{"transfer": {"dest": AGENT_TRANSFER_URL,
                           "method": "POST",
                           "params": {"phone": "%{message.from}"}}}]
            if AGENT_TRANSFER_URL
            else [_reply(_agent_fallback_text())]
        ),
    }

    return {"version": "1.0.0", "sections": sections}


def _agent_fallback_text():
    """Now reads from the editable agent_fallback template."""
    return _agent_fallback_dynamic()


def _call_text():
    """Reply text for CALL — point at the inbound DID and a human number if set."""
    parts = []
    if SMS_FROM_NUMBER:
        parts.append(f"Call us at {SMS_FROM_NUMBER}.")
    if AGENT_PHONE:
        parts.append(f"For a human, ring {AGENT_PHONE}.")
    if not parts:
        parts.append("Call number not configured.")
    parts.append(hours_text())
    return " ".join(parts)


# ---------------------------------------------------------------------------
# Body parsing
# ---------------------------------------------------------------------------

# Anything starting with ORDER (case-insensitive) → "order" intent.
_ORDER_RE = re.compile(r"^\s*order\b[\s:]*([^\n]*)$", re.IGNORECASE)
_DELIVERY_RE = re.compile(
    r"\b(?:delivery|deliver|deliv)\b\s*(.*)?$", re.IGNORECASE)
_PICKUP_RE = re.compile(
    r"\b(?:pickup|pick\s*up|carryout|carry\s*out|takeout|take\s*out|to\s*go)\b",
    re.IGNORECASE)


def _parse_body(body):
    if not body:
        return {"kind": "unknown"}
    body = safe_text(body, limit=400)
    m = _ORDER_RE.match(body)
    if m:
        rest = m.group(1).strip()
        return {"kind": "order", "rest": rest}
    return {"kind": "unknown"}


def parse_fulfillment(rest):
    """Pull a fulfillment qualifier (DELIVERY <addr> | PICKUP) out of the order tail.

    Returns (fulfillment, address, items_text):
      - fulfillment ∈ {"carryout", "delivery"} (default carryout)
      - address: free-text address when fulfillment="delivery", else None
      - items_text: the part of `rest` left over for parse_picks
    """
    if not rest:
        return ("carryout", None, "")
    rest = rest.strip()

    m = _DELIVERY_RE.search(rest)
    if m:
        items_text = rest[:m.start()].strip().rstrip(",+ ").strip()
        addr = (m.group(1) or "").strip().strip(",")
        # Trim length — addresses for SMS demo cap at ~120 chars
        addr = (addr or None)
        if addr:
            addr = safe_text(addr, limit=120) or None
        return ("delivery", addr, items_text)

    m = _PICKUP_RE.search(rest)
    if m:
        items_text = (rest[:m.start()] + " " + rest[m.end():]).strip()
        items_text = items_text.rstrip(",+ ").strip()
        return ("carryout", None, items_text)

    return ("carryout", None, rest)


# ---------------------------------------------------------------------------
# Outbound notification helper (called by lifecycle ticker in app.py)
# ---------------------------------------------------------------------------

def notify_status_change(order):
    """Text the customer when their order advances to a new state.

    Wording adapts to fulfillment mode:
      - carryout: "ready for pickup", "thanks for picking up"
      - delivery: "out for delivery", "delivered to your address"
    """
    phone = require_e164(order.get("phone"))
    if not phone:
        return
    state = order.get("status")
    n = order.get("order_number")
    is_delivery = (order.get("fulfillment") == "delivery")
    addr = order.get("address") or ""
    addr_tail = f" to {addr}" if (is_delivery and addr) else ""
    if is_delivery:
        msg_for = {
            "preparing": f"Order #{n}: being prepared.",
            "ready":     f"Order #{n}: out for delivery{addr_tail}.",
            "delivered": f"Order #{n}: delivered{addr_tail}. Thanks for ordering from Gino's. Reply AGAIN to repeat.",
            "cancelled": f"Order #{n}: cancelled. Reply MENU to start a new one.",
        }
    else:
        msg_for = {
            "preparing": f"Order #{n}: being prepared.",
            "ready":     f"Order #{n}: ready for pickup. See you soon.",
            "delivered": f"Order #{n}: picked up. Thanks for ordering from Gino's. Reply AGAIN to repeat.",
            "cancelled": f"Order #{n}: cancelled. Reply MENU to start a new one.",
        }
    body = msg_for.get(state)
    if not body:
        return
    log.info("notify_status_change to=%s state=%s order=%s mode=%s",
             mask_phone(phone), state, n,
             "delivery" if is_delivery else "carryout")
    return messaging.send_sms(phone, body)


# ---------------------------------------------------------------------------
# FastAPI route registration
# ---------------------------------------------------------------------------

def register_routes(fastapi_app):
    orders_store.init()

    # ---- SWML document ---------------------------------------------------

    @fastapi_app.post("/swml-message", dependencies=[Depends(basic_auth_required)])
    @fastapi_app.get("/swml-message", dependencies=[Depends(basic_auth_required)])
    async def swml_message(request: Request):
        try:
            await request.body()
        except Exception:
            pass
        doc = _swml_document()
        return Response(content=_swml_dump(doc),
                        media_type="application/x-yaml")

    # ---- Internal /api routes (auth required) ----------------------------

    # Per-phone "when did we last send the MMS menu" cache. In-memory
    # because the demo is single-process; for multi-worker production this
    # would move to a small `customer_meta` table.
    _last_mms_menu_at = {}
    _MMS_COOLDOWN_S = int(os.environ.get("MENU_MMS_COOLDOWN_S", "7200"))  # 2h
    import time as _time

    @fastapi_app.post("/api/menu-decision", dependencies=[Depends(basic_auth_required)])
    async def menu_decision(body: dict):
        """Decide whether the next MENU reply to this phone includes MMS images.

        Carriers filter repeated identical MMS to the same destination.
        We send images on first request per phone in a cooldown window,
        plain text afterward. PHOTOS keyword bypasses this gate.
        """
        phone = require_e164((body or {}).get("phone", ""))
        if not phone:
            return {"with_media": "false"}
        now = int(_time.time())
        last = _last_mms_menu_at.get(phone, 0)
        if now - last >= _MMS_COOLDOWN_S:
            _last_mms_menu_at[phone] = now
            log.info("menu-with-media phone=%s (first in window)", mask_phone(phone))
            return {"with_media": "true"}
        log.info("menu-text-only phone=%s (last_mms=%ds ago)",
                 mask_phone(phone), now - last)
        return {"with_media": "false"}

    @fastapi_app.post("/api/precheck", dependencies=[Depends(basic_auth_required)])
    async def precheck(body: dict):
        """First-touch gate: opt-out check + open-hours.

        Returns one of: opted_out_silent, opted_out_start_only, open.
        """
        phone = require_e164((body or {}).get("phone", ""))
        text = (body or {}).get("body", "") or ""
        is_start = bool(re.match(r"^\s*start\b", text, re.IGNORECASE))
        if phone and orders_store.is_opted_out(phone):
            return {"gate": "opted_out_start_only" if is_start else "opted_out_silent"}
        return {"gate": "open"}

    @fastapi_app.post("/api/parse", dependencies=[Depends(basic_auth_required)])
    async def parse(body: dict):
        return _parse_body((body or {}).get("body", ""))

    async def create_order_inproc(phone, raw, channel="sms"):
        """Shared order-placement core. Both /api/orders (HTTP) and the
        fax-received webhook call this. Returns the same dict shape the
        HTTP endpoint returns; never raises on bad input.
        """
        phone = require_e164(phone or "")
        raw = safe_pick(raw or "")

        if not phone:
            return {"outcome": "invalid_phone"}
        if not raw:
            return {"outcome": "unknown_item", "unknown": "(empty)"}
        if not rate_limit(phone, capacity=10, refill_per_minute=10):
            log.warning("rate_limited phone=%s", mask_phone(phone))
            return {"outcome": "rate_limited"}
        if not is_open():
            return {"outcome": "closed", "message": _closed_text()}
        return await _place_validated_order(phone, raw, channel=channel)

    @fastapi_app.post("/api/orders", dependencies=[Depends(basic_auth_required)])
    async def create_order(body: dict):
        result = await create_order_inproc(
            phone=(body or {}).get("phone", ""),
            raw=(body or {}).get("raw", ""),
        )
        # Preserve HTTP semantics: validation errors get a 400.
        if isinstance(result, dict) and result.get("outcome") in (
                "invalid_phone", "unknown_item") and result.get("unknown") == "(empty)":
            return JSONResponse(result, status_code=400)
        if isinstance(result, dict) and result.get("outcome") == "invalid_phone":
            return JSONResponse(result, status_code=400)
        return result

    async def _place_validated_order(phone, raw, channel="sms"):

        # Parse out the part after "ORDER " (or accept the whole thing if no prefix)
        parsed = _parse_body(raw)
        rest = parsed.get("rest") if parsed.get("kind") == "order" else raw

        # Pull DELIVERY / PICKUP qualifier (and address for delivery) out
        # of the tail before parsing items.
        fulfillment, address, items_text = parse_fulfillment(rest)
        if fulfillment == "delivery" and not address:
            return {
                "outcome": "delivery_needs_address",
                "fulfillment": "delivery",
            }

        picks, unknown = menu_sms.parse_picks(items_text or rest)
        if not picks:
            log.info("create_order phone=%s unknown=%r raw=%r",
                     mask_phone(phone), unknown, safe_text(raw, 80))
            return {"outcome": "unknown_item", "unknown": ", ".join(unknown)[:80]}

        order_number = random.randint(100, 999)
        summary = menu_sms.order_summary(picks)
        subtotal = menu_sms.order_total(picks)
        items = menu_sms.items_for_order(picks)

        # Apply a promo code if one is mentioned in the order text and active.
        promo = config_store.detect_promo_in_text(raw)
        discount, total = config_store.apply_promo(subtotal, promo)
        # Idempotency considers fulfillment+address so different modes don't
        # collapse onto each other.
        idem_seed = (items_text or rest).strip().lower()
        idem = f"{channel}:{fulfillment}:{idem_seed}:{address or ''}"
        # Schedule the first lifecycle advance (placed → preparing).
        import time as _t
        next_advance = int(_t.time()) + prep_seconds()

        row = orders_store.record_order(
            order_number=order_number, phone=phone, items=items, total=total,
            channel=channel, idempotency_key=idem, next_advance_at=next_advance,
            fulfillment=fulfillment, address=address,
        )
        if row.get("_idempotent_replay"):
            log.info("dup-suppressed phone=%s order=%s",
                     mask_phone(phone), row.get("order_number"))
            return {
                "outcome": "duplicate",
                "order_number": row["order_number"],
            }

        log.info("order_placed phone=%s order=%s mode=%s items=%d total=%.2f",
                 mask_phone(phone), order_number, fulfillment, len(items), total)
        eta = (prep_seconds() + ready_seconds()) // 60 or 1
        if fulfillment == "delivery":
            eta += 5  # rough delivery overhead window
        return {
            "outcome": "placed",
            "order_number": order_number,
            "summary": summary,
            "subtotal": f"{subtotal:.2f}",
            "total": f"{total:.2f}",
            "discount": f"{discount:.2f}",
            "promo_code": promo["code"] if promo else "",
            "promo_amount": config_store.format_promo_amount(promo) if promo else "",
            "promo_present": "true" if promo else "false",
            "eta_minutes": eta,
            "fulfillment": fulfillment,
            "address": address or "",
        }

    @fastapi_app.post("/api/orders/latest", dependencies=[Depends(basic_auth_required)])
    async def latest(body: dict):
        phone = require_e164((body or {}).get("phone", ""))
        if not phone:
            return {"found": "false"}
        row = orders_store.latest_for_phone(phone)
        if not row:
            return {"found": "false"}
        # Friendly status + ETA narration. "ready" wording differs by mode.
        is_delivery = (row.get("fulfillment") == "delivery")
        humanize = {
            "placed":     "received, queueing for the oven",
            "preparing":  "being made now",
            "ready":      "out for delivery" if is_delivery else "ready for pickup",
            "delivered":  "delivered" if is_delivery else "picked up",
            "cancelled":  "cancelled",
        }
        status_h = humanize.get(row["status"], row["status"])
        eta_text = ""
        if row["status"] in ("placed", "preparing") and row.get("next_advance_at"):
            import time as _t
            mins = max(0, (row["next_advance_at"] - int(_t.time())) // 60)
            eta_text = f"~{mins} min to next update."
        return {
            "found": "true",
            "order_number": row["order_number"],
            "status": row["status"],
            "status_human": status_h,
            "eta_text": eta_text,
            "channel": row["channel"],
            "total": f"{row['total']:.2f}",
        }

    @fastapi_app.post("/api/orders/cancel", dependencies=[Depends(basic_auth_required)])
    async def cancel(body: dict):
        phone = require_e164((body or {}).get("phone", ""))
        if not phone:
            return {"cancelled": "false", "status": "none"}
        latest_row = orders_store.latest_for_phone(phone)
        if not latest_row:
            return {"cancelled": "false", "status": "none"}
        cancelled = orders_store.cancel_latest_for_phone(phone)
        if not cancelled:
            return {"cancelled": "false", "status": latest_row["status"]}
        log.info("order_cancelled phone=%s order=%s",
                 mask_phone(phone), cancelled["order_number"])
        return {
            "cancelled": "true",
            "order_number": cancelled["order_number"],
            "status": cancelled["status"],
        }

    @fastapi_app.post("/api/orders/again", dependencies=[Depends(basic_auth_required)])
    async def again(body: dict):
        phone = require_e164((body or {}).get("phone", ""))
        if not phone:
            return {"outcome": "no_history"}
        active = orders_store.latest_active_for_phone(phone)
        if active:
            return {
                "outcome": "active",
                "order_number": active["order_number"],
                "status": active["status"],
            }
        last = orders_store.latest_for_phone(phone)
        if not last:
            return {"outcome": "no_history"}
        if not is_open():
            return {"outcome": "closed",
                    "message": _closed_text()}
        # Re-place the same items as a fresh order.
        import json as _j
        items = _j.loads(last.get("items_json") or "[]")
        if not items:
            return {"outcome": "no_history"}
        total = sum((it.get("price") or 0) * (it.get("qty") or 1) for it in items)
        order_number = random.randint(100, 999)
        import time as _t
        next_advance = int(_t.time()) + prep_seconds()
        idem = f"sms-again:{order_number}"
        prior_mode = (last.get("fulfillment") or "carryout").lower()
        prior_addr = last.get("address") if prior_mode == "delivery" else None
        row = orders_store.record_order(
            order_number=order_number, phone=phone, items=items, total=total,
            channel="sms", idempotency_key=idem, next_advance_at=next_advance,
            fulfillment=prior_mode, address=prior_addr,
        )
        log.info("order_again phone=%s order=%s mode=%s",
                 mask_phone(phone), row["order_number"], prior_mode)
        eta = (prep_seconds() + ready_seconds()) // 60 or 1
        if prior_mode == "delivery":
            eta += 5
        return {
            "outcome": "placed",
            "order_number": row["order_number"],
            "summary": ", ".join(it.get("name", "?") for it in items)[:120],
            "total": f"{total:.2f}",
            "eta_minutes": eta,
            "fulfillment": prior_mode,
            "address": prior_addr or "",
        }

    @fastapi_app.post("/api/optout", dependencies=[Depends(basic_auth_required)])
    async def optout(body: dict):
        phone = require_e164((body or {}).get("phone", ""))
        if phone:
            orders_store.opt_out(phone, reason=safe_text(
                (body or {}).get("reason", "STOP"), 32))
            log.info("opt_out phone=%s", mask_phone(phone))
        return {"ok": True}

    @fastapi_app.post("/api/optin", dependencies=[Depends(basic_auth_required)])
    async def optin(body: dict):
        phone = require_e164((body or {}).get("phone", ""))
        if phone:
            orders_store.opt_in(phone)
            log.info("opt_in phone=%s", mask_phone(phone))
        return {"ok": True}

    # ---- Click-to-call -------------------------------------------------

    @fastapi_app.post("/api/place-call", dependencies=[Depends(basic_auth_required)])
    async def place_call(body: dict):
        """Originate an outbound voice call back to the SMS sender.

        Triggered by the CALL keyword's do_call_back section. The voice
        call answers into the existing voice agent (/swml on this same
        container).
        """
        phone = require_e164((body or {}).get("phone", ""))
        if not phone:
            return {"outcome": "invalid_phone", "from": SMS_FROM_NUMBER}
        if orders_store.is_opted_out(phone):
            return {"outcome": "opted_out"}
        if not rate_limit(phone, capacity=3, refill_per_minute=3):
            log.warning("call-rate_limited phone=%s", mask_phone(phone))
            return {"outcome": "rate_limited"}

        result = messaging.place_outbound_call(phone)
        if result.get("error") or result.get("dry_run"):
            log.warning("place_outbound_call error phone=%s result=%s",
                        mask_phone(phone), result)
            return {"outcome": "error", "from": SMS_FROM_NUMBER,
                    "detail": (result.get("error") or "dry_run")}
        if result.get("opted_out"):
            return {"outcome": "opted_out"}
        log.info("call-back_queued to=%s sid=%s",
                 mask_phone(phone), result.get("id"))
        return {
            "outcome": "queued",
            "from": SMS_FROM_NUMBER,
            "to": phone,
            "call_id": result.get("id"),
        }

    @fastapi_app.post("/call-status", dependencies=[Depends(basic_auth_required)])
    async def call_status(request: Request):
        """Receives call-state callbacks for outbound voice calls we placed."""
        try:
            body = await request.json()
        except Exception:
            try:
                body = dict((await request.form()).items())
            except Exception:
                body = {}
        # Relay events come as {"params": {...}, "event_type": "calling.call.state"}
        params = body.get("params") if isinstance(body, dict) else None
        if isinstance(params, dict):
            cid = params.get("call_id")
            state = params.get("call_state")
            to = mask_phone((params.get("device") or {}).get("params", {}).get("to_number")
                            or params.get("to") or "")
            log.info("call_status cid=%s state=%s to=%s reason=%s",
                     cid, state, to, params.get("end_reason"))
        else:
            log.info("call_status raw=%s", str(body)[:300])
        return Response(status_code=204)

    # ---- Voice entry with answering-machine detection --------------------
    #
    # Outbound CALL flow (CALL keyword → /api/place-call) targets this URL
    # rather than /swml directly. The doc here:
    #   1. answers the call
    #   2. runs detect_machine (AMD + fax detection)
    #   3. on HUMAN / NOTSURE / unknown: transfers to /swml (AI voice agent)
    #   4. on MACHINE / READY: plays a brief voicemail TTS and hangs up
    #
    # All AMD knobs and the voicemail body are admin-editable in the panel.

    def _agent_swml_url():
        base = (os.environ.get("SWML_PROXY_URL_BASE")
                or os.environ.get("PUBLIC_BASE_URL", "")).strip().rstrip("/")
        if not base:
            return None
        u = os.environ.get("SWML_BASIC_AUTH_USER", "signalwire")
        p = os.environ.get("SWML_BASIC_AUTH_PASSWORD", "")
        if p and "://" in base:
            scheme, rest = base.split("://", 1)
            return f"{scheme}://{u}:{p}@{rest}/swml"
        return f"{base}/swml"

    def _amd_float(key, default):
        try:
            return float(config_store.get_setting(key, default))
        except (TypeError, ValueError):
            return float(default)

    @fastapi_app.get("/voice-entry", dependencies=[Depends(basic_auth_required)])
    @fastapi_app.post("/voice-entry", dependencies=[Depends(basic_auth_required)])
    async def voice_entry(request: Request):
        try:
            await request.body()
        except Exception:
            pass
        voicemail = (config_store.get_template("voicemail_text")
                     or "Hi, this is Gino's Pizza calling you back about your order. "
                        "Please reply to our text or call us back during open hours. "
                        "Thanks!")
        agent_url = _agent_swml_url()

        # detect_result values are lowercase: human | machine | fax | unknown
        # https://signalwire.com/docs/swml/reference/detect-machine.md
        machine_branch = [
            {"play": {"urls": ["silence:0.5", f"say:{voicemail}"]}},
            "hangup",
        ]
        # Fax branch: the called number answered with a CED/CNG fax tone.
        # Build a send_fax verb pointing at our /menu.pdf endpoint so the
        # caller's fax machine receives a pretty current menu print-out.
        fax_doc_url = messaging._with_basic_auth("/menu.pdf")
        fax_status_url = messaging._with_basic_auth("/fax-status")
        fax_branch = []
        if fax_doc_url:
            send_fax = {
                "document": fax_doc_url,
                "header_info": "Gino's Pizza Menu",
            }
            if fax_status_url:
                send_fax["status_url"] = fax_status_url
            fax_branch.append({"send_fax": send_fax})
        fax_branch.append("hangup")
        if agent_url:
            human_branch = [{"transfer": {"dest": agent_url}}]
        else:
            human_branch = [
                {"play": {"urls": ["say:Connecting you to Gino's Pizza now."]}},
                "hangup",
            ]

        # The Relay runtime rejects most timing-knob values with
        # "invalid value" warnings even when the schema declares them OK.
        # Stick with platform defaults; only opt into a status_url for
        # async event logging.
        amd_params = {}
        if PUBLIC_BASE_URL:
            amd_params["status_url"] = messaging._with_basic_auth("/amd-status")

        sections = {"main": [
            "answer",
            {"detect_machine": amd_params},
            {"switch": {
                "variable": "detect_result",
                "case": {
                    # The runtime emits uppercase (MACHINE/FAX) per
                    # observed `calling.call.detect` events; the public
                    # docs claim lowercase. Cover both to be safe.
                    "MACHINE": machine_branch,
                    "machine": machine_branch,
                    "FAX": fax_branch,
                    "fax": fax_branch,
                },
                "default": human_branch,
            }},
        ]}
        log.info("voice-entry served (agent_url_set=%s)", bool(agent_url))
        return Response(content=_swml_dump({"version": "1.0.0", "sections": sections}),
                        media_type="application/x-yaml")

    # ---- Fax delivery: pretty PDF of the live menu --------------------
    #
    # Fetched by SignalWire's send_fax verb when /voice-entry routes a fax
    # answer to the fax_branch. Generated on demand from config_store so
    # admin edits propagate to the next outbound fax.

    @fastapi_app.get("/menu.pdf", dependencies=[Depends(basic_auth_required)])
    async def menu_pdf():
        # The fax-bound menu is also a fillable order form: customer
        # checks pizzas, writes qty/phone/promo/address, faxes it back.
        import fax_form as _ff
        body = _ff.render_pdf()
        log.info("menu.pdf (order form) served (%d bytes)", len(body))
        return Response(content=body, media_type="application/pdf",
                        headers={"Content-Disposition": "inline; filename=ginos-order-form.pdf"})

    # ---- Inbound fax: receive an order form, OCR it, place the order ---

    @fastapi_app.get("/inbound-fax", dependencies=[Depends(basic_auth_required)])
    @fastapi_app.post("/inbound-fax", dependencies=[Depends(basic_auth_required)])
    async def inbound_fax(request: Request):
        """SWML returned when a fax call comes in. Configure this URL on
        the SignalWire phone number's voice/fax webhook.
        """
        try:
            await request.body()
        except Exception:
            pass
        cb = messaging._with_basic_auth("/fax-received") if PUBLIC_BASE_URL else None
        recv = {}
        if cb:
            recv["status_url"] = cb
        sections = {"main": [
            "answer",
            {"receive_fax": recv},
            "hangup",
        ]}
        return Response(content=_swml_dump({"version": "1.0.0", "sections": sections}),
                        media_type="application/x-yaml")

    @fastapi_app.post("/fax-received", dependencies=[Depends(basic_auth_required)])
    async def fax_received(request: Request):
        """receive_fax status webhook. Payload includes the URL of the
        captured fax media; we download, OCR, place the order, then
        originate an outbound confirmation fax."""
        try:
            body = await request.json()
        except Exception:
            try:
                body = dict((await request.form()).items())
            except Exception:
                body = {}
        params = body.get("params") if isinstance(body, dict) else {}
        params = params if isinstance(params, dict) else {}
        # Common param shapes: media_url, document_url, document
        media_url = (params.get("media_url") or params.get("document_url")
                     or params.get("document") or params.get("url"))
        log.info("fax-received params=%s media=%s",
                 list(params.keys()) if isinstance(params, dict) else type(params),
                 media_url)
        if not media_url:
            return Response(status_code=204)

        try:
            import fax_ocr as _ocr
            media_bytes = _ocr.fetch_media(
                media_url,
                auth=(BASIC_AUTH_USER, BASIC_AUTH_PASS) if BASIC_AUTH_PASS else None,
            )
            parsed = _ocr.parse_media(media_bytes)
            order_text = _ocr.order_text_for_sms_pipeline(parsed)
        except Exception as e:
            log.exception("fax OCR failed: %s", e)
            return Response(status_code=204)

        if not order_text or not parsed.get("phone"):
            log.info("fax order incomplete: text=%r phone=%r",
                     order_text[:80], parsed.get("phone"))
            return Response(status_code=204)

        log.info("fax-parsed: phone=%s order=%r",
                 mask_phone(parsed["phone"]), order_text)

        # Reuse the same /api/orders code path the SMS pipeline uses.
        # We call the function directly rather than HTTP-looping back so
        # we keep the auth context.
        result = await create_order_inproc(
            phone=parsed["phone"], raw=order_text, channel="fax")
        log.info("fax-placed result=%s", str(result)[:200])

        # If it was placed, originate an outbound fax with confirmation.
        if isinstance(result, dict) and result.get("outcome") == "placed":
            order_number = result.get("order_number")
            messaging.originate_fax_call(
                to=parsed["phone"],
                fax_swml_path=f"/fax-send/{order_number}",
            )
        return Response(status_code=204)

    @fastapi_app.get("/fax-send/{order_number}",
                     dependencies=[Depends(basic_auth_required)])
    @fastapi_app.post("/fax-send/{order_number}",
                      dependencies=[Depends(basic_auth_required)])
    async def fax_send_swml(order_number: int):
        """SWML executed on the outbound fax call: answer + send_fax of
        the confirmation PDF for `order_number`, then hangup.
        """
        doc_url = messaging._with_basic_auth(
            f"/confirmation.pdf?order={int(order_number)}")
        status_url = messaging._with_basic_auth("/fax-status")
        send_fax = {"document": doc_url, "header_info": "Gino's Pizza Order Confirmation"}
        if status_url:
            send_fax["status_url"] = status_url
        sections = {"main": [
            "answer",
            {"send_fax": send_fax},
            "hangup",
        ]}
        return Response(content=_swml_dump({"version": "1.0.0", "sections": sections}),
                        media_type="application/x-yaml")

    @fastapi_app.get("/confirmation.pdf",
                     dependencies=[Depends(basic_auth_required)])
    async def confirmation_pdf(order: int):
        row = orders_store.by_order_number(int(order))
        if not row:
            return Response(status_code=404)
        # Reshape the DB row into the dict render_confirmation_pdf expects.
        order_dict = {
            "order_number": row.get("order_number"),
            "summary": row.get("items_summary") or row.get("summary") or "",
            "subtotal": f"{float(row.get('total', 0)):.2f}",
            "total": f"{float(row.get('total', 0)):.2f}",
            "discount": "0.00",
            "promo_code": "",
            "fulfillment": row.get("fulfillment") or "pickup",
            "address": row.get("address") or "",
            "eta_minutes": "20",
        }
        import menu_pdf as _pdf
        body = _pdf.render_confirmation_pdf(order_dict)
        return Response(content=body, media_type="application/pdf")

    @fastapi_app.post("/fax-status", dependencies=[Depends(basic_auth_required)])
    async def fax_status(request: Request):
        try:
            body = await request.json()
        except Exception:
            try:
                body = dict((await request.form()).items())
            except Exception:
                body = {}
        log.info("fax-status payload=%s", str(body)[:400])
        return Response(status_code=204)

    @fastapi_app.post("/amd-status", dependencies=[Depends(basic_auth_required)])
    async def amd_status(request: Request):
        """Async detect_machine event sink (when status_url is set)."""
        try:
            body = await request.json()
        except Exception:
            try:
                body = dict((await request.form()).items())
            except Exception:
                body = {}
        log.info("amd-status payload=%s", str(body)[:400])
        return Response(status_code=204)

    # ---- AGENT escalation handoff ----------------------------------------

    @fastapi_app.post("/agent-handoff", dependencies=[Depends(basic_auth_required)])
    @fastapi_app.get("/agent-handoff", dependencies=[Depends(basic_auth_required)])
    async def agent_handoff(request: Request):
        """SWML returned for the `transfer` target on the AGENT keyword.

        If AGENT_PHONE is set, the handoff doc texts the caller's number
        to the agent so they have context, then sends a short reply back
        to the customer. If AGENT_PHONE is not set, the doc replies with
        a canned escalation message.
        """
        # Pull the caller's phone from the transferred params (SignalWire posts
        # them in the request body when executing `transfer` with params).
        try:
            body = await request.json()
        except Exception:
            body = {}
        caller = require_e164((body.get("params") or {}).get("phone")
                              or body.get("phone") or "") or "(unknown)"

        sections = {"main": []}
        if AGENT_PHONE:
            sections["main"].append({"reply": {
                "body": f"A team member at {AGENT_PHONE} has been notified and will reach out.",
                "from": SMS_FROM_NUMBER,
            }})
            # Outbound page to the human agent
            sections["main"].append({"send": {
                "to_number": AGENT_PHONE,
                "from_number": SMS_FROM_NUMBER,
                "body": f"Customer escalation: caller {mask_phone(caller)} needs help.",
            }})
        else:
            sections["main"].append({"reply": {
                "body": _agent_fallback_text(),
                "from": SMS_FROM_NUMBER,
            }})
        doc = {"version": "1.0.0", "sections": sections}
        return Response(content=_swml_dump(doc),
                        media_type="application/x-yaml")

    # ---- Outbound delivery-receipt sink ----------------------------------

    @fastapi_app.post("/sms-status", dependencies=[Depends(basic_auth_required)])
    async def sms_status(request: Request):
        """Receives delivery-receipt callbacks for outbound SMS we've sent.

        Relay messaging posts JSON (id, from, to, status, error_code, ...).
        Form-encoded fallback exists in case some callers still send LaML-
        style payloads.
        """
        try:
            payload = await request.json()
        except Exception:
            try:
                payload = dict((await request.form()).items())
            except Exception:
                payload = {}
        # Relay-style: id, from, to, status, error_code, error_message
        # LaML-style:  MessageSid, MessageStatus, To, From, ErrorCode
        sid = payload.get("id") or payload.get("MessageSid", "?")
        st  = payload.get("status") or payload.get("MessageStatus", "?")
        to  = mask_phone(payload.get("to") or payload.get("To", ""))
        err = (payload.get("error_code") or payload.get("error_message")
               or payload.get("ErrorCode") or payload.get("ErrorMessage"))
        log.info("sms_status sid=%s status=%s to=%s err=%s", sid, st, to, err)
        return Response(status_code=204)
