"""Fax order-form PDF: stable geometry shared with the OCR pipeline.

The form has a fixed layout grid; every checkbox / text field has a
deterministic position in PDF points. The same module computes
pixel-coordinate ROIs for the OCR step (`form_geometry_px`) so the form
generator and the parser can never drift.

Caveats:
  * Layout is regenerated from the *current* menu each time the form is
    rendered. If the menu changes between fax-out and fax-in, item rows
    may not line up. Acceptable for a demo; production would want a
    version watermark + per-form layout cache.
  * Phone is collected as 10 individual digit boxes (NANP, +1 implied).
  * Promo is 10 letter/digit boxes.
"""

import io

from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas
from reportlab.lib.units import inch

import config_store
import menu_sms

PAGE_W, PAGE_H = letter            # 612 x 792 pt
MARGIN_X = 0.6 * inch
DPI_FOR_OCR = 200                  # used by form_geometry_px

BRAND_RED = colors.HexColor("#cc3333")
INK = colors.HexColor("#222222")
MUTED = colors.HexColor("#666666")


def build_layout():
    """Compute every field's position (in PDF points, bottom-left origin)
    based on the live menu. Returns a layout dict consumed by render_pdf
    and form_geometry_px.
    """
    items = menu_sms.get_sms_menu()

    # Row geometry — 24pt rows for menu items
    row_h = 24
    rows_top = PAGE_H - 1.7 * inch
    name_x = MARGIN_X + 30
    check_x = MARGIN_X + 6                # left checkbox column
    qty_x = PAGE_W - 1.4 * inch
    price_x = qty_x - 0.65 * inch

    item_rows = []
    for i, item in enumerate(items):
        y = rows_top - row_h * (i + 1)
        item_rows.append({
            "index": i + 1,
            "name": item["name"],
            "price": float(item["price"]),
            "label": item.get("active_label") or "",
            "key": item["key"],
            # Checkbox to the LEFT of the row
            "check_box": (check_x, y + 4, 14, 14),     # x,y,w,h (BL)
            # Qty box on the RIGHT of the row
            "qty_box":   (qty_x, y + 2, 22, 18),
            # Text origin for name + price (used by render_pdf only)
            "name_text_y": y + 7,
            "price_text_y": y + 7,
            "name_x": name_x,
            "price_x": price_x,
            "row_y": y,
        })

    # Bottom region — start at the y under the last item, stepping down
    last_item_bottom = (item_rows[-1]["row_y"] - 8) if item_rows else (rows_top - 24)

    # Pickup / Delivery toggles
    fulfilment_y = last_item_bottom - 36
    pickup_box = (MARGIN_X + 6, fulfilment_y, 14, 14)
    delivery_box = (MARGIN_X + 1.5 * inch, fulfilment_y, 14, 14)

    # Address line
    address_y = fulfilment_y - 32
    address_line = (MARGIN_X + 6, address_y, PAGE_W - MARGIN_X - 6, address_y)

    # Phone — 10 boxes of width 22, gap 4
    phone_y = address_y - 56
    phone_boxes = []
    px = MARGIN_X + 1.05 * inch
    for n in range(10):
        phone_boxes.append((px, phone_y, 22, 24))
        px += 26
        if n in (2, 5):  # space between groups for NXX-NXX-XXXX
            px += 6

    # Promo — 10 letter/digit boxes
    promo_y = phone_y - 50
    promo_boxes = []
    px = MARGIN_X + 1.05 * inch
    for _ in range(10):
        promo_boxes.append((px, promo_y, 22, 24))
        px += 26

    return {
        "items": item_rows,
        "pickup_box": pickup_box,
        "delivery_box": delivery_box,
        "address_line": address_line,
        "phone_boxes": phone_boxes,
        "promo_boxes": promo_boxes,
        "fulfilment_y": fulfilment_y,
        "address_y": address_y,
        "phone_y": phone_y,
        "promo_y": promo_y,
    }


