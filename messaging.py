"""Outbound SMS/MMS + voice origination via SignalWire's Relay/SWML REST API.

All endpoints used here are the SWML-native (Relay) flavour:
  - Outbound messages: POST /api/messaging/messages       (JSON; from/to/body/media/status_callback)
  - Outbound calls:    POST /api/calling/calls             (JSON; command=dial)

We deliberately do NOT touch /api/laml/2010-04-01/...  (the cXML compat
surface). The whole demo is SWML end-to-end: inbound webhooks return SWML
docs, outbound is via the Relay messaging/calling APIs.

Used by the lifecycle ticker to text customers as their orders advance,
and by the click-to-call flow. Respects the opt_outs table so customers
who have texted STOP get nothing.
"""

import logging
import os

import requests

import orders_store

log = logging.getLogger(__name__)

SPACE = (os.environ.get("SIGNALWIRE_SPACE_NAME", "")).strip()
PROJECT_ID = (os.environ.get("SIGNALWIRE_PROJECT_ID", "")).strip()
TOKEN = (os.environ.get("SIGNALWIRE_TOKEN", "")).strip()
FROM_NUMBER = (os.environ.get("SMS_FROM_NUMBER", "")).strip()
PUBLIC_BASE_URL = (os.environ.get("SWML_PROXY_URL_BASE")
                   or os.environ.get("PUBLIC_BASE_URL", "")).strip().rstrip("/")
BASIC_AUTH_USER = os.environ.get("SWML_BASIC_AUTH_USER", "signalwire")
BASIC_AUTH_PASS = os.environ.get("SWML_BASIC_AUTH_PASSWORD", "")


def _voice_answer_url():
    """URL the originated voice call fetches when the customer answers.

    Points at /voice-entry, which runs detect_machine (AMD + fax detection)
    first, then either transfers to the AI voice agent at /swml on a HUMAN
    answer or plays a brief voicemail TTS on a MACHINE / READY result.
    Basic auth is embedded so the SignalWire executor's POST is accepted.
    """
    if not PUBLIC_BASE_URL:
        return None
    if BASIC_AUTH_PASS and "://" in PUBLIC_BASE_URL:
        scheme, rest = PUBLIC_BASE_URL.split("://", 1)
        return f"{scheme}://{BASIC_AUTH_USER}:{BASIC_AUTH_PASS}@{rest}/voice-entry"
    return f"{PUBLIC_BASE_URL}/voice-entry"


def _with_basic_auth(path):
    """Build a public URL to one of our routes with basic-auth credentials
    embedded so SignalWire's webhook POSTs pass our auth gate."""
    if not PUBLIC_BASE_URL:
        return None
    if BASIC_AUTH_PASS and "://" in PUBLIC_BASE_URL:
        scheme, rest = PUBLIC_BASE_URL.split("://", 1)
        return f"{scheme}://{BASIC_AUTH_USER}:{BASIC_AUTH_PASS}@{rest}{path}"
    return f"{PUBLIC_BASE_URL}{path}"


def call_status_url():
    """Public URL where SignalWire posts call-state callbacks."""
    return _with_basic_auth("/call-status")


def _space_host():
    if not SPACE:
        return None
    return SPACE if "." in SPACE else f"{SPACE}.signalwire.com"


def _ready():
    """All four credentials present; otherwise we're in dry-run mode."""
    return all([_space_host(), PROJECT_ID, TOKEN, FROM_NUMBER])


def status_callback_url():
    """Public URL where SignalWire posts delivery receipts."""
    return _with_basic_auth("/sms-status")


