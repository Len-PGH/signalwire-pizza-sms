"""Pretty fax-friendly PDF rendering of the live SMS menu.

Used by /menu.pdf, which the SWML send_fax verb fetches when the AMD
branch detects a fax tone instead of a human or voicemail. PDF is
generated on demand from the current state of config_store so admin
edits to the menu / pricing rules / promo codes show up on the next fax.
"""

import datetime
import io

from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import inch
from reportlab.platypus import (
    SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, KeepTogether
)

import config_store
import menu_sms

BRAND_RED = colors.HexColor("#cc3333")
INK       = colors.HexColor("#222222")
MUTED     = colors.HexColor("#666666")
RULE      = colors.HexColor("#dddddd")


def _styles():
    base = getSampleStyleSheet()
    return {
        "title":  ParagraphStyle("title",  parent=base["Title"],
                                 fontSize=28, leading=32, textColor=BRAND_RED,
                                 spaceAfter=4, alignment=1),  # center
        "tag":    ParagraphStyle("tag",    parent=base["Normal"],
                                 fontSize=11, leading=14, textColor=MUTED,
                                 spaceAfter=18, alignment=1),
        "h2":     ParagraphStyle("h2",     parent=base["Heading2"],
                                 fontSize=14, leading=18, textColor=INK,
                                 spaceBefore=14, spaceAfter=6),
        "item":   ParagraphStyle("item",   parent=base["Normal"],
                                 fontSize=12, leading=15, textColor=INK),
        "small":  ParagraphStyle("small",  parent=base["Normal"],
                                 fontSize=9,  leading=12, textColor=MUTED),
        "label":  ParagraphStyle("label",  parent=base["Normal"],
                                 fontSize=9,  leading=11, textColor=BRAND_RED),
    }


def _menu_rows(s):
    """Return Platypus rows: [#, name + active label, price]."""
    rows = [
        [Paragraph("<b>#</b>", s["small"]),
         Paragraph("<b>Pizza</b>", s["small"]),
         Paragraph("<b>Price</b>", s["small"])]
    ]
    for i, item in enumerate(menu_sms.get_sms_menu(), 1):
        name_html = f"<b>{item['name']}</b>"
        if item.get("active_label"):
            name_html += f"<br/><font color='#cc3333' size='9'>★ {item['active_label']}</font>"
        rows.append([
            Paragraph(str(i), s["item"]),
            Paragraph(name_html, s["item"]),
            Paragraph(f"${item['price']:.2f}", s["item"]),
        ])
    return rows


def _promo_rows(s):
    promos = config_store.get_promos(enabled_only=True)
    if not promos:
        return None
    rows = [
        [Paragraph("<b>Code</b>", s["small"]),
         Paragraph("<b>Discount</b>", s["small"]),
         Paragraph("<b>Details</b>", s["small"])]
    ]
    for p in promos:
        amt = config_store.format_promo_amount(p)
        rows.append([
            Paragraph(f"<b>{p['code']}</b>", s["item"]),
            Paragraph(amt, s["item"]),
            Paragraph(p.get("label") or "", s["small"]),
        ])
    return rows


def render_confirmation_pdf(order):
    """Single-page confirmation faxed back after a fax-channel order is
    placed. `order` is the dict the orders endpoint returned.
    """
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.units import inch as RL_inch
    from reportlab.pdfgen import canvas as rl_canvas
    buf = io.BytesIO()
    c = rl_canvas.Canvas(buf, pagesize=letter)
    W, H = letter
    c.setTitle("Gino's Pizza — Order Confirmation")

    c.setFillColor(BRAND_RED)
    c.setFont("Helvetica-Bold", 26)
    c.drawCentredString(W / 2, H - 0.7 * RL_inch, "ORDER CONFIRMED")

    c.setFillColor(INK)
    c.setFont("Helvetica-Bold", 14)
    c.drawCentredString(W / 2, H - 1.0 * RL_inch,
                        f"Order #{order.get('order_number','?')}")

    y = H - 1.6 * RL_inch
    c.setFont("Helvetica", 11)
    c.drawString(0.7 * RL_inch, y, f"Items: {order.get('summary','')}")

    y -= 0.3 * RL_inch
    if order.get("promo_code"):
        c.drawString(0.7 * RL_inch, y,
                     f"Subtotal: ${order.get('subtotal','?')}")
        y -= 0.25 * RL_inch
        c.drawString(0.7 * RL_inch, y,
                     f"Promo {order['promo_code']}: -${order.get('discount','0.00')}")
        y -= 0.25 * RL_inch

    c.setFont("Helvetica-Bold", 12)
    c.drawString(0.7 * RL_inch, y, f"Total: ${order.get('total','?')}")

    y -= 0.5 * RL_inch
    c.setFont("Helvetica", 11)
    c.drawString(0.7 * RL_inch, y,
                 f"Fulfilment: {order.get('fulfillment','pickup').upper()}")
    if order.get("address"):
        y -= 0.25 * RL_inch
        c.drawString(0.7 * RL_inch, y, f"Address: {order['address']}")
    y -= 0.25 * RL_inch
    c.drawString(0.7 * RL_inch, y,
                 f"ETA: ~{order.get('eta_minutes','?')} minutes.")

    y -= 0.5 * RL_inch
    c.setFillColor(MUTED)
    c.setFont("Helvetica-Oblique", 9)
    c.drawString(0.7 * RL_inch, y,
                 "Reply to this fax with another order at any time, "
                 "or text us for status updates.")

    c.showPage()
    c.save()
    return buf.getvalue()


