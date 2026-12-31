"""Reading customer files: classification, thumbnails and print-ready images."""
import io
import os
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path

from PIL import Image, ImageCms, ImageDraw, ImageEnhance, ImageOps

try:
    import pillow_heif
    pillow_heif.register_heif_opener()
except ImportError:
    pillow_heif = None
try:
    import rawpy
except ImportError:
    rawpy = None
import pypdfium2 as pdfium

import decor

Image.MAX_IMAGE_PIXELS = 250_000_000  # large scans are legitimate; still guards against bombs

PHOTO = set("jpg jpeg jpe jfif png heic heif hif webp avif tif tiff bmp dib gif psd jp2 j2k jpx jpf tga ppm pgm pbm "
            "pcx sgi rgb ras icns qoi dds".split())
RAW = set("cr2 cr3 crw nef nrw arw srf sr2 dng orf rw2 raf pef srw raw 3fr iiq erf mrw x3f kdc dcr mos rwl".split())
# Illustrator files are PDFs inside (since CS); read like PDF.
PDFLIKE = {"pdf", "ai"}
OFFICE = set("doc docx docm dot dotx odt ott rtf txt wps wpd xls xlsx xlsm xlsb xlt xltx ods csv "
             "ppt pptx pptm pps ppsx pot potx odp odg vsd vsdx pub".split())
# Never offered nor accepted: things that could run on the shop's computers.
BLOCKED = set("exe msi msix appx bat cmd com scr pif ps1 vbs vbe js jse wsf wsh hta jar lnk url reg dll sys "
              "cpl inf ini db ico chm iso img vhd vhdx html htm xhtml mht svg one appref-ms".split())
# Camera side-files which only confuse the customer.
SIDECAR = set("thm lrv xmp ctg dat bdm mpl cpi bin aae ind modd moff tmp log pp3".split())

_pdf_lock = threading.Lock()     # PDFium is not thread-safe
_office_lock = threading.Lock()  # one LibreOffice at a time


class MediaError(Exception):
    """Message is shown to a person, in Hebrew."""


def ext(name):
    return os.path.splitext(name)[1].lower().lstrip(".")


def kind(name):
    """photo / doc / other, or None when the file must not be offered."""
    e = ext(name)
    if e in PHOTO or e in RAW:
        return "photo"
    if e in PDFLIKE or e in OFFICE:
        return "doc"
    if not e or e in BLOCKED or e in SIDECAR:
        return None
    return "other"


def _to_srgb(img):
    icc = img.info.get("icc_profile")
    if icc and img.mode in ("RGB", "CMYK", "L"):
        try:
            return ImageCms.profileToProfile(
                img, ImageCms.ImageCmsProfile(io.BytesIO(icc)), ImageCms.createProfile("sRGB"), outputMode="RGB")
        except (ImageCms.PyCMSError, OSError, ValueError):
            pass
    if img.mode in ("RGBA", "LA", "PA") or "transparency" in img.info:
        rgba = img.convert("RGBA")
        white = Image.new("RGB", img.size, "white")
        white.paste(rgba, mask=rgba.getchannel("A"))
        return white
    if img.mode.startswith("I;16") or img.mode in ("I", "F"):  # 16-bit scans; plain convert() clips to white
        img = img.convert("F").point(lambda v: v / 256).convert("L")
    return img.convert("RGB")


# Only these Pillow readers ever see a customer's file, whatever its name says. Readers that hand the file to
# other programs (WMF: Windows GDI, EPS: Ghostscript) are also removed for the whole process, so that a
# wrapper format cannot reach them from the inside.
_SAFE_FORMATS = ("JPEG", "MPO", "PNG", "HEIF", "AVIF", "WEBP", "TIFF", "BMP", "DIB", "GIF", "PSD", "JPEG2000",
                 "TGA", "PPM", "PCX", "SGI", "SUN", "ICNS", "QOI", "DDS")
Image.init()
for _name in ("WMF", "EPS"):
    Image.OPEN.pop(_name, None)
    Image.ID[:] = [i for i in Image.ID if i != _name]


def _formats():
    return [f for f in _SAFE_FORMATS if f in Image.OPEN]


def open_photo(path, thumb=None):
    """Upright sRGB image. With `thumb`, any size >= thumb is good enough (much faster)."""
    try:
        if ext(str(path)) in RAW:
            return _open_raw(path, thumb)
        with Image.open(path, formats=_formats()) as img:
            if thumb and img.format == "JPEG":
                img.draft("RGB", (thumb, thumb))
            img.load()
            turned = ImageOps.exif_transpose(img)
            return _to_srgb(turned)
    except MediaError:
        raise
    except Exception as e:
        raise MediaError("הקובץ פגום או בפורמט שלא נתמך") from e


