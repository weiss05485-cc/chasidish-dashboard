"""Reading customer files: classification, thumbnails and print-ready images."""
import io
import os
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path

from PIL import Image, ImageCms, ImageOps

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

Image.MAX_IMAGE_PIXELS = 250_000_000  # large scans are legitimate; still guards against bombs

PHOTO = set("jpg jpeg jpe jfif png heic heif hif webp avif tif tiff bmp gif psd jp2 tga ppm".split())
RAW = set("cr2 cr3 crw nef nrw arw srf sr2 dng orf rw2 raf pef srw raw 3fr iiq erf mrw x3f kdc dcr mos rwl".split())
OFFICE = set("doc docx docm odt rtf txt xls xlsx xlsm ods csv ppt pptx pptm pps ppsx odp".split())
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
    if e == "pdf" or e in OFFICE:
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


def open_photo(path, thumb=None):
    """Upright sRGB image. With `thumb`, any size >= thumb is good enough (much faster)."""
    try:
        if ext(str(path)) in RAW:
            return _open_raw(path, thumb)
        with Image.open(path) as img:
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
                    img = Image.open(io.BytesIO(t.data))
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


def thumbnail(path, size=320, crop=None):
    """JPEG bytes for a photo or PDF."""
    if ext(str(path)) == "pdf":
        img = pdf_page(path, 0, size)
    else:
        img = crop_photo(open_photo(path, int(size / min(crop[2:])) if crop else size), crop)
    img.thumbnail((size, size))
    out = io.BytesIO()
    img.save(out, "JPEG", quality=82)
    return out.getvalue()


def compose(img, w, h, fill):
    """Place img on a w*h px sheet, turning it when that matches the sheet better.
    fill=True covers the sheet and crops the excess; False shows everything with white margins."""
    if img.width != img.height and w != h and (img.width > img.height) != (w > h):
        img = img.transpose(Image.Transpose.ROTATE_90)
    if fill:
        return ImageOps.fit(img, (w, h), Image.Resampling.LANCZOS)
    fitted = ImageOps.contain(img, (w, h), Image.Resampling.LANCZOS)
    sheet = Image.new("RGB", (w, h), "white")
    sheet.paste(fitted, ((w - fitted.width) // 2, (h - fitted.height) // 2))
    return sheet