def render_menu_pdf():
    """Generate the PDF in-memory and return its bytes."""
    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=letter,
        leftMargin=0.7 * inch, rightMargin=0.7 * inch,
        topMargin=0.6 * inch, bottomMargin=0.6 * inch,
        title="Gino's Pizza Menu",
    )
    s = _styles()
    flow = []

    # Header
    flow.append(Paragraph("GINO'S PIZZA", s["title"]))
    flow.append(Paragraph(
        "Hand-tossed, wood-fired, brick-oven Pittsburgh classic since 1972",
        s["tag"]))

    # Menu table
    flow.append(Paragraph("Specialty pizzas", s["h2"]))
    menu_data = _menu_rows(s)
    menu_tbl = Table(menu_data, colWidths=[0.5 * inch, 4.5 * inch, 1.0 * inch])
    menu_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f4eeee")),
        ("LINEBELOW", (0, 0), (-1, 0), 1, BRAND_RED),
        ("LINEBELOW", (0, 1), (-1, -1), 0.25, RULE),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    flow.append(menu_tbl)

    # Promo codes (optional)
    promo_data = _promo_rows(s)
    if promo_data:
        flow.append(Paragraph("Active promo codes", s["h2"]))
        promo_tbl = Table(
            promo_data, colWidths=[1.5 * inch, 1.5 * inch, 3.0 * inch])
        promo_tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f4eeee")),
            ("LINEBELOW", (0, 0), (-1, 0), 1, BRAND_RED),
            ("LINEBELOW", (0, 1), (-1, -1), 0.25, RULE),
            ("LEFTPADDING", (0, 0), (-1, -1), 6),
            ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ("TOPPADDING", (0, 0), (-1, -1), 5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ]))
        flow.append(promo_tbl)
        flow.append(Spacer(1, 8))
        flow.append(Paragraph(
            "<i>Mention the code with your order to apply the discount.</i>",
            s["small"]))

    flow.append(Spacer(1, 18))

    # How to order
    flow.append(Paragraph("How to order", s["h2"]))
    open_h = config_store.get_setting("store_open_hour", "11")
    close_h = config_store.get_setting("store_close_hour", "23")
    flow.append(Paragraph(
        f"Text us — reply with <b>ORDER &lt;#&gt;</b> for any pizza on the list. "
        f"Try <b>ORDER 1+3</b> for a combo or <b>ORDER 2 x2</b> for two of the same. "
        f"Add <b>PICKUP</b> or <b>DELIVERY &lt;address&gt;</b>. "
        f"Open {open_h}:00 to {close_h}:00 every day. "
        f"Reply <b>HELP</b> for the full keyword list.",
        s["item"]))

    # Footer
    flow.append(Spacer(1, 24))
    rendered_at = datetime.datetime.now().strftime("%a %b %-d, %Y at %-I:%M %p")
    flow.append(Paragraph(
        f"<font color='#999999'>Faxed live from our menu system on "
        f"{rendered_at}. Pricing reflects current specials at time of fax.</font>",
        s["small"]))

    doc.build(flow)
    pdf = buf.getvalue()
    buf.close()
    return pdf
