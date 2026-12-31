"""Main shop computer: receives orders from the stations and prints them."""
import argparse
import hashlib
import hmac
import os
import queue
import re
import secrets
import shutil
import socket
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import segno
import segno.helpers

import decor
import media
import printing
import slip
from web_common import (ROOT, Handler, HttpError, Server, log, open_url, read_json, setup_logging, write_json)

PORT = 8377
PHONE_MAX_FILES, PHONE_MAX_FILE = 300, 500 * 2**20
PHONE_MAX_UPLOADING = 40  # unfinished phone orders at once
ORDER_RE = re.compile(r"\d{8}-\d{3,}")


def product(pid, name, kind, w, h, **extra):
    return {"id": pid, "name": name, "kind": kind, "w_mm": w, "h_mm": h, "price": 0,
            "printer": "", "paper": "", "gray": False, **extra}


def photo(pid, name, w, h, price=0):
    return product(pid, name, "photo", w, h, printer=printing.JPG, price=price)


def doc(pid, name, w, h, **extra):
    return product(pid, name, "doc", w, h, printer=printing.JPG, **extra)


DETAILS = ("both", "one", "none")  # what the customer must type before choosing: name and phone / one of them / nothing
DEFAULTS = {
    "jpg_dir": "C:\\photo-jpg" if printing.IS_WINDOWS else "",
    "slip_printer": "", "slip_when": "arrive",  # arrive / printed / manual
    "slip_copies": 1, "slip_note": "",
    "shop": "פוטו איכות", "currency": "₪", "auto_print": False, "keep_days": 30,
    "phone_enabled": True, "wifi_name": "", "wifi_password": "",
    "details": "both", "next_number": 1,
    "papers": [{"name": "מבריק", "code": "glossy"}, {"name": "מט", "code": "matte"}],
    # sizes and prices as they were in the shop's previous system
    "products": [
        photo("10x15", "10×15", 102, 152, 1.6), photo("13x18", "13×18", 127, 178, 2.6),
        photo("15x15", "15×15", 152, 152, 5), photo("15x20", "15×20", 152, 203, 6),
        photo("15x21", "15×21", 152, 210, 6), photo("20x30", "20×30", 203, 305, 16),
        photo("30x45", "30×45", 305, 457, 35), photo("a4photo", "A4 תמונה", 210, 297),
        doc("a4bw", "A4 שחור־לבן", 210, 297, gray=True), doc("a4color", "A4 צבע", 210, 297),
        doc("a3color", "A3 צבע", 297, 420),
    ],
}


def text(value, limit):
    return re.sub(r"[\x00-\x1f]", " ", str(value or "")).strip()[:limit]


def safe_name(name):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(name)).strip(". ")[-100:]
    return name or "file"


def ascii_name(name, fallback):
    """File names the photo printer's software can surely read."""
    name = re.sub(r"[^A-Za-z0-9_-]+", "_", str(name).replace("×", "x")).strip("_")[:40]
    return name if re.search(r"[A-Za-z0-9]", name) else fallback


def page_list(value):
    """The PDF pages a customer chose (0-based, in order), or None for the whole document."""
    if not isinstance(value, list) or not value or len(value) > 5000:
        return None
    if not all(isinstance(x, int) and not isinstance(x, bool) and 0 <= x < 100000 for x in value):
        raise HttpError(400, "בחירת עמודים לא תקינה")
    return sorted(set(value))


def number(value, low, high, integer=False):
    try:
        n = float(value)
    except (TypeError, ValueError):
        n = float("nan")
    if not low <= n <= high or (integer and n != int(n)):
        raise HttpError(400, "ערך מספרי לא תקין")
    return int(n) if integer or n == int(n) else round(n, 2)


def crop_rect(value):
    """[x, y, w, h] as fractions of the picture, or None for no crop."""
    if value is None:
        return None
    if not isinstance(value, list) or len(value) != 4:
        raise HttpError(400, "חיתוך לא תקין")
    try:
        x, y, w, h = (float(v) for v in value)
    except (TypeError, ValueError):
        raise HttpError(400, "חיתוך לא תקין") from None
    if not (x >= 0 and y >= 0 and w >= 0.02 and h >= 0.02 and x + w <= 1.001 and y + h <= 1.001):
        raise HttpError(400, "חיתוך לא תקין")
    return [x, y, w, h]


