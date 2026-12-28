"""Decorative frames, text on a picture and special effects. All drawn here: no customer file is read."""
import io
import os
import re
import threading
from pathlib import Path

from bidi.algorithm import get_display
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps

from web_common import ROOT

# --- fonts: every .ttf / .otf in the "fonts" folder next to the program (free fonts from Google Fonts, licences
# in fonts/licenses). A few that come with Windows are the fallback when that folder is empty.
FONT_DIR = ROOT / "fonts"
FONT_NAMES = {"secularone": "סקולר", "suezone": "סואץ", "rubik": "רוביק", "heebo": "היבו", "frankruhllibre": "פרנק ריהל",
              "davidlibre": "דוד", "amaticsc": "אמטיק", "varelaround": "וארלה", "karantina": "קרנטינה", "alef": "אלף",
              "assistant": "אסיסטנט", "bellefair": "בלפייר", "miriamlibre": "מרים", "notoserifhebrew": "נוטו סריף",
              "playpensanshebrew": "כתב יד", "solitreo": "סוליטריאו", "rubikdirt": "רוביק מחוספס",
              "fredoka": "פרדוקה", "bonanovasc": "בונה נובה", "tinos": "טינוס"}
WINDOWS_FONTS = (("arialbd", "אריאל"), ("davidbd", "דוד ישן"), ("frank", "פרנק ישן"), ("gishabd", "גישה"),
                 ("ahronbd", "אהרוני"), ("nrkis", "נרקיסים"), ("rod", "רוד"), ("lvnmbd", "לבנים"))
ID = r"[\w-]{1,40}"
_lock = threading.Lock()
_fonts = {"sig": None, "list": []}


def _font_id(stem):
    return re.sub(r"[^a-z0-9]+", "-", stem.lower()).strip("-")[:40]