def render_pdf(layout=None):
    """Return PDF bytes for the order form."""
    if layout is None:
        layout = build_layout()
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=letter)
    c.setTitle("Gino's Pizza — Fax Order Form")

    # Header
    c.setFillColor(BRAND_RED)
    c.setFont("Helvetica-Bold", 24)
    c.drawCentredString(PAGE_W / 2, PAGE_H - 0.7 * inch, "GINO'S PIZZA")
    c.setFillColor(INK)
    c.setFont("Helvetica", 12)
    c.drawCentredString(PAGE_W / 2, PAGE_H - 0.95 * inch,
                        "FAX ORDER FORM")
    c.setFillColor(MUTED)
    c.setFont("Helvetica", 9)
    c.drawCentredString(PAGE_W / 2, PAGE_H - 1.15 * inch,
                        "Mark each pizza you want and write a quantity (1–9). "
                        "Then fill phone & PICKUP/DELIVERY. Fax this page back to us.")

    # Items
    c.setFont("Helvetica-Bold", 10)
    c.setFillColor(INK)
    c.drawString(MARGIN_X, PAGE_H - 1.55 * inch, "Pizza")
    c.drawString(layout["items"][0]["price_x"] if layout["items"] else (PAGE_W / 2),
                 PAGE_H - 1.55 * inch, "Price")
    c.drawString(layout["items"][0]["qty_box"][0] if layout["items"] else (PAGE_W - 1.4 * inch),
                 PAGE_H - 1.55 * inch, "Qty")
    c.setLineWidth(0.6)
    c.setStrokeColor(BRAND_RED)
    c.line(MARGIN_X, PAGE_H - 1.6 * inch, PAGE_W - MARGIN_X, PAGE_H - 1.6 * inch)

    c.setStrokeColor(INK)
    c.setFont("Helvetica", 11)
    for row in layout["items"]:
        # checkbox
        cx, cy, cw, ch = row["check_box"]
        c.rect(cx, cy, cw, ch)
        # qty box
        qx, qy, qw, qh = row["qty_box"]
        c.rect(qx, qy, qw, qh)
        # text
        c.setFillColor(INK)
        c.drawString(row["name_x"], row["name_text_y"],
                     f"{row['index']}.  {row['name']}")
        if row["label"]:
            c.setFillColor(BRAND_RED)
            c.setFont("Helvetica-Oblique", 8)
            c.drawString(row["name_x"] + 200, row["name_text_y"],
                         f"★ {row['label']}")
            c.setFillColor(INK)
            c.setFont("Helvetica", 11)
        c.drawRightString(row["qty_box"][0] - 8,
                          row["price_text_y"], f"${row['price']:.2f}")

    # Fulfilment row
    fy = layout["fulfilment_y"]
    c.setFont("Helvetica-Bold", 11)
    c.drawString(MARGIN_X, fy + 22, "Fulfilment")
    px, py, pw, ph = layout["pickup_box"]
    c.rect(px, py, pw, ph)
    c.setFont("Helvetica", 11)
    c.drawString(px + pw + 6, py + 3, "PICKUP")
    dx, dy, dw, dh = layout["delivery_box"]
    c.rect(dx, dy, dw, dh)
    c.drawString(dx + dw + 6, dy + 3, "DELIVERY (write address below)")

    # Address line
    ax1, ay, ax2, _ = layout["address_line"]
    c.setLineWidth(0.6)
    c.setStrokeColor(MUTED)
    c.line(ax1, ay, ax2, ay)
    c.setFillColor(MUTED)
    c.setFont("Helvetica-Oblique", 8)
    c.drawString(ax1, ay - 10, "Delivery address")

    # Phone boxes
    py = layout["phone_y"]
    c.setFillColor(INK)
    c.setFont("Helvetica-Bold", 11)
    c.drawString(MARGIN_X, py + 28, "Your phone (10 digits, US)")
    c.setStrokeColor(INK)
    for i, (bx, by, bw, bh) in enumerate(layout["phone_boxes"]):
        c.rect(bx, by, bw, bh)
        if i in (2, 5):  # dashes between groups
            c.setFont("Helvetica", 14)
            c.drawString(bx + bw + 1, by + 7, "-")

    # Promo boxes
    py = layout["promo_y"]
    c.setFont("Helvetica-Bold", 11)
    c.drawString(MARGIN_X, py + 28, "Promo code (optional)")
    for bx, by, bw, bh in layout["promo_boxes"]:
        c.rect(bx, by, bw, bh)

    # Footer
    c.setFont("Helvetica", 8)
    c.setFillColor(MUTED)
    c.drawCentredString(PAGE_W / 2, 0.5 * inch,
                        "Fax this completed form back to the same number. "
                        "We'll text you a confirmation when the order is placed. "
                        "Form generated live from the current menu.")

    c.showPage()
    c.save()
    return buf.getvalue()


def form_geometry_px(layout=None, dpi=DPI_FOR_OCR):
    """Convert a layout dict (PDF points, bottom-left origin) into pixel
    ROIs (top-left origin) for the OCR pipeline. Each region returns
    (x, y, w, h) in pixels at the chosen DPI.

    Page in pixels: dpi * page-size-in-inches.
      letter @ 200 dpi  ->  1700 x 2200 px
    """
    if layout is None:
        layout = build_layout()
    scale = dpi / 72.0
    page_h_px = PAGE_H * scale

    def to_px(box):
        x, y, w, h = box
        # PDF y is bottom-left; image y is top-left → flip top-left of box
        x_px = round(x * scale)
        y_top_px = round(page_h_px - (y + h) * scale)
        w_px = round(w * scale)
        h_px = round(h * scale)
        return (x_px, y_top_px, w_px, h_px)

    items = []
    for row in layout["items"]:
        items.append({
            "index": row["index"],
            "key": row["key"],
            "name": row["name"],
            "price": row["price"],
            "check_box": to_px(row["check_box"]),
            "qty_box":   to_px(row["qty_box"]),
        })
    return {
        "page_size": (round(PAGE_W * scale), round(PAGE_H * scale)),
        "items": items,
        "pickup_box":   to_px(layout["pickup_box"]),
        "delivery_box": to_px(layout["delivery_box"]),
        "phone_boxes":  [to_px(b) for b in layout["phone_boxes"]],
        "promo_boxes":  [to_px(b) for b in layout["promo_boxes"]],
        # Approximate address ROI: the row above the address-line baseline
        "address_box": (
            round(layout["address_line"][0] * scale),
            round(page_h_px - (layout["address_y"] + 22) * scale),
            round((layout["address_line"][2] - layout["address_line"][0]) * scale),
            round(22 * scale),
        ),
    }