class Shop:
    def __init__(self, data):
        self.data, self.orders = Path(data), Path(data, "orders")
        self.orders.mkdir(parents=True, exist_ok=True)
        decor.FRAME_DIR = self.data / "frames"  # the shop's own PNG frames
        decor.FRAME_DIR.mkdir(exist_ok=True)
        self.lock = threading.RLock()
        self.jobs, self.slips = queue.Queue(), queue.Queue()
        saved = read_json(self.data / "settings.json", {})
        self.settings = {**DEFAULTS, **saved}
        if self.settings["shop"] == "פוטו":  # the placeholder of earlier versions
            self.settings["shop"] = DEFAULTS["shop"]
        if not self.settings.get("key"):
            self.settings["key"] = secrets.token_hex(4).upper()
        if not self.settings.get("exit_code"):  # lets staff close a station's full screen
            self.settings["exit_code"] = f"{secrets.randbelow(10000):04d}"
        if not self.settings.get("phone_key"):  # printed on the public QR: only allows sending orders
            self.settings["phone_key"] = secrets.token_urlsafe(9)
        if not self.settings["jpg_dir"]:
            self.settings["jpg_dir"] = str((self.data / "jpg").resolve())
        self.save_settings()
        self.live = {}
        for d in sorted(self.orders.iterdir()):
            if ORDER_RE.fullmatch(d.name):
                try:
                    order = read_json(d / "order.json", None)
                except ValueError:
                    log.error("unreadable order %s", d.name)
                    continue
                if order:
                    self.live[d.name] = order
                    for line in order["lines"]:  # was interrupted: let the operator decide
                        if line["state"] in ("queued", "printing"):
                            line["state"], line["error"] = "error", "ההדפסה הופסקה באמצע, בדקו מה כבר יצא"
        if "next_number" not in saved:  # earlier versions started again from 1 every day
            self.settings["next_number"] = max((o.get("number", 0) for o in self.live.values()), default=0) + 1
            self.save_settings()
        threading.Thread(target=self.worker, daemon=True).start()
        threading.Thread(target=self.slip_worker, daemon=True).start()
        threading.Thread(target=self.cleaner, daemon=True).start()
        for o in self.live.values():
            if o["status"] != "uploading" and any(f["pages"] is None and not f["error"] for f in o["files"]):
                self.jobs.put(("prepare", o["id"], None))

    # --- storage
    def save_settings(self):
        write_json(self.data / "settings.json", self.settings)

    def save(self, order):
        write_json(self.orders / order["id"] / "order.json", order)

    def get(self, oid):
        order = self.live.get(oid)
        if not order:
            raise HttpError(404, "ההזמנה לא נמצאה")
        return order

    def file_path(self, order, n):
        return self.orders / order["id"] / "files" / order["files"][n]["stored"]

    def printable(self, order, n):
        """Path that can be rendered (Office files become PDF)."""
        p = self.file_path(order, n)
        if media.ext(p.name) in media.OFFICE:
            return media.office_to_pdf(p, self.orders / order["id"] / "converted" / f"{n}.pdf")
        return p

    def product(self, pid):
        return next((p for p in self.settings["products"] if p["id"] == pid), None)

    def paper_code(self, order):
        code = next((x["code"] for x in self.settings["papers"] if x["name"] == order.get("paper")), "")
        return ascii_name(code, "") if code else ""

    def details_missing(self, name, phone):
        """Hebrew message when the shop's rule for customer details is not met, else ''."""
        rule = self.settings["details"]
        if rule == "both" and not (name and phone):
            return "נא למלא שם וטלפון"
        if rule == "one" and not (name or phone):
            return "נא למלא שם או טלפון"
        return ""

    # --- receiving
    def create(self, body, **extra):
        files, lines = body.get("files"), body.get("lines")
        if not isinstance(files, list) or not isinstance(lines, list) or not files or not lines \
                or len(files) > 5000 or len(lines) > 20000:
            raise HttpError(400, "הזמנה ריקה או גדולה מדי")
        papers = [x["name"] for x in self.settings["papers"]]
        paper = text(body.get("paper"), 40)
        border = body.get("border") or "none"
        frame = media.border_name(border)
        if frame is None:
            raise HttpError(400, "מסגרת לא תקינה")
        order = {"station": text(body.get("station"), 40), "name": text(body.get("name"), 60),
                 "phone": text(body.get("phone"), 30), "fill": bool(body.get("fill", True)),
                 "paper": paper if paper in papers else (papers[0] if papers else ""), "border": border,
                 "frame": frame if border.startswith(media.FRAME) else "", "status": "uploading", "total": None, "files": [], "lines": [],
                 "created": datetime.now().isoformat(timespec="seconds"), **extra}
        for n, f in enumerate(files):
            name = text(f.get("name"), 200) if isinstance(f, dict) else ""
            kind = media.kind(name)
            if not kind:
                raise HttpError(400, f"סוג קובץ לא נתמך: {name}")
            try:
                edit = media.clean_edit(f.get("edit")) if kind == "photo" else None
            except ValueError:
                raise HttpError(400, "עריכה לא תקינה") from None
            order["files"].append({"name": name, "kind": kind, "stored": f"{n + 1:04d}_{safe_name(name)}",
                                   "size": number(f.get("size"), 0, 2**40, True), "received": False,
                                   "pages": 1 if kind == "photo" else None, "error": "", "edit": edit,
                                   "only": page_list(f.get("only")) if media.is_pdf(name) else None})
        for ln in lines:
            if not isinstance(ln, dict):
                raise HttpError(400, "בקשה לא תקינה")
            n = number(ln.get("file"), 0, len(files) - 1, True)
            p = self.product(ln.get("product"))
            kind = order["files"][n]["kind"]
            if kind != "other" and (not p or p["kind"] != kind):
                raise HttpError(400, "גודל ההדפסה כבר לא קיים, בחרו שוב")
            order["lines"].append({"file": n, "product": p["id"] if kind != "other" else None,
                                   "product_name": p["name"] if kind != "other" else "לטיפול בדלפק",
                                   "price": p["price"] if kind != "other" else None,
                                   "copies": number(ln.get("copies"), 1, 999, True),
                                   "crop": crop_rect(ln.get("crop")) if kind == "photo" else None,
                                   "state": "manual" if kind == "other" else "pending", "error": ""})
        order["edited"] = any(f["edit"] for f in order["files"]) or any(ln["crop"] for ln in order["lines"])
        with self.lock:  # one running number for all the stations, like the shop's previous system
            day = datetime.now().strftime("%Y%m%d")
            n = max(1, int(self.settings["next_number"]))
            while (self.orders / f"{day}-{n:03d}").exists():
                n += 1
            self.settings["next_number"] = n + 1
            self.save_settings()
            order["number"], order["id"] = n, f"{day}-{n:03d}"
            (self.orders / order["id"] / "files").mkdir(parents=True)
            self.save(order)
            self.live[order["id"]] = order
        return order

    def create_from_phone(self, body):
        files = body.get("files")
        if not isinstance(files, list) or len(files) > PHONE_MAX_FILES:
            raise HttpError(400, f"אפשר לשלוח עד {PHONE_MAX_FILES} קבצים בהזמנה")
        sizes = [number(f.get("size") if isinstance(f, dict) else None, 1, 2**40, True) for f in files]
        if max(sizes, default=0) > PHONE_MAX_FILE:
            raise HttpError(400, "אחד הקבצים גדול מדי לשליחה מהטלפון")
        missing = self.details_missing(text(body.get("name"), 60), text(body.get("phone"), 30))
        if missing:
            raise HttpError(400, missing)
        if shutil.disk_usage(self.orders).free < sum(sizes) + 2 * 2**30 or sum(
                o["status"] == "uploading" and "secret" in o for o in list(self.live.values())) >= PHONE_MAX_UPLOADING:
            raise HttpError(503, "אי אפשר לקבל הזמנות מהטלפון כרגע, פנו לדלפק")
        return self.create({**body, "station": "טלפון"}, secret=secrets.token_urlsafe(12))

    def receive(self, order, n, stream, length):
        if order["status"] != "uploading":
            raise HttpError(409, "ההזמנה כבר נשלחה")
        if not 0 <= n < len(order["files"]):
            raise HttpError(404, "קובץ לא קיים")
        f = order["files"][n]
        if length != f["size"]:
            raise HttpError(400, "גודל הקובץ לא תואם")
        dest = self.file_path(order, n)
        part = dest.with_name(dest.name + ".part")
        digest, left = hashlib.sha256(), length
        with open(part, "wb") as out:
            while left:
                chunk = stream.read(min(left, 1 << 20))
                if not chunk:
                    raise ConnectionError("upload cut")
                out.write(chunk)
                digest.update(chunk)
                left -= len(chunk)
        os.replace(part, dest)
        f["received"] = True
        return digest.hexdigest()

    def commit(self, order):
        with self.lock:
            if order["status"] == "uploading":
                if not all(f["received"] for f in order["files"]):
                    raise HttpError(409, "לא כל הקבצים הגיעו")
                order["status"] = "new"
                self.price(order)
                self.save(order)
                self.jobs.put(("prepare", order["id"], None))
                log.info("order %s received from %s", order["id"], order["station"])
        return order

    @staticmethod
    def price(order):
        """None while something can only be priced at the counter."""
        total = 0
        for ln in order["lines"]:
            pages = order["files"][ln["file"]]["pages"]
            if not ln["price"] or pages is None:
                order["total"] = None
                return
            total += ln["price"] * pages * ln["copies"]
        order["total"] = round(total, 2)

    # --- printing
    def enqueue(self, order, wanted=None):
        with self.lock:
            if order["status"] == "uploading":
                raise HttpError(409, "ההזמנה עוד לא התקבלה")
            count = 0
            for i, ln in enumerate(order["lines"]):
                chosen = i in wanted if wanted is not None else ln["state"] in ("pending", "error")
                if chosen and ln["state"] not in ("manual", "queued", "printing"):
                    ln["state"], ln["error"] = "queued", ""
                    self.jobs.put(("print", order["id"], i))
                    count += 1
            self.save(order)
        return count

    def worker(self):
        while True:
            job, oid, i = self.jobs.get()
            order = self.live.get(oid)
            if not order:
                continue
            try:
                self.prepare(order) if job == "prepare" else self.print_line(order, order["lines"][i])
            except Exception:
                log.exception("job failed: %s %s", job, oid)

    def prepare(self, order):
        for n, f in enumerate(order["files"]):
            if f["kind"] == "doc" and f["pages"] is None:
                try:
                    count = media.pdf_page_count(self.printable(order, n))
                    if f.get("only"):  # the customer chose some of the pages: only these are printed and paid for
                        f["only"] = [i for i in f["only"] if i < count] or None
                    f["pages"], f["error"] = len(f["only"]) if f.get("only") else count, ""
                except media.MediaError as e:
                    f["error"] = str(e)
        with self.lock:
            if order["id"] not in self.live:
                return
            self.price(order)
            self.save(order)
        if self.settings["slip_when"] == "arrive" and not order.get("slip"):
            self.want_slip(order)
        if self.settings["auto_print"] and all(ln["state"] in ("pending", "manual") for ln in order["lines"]):
            self.enqueue(order)

    def want_slip(self, order, asked=False):
        if not self.settings["slip_printer"]:
            if asked:
                raise HttpError(400, "לא נבחרה מדפסת פתקים בהגדרות")
            return
        order["slip"] = {"state": "queued", "error": ""}
        self.slips.put(order["id"])

    def slip_worker(self):
        while True:
            order = self.live.get(self.slips.get())
            if not order:
                continue
            try:
                for _ in range(self.settings["slip_copies"]):
                    printing.print_slip(self.settings["slip_printer"], lambda w: slip.render(order, self.settings, w),
                                        f"פתק הזמנה {order['number']}", self.data / "print_output")
                order["slip"] = {"state": "printed", "error": ""}
            except Exception as e:
                log.exception("slip failed")
                order["slip"] = {"state": "error", "error": str(e)}
            with self.lock:
                if order["id"] in self.live:
                    self.save(order)

    def export_dir(self, order):
        return Path(self.settings["jpg_dir"]) / order["id"]

    def print_line(self, order, ln):
        ln["state"] = "printing"
        n = ln["file"]
        try:
            p = self.product(ln["product"])
            if not p:
                raise media.MediaError("גודל ההדפסה נמחק מההגדרות")
            path = self.printable(order, n)
            f = order["files"][n]
            if f["kind"] == "photo":  # paper type and frame are the customer's choice for the whole order
                p = {**p, "border": order.get("border", "none")}
            if f["kind"] == "doc":
                dpi = min(printing.MAX_DPI, 300)
                px = int(max(p["w_mm"], p["h_mm"]) / 25.4 * dpi)
                pages = [lambda i=i: media.pdf_page(path, i, px)
                         for i in f.get("only") or range(media.pdf_page_count(path))]
                fill = False
            else:
                crop, edit = ln.get("crop"), f.get("edit")
                pages = [lambda: media.crop_photo(media.apply_edit(media.open_photo(path), edit), crop)]
                fill = bool(crop) or order["fill"]  # a cropped picture already has the paper's shape
            ln["via"] = "jpg" if p["printer"] == printing.JPG else "printer"
            if ln["via"] == "jpg":
                folder = self.export_dir(order)
                order["jpg"] = str(folder)
                size = ascii_name(p["name"], f"{p['w_mm']:g}x{p['h_mm']:g}mm")
                if f["kind"] == "photo" and self.paper_code(order):  # e.g. 10x15_matte
                    size += "_" + self.paper_code(order)
                stem = ascii_name(Path(order["files"][n]["name"]).stem, "photo")
                # The lab printer writes the file name on the back of each print: that is how the order number
                # gets there. Same shape as the shop's previous system: original name, ^, order number.
                printing.export_jpg(pages, p, ln["copies"], fill, folder / size,
                                    f"{stem}^{order['number']:05d}_{order['lines'].index(ln) + 1:03d}")
            else:
                printing.print_pages(pages, p, ln["copies"], fill, " - ".join(
                    x for x in (f"הזמנה {order['number']}", order.get("paper") if f["kind"] == "photo" else "", f["name"]) if x),
                    self.data / "print_output")
            ln["state"], ln["error"] = "printed", ""
        except Exception as e:
            if not isinstance(e, media.MediaError):
                log.exception("print failed")
            ln["state"], ln["error"] = "error", str(e) if isinstance(e, media.MediaError) else f"שגיאה: {e}"
        with self.lock:
            if order["id"] not in self.live:
                return
            if order["status"] == "new" and all(x["state"] in ("printed", "manual") for x in order["lines"]):
                order["status"] = "printed"
                if self.settings["slip_when"] == "printed" and not order.get("slip"):
                    self.want_slip(order)
            self.save(order)

    # --- housekeeping
    def delete(self, order):
        with self.lock:
            if any(ln["state"] in ("queued", "printing") for ln in order["lines"]):
                raise HttpError(409, "ההזמנה בהדפסה כרגע")
            self.live.pop(order["id"], None)
            shutil.rmtree(self.orders / order["id"], ignore_errors=True)
            if order.get("jpg") and Path(order["jpg"]).name == order["id"]:  # only the folder made for this order
                shutil.rmtree(order["jpg"], ignore_errors=True)

    def cleaner(self):
        while True:
            now = datetime.now()
            for o in list(self.live.values()):
                age = (now - datetime.fromisoformat(o["created"])).total_seconds() / 86400
                expired = o["status"] == "done" and self.settings["keep_days"] and age > self.settings["keep_days"]
                if expired or (o["status"] == "uploading" and age > 1):
                    try:
                        self.delete(o)
                    except HttpError:
                        pass
            time.sleep(3600)

    def update_settings(self, body):
        items, seen = body.get("products"), set()
        if not isinstance(items, list) or not items:
            raise HttpError(400, "חייב להיות לפחות גודל הדפסה אחד")
        products = []
        for p in items:
            if not isinstance(p, dict) or p.get("kind") not in ("photo", "doc") or not text(p.get("name"), 40):
                raise HttpError(400, "לכל גודל צריך שם וסוג")
            pid = re.sub(r"[^\w-]", "", str(p.get("id") or ""))[:40] or secrets.token_hex(4)
            if pid in seen:
                raise HttpError(400, "גודל כפול")
            seen.add(pid)
            products.append({"id": pid, "name": text(p["name"], 40), "kind": p["kind"],
                             "w_mm": number(p.get("w_mm"), 20, 2000), "h_mm": number(p.get("h_mm"), 20, 2000),
                             "price": number(p.get("price") or 0, 0, 100000), "gray": bool(p.get("gray")),
                             "printer": text(p.get("printer"), 200), "paper": text(p.get("paper"), 100)})
        exit_code = text(body.get("exit_code", self.settings["exit_code"]), 20)
        if not re.fullmatch(r"[0-9]{4,8}", exit_code):
            raise HttpError(400, "קוד היציאה צריך להיות 4 עד 8 ספרות")
        slip_when = body.get("slip_when", self.settings["slip_when"])
        if slip_when not in ("arrive", "printed", "manual"):
            raise HttpError(400, "מועד הדפסת הפתק לא תקין")
        papers, names = [], set()
        for i, x in enumerate(body.get("papers", self.settings["papers"]) or []):
            name = text(x.get("name"), 30) if isinstance(x, dict) else ""
            if not name:
                continue
            if name in names:
                raise HttpError(400, "סוג נייר כפול")
            names.add(name)
            papers.append({"name": name, "code": ascii_name(text(x.get("code"), 30) or name, f"paper{i + 1}")})
        details = body.get("details", self.settings["details"])
        if details not in DETAILS:
            raise HttpError(400, "הגדרת פרטי הלקוח לא תקינה")
        jpg_dir = Path(text(body.get("jpg_dir"), 200) or self.settings["jpg_dir"])
        try:
            if not jpg_dir.is_absolute():
                raise OSError
            jpg_dir.mkdir(parents=True, exist_ok=True)
            probe = jpg_dir / ".check"
            probe.write_bytes(b"")
            probe.unlink()
        except OSError:
            raise HttpError(400, f"אי אפשר לשמור בתיקיית ה־JPG: {jpg_dir}") from None
        new = {"jpg_dir": str(jpg_dir), "slip_when": slip_when,
               "slip_printer": text(body.get("slip_printer", self.settings["slip_printer"]), 200), "exit_code": exit_code, "shop": text(body.get("shop"), 60) or DEFAULTS["shop"], "currency": text(body.get("currency"), 5) or "₪",
               "auto_print": bool(body.get("auto_print")), "keep_days": number(body.get("keep_days"), 0, 3650, True),
               "phone_enabled": bool(body.get("phone_enabled")), "wifi_name": text(body.get("wifi_name"), 32),
               "wifi_password": text(body.get("wifi_password"), 63), "products": products, "papers": papers,
               "details": details, "slip_note": text(body.get("slip_note", self.settings["slip_note"]), 120),
               "slip_copies": number(body.get("slip_copies", self.settings["slip_copies"]), 1, 3, True)}
        if "next_number" in body:  # sent only when staff changed it, so a stale page cannot set the count back
            new["next_number"] = number(body["next_number"], 1, 9_999_999, True)
        with self.lock:
            self.settings.update(new)
            self.save_settings()


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.168.255.255", 9))  # no packet is sent; only picks the network card
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def phone_info(settings, address):
    """What a screen needs to invite customers to order from their phone, or None when switched off."""
    if not settings["phone_enabled"]:
        return None
    url, wifi = f"http://{address}/p/{settings['phone_key']}", None
    if settings["wifi_name"]:
        password = settings["wifi_password"]
        wifi = {"name": settings["wifi_name"], "password": password, "qr": segno.helpers.make_wifi(
            settings["wifi_name"], password or None, "WPA" if password else None).svg_data_uri(scale=6, border=3, light="#fff")}
    return {"url": url, "qr": segno.make(url, micro=False).svg_data_uri(scale=6, border=3, light="#fff"), "wifi": wifi}


