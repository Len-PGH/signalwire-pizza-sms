"""Admin panel for the Gino's SMS demo.

Serves a single-page UI at GET /admin and a small JSON API under
/admin/api/* for managing menu items, reply templates, and runtime
settings (promo code, hours, lifecycle timings).

All routes are gated by HTTP Basic Auth using ADMIN_USER (default 'admin')
and ADMIN_PASSWORD (no default — admin is disabled until set, returning
503 with a helpful message).
"""

import logging
import os
import re
import secrets
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials

import config_store

log = logging.getLogger(__name__)

ADMIN_USER = os.environ.get("ADMIN_USER", "admin")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
KEY_RE = re.compile(r"^[a-z0-9_-]{1,40}$")
HHMM_RE = re.compile(r"^\d{2}:\d{2}$")
MAX_RULES_PER_ITEM = 20

_basic = HTTPBasic(auto_error=False)


def _admin_auth(creds: HTTPBasicCredentials = Depends(_basic)):
    if not ADMIN_PASSWORD:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Admin disabled: set ADMIN_PASSWORD in env to enable.",
        )
    if (creds is None
            or not secrets.compare_digest(creds.username, ADMIN_USER)
            or not secrets.compare_digest(creds.password, ADMIN_PASSWORD)):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid_credentials",
            headers={"WWW-Authenticate": 'Basic realm="ginospizza-admin"'},
        )
    return True


def _safe_key(s):
    return s if (s and KEY_RE.match(s)) else None


def _safe_str(s, limit=2000):
    if s is None:
        return ""
    s = str(s).replace("\r", "")
    return s[:limit]


