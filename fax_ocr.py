"""OCR pipeline for inbound fax order forms.

Inputs a fax media URL or local image, returns a normalised order dict
that the same handler used for SMS orders can consume.

Approach
--------
The form has a known geometry (`fax_form.form_geometry_px`). For each
field we crop a small ROI from the rendered page image and run cheap,
focused processing:

  * Checkboxes -> count the dark-pixel ratio inside the ROI.
  * Quantity / phone / promo digit boxes -> Tesseract with --psm 10 (single
    char) on each box.
  * Address -> Tesseract with --psm 7 (single line) on the strip above
    the address-line.

Because individual digit boxes are processed in isolation, we do not
need handwriting recognition to interpret a free-form line — we just
need Tesseract to identify a single character per cell.

Limitations
-----------
* Tesseract on faxed handwriting is noisy; the form is most reliable
  when filled with a typewriter or clear block printing.
* We pick the form geometry from the *current* menu, so if the menu
  changed between fax-out and fax-in the rows can mismatch. Acceptable
  for the demo.
"""

import io
import logging
import os
import tempfile

import numpy as np
import requests
from PIL import Image, ImageOps

import fax_form

log = logging.getLogger(__name__)


def _try(callable_, *args, **kwargs):
    """Return the callable's result or None on any exception (so missing
    optional deps don't blow up the request)."""
    try:
        return callable_(*args, **kwargs)
    except Exception as e:  # noqa: BLE001
        log.warning("fax_ocr suppressed exception: %s", e)
        return None


# ---------------------------------------------------------------------------
# Image acquisition
# ---------------------------------------------------------------------------

def fetch_media(url, auth=None, timeout=30):
    """Download fax media from the SignalWire-supplied URL, return bytes."""
    r = requests.get(url, auth=auth, timeout=timeout, allow_redirects=True)
    r.raise_for_status()
    return r.content


def to_image(media_bytes, dpi=fax_form.DPI_FOR_OCR):
    """Convert downloaded media (TIFF or PDF) into a single PIL Image at
    the configured DPI in grayscale."""
    # Sniff file type
    if media_bytes[:4] == b"%PDF":
        from pdf2image import convert_from_bytes
        pages = convert_from_bytes(media_bytes, dpi=dpi, fmt="png", grayscale=True)
        if not pages:
            raise ValueError("PDF had no pages")
        return pages[0].convert("L")
    # Otherwise assume TIFF/JPEG/PNG via Pillow
    img = Image.open(io.BytesIO(media_bytes)).convert("L")
    # Normalise size to the same DPI as the geometry (resize if needed)
    target_w = int(8.5 * dpi)
    if abs(img.width - target_w) > 50:
        ratio = target_w / img.width
        img = img.resize((target_w, int(img.height * ratio)), Image.LANCZOS)
    return img


# ---------------------------------------------------------------------------
# Field detection
# ---------------------------------------------------------------------------

def _crop(img, box):
    x, y, w, h = box
    return img.crop((x, y, x + w, y + h))


def _is_checked(roi, threshold=0.18, border=2):
    """Return True if the central area of `roi` is sufficiently dark.

    `threshold` is the share of pixels that must be below mid-gray after
    we strip the border so the printed checkbox edges don't dominate.
    """
    arr = np.asarray(roi)
    if border:
        arr = arr[border:-border, border:-border]
    if arr.size == 0:
        return False
    # Dark pixels = below 128 on a 0–255 grayscale
    dark_ratio = (arr < 128).sum() / arr.size
    return dark_ratio >= threshold


def _ocr_char(roi, allow="0123456789", psm=10):
    """OCR a single cell expecting a single character. Returns "" on fail.

    Pre-processes the ROI so Tesseract has a clean glyph regardless of
    cell size: threshold to pure black/white, tight-crop to the content
    bounding box, then pad with a fixed white border.
    """
    import pytesseract
    img = roi.copy()
    # Threshold: anything below 160 becomes black, rest white.
    img = img.point(lambda v: 0 if v < 160 else 255).convert("L")
    # Strip any printed cell border by inverting and finding the content
    # bounding box, then re-cropping. Falls back to the original ROI.
    inverted = ImageOps.invert(img)
    bbox = inverted.getbbox()
    if bbox:
        img = img.crop(bbox)
    # Skip the printed cell-border stroke if any survived (a few px in)
    if img.size[0] > 8 and img.size[1] > 8:
        img = img.crop((2, 2, img.size[0] - 2, img.size[1] - 2))
        bbox = ImageOps.invert(img).getbbox()
        if bbox:
            img = img.crop(bbox)
    if img.size[0] < 4 or img.size[1] < 4:
        return ""
    img = ImageOps.expand(img, border=10, fill=255)
    try:
        cfg = f"--psm {psm} -c tessedit_char_whitelist={allow}"
        out = pytesseract.image_to_string(img, config=cfg)
    except Exception as e:  # noqa: BLE001
        log.warning("tesseract char OCR failed: %s", e)
        return ""
    out = (out or "").strip()
    return out[:1] if out else ""