def _open_raw(path, thumb):
    if rawpy is None:
        raise MediaError("חסר רכיב לקריאת קובצי RAW")
    with rawpy.imread(str(path)) as raw:
        if thumb:
            try:
                t = raw.extract_thumb()
                if t.format == rawpy.ThumbFormat.JPEG:
                    img = Image.open(io.BytesIO(t.data), formats=["JPEG", "MPO"])
                    img.draft("RGB", (thumb, thumb))
                    has_orientation = img.getexif().get(0x0112)
                    img = ImageOps.exif_transpose(img)
                    if not has_orientation:
                        turn = {3: 180, 5: 90, 6: 270}.get(raw.sizes.flip)
                        img = img.rotate(turn, expand=True) if turn else img
                    return img.convert("RGB")
            except (rawpy.LibRawError, OSError):
                pass
        return Image.fromarray(raw.postprocess(use_camera_wb=True, half_size=bool(thumb)))


def pdf_page_count(path):
    with _pdf_lock:
        try:
            doc = pdfium.PdfDocument(str(path))
        except pdfium.PdfiumError as e:
            raise MediaError("לא ניתן לפתוח את ה-PDF (פגום או מוגן בסיסמה)") from e
        try:
            return len(doc)
        finally:
            doc.close()


def pdf_page(path, index, long_px):
    """One PDF page as an image whose longest side is about long_px."""
    with _pdf_lock:
        try:
            doc = pdfium.PdfDocument(str(path))
            try:
                if not 0 <= index < len(doc):
                    raise MediaError("אין עמוד כזה במסמך")
                page = doc[index]
                w, h = page.get_size()
                return page.render(scale=long_px / max(w, h, 1), may_draw_forms=True).to_pil().convert("RGB")
            finally:
                doc.close()
        except pdfium.PdfiumError as e:
            raise MediaError("לא ניתן לפתוח את ה-PDF (פגום או מוגן בסיסמה)") from e


def find_soffice():
    found = shutil.which("soffice")
    if found:
        return found
    for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)")):
        p = Path(base or "", "LibreOffice", "program", "soffice.exe")
        if base and p.exists():
            return str(p)
    return None


# Customer documents may point at web addresses or network shares (images, linked sheets, WEBSERVICE formulas).
# The throw-away profile tells LibreOffice not to follow any of them while converting.
# "Never update links" is 0 in Writer and 1 in Calc.
_OFFICE_PROFILE = """<?xml version="1.0" encoding="UTF-8"?>
<oor:items xmlns:oor="http://openoffice.org/2001/registry" xmlns:xs="http://www.w3.org/2001/XMLSchema" \
xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
<item oor:path="/org.openoffice.Office.Common/Security/Scripting"><prop oor:name="MacroSecurityLevel" oor:op="fuse"><value>3</value></prop></item>
<item oor:path="/org.openoffice.Office.Common/Security/Scripting"><prop oor:name="DisableMacrosExecution" oor:op="fuse"><value>true</value></prop></item>
<item oor:path="/org.openoffice.Office.Common/Security/Scripting"><prop oor:name="BlockUntrustedRefererLinks" oor:op="fuse"><value>true</value></prop></item>
<item oor:path="/org.openoffice.Office.Common/Security/Scripting"><prop oor:name="DisableActiveContent" oor:op="fuse"><value>true</value></prop></item>
<item oor:path="/org.openoffice.Office.Writer/Content/Update"><prop oor:name="Link" oor:op="fuse"><value>0</value></prop></item>
<item oor:path="/org.openoffice.Office.Calc/Content/Update"><prop oor:name="Link" oor:op="fuse"><value>1</value></prop></item>
<item oor:path="/org.openoffice.Office.Calc/Formula/Load"><prop oor:name="OOXMLRecalcMode" oor:op="fuse"><value>1</value></prop></item>
<item oor:path="/org.openoffice.Office.Calc/Formula/Load"><prop oor:name="ODFRecalcMode" oor:op="fuse"><value>1</value></prop></item>
</oor:items>
"""