def send_sms(to, body, media_urls=None):
    """Send an outbound SMS/MMS via the LaML compat REST API.

    Returns the parsed response dict on success, or {"error": ...} on
    failure. Respects opt_outs — a STOP-flagged number gets logged-only
    treatment with {"opted_out": True}.
    """
    if not to:
        return {"error": "no_recipient"}
    if orders_store.is_opted_out(to):
        log.info("send_sms: %s is opted out — suppressing", to)
        return {"opted_out": True}
    if not _ready():
        log.warning("send_sms (dry-run, creds missing) to=%s body=%r media=%r",
                    to, body[:80], media_urls)
        return {"dry_run": True}
    host = _space_host()
    # SWML-native Relay messaging endpoint. JSON body, lowercase keys.
    url = f"https://{host}/api/messaging/messages"
    payload = {
        "from": FROM_NUMBER,
        "to": to,
        "body": body,
    }
    cb = status_callback_url()
    if cb:
        payload["status_callback"] = cb
    if media_urls:
        # MMS limit is 8 media items per message
        payload["media"] = list(media_urls)[:8]
    try:
        r = requests.post(url, auth=(PROJECT_ID, TOKEN), json=payload, timeout=10)
        if r.status_code >= 400:
            log.error("send_sms failed status=%s body=%s", r.status_code, r.text[:300])
            return {"error": f"http_{r.status_code}", "detail": r.text[:300]}
        return r.json()
    except Exception as e:
        log.exception("send_sms exception: %s", e)
        return {"error": str(e)}


def originate_fax_call(to, fax_swml_path="/fax-send", timeout=60):
    """Originate an outbound voice call whose SWML doc faxes a document
    to `to`. The SWML doc lives at `fax_swml_path` and contains a
    send_fax verb that the SignalWire executor runs once the called
    fax machine answers. Returns the parsed Relay response or an error.
    """
    if not to:
        return {"error": "no_recipient"}
    if not _ready():
        log.warning("originate_fax_call (dry-run, creds missing) to=%s", to)
        return {"dry_run": True}
    fax_url = _with_basic_auth(fax_swml_path)
    if not fax_url:
        return {"error": "no_fax_url"}

    host = _space_host()
    api_url = f"https://{host}/api/calling/calls"
    payload = {
        "command": "dial",
        "params": {
            "from": FROM_NUMBER,
            "to": to,
            "caller_id": FROM_NUMBER,
            "timeout": int(timeout),
            "url": fax_url,
            "status_events": ["created", "ringing", "answered", "ended"],
        },
    }
    cb = call_status_url()
    if cb:
        payload["params"]["status_url"] = cb
    try:
        r = requests.post(api_url, auth=(PROJECT_ID, TOKEN),
                          json=payload, timeout=10)
        if r.status_code >= 400:
            log.error("originate_fax_call failed status=%s body=%s",
                      r.status_code, r.text[:300])
            return {"error": f"http_{r.status_code}", "detail": r.text[:300]}
        return r.json()
    except Exception as e:
        log.exception("originate_fax_call exception: %s", e)
        return {"error": str(e)}


def place_outbound_call(to, timeout=30):
    """Originate an outbound voice call from FROM_NUMBER to `to`.

    Used by the SMS click-to-call flow: customer texts CALL, we kick off
    a voice call back to their phone, and the voice agent answers when
    they pick up.

    Returns the parsed response dict on success, {"opted_out": True} for
    STOP-flagged numbers, or {"error": ...} on failure.
    """
    if not to:
        return {"error": "no_recipient"}
    if orders_store.is_opted_out(to):
        log.info("place_outbound_call: %s is opted out — suppressing", to)
        return {"opted_out": True}
    if not _ready():
        log.warning("place_outbound_call (dry-run, creds missing) to=%s", to)
        return {"dry_run": True}
    voice_url = _voice_answer_url()
    if not voice_url:
        return {"error": "no_voice_url"}

    host = _space_host()
    api_url = f"https://{host}/api/calling/calls"
    payload = {
        "command": "dial",
        "params": {
            "from": FROM_NUMBER,
            "to": to,
            "caller_id": FROM_NUMBER,
            "timeout": int(timeout),
            "url": voice_url,
            "status_events": ["created", "ringing", "answered", "ended"],
        },
    }
    cb = call_status_url()
    if cb:
        payload["params"]["status_url"] = cb
    try:
        r = requests.post(api_url, auth=(PROJECT_ID, TOKEN),
                          json=payload, timeout=10)
        if r.status_code >= 400:
            log.error("place_outbound_call failed status=%s body=%s",
                      r.status_code, r.text[:300])
            return {"error": f"http_{r.status_code}", "detail": r.text[:300]}
        return r.json()
    except Exception as e:
        log.exception("place_outbound_call exception: %s", e)
        return {"error": str(e)}