def _ocr_line(roi, psm=7):
    """OCR a single text line. Returns trimmed string."""
    import pytesseract
    try:
        cfg = f"--psm {psm}"
        out = pytesseract.image_to_string(roi, config=cfg)
    except Exception as e:  # noqa: BLE001
        log.warning("tesseract line OCR failed: %s", e)
        return ""
    return (out or "").strip()


# ---------------------------------------------------------------------------
# Top-level form parser
# ---------------------------------------------------------------------------

def parse_form(image, geom=None):
    """Walk every ROI in `geom` and return a normalised order dict:

      {
        "items":     [{"key": ..., "qty": int}, ...],
        "fulfillment": "pickup" | "delivery" | None,
        "address":   str,
        "phone":     "+1NXXNXXXXXX" | "",
        "promo":     str,
      }
    """
    if geom is None:
        geom = fax_form.form_geometry_px()

    # --- items
    items = []
    for it in geom["items"]:
        check_roi = _crop(image, it["check_box"])
        if not _is_checked(check_roi):
            continue
        qty_roi = _crop(image, it["qty_box"])
        qty_char = _ocr_char(qty_roi, allow="123456789")
        try:
            qty = int(qty_char) if qty_char else 1
        except ValueError:
            qty = 1
        items.append({"key": it["key"], "qty": max(1, min(9, qty)),
                      "index": it["index"], "name": it["name"],
                      "price": it["price"]})

    # --- fulfilment
    pickup_checked = _is_checked(_crop(image, geom["pickup_box"]))
    delivery_checked = _is_checked(_crop(image, geom["delivery_box"]))
    if delivery_checked and not pickup_checked:
        fulfillment = "delivery"
    elif pickup_checked and not delivery_checked:
        fulfillment = "pickup"
    elif pickup_checked and delivery_checked:
        fulfillment = "pickup"  # tie-break
    else:
        fulfillment = None

    # --- phone (10 digit boxes); accept iff every cell yielded a digit
    digits = []
    for box in geom["phone_boxes"]:
        ch = _ocr_char(_crop(image, box), allow="0123456789")
        digits.append(ch if (ch and ch.isdigit()) else "")
    phone = ""
    if all(d for d in digits) and len(digits) == 10:
        phone = "+1" + "".join(digits)

    # --- promo (10 letter/digit boxes; trim trailing blanks)
    promo_chars = []
    for box in geom["promo_boxes"]:
        ch = _ocr_char(_crop(image, box),
                       allow="0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ", psm=10)
        promo_chars.append(ch.upper() if ch else "")
    promo = "".join(promo_chars).strip().upper()

    # --- address
    address = ""
    if fulfillment == "delivery":
        address = _try(_ocr_line, _crop(image, geom["address_box"])) or ""

    return {
        "items": items,
        "fulfillment": fulfillment,
        "address": address,
        "phone": phone,
        "promo": promo,
    }


def parse_media(media_bytes):
    """End-to-end: bytes (PDF/TIFF/PNG) → parsed order dict."""
    img = to_image(media_bytes)
    return parse_form(img)


def order_text_for_sms_pipeline(parsed):
    """Render a parsed fax-order dict into the same text shape an SMS
    customer would type. The SMS handler's existing parser then takes
    over, so the fax flow rides on the same code path.
    """
    if not parsed.get("items"):
        return ""
    pieces = []
    for it in parsed["items"]:
        if it.get("qty", 1) > 1:
            pieces.append(f"{it['index']} x{it['qty']}")
        else:
            pieces.append(str(it["index"]))
    body = "ORDER " + "+".join(pieces)
    if parsed.get("fulfillment") == "delivery" and parsed.get("address"):
        body += f" DELIVERY {parsed['address']}"
    elif parsed.get("fulfillment") == "pickup":
        body += " PICKUP"
    if parsed.get("promo"):
        body += " " + parsed["promo"]
    return body