def register_routes(app: FastAPI):
    config_store.init()

    # ---- Admin page (HTML) ------------------------------------------

    @app.get("/admin", response_class=HTMLResponse, dependencies=[Depends(_admin_auth)])
    @app.get("/admin/", response_class=HTMLResponse, dependencies=[Depends(_admin_auth)])
    async def admin_index(request: Request):
        here = Path(__file__).parent / "web" / "admin.html"
        if here.exists():
            return HTMLResponse(here.read_text())
        return HTMLResponse("<h1>Admin</h1><p>web/admin.html missing.</p>",
                            status_code=500)

    # ---- Menu items -------------------------------------------------

    @app.get("/admin/api/menu", dependencies=[Depends(_admin_auth)])
    async def list_menu():
        return {"items": config_store.get_menu_items(enabled_only=False)}

    @app.post("/admin/api/menu", dependencies=[Depends(_admin_auth)])
    async def upsert_menu(body: dict):
        key = _safe_key((body or {}).get("key", "").strip().lower())
        if not key:
            return JSONResponse({"error": "invalid_key",
                                 "detail": "key must match [a-z0-9_-]{1,40}"},
                                status_code=400)
        name = _safe_str((body or {}).get("name", "").strip(), limit=80)
        if not name:
            return JSONResponse({"error": "invalid_name"}, status_code=400)
        try:
            price = float((body or {}).get("price", 0))
        except (TypeError, ValueError):
            return JSONResponse({"error": "invalid_price"}, status_code=400)
        image_url = _safe_str((body or {}).get("image_url", ""), limit=400) or None
        try:
            position = int((body or {}).get("position", 1))
        except (TypeError, ValueError):
            position = 1
        enabled = 1 if (body or {}).get("enabled", True) else 0
        image_enabled = 1 if (body or {}).get("image_enabled", True) else 0
        config_store.upsert_menu_item(
            key=key, name=name, price=price,
            image_url=image_url, position=position,
            enabled=enabled, image_enabled=image_enabled)
        log.info("admin: upserted menu item key=%s", key)
        return {"ok": True, "key": key}

    @app.delete("/admin/api/menu/{key}", dependencies=[Depends(_admin_auth)])
    async def delete_menu(key: str):
        k = _safe_key(key.strip().lower())
        if not k:
            return JSONResponse({"error": "invalid_key"}, status_code=400)
        config_store.delete_menu_item(k)
        log.info("admin: deleted menu item key=%s", k)
        return {"ok": True}

    # ---- Pricing rules ---------------------------------------------

    @app.get("/admin/api/menu/{key}/rules", dependencies=[Depends(_admin_auth)])
    async def get_rules(key: str):
        k = _safe_key(key.strip().lower())
        if not k:
            return JSONResponse({"error": "invalid_key"}, status_code=400)
        return {"key": k, "rules": config_store.get_menu_rules(k)}

    @app.put("/admin/api/menu/{key}/rules", dependencies=[Depends(_admin_auth)])
    async def put_rules(key: str, body: dict):
        k = _safe_key(key.strip().lower())
        if not k:
            return JSONResponse({"error": "invalid_key"}, status_code=400)
        raw = (body or {}).get("rules", [])
        if not isinstance(raw, list):
            return JSONResponse({"error": "rules_must_be_list"}, status_code=400)
        cleaned = []
        for r in raw[:MAX_RULES_PER_ITEM]:
            if not isinstance(r, dict):
                continue
            rule = {}
            days = r.get("days")
            if isinstance(days, list):
                clean_days = sorted({
                    int(d) for d in days
                    if isinstance(d, (int, str)) and str(d).isdigit()
                    and 0 <= int(d) <= 6
                })
                if clean_days and len(clean_days) < 7:
                    rule["days"] = clean_days
            for tk in ("start", "end"):
                v = r.get(tk)
                if v and isinstance(v, str) and HHMM_RE.match(v):
                    rule[tk] = v
            try:
                price = float(r.get("price"))
                if price < 0 or price > 9999:
                    continue
                rule["price"] = round(price, 2)
            except (TypeError, ValueError):
                continue
            label = r.get("label")
            if label and isinstance(label, str):
                rule["label"] = _safe_str(label, limit=60)
            cleaned.append(rule)
        config_store.set_menu_rules(k, cleaned)
        log.info("admin: set %d rules for key=%s", len(cleaned), k)
        return {"ok": True, "key": k, "count": len(cleaned), "rules": cleaned}

    # ---- Templates --------------------------------------------------

    @app.get("/admin/api/templates", dependencies=[Depends(_admin_auth)])
    async def list_templates():
        return {"templates": config_store.get_templates()}

    @app.post("/admin/api/templates", dependencies=[Depends(_admin_auth)])
    async def upsert_template(body: dict):
        name = _safe_key((body or {}).get("name", "").strip().lower())
        if not name:
            return JSONResponse({"error": "invalid_name"}, status_code=400)
        body_text = _safe_str((body or {}).get("body", ""), limit=4000)
        if not body_text:
            return JSONResponse({"error": "invalid_body"}, status_code=400)
        config_store.upsert_template(name, body_text)
        log.info("admin: upserted template name=%s", name)
        return {"ok": True, "name": name}

    # ---- Promo codes -----------------------------------------------

    @app.get("/admin/api/promos", dependencies=[Depends(_admin_auth)])
    async def list_promos():
        return {"promos": config_store.get_promos(enabled_only=False)}

    @app.post("/admin/api/promos", dependencies=[Depends(_admin_auth)])
    async def upsert_promo(body: dict):
        code = (body or {}).get("code", "").strip().upper()
        if not code or not re.match(r"^[A-Z0-9_-]{2,40}$", code):
            return JSONResponse({"error": "invalid_code",
                                 "detail": "Code must be 2–40 chars [A-Z0-9_-]"},
                                status_code=400)
        dtype = (body or {}).get("discount_type", "percent")
        if dtype not in ("percent", "flat"):
            return JSONResponse({"error": "invalid_discount_type"}, status_code=400)
        try:
            dval = float((body or {}).get("discount_value", 0))
        except (TypeError, ValueError):
            return JSONResponse({"error": "invalid_discount_value"}, status_code=400)
        if dval < 0 or (dtype == "percent" and dval > 100) or dval > 9999:
            return JSONResponse({"error": "invalid_discount_value"}, status_code=400)
        label = _safe_str((body or {}).get("label", ""), limit=120) or None
        enabled = 1 if (body or {}).get("enabled", True) else 0
        config_store.upsert_promo(
            code=code, discount_type=dtype, discount_value=dval,
            label=label, enabled=enabled)
        log.info("admin: upserted promo code=%s type=%s value=%s",
                 code, dtype, dval)
        return {"ok": True, "code": code}

    @app.delete("/admin/api/promos/{code}", dependencies=[Depends(_admin_auth)])
    async def delete_promo(code: str):
        c = code.strip().upper()
        if not re.match(r"^[A-Z0-9_-]{2,40}$", c):
            return JSONResponse({"error": "invalid_code"}, status_code=400)
        config_store.delete_promo(c)
        log.info("admin: deleted promo code=%s", c)
        return {"ok": True}

    # ---- Settings ---------------------------------------------------

    @app.get("/admin/api/settings", dependencies=[Depends(_admin_auth)])
    async def list_settings():
        return {"settings": config_store.get_settings()}

    @app.post("/admin/api/settings", dependencies=[Depends(_admin_auth)])
    async def upsert_setting(body: dict):
        key = _safe_key((body or {}).get("key", "").strip().lower())
        if not key:
            return JSONResponse({"error": "invalid_key"}, status_code=400)
        value = _safe_str((body or {}).get("value", ""), limit=400)
        config_store.upsert_setting(key, value)
        log.info("admin: upserted setting key=%s", key)
        return {"ok": True, "key": key}
