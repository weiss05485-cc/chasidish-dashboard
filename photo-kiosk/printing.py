"""Printer access. On Windows uses the installed drivers; elsewhere writes files (for tests)."""
import os
import sys
import time
from pathlib import Path

from PIL import ImageCms

import media

MAX_DPI = 360  # beyond this the driver upsamples; keeps memory sane on 2400-dpi devices
JPG = "@jpg"   # a product whose "printer" is this is written as JPG files instead
SRGB = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
IS_WINDOWS = sys.platform == "win32"

if IS_WINDOWS:
    import pywintypes
    import win32con
    import win32gui
    import win32print
    import win32ui
    from PIL import ImageWin


def place(area, mm, dpi):
    """Rectangle (x, y, w, h) in device px for a print of `mm` (w, h) on `area` (x, y, w, h).
    Same size as the sheet, or bigger -> the whole area. Smaller -> true size, centred."""
    ax, ay, aw, ah = area
    w, h = (mm[i] / 25.4 * dpi[i] for i in (0, 1))
    if (w > h) != (aw > ah):
        w, h = mm[1] / 25.4 * dpi[0], mm[0] / 25.4 * dpi[1]
    if w >= aw * 0.93 and h >= ah * 0.93:
        return ax, ay, aw, ah
    w, h = min(int(w), aw), min(int(h), ah)
    return ax + (aw - w) // 2, ay + (ah - h) // 2, w, h


def _sheets(pages, area, dpi, product, fill):
    x, y, w, h = place(area, (product["w_mm"], product["h_mm"]), dpi)
    scale = min(1, MAX_DPI / max(dpi))
    for load in pages:
        img = media.compose(load(), max(1, int(w * scale)), max(1, int(h * scale)), fill,
                            product.get("border", "none"), dpi[0] * scale / 25.4)
        if product.get("gray"):
            img = img.convert("L").convert("RGB")
        yield (x, y, w, h), img


def export_jpg(pages, product, copies, fill, folder, stem):
    """Ready-to-print JPGs (exact size, 300 dpi, sRGB), one file per copy, for the photo printer's own software."""
    try:
        folder.mkdir(parents=True, exist_ok=True)
        short, long = sorted(round(product[k] / 25.4 * 300) for k in ("w_mm", "h_mm"))
        for n, load in enumerate(pages, 1):
            img = load()
            img = media.compose(img, *((long, short) if img.width > img.height else (short, long)), fill,
                                product.get("border", "none"), 300 / 25.4)
            if product.get("gray"):
                img = img.convert("L").convert("RGB")
            for c in range(1, copies + 1):
                name = stem + (f"_p{n}" if len(pages) > 1 else "") + (f"_{c}" if copies > 1 else "")
                part = folder / f"{name}.part"  # renamed when complete, so a watching program never sees half a file
                img.save(part, "JPEG", quality=95, subsampling=0, dpi=(300, 300), icc_profile=SRGB)
                os.replace(part, folder / f"{name}.jpg")
    except OSError as e:
        raise media.MediaError(f"לא ניתן לשמור בתיקיית ה־JPG: {folder}") from e


def print_slip(printer, render, title, out_dir):
    """`render(width_px)` gives the receipt picture for the roll's printable width."""
    if not IS_WINDOWS:
        Path(out_dir).mkdir(parents=True, exist_ok=True)
        render(576).save(Path(out_dir) / f"slip_{time.time_ns()}.png")
        return
    try:
        dc = _open_dc(printer, "")
        try:
            width, page = dc.GetDeviceCaps(win32con.HORZRES), dc.GetDeviceCaps(win32con.VERTRES)
            # On an ordinary A4 printer keep the slip receipt-sized.
            width = min(width, int(dc.GetDeviceCaps(win32con.LOGPIXELSX) * 80 / 25.4))
            img = render(width).convert("RGB")
            dc.StartDoc(title)
            try:
                for top in range(0, img.height, page):
                    piece = img.crop((0, top, width, min(img.height, top + page)))
                    dc.StartPage()
                    ImageWin.Dib(piece).draw(dc.GetHandleOutput(), (0, 0, piece.width, piece.height))
                    dc.EndPage()
            except BaseException:
                dc.AbortDoc()
                raise
            dc.EndDoc()
        finally:
            dc.DeleteDC()
    except (pywintypes.error, win32ui.error) as e:
        raise media.MediaError(f"שגיאת מדפסת פתקים: {e.args[-1] if e.args else e}") from e


