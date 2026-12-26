"""Printer access. On Windows uses the installed drivers; elsewhere writes files (for tests)."""
import sys
import time
from pathlib import Path

import media

MAX_DPI = 360  # beyond this the driver upsamples; keeps memory sane on 2400-dpi devices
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
        img = media.compose(load(), max(1, int(w * scale)), max(1, int(h * scale)), fill)
        if product.get("gray"):
            img = img.convert("L").convert("RGB")
        yield (x, y, w, h), img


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


def _print_windows(pages, product, copies, fill, title):
    name = product.get("printer") or win32print.GetDefaultPrinter()
    handle = win32print.OpenPrinter(name)
    try:
        dm = _devmode(handle, name)
        if product.get("paper"):
            paper_id = _papers(name).get(product["paper"])
            if paper_id is None:
                raise media.MediaError(f"הנייר '{product['paper']}' לא קיים במדפסת {name}")
            dm.PaperSize = paper_id
            # A stale custom width/length would override the chosen paper.
            dm.Fields = (dm.Fields | win32con.DM_PAPERSIZE) & ~(win32con.DM_PAPERWIDTH | win32con.DM_PAPERLENGTH)
        dm.Copies = 1  # copies are sent as pages: works on every driver
        win32print.DocumentProperties(0, handle, name, dm, dm, win32con.DM_IN_BUFFER | win32con.DM_OUT_BUFFER)
        dc = win32ui.CreateDCFromHandle(win32gui.CreateDC("WINSPOOL", name, dm))
    finally:
        win32print.ClosePrinter(handle)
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