class MainHandler(Handler):
    shop = None
    thumbs = threading.Semaphore(4)

    def route(self, method, path, query):
        if path.startswith("/api/station/"):
            given = self.headers.get("X-Key") or ""
            if not hmac.compare_digest(given.encode(), self.shop.settings["key"].encode()):
                time.sleep(0.5)
                raise HttpError(401, "קוד החיבור שגוי")
            return self.station(method, path[len("/api/station/"):])
        if path.startswith(("/p/", "/api/phone/")):
            page = path.startswith("/p/")
            given = path[3:] if page else self.headers.get("X-Key") or ""
            if not self.shop.settings["phone_enabled"] or not hmac.compare_digest(
                    given.encode(), self.shop.settings["phone_key"].encode()):
                time.sleep(0.5)
                raise HttpError(403, "הקוד אינו בתוקף, סרקו שוב את הקוד שבחנות")
            return self.send_page("phone.html") if page and method == "GET" else self.station(
                method, path[len("/api/phone/"):], phone=True)
        if method == "GET" and path == "/logo.png":  # also shown on customers' phones
            return self.send_page("logo.png")
        self.require_local()
        self.admin(method, path, query)

    def upload_order(self, oid, phone):
        order = self.shop.get(oid)
        # Order ids are guessable, so a phone may only touch the order it opened itself.
        if phone and not hmac.compare_digest((self.headers.get("X-Order") or "").encode(),
                                             order.get("secret", "").encode() or b"-"):
            raise HttpError(404, "ההזמנה לא נמצאה")
        return order

    def send_frame(self, frame_id):
        with self.thumbs:  # one drawing at a time, like the thumbnails
            data = decor.frame_preview(frame_id)
        if not data:
            raise HttpError(404, "המסגרת לא נמצאה")
        return self.send_bytes(data, "image/jpeg", cache=True)

    def station(self, method, path, phone=False):
        shop = self.shop
        if method == "GET" and path == "config":
            s = shop.settings
            keep = ("id", "name", "kind", "price", "w_mm", "h_mm")
            return self.send_json({"shop": s["shop"], "currency": s["currency"], "details": s["details"],
                                   "papers": [x["name"] for x in s["papers"]], "frames": decor.frames(),
                                   # the address this station really reached us on, so phones can too
                                   **({} if phone else {"exit_code": s["exit_code"], "phone": phone_info(
                                       s, f"{self.connection.getsockname()[0]}:{self.server.server_port}")}),
                                   "products": [{k: p[k] for k in keep} for p in s["products"]]})
        m = re.fullmatch(rf"frame/({decor.ID})", path)
        if method == "GET" and m and not phone:  # phones only get the names
            return self.send_frame(m[1])
        if method == "POST" and path == "orders":
            if phone:
                o = shop.create_from_phone(self.json_body())
                return self.send_json({"id": o["id"], "secret": o["secret"]})
            return self.send_json({"id": shop.create(self.json_body())["id"]})
        m = re.fullmatch(r"orders/([\d-]+)/files/(\d+)", path)
        if method == "PUT" and m:
            digest = shop.receive(self.upload_order(m[1], phone), int(m[2]), self.rfile, self.length())
            self.body_read = True
            return self.send_json({"sha256": digest})
        m = re.fullmatch(r"orders/([\d-]+)/commit", path)
        if method == "POST" and m:
            self.json_body()
            o = shop.commit(self.upload_order(m[1], phone))
            return self.send_json({"number": o["number"], "total": o["total"]})
        raise HttpError(404, "לא נמצא")

    def admin(self, method, path, query):
        shop = self.shop
        if method == "GET":
            if path == "/":
                return self.send_page("main.html")
            if path == "/poster":
                return self.send_page("poster.html")
            if path == "/api/orders":
                with shop.lock:
                    return self.send_json([o for o in sorted(shop.live.values(), key=lambda o: o["id"], reverse=True)
                                           if o["status"] != "uploading"][:500])
            if path == "/api/settings":
                return self.send_json({**shop.settings, "address": f"{lan_ip()}:{self.server.server_port}",
                                       "phone": phone_info(shop.settings, f"{lan_ip()}:{self.server.server_port}"),
                                       "computer": socket.gethostname(), "printers": printing.printers(),
                                       "office": bool(media.find_soffice()), "frames": decor.frames(),
                                       "frames_dir": str(decor.FRAME_DIR.resolve()), "fonts_dir": str(decor.FONT_DIR),
                                       "fonts": [{k: f[k] for k in ("id", "name")} for f in decor.fonts()]})
            m = re.fullmatch(rf"/api/(frame|font)/({decor.ID})", path)
            if m and m[1] == "frame":
                return self.send_frame(m[2])
            if m:
                data = decor.font_sample(m[2])
                if not data:
                    raise HttpError(404, "הפונט לא נמצא")
                return self.send_bytes(data, "image/png", cache=True)
            if path == "/api/papers":
                if query.get("printer") not in printing.printers():
                    return self.send_json([])
                return self.send_json(printing.papers(query["printer"]))
            m = re.fullmatch(r"/api/orders/([\d-]+)/thumb/(\d+)", path)
            if m:
                order, n = shop.get(m[1]), int(m[2])
                if n >= len(order["files"]) or order["files"][n]["kind"] == "other":
                    raise HttpError(404, "אין תצוגה")
                size = 1400 if query.get("big") else 260
                line = int(query["line"]) if query.get("line", "").isdecimal() else -1
                ln = order["lines"][line] if 0 <= line < len(order["lines"]) else {}
                crop = ln.get("crop") if ln.get("file") == n else None
                cache = shop.orders / order["id"] / "thumbs" / f"{n}_{size}{f'_line{line}' if crop else ''}.jpg"
                if not cache.exists():
                    with self.thumbs:
                        try:
                            data = media.thumbnail(shop.printable(order, n), size, crop, order["files"][n].get("edit"))
                        except media.MediaError as e:
                            raise HttpError(422, str(e)) from e
                    cache.parent.mkdir(exist_ok=True)
                    cache.write_bytes(data)
                return self.send_bytes(cache.read_bytes(), "image/jpeg", cache=True)
        if method == "POST":
            body = self.json_body()
            if path == "/api/settings":
                shop.update_settings(body)
                return self.send_json({"ok": True})
            m = re.fullmatch(r"/api/orders/([\d-]+)/(print|status|delete|folder|slip)", path)
            if m:
                order = shop.get(m[1])
                if m[2] == "print":
                    lines = body.get("lines")
                    wanted = {i for i in lines if isinstance(i, int)} if isinstance(lines, list) else None
                    return self.send_json({"queued": shop.enqueue(order, wanted)})
                if m[2] == "status":
                    if body.get("status") not in ("new", "printed", "done"):
                        raise HttpError(400, "מצב לא תקין")
                    with shop.lock:
                        order["status"] = body["status"]
                        shop.save(order)
                elif m[2] == "delete":
                    shop.delete(order)
                elif m[2] == "slip":
                    shop.want_slip(order, asked=True)
                elif hasattr(os, "startfile"):  # opens the folder only, never a customer's file
                    folder = Path(order["jpg"]) if body.get("jpg") and order.get("jpg") else \
                        shop.orders / order["id"] / "files"
                    if not folder.is_dir():
                        raise HttpError(404, "התיקייה כבר לא קיימת")
                    os.startfile(folder)
                return self.send_json({"ok": True})
        raise HttpError(404, "לא נמצא")


def make_server(data, port=PORT, host="0.0.0.0"):
    handler = type("BoundMain", (MainHandler,), {"shop": Shop(data)})
    return Server((host, port), handler)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default=ROOT / "data")
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--no-browser", action="store_true")
    a = ap.parse_args()
    setup_logging(Path(a.data) / "main.log")
    url = f"http://127.0.0.1:{a.port}/"
    with socket.socket() as probe:  # already running: just show the window
        running = probe.connect_ex(("127.0.0.1", a.port)) == 0
    if running:
        open_url(url, app=True)
        sys.exit(0)
    server = make_server(a.data, a.port)
    log.info("main computer ready: %s", url)
    if not a.no_browser:
        open_url(url, app=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