def office_to_pdf(src, dest):
    """Convert Word/Excel/PowerPoint/text to PDF with LibreOffice (macros stay disabled)."""
    if dest.exists():
        return dest
    exe = find_soffice()
    if not exe:
        raise MediaError("כדי להדפיס Word/Excel יש להתקין LibreOffice במחשב הראשי")
    with _office_lock:
        if dest.exists():
            return dest
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp, "profile", "user")
            profile.mkdir(parents=True)
            (profile / "registrymodifications.xcu").write_text(_OFFICE_PROFILE, "utf-8")
            try:
                subprocess.run(
                    [exe, "--headless", "--norestore", f"-env:UserInstallation={Path(tmp, 'profile').as_uri()}",
                     "--convert-to", "pdf", "--outdir", tmp, str(src)],
                    timeout=180, capture_output=True, check=True,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except (subprocess.SubprocessError, OSError) as e:
                raise MediaError("המרת המסמך נכשלה") from e
            made = list(Path(tmp).glob("*.pdf"))
            if not made:
                raise MediaError("המרת המסמך נכשלה")
            dest.parent.mkdir(parents=True, exist_ok=True)
            part = dest.with_suffix(".part")
            shutil.move(str(made[0]), part)
            part.replace(dest)
    return dest


def crop_photo(img, crop):
    """crop = [x, y, w, h] as fractions of the upright picture."""
    if not crop:
        return img
    x, y, w, h = crop
    left, top = min(round(x * img.width), img.width - 1), min(round(y * img.height), img.height - 1)
    return img.crop((left, top, max(left + 1, min(img.width, round((x + w) * img.width))),
                     max(top + 1, min(img.height, round((y + h) * img.height)))))


def is_pdf(name):
    return ext(str(name)) in PDFLIKE


def photo_size(path):
    """(width, height) of the upright picture, read from the file header when possible."""
    try:
        if ext(str(path)) in RAW:
            if rawpy is None:
                return None
            with rawpy.imread(str(path)) as raw:
                w, h = raw.sizes.width, raw.sizes.height
                return (h, w) if raw.sizes.flip in (5, 6) else (w, h)
        with Image.open(path, formats=_formats()) as img:
            w, h = img.size
            return (h, w) if img.getexif().get(0x0112) in (5, 6, 7, 8) else (w, h)
    except Exception as e:
        raise MediaError("הקובץ פגום או בפורמט שלא נתמך") from e


# --- the customer's own edits: turn, light, colour and red eyes
TONES = ("color", "bw", "sepia")


def clean_edit(value):
    """Checked copy of an edit, or None when it changes nothing. Raises ValueError when malformed."""
    if value in (None, {}):
        return None
    if not isinstance(value, dict):
        raise ValueError("edit")
    rot, light, tone, eyes = value.get("rot", 0), value.get("light", 0), value.get("tone", "color"), value.get("eyes", [])
    fx = value.get("fx", "none")
    if not (isinstance(rot, int) and 0 <= rot <= 3 and isinstance(light, int) and -4 <= light <= 4
            and tone in TONES and isinstance(eyes, list) and len(eyes) <= 20 and fx in decor.EFFECTS):
        raise ValueError("edit")
    texts = decor.clean_texts(value.get("texts", []))
    clean = []
    for e in eyes:
        if not (isinstance(e, list) and len(e) == 3 and all(isinstance(v, (int, float)) for v in e)):
            raise ValueError("edit")
        x, y, r = (float(v) for v in e)
        if not (0 <= x <= 1 and 0 <= y <= 1 and 0.003 <= r <= 0.2):
            raise ValueError("edit")
        clean.append([round(x, 4), round(y, 4), round(r, 4)])
    edit = {"rot": rot, "light": light, "tone": tone, "eyes": clean, "fx": fx, "texts": texts}
    return None if edit == {"rot": 0, "light": 0, "tone": "color", "eyes": [], "fx": "none", "texts": []} else edit


def _fix_eyes(img, eyes):
    """Only the small box around each eye is touched, so a huge photo costs no extra memory."""
    import numpy as np
    wid, hgt = img.size
    img = img.copy()
    for x, y, r in eyes:
        rad = max(2, r * min(wid, hgt))
        cx, cy = x * wid, y * hgt
        x0, x1 = max(0, int(cx - rad)), min(wid, int(cx + rad) + 1)
        y0, y1 = max(0, int(cy - rad)), min(hgt, int(cy + rad) + 1)
        if x0 >= x1 or y0 >= y1:
            continue
        part = np.asarray(img.crop((x0, y0, x1, y1)), dtype=np.int16).copy()
        yy, xx = np.ogrid[y0:y1, x0:x1]
        red, green, blue = part[..., 0], part[..., 1], part[..., 2]
        rest = (green + blue) // 2
        mask = ((xx - cx) ** 2 + (yy - cy) ** 2 <= rad * rad) & (red > rest * 1.4) & (red > 60)
        red[mask] = rest[mask]
        img.paste(Image.fromarray(part.astype(np.uint8), "RGB"), (x0, y0))
    return img


def apply_edit(img, edit):
    """The customer's edit on an upright RGB picture. Eye positions are fractions of the turned picture."""
    if not edit:
        return img
    if edit["rot"]:
        img = img.rotate(-90 * edit["rot"], expand=True)  # clockwise
    if edit["eyes"]:
        img = _fix_eyes(img, edit["eyes"])
    if edit.get("fx", "none") != "none":
        img = decor.effect(img, edit["fx"])
    if edit["tone"] != "color":
        gray = ImageOps.grayscale(img)
        img = gray.convert("RGB") if edit["tone"] == "bw" else ImageOps.colorize(gray, "#1e140a", "#fff8ec", "#9b7b56")
    if edit["light"]:
        img = ImageEnhance.Brightness(img).enhance(1 + 0.12 * edit["light"])
    return decor.draw_texts(img, edit.get("texts"))


def thumbnail(path, size=320, crop=None, edit=None, base=None, page=0):
    """JPEG bytes for a photo or PDF. `base` is the already opened picture, for quick repeated previews."""
    if base is not None:
        img = apply_edit(base, edit)
    elif is_pdf(path):
        img = pdf_page(path, page, size)
    else:
        img = crop_photo(apply_edit(open_photo(path, int(size / min(crop[2:])) if crop else size), edit), crop)
    img.thumbnail((size, size))
    out = io.BytesIO()
    img.save(out, "JPEG", quality=82)
    return out.getvalue()


BORDERS = ("none", "white", "line")
BORDER_MM, LINE_MM = 4, 0.4
FRAME = "f:"  # a border that starts with this is a decorative frame from decor.frames()


def border_name(border):
    """None when there is no such border."""
    if border in BORDERS:
        return border
    return decor.frame_name(border[len(FRAME):]) if isinstance(border, str) and border.startswith(FRAME) else None


def _place(img, w, h, fill):
    if fill:
        return ImageOps.fit(img, (w, h), Image.Resampling.LANCZOS)
    pic = ImageOps.contain(img, (w, h), Image.Resampling.LANCZOS)
    sheet = Image.new("RGB", (w, h), "white")
    sheet.paste(pic, ((w - pic.width) // 2, (h - pic.height) // 2))
    return sheet


def compose(img, w, h, fill, border="none", px_per_mm=0):
    """Place img on a w*h px sheet, turning it when that matches the sheet better.
    fill=True covers the sheet and crops the excess; False shows everything with white margins.
    border "white" keeps a white frame around the picture, "line" adds a thin black line around it,
    "f:<id>" puts a decorative frame on top, the same way up as the picture."""
    turned = img.width != img.height and w != h and (img.width > img.height) != (w > h)
    if turned:
        img = img.transpose(Image.Transpose.ROTATE_90)
    if border.startswith(FRAME):
        sheet = _place(img, w, h, fill)
        over = decor.overlay(border[len(FRAME):], *((h, w) if turned else (w, h)), px_per_mm)
        if over is not None:
            over = over.transpose(Image.Transpose.ROTATE_90) if turned else over
            sheet.paste(over, (0, 0), over)
        return sheet
    m = round(BORDER_MM * px_per_mm) if border in ("white", "line") and px_per_mm else 0
    m = min(m, (min(w, h) - 2) // 4)
    iw, ih = w - 2 * m, h - 2 * m
    if fill:
        pic = ImageOps.fit(img, (iw, ih), Image.Resampling.LANCZOS)
        if not m:
            return pic
    else:
        pic = ImageOps.contain(img, (iw, ih), Image.Resampling.LANCZOS)
    sheet = Image.new("RGB", (w, h), "white")
    x, y = (w - pic.width) // 2, (h - pic.height) // 2
    sheet.paste(pic, (x, y))
    if border == "line" and m:
        line = max(1, round(LINE_MM * px_per_mm))
        ImageDraw.Draw(sheet).rectangle((x - line, y - line, x + pic.width + line - 1, y + pic.height + line - 1),
                                        outline="black", width=line)
    return sheet