def _devmode(handle, name):
    """The user's own Printing Preferences for this printer (quality, borderless, tray...)."""
    size = win32print.DocumentProperties(0, handle, name, None, None, 0)
    dm = pywintypes.DEVMODEType(size - pywintypes.DEVMODEType().Size)
    win32print.DocumentProperties(0, handle, name, dm, None, win32con.DM_OUT_BUFFER)
    return dm


def printers():
    if not IS_WINDOWS:
        return ["(בדיקה) שמירה לקובץ"]
    flags = win32print.PRINTER_ENUM_LOCAL | win32print.PRINTER_ENUM_CONNECTIONS
    return [p[2] for p in win32print.EnumPrinters(flags)]


def _papers(name):
    handle = win32print.OpenPrinter(name)
    try:
        port = win32print.GetPrinter(handle, 2)["pPortName"]
    finally:
        win32print.ClosePrinter(handle)
    names = win32print.DeviceCapabilities(name, port, win32con.DC_PAPERNAMES)
    ids = win32print.DeviceCapabilities(name, port, win32con.DC_PAPERS)
    return {n.split("\0")[0].strip(): i for n, i in zip(names, ids)}


def papers(name):
    return list(_papers(name)) if IS_WINDOWS and name else []


def print_pages(pages, product, copies, fill, title, out_dir):
    """`pages` is a list of zero-argument loaders, so only one page is in memory at a time."""
    if not IS_WINDOWS:
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        dpi = (300, 300)
        area = (0, 0, round(product["w_mm"] / 25.4 * 300), round(product["h_mm"] / 25.4 * 300))
        for n, (_, img) in enumerate(_sheets(pages, area, dpi, product, fill), 1):
            for c in range(1, copies + 1):
                img.save(out_dir / f"{time.time_ns()}_{product['id']}_p{n}_c{c}.png", dpi=dpi)
        return
    try:
        _print_windows(pages, product, copies, fill, title)
    except (pywintypes.error, win32ui.error) as e:
        raise media.MediaError(f"שגיאת מדפסת: {e.args[-1] if e.args else e}") from e


def _open_dc(name, paper):
    handle = win32print.OpenPrinter(name)
    try:
        dm = _devmode(handle, name)
        if paper:
            paper_id = _papers(name).get(paper)
            if paper_id is None:
                raise media.MediaError(f"הנייר '{paper}' לא קיים במדפסת {name}")
            dm.PaperSize = paper_id
            # A stale custom width/length would override the chosen paper.
            dm.Fields = (dm.Fields | win32con.DM_PAPERSIZE) & ~(win32con.DM_PAPERWIDTH | win32con.DM_PAPERLENGTH)
        dm.Copies = 1  # copies are sent as pages: works on every driver
        win32print.DocumentProperties(0, handle, name, dm, dm, win32con.DM_IN_BUFFER | win32con.DM_OUT_BUFFER)
        return win32ui.CreateDCFromHandle(win32gui.CreateDC("WINSPOOL", name, dm))
    finally:
        win32print.ClosePrinter(handle)


def _print_windows(pages, product, copies, fill, title):
    dc = _open_dc(product.get("printer") or win32print.GetDefaultPrinter(), product.get("paper"))
    try:
        caps = dc.GetDeviceCaps
        dpi = caps(win32con.LOGPIXELSX), caps(win32con.LOGPIXELSY)
        if fill:  # up to the paper's edge (or beyond it, for borderless modes)
            area = (-caps(win32con.PHYSICALOFFSETX), -caps(win32con.PHYSICALOFFSETY),
                    caps(win32con.PHYSICALWIDTH), caps(win32con.PHYSICALHEIGHT))
        else:     # keep everything inside the printable area
            area = (0, 0, caps(win32con.HORZRES), caps(win32con.VERTRES))
        dc.StartDoc(title)
        try:
            # One copy after the other, so multi-page documents come out collated.
            for _ in range(copies):
                for (x, y, w, h), img in _sheets(pages, area, dpi, product, fill):
                    dc.StartPage()
                    ImageWin.Dib(img).draw(dc.GetHandleOutput(), (x, y, x + w, y + h))
                    dc.EndPage()
        except BaseException:
            dc.AbortDoc()
            raise
        dc.EndDoc()
    finally:
        dc.DeleteDC()
