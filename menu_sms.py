"""Specialty-only SMS menu with quantity-aware parsing and MMS images.

A single SMS-side ordering line (e.g. "ORDER 1+3 x2, 5") parses into a
list of (item, qty) tuples. Numbers map to the live SMS_MENU index;
specialty names are matched case-insensitively. Output is suitable for
record_order's items list.

Menu data comes from `config_store.get_menu_items()` (DB-backed and
runtime-editable via the admin panel). On first boot the DB is seeded
from menu.SPECIALTIES so the demo works out of the box.
"""

import os
import re

import config_store

DEFAULT_SIZE = "medium"


def get_sms_menu():
    """Return the live menu in SMS_MENU shape with effective price applied.

    Each entry:
      key, name, price (effective), base_price, active_label, image_url?
    """
    out = []
    for it in config_store.get_menu_items(enabled_only=True):
        price, label = config_store.effective_price(it)
        entry = {
            "key": it["key"],
            "name": it["name"],
            "price": float(price),
            "base_price": float(it["price"]),
            "active_label": label,
        }
        if it.get("image_url") and it.get("image_enabled", 1):
            entry["image_url"] = it["image_url"]
        out.append(entry)
    return out


# Backwards-compat: code that read the module-level constant still works,
# but it's just a snapshot — at request time the SMS handler should call
# get_sms_menu() to pick up admin-panel edits.
SMS_MENU = get_sms_menu()


_KEYCAP_DIGITS = {n: f"{n}️⃣" for n in range(1, 10)}  # 1️⃣..9️⃣


def _bold(s):
    """ASCII → Unicode mathematical sans-serif bold. Renders as bold on
    iMessage, Google Messages, WhatsApp; falls back to outlined boxes on
    very old devices. Forces UCS-2 SMS encoding (70 chars/segment)."""
    out = []
    for ch in s:
        c = ord(ch)
        if 0x41 <= c <= 0x5A:        # A-Z → 𝗔-𝗭
            out.append(chr(0x1D5D4 + c - 0x41))
        elif 0x61 <= c <= 0x7A:      # a-z → 𝗮-𝘇
            out.append(chr(0x1D5EE + c - 0x61))
        elif 0x30 <= c <= 0x39:      # 0-9 → 𝟬-𝟵
            out.append(chr(0x1D7EC + c - 0x30))
        else:
            out.append(ch)
    return "".join(out)


def _bullet(n):
    """Keycap emoji for 1–9, bold digit fallback above."""
    return _KEYCAP_DIGITS.get(n, _bold(str(n)))


def format_menu_reply():
    """Body text for the MENU keyword (paired with the same image set as media).

    Stays in the Unicode BMP (no surrogate pairs) so every carrier/device
    renders cleanly: keycap digits as bullets, plain ASCII for names.
    """
    item_lines = []
    for i, item in enumerate(get_sms_menu(), 1):
        line = f"{_bullet(i)}  {item['name']} — ${item['price']:.2f}"
        if item.get("active_label"):
            line += f"  ✨ {item['active_label']}"
        item_lines.append(line)

    # Each keycap-digit emoji renders ~2 visual columns but only counts
    # as 1 character on a typical phone screen budget. We want the
    # separator to fill an entire SMS display line so the visual break
    # actually reads as a divider. Phone displays typically show 38–44
    # characters per line; pad to the widest item plus margin to be safe.
    base = max((len(l) for l in item_lines), default=24)
    sep = "-" * max(base + 6, 42)

    lines = ["🍕 Gino's Pizza Menu", sep]
    for line in item_lines:
        lines.append(line)
        lines.append(sep)
    lines.append(
        "Text ORDER <#> to buy. Try ORDER 1+3 (combo), ORDER 2 x2 (qty), "
        "ORDER 1 PICKUP, ORDER 1 DELIVERY 123 Main St."
    )
    lines.append(sep)
    lines.append(
        "Reply STATUS, CANCEL, AGAIN, HOURS, PROMO, CALL, AGENT, HELP, STOP."
    )
    lines.append(sep)
    return "\n".join(lines)


def menu_media_urls():
    """List of image URLs to attach as MMS media on the menu reply."""
    return [it["image_url"] for it in get_sms_menu() if it.get("image_url")]


# ---------------------------------------------------------------------------
# Quantity-aware parsing
# ---------------------------------------------------------------------------

# A single token like "3", "margherita", "1x2", "3 x2"
_QTY_RE = re.compile(r"\s*[xX]\s*(\d+)\s*$")


def _resolve_one(raw):
    """Match a single bare token against the live menu. Returns item or None."""
    if raw is None:
        return None
    s = raw.strip().lower()
    if not s:
        return None
    menu = get_sms_menu()
    if s.isdigit():
        i = int(s)
        if 1 <= i <= len(menu):
            return menu[i - 1]
        return None
    for item in menu:
        if s in item["name"].lower() or s == item["key"]:
            return item
    return None


def parse_picks(text, max_lines=8):
    """Parse "1+3 x2, 5" into [(item, qty), ...].

    Rules:
    - `+` and `,` are separators between distinct items (combine to one order).
    - `xN` or `x N` after a token sets quantity for that token.
    - Unknown tokens are skipped (caller can detect by len(result) < tokens).

    Returns ([(item, qty)], unknown_tokens).
    """
    if not text:
        return [], []
    text = str(text).strip()
    # Split on + or , — both are item separators
    parts = re.split(r"[+,]", text)
    out = []
    unknown = []
    for raw in parts[:max_lines]:
        raw = raw.strip()
        if not raw:
            continue
        # Pull out optional xN suffix
        qty = 1
        m = _QTY_RE.search(raw)
        if m:
            qty = max(1, min(99, int(m.group(1))))
            raw = _QTY_RE.sub("", raw).strip()
        item = _resolve_one(raw)
        if item:
            out.append((item, qty))
        else:
            unknown.append(raw)
    return out, unknown


def pick(index_or_name):
    """Single-pick API kept for backwards compat with callers that pass a bare token."""
    return _resolve_one(index_or_name)


# ---------------------------------------------------------------------------
# Order summary helpers
# ---------------------------------------------------------------------------

def items_for_order(picks):
    """Convert [(item, qty)] into the items list shape that record_order persists."""
    return [
        {"key": it["key"], "name": it["name"], "price": it["price"], "qty": qty}
        for it, qty in picks
    ]


def order_total(picks):
    return sum(it["price"] * qty for it, qty in picks)


def order_summary(picks):
    """Short human-readable description like '2x Margherita + Hawaiian'."""
    parts = []
    for it, qty in picks:
        parts.append(f"{qty}x {it['name']}" if qty > 1 else it["name"])
    return " + ".join(parts)