def fonts():
    """[{id, name, path}], the shop's own folder first."""
    files = sorted(p for p in FONT_DIR.glob("*") if p.suffix.lower() in (".ttf", ".otf")) if FONT_DIR.is_dir() else []
    sig = tuple((p.name, p.stat().st_mtime_ns) for p in files)
    with _lock:
        if _fonts["sig"] != sig:
            found, seen = [], set()
            for p in files[:60]:
                fid = _font_id(p.stem)
                try:
                    family = ImageFont.truetype(str(p), 20).getname()[0]
                except OSError:
                    continue
                if fid and fid not in seen:
                    seen.add(fid)
                    key = re.sub(r"[^a-z]", "", (family or p.stem).lower())
                    found.append({"id": fid, "name": FONT_NAMES.get(key, family or p.stem), "path": str(p)})
            folder = Path(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")
            for stem, name in () if found else WINDOWS_FONTS:  # only when the fonts folder is empty
                if (folder / f"{stem}.ttf").is_file() and stem not in seen:
                    found.append({"id": stem, "name": name, "path": str(folder / f"{stem}.ttf")})
            _fonts.update(sig=sig, list=found)
        return list(_fonts["list"])


def _font(font_id, size):
    found = fonts()
    pick = next((f for f in found if f["id"] == font_id), found[0] if found else None)
    if pick:
        try:
            # BASIC: python-bidi already puts the letters in drawing order
            font = ImageFont.truetype(pick["path"], size, layout_engine=ImageFont.Layout.BASIC)
        except OSError:
            return ImageFont.load_default(size)
        try:  # a font file with every weight inside: thin letters get lost on a photo, so take a bold one
            axes = font.get_variation_axes()
            font.set_variation_by_axes([min(700, a["maximum"]) if a.get("name") in ("Weight", b"Weight") else a["default"]
                                        for a in axes])
        except (OSError, AttributeError, KeyError):
            pass
        return font
    return ImageFont.load_default(size)


def font_sample(font_id):
    """PNG of the font's name written in the font itself, for the button that chooses it."""
    name = next((f["name"] for f in fonts() if f["id"] == font_id), None)
    if name is None:
        return None
    font = _font(font_id, 44)
    text = get_display(name)
    box = font.getbbox(text)
    img = Image.new("RGBA", (max(1, box[2] - box[0]) + 12, 64), (0, 0, 0, 0))
    ImageDraw.Draw(img).text((img.width / 2, 32), text, font=font, fill="#1b2a35", anchor="mm")
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


# --- text on the picture
def clean_texts(value):
    """Checked copy. Position is the middle of the text, size its height, both as a part of the picture."""
    if not isinstance(value, list) or len(value) > 4:
        raise ValueError("texts")
    out = []
    for t in value:
        if not isinstance(t, dict):
            raise ValueError("texts")
        s, x, y, size, font, color = (t.get(k) for k in ("t", "x", "y", "s", "font", "color"))
        if not (isinstance(s, str) and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (x, y, size))
                and isinstance(font, str) and re.fullmatch(ID, font)
                and isinstance(color, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", color)
                and 0 <= x <= 1 and 0 <= y <= 1 and 0.02 <= size <= 0.5):
            raise ValueError("texts")
        s = "".join(c for c in s if c.isprintable()).strip()[:60]
        if s:
            out.append({"t": s, "x": round(float(x), 4), "y": round(float(y), 4), "s": round(float(size), 4),
                        "font": font, "color": color.lower(), "edge": bool(t.get("edge", True))})
    return out


def draw_texts(img, texts):
    if not texts:
        return img
    img = img.copy()
    draw = ImageDraw.Draw(img)
    short = min(img.size)
    for t in texts:
        size = max(6, round(t["s"] * short))
        r, g, b = (int(t["color"][i:i + 2], 16) for i in (1, 3, 5))
        dark = r * 0.3 + g * 0.59 + b * 0.11 < 140
        edge = max(1, size // 14) if t["edge"] else 0
        draw.text((t["x"] * img.width, t["y"] * img.height), get_display(t["t"]), font=_font(t["font"], size),
                  fill=(r, g, b), anchor="mm", stroke_width=edge, stroke_fill="white" if dark else "black")
    return img


# --- special effects
EFFECTS = ("none", "vivid", "contrast", "soft", "sharp", "warm", "cool", "negative", "emboss", "sketch", "old")


def effect(img, name):
    short = min(img.size)
    if name == "vivid":
        return ImageEnhance.Color(img).enhance(1.5)
    if name == "contrast":
        return ImageEnhance.Contrast(img).enhance(1.35)
    if name == "soft":
        return img.filter(ImageFilter.GaussianBlur(max(1, short / 260)))
    if name == "sharp":
        return img.filter(ImageFilter.UnsharpMask(max(1, short / 500), 170, 2))
    if name in ("warm", "cool"):
        r, g, b = img.split()
        up, down = (r, b) if name == "warm" else (b, r)
        up, down = up.point(lambda v: min(255, int(v * 1.12))), down.point(lambda v: int(v * 0.86))
        return Image.merge("RGB", (up, g, down) if name == "warm" else (down, g, up))
    if name == "negative":
        return ImageOps.invert(img)
    if name in ("emboss", "sketch"):  # done on a picture of a fixed size, so print and preview look alike
        small = ImageOps.grayscale(img)
        small.thumbnail((1400, 1400))
        if name == "emboss":
            small = small.filter(ImageFilter.EMBOSS)
        else:
            edges = small.filter(ImageFilter.GaussianBlur(1.5)).filter(ImageFilter.FIND_EDGES)
            edges = edges.crop((2, 2, edges.width - 2, edges.height - 2)).resize(small.size)  # the rim is always an "edge"
            small = Image.eval(edges, lambda v: 255 - min(255, v * 5))
        return small.resize(img.size, Image.Resampling.BICUBIC).convert("RGB")
    if name == "old":  # faded colours with dark corners
        img = ImageEnhance.Color(img).enhance(0.55)
        img = Image.blend(img, Image.new("RGB", img.size, "#e8d9b5"), 0.18)
        mask = Image.new("L", (64, 64), 0)
        ImageDraw.Draw(mask).ellipse((-14, -14, 78, 78), fill=255)
        mask = mask.filter(ImageFilter.GaussianBlur(9)).resize(img.size, Image.Resampling.BICUBIC)
        return Image.composite(img, ImageEnhance.Brightness(img).enhance(0.55), mask)
    return img


# --- decorative frames: a see-through sheet that goes on top of the picture
FRAME_DIR = None  # the shop's own PNG frames; the main computer sets it
WHITE, BLACK, GOLD = (255, 255, 255, 255), (20, 20, 20, 255), (176, 141, 60, 255)


def _edges(w, h, b, d, colour):
    d.rectangle((0, 0, w, b), fill=colour)
    d.rectangle((0, h - b, w, h), fill=colour)
    d.rectangle((0, 0, b, h), fill=colour)
    d.rectangle((w - b, 0, w, h), fill=colour)


def _teeth(w, h, b, pitch, shape):
    """Start points of the teeth along the four inner edges: (x, y, dx, dy) with (dx, dy) pointing inwards."""
    for length, start, step, inward in ((w - 2 * b, (b, b), (1, 0), (0, 1)), (w - 2 * b, (b, h - b), (1, 0), (0, -1)),
                                        (h - 2 * b, (b, b), (0, 1), (1, 0)), (h - 2 * b, (w - b, b), (0, 1), (-1, 0))):
        n = max(3, round(length / pitch))
        p = length / n
        for i in range(n):
            x, y = start[0] + step[0] * p * i, start[1] + step[1] * p * i
            shape(x, y, step[0] * p, step[1] * p, inward)


def _zigzag(w, h, u, d):
    b, depth = 4 * u, 2.2 * u
    _edges(w, h, b, d, WHITE)
    _teeth(w, h, b, 4.4 * u, lambda x, y, sx, sy, n: d.polygon(
        [(x, y), (x + sx, y + sy), (x + sx / 2 + n[0] * depth, y + sy / 2 + n[1] * depth)], fill=WHITE))


def _scallop(w, h, u, d):
    b = 4 * u
    _edges(w, h, b, d, WHITE)

    def arc(x, y, sx, sy, n):
        r = (abs(sx) + abs(sy)) / 2
        cx, cy = x + sx / 2, y + sy / 2
        d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=WHITE)
    _teeth(w, h, b, 5 * u, arc)


def _hole(w, h, d, box, radius=0, oval=False):
    d.rectangle((0, 0, w, h), fill=WHITE)
    (d.ellipse if oval else lambda b, fill: d.rounded_rectangle(b, radius, fill=fill))(box, fill=(255, 255, 255, 0))


def _rounded(w, h, u, d):
    _hole(w, h, d, (4 * u, 4 * u, w - 4 * u, h - 4 * u), 9 * u)


def _oval(w, h, u, d):
    _hole(w, h, d, (4 * u, 4 * u, w - 4 * u, h - 4 * u), oval=True)


def _double(w, h, u, d):
    _edges(w, h, 7 * u, d, WHITE)
    d.rectangle((2.5 * u, 2.5 * u, w - 2.5 * u, h - 2.5 * u), outline=GOLD, width=max(1, round(0.5 * u)))
    d.rectangle((4.5 * u, 4.5 * u, w - 4.5 * u, h - 4.5 * u), outline=GOLD, width=max(1, round(0.25 * u)))


def _polaroid(w, h, u, d):
    _edges(w, h, 5 * u, d, WHITE)
    d.rectangle((0, h - 20 * u, w, h), fill=WHITE)


def _black(w, h, u, d):
    _edges(w, h, 5 * u, d, BLACK)
    d.rectangle((3.5 * u, 3.5 * u, w - 3.5 * u, h - 3.5 * u), outline=WHITE, width=max(1, round(0.4 * u)))


def _film(w, h, u, d):
    b, flat = 8 * u, w >= h
    for k in (0, 1):
        d.rectangle(((0, k * (h - b), w, k * (h - b) + b) if flat else (k * (w - b), 0, k * (w - b) + b, h)), fill=BLACK)
    n = max(4, round((w if flat else h) / (6.5 * u)))
    p = (w if flat else h) / n
    for i in range(n):
        for k in (0, 1):
            a, c = p * i + p * 0.25, k * ((h if flat else w) - b) + b * 0.25
            box = (a, c, a + p * 0.5, c + b * 0.5) if flat else (c, a, c + b * 0.5, a + p * 0.5)
            d.rounded_rectangle(box, u * 0.5, fill=WHITE)


def _corners(w, h, u, d):
    s = 16 * u
    for x, y, sx, sy in ((0, 0, 1, 1), (w, 0, -1, 1), (0, h, 1, -1), (w, h, -1, -1)):
        d.polygon([(x, y), (x + sx * s, y), (x, y + sy * s)], fill=BLACK)
        d.line([(x + sx * s * 0.72, y + sy * u), (x + sx * u, y + sy * s * 0.72)], fill=GOLD, width=max(1, round(0.5 * u)))


BUILTIN = {"zigzag": ("זיגזג", _zigzag), "scallop": ("גלים", _scallop), "rounded": ("פינות עגולות", _rounded),
           "oval": ("אליפסה", _oval), "double": ("קו זהב כפול", _double), "polaroid": ("פולארויד", _polaroid),
           "black": ("מסגרת שחורה", _black), "film": ("סרט צילום", _film), "corners": ("פינות אלבום", _corners)}
_custom = {"sig": None, "list": {}}


def _own_frames():
    """{id: path} of the shop's PNG files that really have a see-through part."""
    if not FRAME_DIR or not Path(FRAME_DIR).is_dir():
        return {}
    files = sorted(p for p in Path(FRAME_DIR).glob("*.png") if p.stat().st_size < 60_000_000)[:60]
    sig = tuple((p.name, p.stat().st_mtime_ns) for p in files)
    with _lock:
        if _custom["sig"] != sig:
            found = {}
            for p in files:
                name = re.sub(r"[^\w-]+", "-", p.stem).strip("-")[:40]
                try:
                    with Image.open(p, formats=["PNG"]) as img:
                        img.thumbnail((200, 200))
                        clear = img.convert("RGBA").getchannel("A").getextrema()[0] < 128
                except Exception:
                    continue
                if name and clear and name not in BUILTIN:
                    found[name] = p
            _custom.update(sig=sig, list=found)
        return dict(_custom["list"])


def frames():
    """[{id, name}]: the built-in ones, then the shop's own."""
    return [{"id": k, "name": v[0]} for k, v in BUILTIN.items()] + [{"id": k, "name": k.replace("-", " ")} for k in _own_frames()]


def frame_name(frame_id):
    return next((f["name"] for f in frames() if f["id"] == frame_id), None)


def overlay(frame_id, w, h, px_per_mm=0):
    """RGBA sheet of w*h px, or None when the frame is gone. Sizes inside are in mm of a real print."""
    u = px_per_mm or max(w, h) / 152
    if frame_id in BUILTIN:
        scale = 2 if max(w, h) < 1600 else 1  # small previews are drawn double and reduced, for smooth edges
        sheet = Image.new("RGBA", (w * scale, h * scale), (255, 255, 255, 0))
        BUILTIN[frame_id][1](w * scale, h * scale, u * scale, ImageDraw.Draw(sheet))
        if frame_id == "oval":
            a = sheet.getchannel("A").filter(ImageFilter.GaussianBlur(1.2 * u * scale))
            sheet.putalpha(a)
        return sheet.resize((w, h), Image.Resampling.LANCZOS) if scale > 1 else sheet
    path = _own_frames().get(frame_id)
    if not path:
        return None
    try:
        with Image.open(path, formats=["PNG"]) as img:
            if max(img.size) > 3 * max(w, h):  # a small preview does not need the whole file in memory as RGBA
                img.thumbnail((2 * max(w, h), 2 * max(w, h)))
            sheet = img.convert("RGBA")
    except Exception:
        return None
    if sheet.width != sheet.height and w != h and (sheet.width > sheet.height) != (w > h):
        sheet = sheet.transpose(Image.Transpose.ROTATE_90)
    return sheet.resize((w, h), Image.Resampling.LANCZOS)


_previews = {}


def frame_preview(frame_id, size=330):
    """JPEG of the frame on a made-up picture, for the button that chooses it. Drawn once per frame file."""
    path = _own_frames().get(frame_id)
    if frame_id not in BUILTIN and not path:
        return None
    key = (frame_id, size, path.stat().st_mtime_ns if path else 0)
    with _lock:
        if key in _previews:
            return _previews[key]
    data = _frame_preview(frame_id, size)
    with _lock:
        if len(_previews) > 200:
            _previews.clear()
        if data:
            _previews[key] = data
    return data


def _frame_preview(frame_id, size):
    w, h = size, round(size * 2 / 3)
    sheet = overlay(frame_id, w, h)
    if sheet is None:
        return None
    pic = Image.linear_gradient("L").resize((w, h))
    pic = ImageOps.colorize(pic, "#5fa8e0", "#f6d9a4", "#bfe0f2")
    d = ImageDraw.Draw(pic)
    d.ellipse((w * 0.62, h * 0.2, w * 0.62 + h * 0.22, h * 0.42), fill="#fff3b0")
    d.polygon([(0, h), (0, h * 0.72), (w * 0.3, h * 0.5), (w * 0.55, h * 0.75), (w * 0.8, h * 0.56), (w, h * 0.7), (w, h)], fill="#4f8a55")
    pic.paste(sheet, (0, 0), sheet)
    out = io.BytesIO()
    pic.save(out, "JPEG", quality=85)
    return out.getvalue()
