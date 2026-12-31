"""The small receipt-printer slip that is attached to the customer's bag."""
import re
from datetime import datetime

from bidi.algorithm import get_display
from PIL import Image, ImageDraw, ImageFont

from web_common import WEB

FONTS = {True: ("arialbd.ttf", "LiberationSans-Bold.ttf", "DejaVuSans-Bold.ttf"),
         False: ("arial.ttf", "LiberationSans-Regular.ttf", "DejaVuSans.ttf")}


def _font(size, bold):
    for name in FONTS[bold]:
        try:
            # BASIC: the text is put in visual order by python-bidi, so the font engine must not reorder it again
            return ImageFont.truetype(name, size, layout_engine=ImageFont.Layout.BASIC)
        except OSError:
            continue
    raise RuntimeError("no Hebrew font found")


def visual(text):
    """Order for drawing left to right. A latin x between the numbers keeps 10×15 from turning into 15×10."""
    text = re.sub(r"(?<=\d)\s*[×*]\s*(?=\d)", "x", text)
    return re.sub(r"(?<=\d)x(?=\d)", "×", get_display(text, base_dir="R"))


def summary(order):
    """[(size name, prints)] plus the number of files that need manual handling."""
    sizes, manual = {}, 0
    for ln in order["lines"]:
        if ln["state"] == "manual":
            manual += 1
        else:
            pages = order["files"][ln["file"]]["pages"] or 1
            sizes[ln["product_name"]] = sizes.get(ln["product_name"], 0) + ln["copies"] * pages
    return list(sizes.items()), manual


BORDER_TEXT = {"none": "בלי שוליים", "white": "עם שוליים לבנים", "line": "שוליים לבנים וקו שחור"}


def options(order):
    """The customer's choices that matter at the counter, one short line each."""
    if not any(f["kind"] == "photo" for f in order["files"]):
        return []
    lines = [f"נייר {order['paper']}"] if order.get("paper") else []
    lines.append("מילוי הנייר" if order["fill"] else "תמונה שלמה (FIT)")
    lines.append(f"מסגרת {order['frame']}" if order.get("frame") else BORDER_TEXT.get(order.get("border", "none"), ""))
    if order.get("edited"):
        lines.append("בוצעה עריכה בתמונות")
    return lines


PDF_WARNING = "שימו לב: כשהמקור הוא PDF התמונה עלולה לצאת לא ברורה. ההדפסה על אחריות הלקוח בלבד."


def has_pdf(order):
    return any(f["name"].lower().endswith(".pdf") for f in order["files"])


def render(order, settings, width):
    """Black on white picture, exactly `width` px wide and as tall as needed."""
    u = width / 100
    img = Image.new("L", (width, int(u * (460 + 10 * len(order["lines"])))), 255)
    d = ImageDraw.Draw(img)
    y = 2 * u

    def put(text, x, size, bold=False, anchor="ra", limit=98):
        text = str(text)
        font = _font(max(8, int(size * u)), bold)
        while len(text) > 1 and font.getlength(visual(text)) > limit * u:
            text = text[:-2] + "…"
        d.text((x * u, y), visual(text), fill=0, font=font, anchor=anchor)

    def rule():
        nonlocal y
        y += 1.5 * u
        d.line((0, y, width, y), fill=0, width=max(1, int(u * 0.5)))
        y += 2.5 * u

    with Image.open(WEB / "logo_slip.png") as logo:
        w = int(46 * u)
        logo = logo.convert("L").resize((w, w * logo.height // logo.width), Image.Resampling.LANCZOS)
    img.paste(logo, ((width - w) // 2, int(y)))
    y += logo.height + 4 * u
    put(f"הזמנה {order['number']}", 50, 15, True, "ma")
    y += 19 * u
    if order["name"]:
        put(order["name"], 50, 9, True, "ma")
        y += 12 * u
    if order["phone"]:
        put(order["phone"], 50, 9, True, "ma")
        y += 11 * u
    put(f"{datetime.fromisoformat(order['created']):%d/%m/%Y %H:%M} · {order['station']}", 50, 5, False, "ma")
    y += 7 * u
    chosen = options(order)
    if chosen:
        rule()
        for text in chosen:
            put(text, 50, 6.5, True, "ma")
            y += 9 * u
    rule()
    sizes, manual = summary(order)
    for name, count in sizes:
        put(name, 99, 7.5, True, limit=72)
        put(count, 1, 7.5, True, "la", 25)
        y += 10 * u
    if manual:
        put("קבצים לטיפול ידני", 99, 6, limit=72)
        put(manual, 1, 7, True, "la", 25)
        y += 9 * u
    rule()
    put('סה"כ הדפסות', 99, 7, limit=72)
    put(sum(c for _, c in sizes), 1, 7.5, True, "la", 25)
    y += 10 * u
    put("לתשלום", 99, 7, limit=55)
    put(f"{order['total']:g} {settings['currency']}" if order["total"] is not None else "בדלפק", 1, 7.5, True, "la", 45)
    y += 12 * u
    rule()
    put("נא לגשת לקופה לתשלום", 50, 7.5, True, "ma")
    y += 11 * u
    note_font, line = _font(max(8, int(5.5 * u)), False), ""
    notes = (PDF_WARNING if has_pdf(order) else "").split() + [None] + settings.get("slip_note", "").split() + [None]
    for word in notes:  # the PDF warning, then the shop's own message, each wrapped
        if word is not None and (not line or note_font.getlength(visual(f"{line} {word}")) <= 96 * u):
            line = f"{line} {word}".strip()
            continue
        if line:
            put(line, 50, 5.5, False, "ma")
            y += 8 * u
        line = word or ""
    put(f"תודה שבחרת {settings['shop']}", 50, 6.5, False, "ma")
    y += 12 * u
    return img.crop((0, 0, width, int(y))).point(lambda v: 255 if v > 150 else 0)
