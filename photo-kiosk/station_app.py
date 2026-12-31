"""Customer station: detects a memory card, shows its files, sends the choice to the main computer."""
import argparse
import hashlib
import hmac
import http.client
import json
import os
import re
import socket
import sys
import threading
import time
import urllib.parse
from pathlib import Path

import decor
import media
from web_common import (ROOT, Handler, HttpError, Server, close_kiosk, log, open_url, read_json, setup_logging,
                        write_json)

PORT = 8378
MAX_FILES = 30000
SKIP_DIRS = {"system volume information", "$recycle.bin", "lost.dir", "found.000", "android"}


# --- drives ---------------------------------------------------------------
def _windows_drives():
    import ctypes
    k = ctypes.windll.kernel32
    k.SetErrorMode(1)  # no "insert a disk" pop-ups for empty card-reader slots
    mask, found = k.GetLogicalDrives(), {}
    for i in range(26):
        root = f"{chr(65 + i)}:\\"
        if not mask >> i & 1:
            continue
        kind = k.GetDriveTypeW(root)
        if kind not in (2, 3, 5):  # removable, fixed, CD/DVD
            continue
        label, serial = ctypes.create_unicode_buffer(261), ctypes.c_ulong()
        if k.GetVolumeInformationW(root, label, 261, ctypes.byref(serial), None, None, None, 0):
            found[f"{root}|{serial.value}"] = {"path": root, "label": label.value, "fixed": kind == 3}
    return found


class Drives:
    """Cards and sticks; also external hard disks that were plugged in after start-up."""

    def __init__(self, folders):
        self.folders = folders  # test mode: plain folders act as cards
        self.internal = {k for k, d in self._raw().items() if d["fixed"]}

    def _raw(self):
        if self.folders:
            return {f: {"path": f, "label": Path(f).name, "fixed": False} for f in self.folders if os.path.isdir(f)}
        return _windows_drives() if sys.platform == "win32" else {}

    def now(self):
        return {k: d for k, d in self._raw().items() if k not in self.internal}


def scan(root, add, cancelled):
    """Walk the card. RAW+JPG pairs of the same shot are shown once (the JPG)."""
    count = 0
    for folder, dirs, names in os.walk(root):
        if cancelled():
            return
        dirs[:] = [d for d in dirs if not d.startswith((".", "$")) and d.lower() not in SKIP_DIRS]
        developed = {os.path.splitext(n)[0].lower() for n in names if media.ext(n) in media.PHOTO}
        for name in names:
            kind = media.kind(name)
            if not kind or name.startswith((".", "~$")):
                continue
            if media.ext(name) in media.RAW and os.path.splitext(name)[0].lower() in developed:
                continue
            path = os.path.join(folder, name)
            try:
                st = os.stat(path)
            except OSError:
                continue
            if not st.st_size or os.path.islink(path):
                continue
            add({"path": path, "name": name, "kind": kind, "size": st.st_size, "mtime": st.st_mtime,
                 "folder": os.path.relpath(folder, root).replace("\\", "/")})
            count += 1
            if count >= MAX_FILES:
                return


# --- main computer --------------------------------------------------------
class Remote:
    def __init__(self, address, key):
        host, _, port = address.partition(":")
        self.host, self.port, self.key = host, int(port or 8377), key

    def call(self, method, path, body=None, length=None, timeout=60, raw=False):
        conn = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        try:
            headers = {"X-Key": self.key}
            if length is not None:
                headers["Content-Length"] = str(length)
            elif method == "POST":
                body = json.dumps(body or {}).encode()
            conn.request(method, "/api/station/" + path, body, headers)
            r = conn.getresponse()
            data = r.read()
            if raw and r.status == 200:
                return data
            data = json.loads(data or b"{}")
        except (OSError, http.client.HTTPException, ValueError) as e:
            raise ConnectionError("אין חיבור למחשב הראשי") from e
        finally:
            conn.close()
        if r.status != 200:
            raise HttpError(r.status, data.get("error") or "שגיאה במחשב הראשי")
        return data


class CardError(Exception):
    pass


class HashingFile:
    """File body for http.client that hashes and reports what was sent."""

    def __init__(self, path, progress):
        self.f, self.digest, self.progress = open(path, "rb"), hashlib.sha256(), progress

    def read(self, n=-1):
        try:
            data = self.f.read(1 << 20)
        except OSError as e:
            raise CardError from e
        self.digest.update(data)
        self.progress(len(data))
        return data


# --- state ----------------------------------------------------------------
class Station:
    def __init__(self, data, folders=()):
        self.config_path = Path(data) / "station.json"
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        self.config = read_json(self.config_path, {})
        self.drives = Drives(list(folders))
        self.lock = threading.RLock()
        self.shop, self.online, self.problem = None, False, ""
        self.session, self.frames = 0, {}
        self.wrong_codes, self.locked_until = 0, 0.0
        self.quit = lambda: None  # set by main()
        self.clear()
        threading.Thread(target=self.poll_main, daemon=True).start()

    def clear(self):
        with self.lock:
            self.session += 1
            self.drive, self.files, self.scanned, self.thumbs, self.sending = None, [], False, {}, None
            self.base = None

    def remote(self):
        return Remote(self.config["main"], self.config["key"])

    def refresh(self):
        try:
            self.accept(self.remote().call("GET", "config", timeout=5))
        except (ConnectionError, HttpError) as e:
            self.online, self.problem = False, str(e)

    def accept(self, shop):
        """Settings from the main computer. The exit code is kept apart: the customer's page never gets it."""
        code = shop.pop("exit_code", None)
        if code and code != self.config.get("exit_code"):
            self.config = {**self.config, "exit_code": code}
            write_json(self.config_path, self.config)  # so it also works while the main computer is off
        if shop.get("frames") != (self.shop or {}).get("frames"):
            self.frames = {}  # the shop added or changed a frame
        self.shop, self.online, self.problem = shop, True, ""

    def check_exit(self, code):
        with self.lock:
            if self.sending and self.sending["state"] == "sending":
                raise HttpError(409, "שליחה בעיצומה, נסו שוב בעוד רגע")
            wanted = self.config.get("exit_code")
            if not wanted:  # not connected yet: nothing to protect
                return
            if time.monotonic() < self.locked_until:
                raise HttpError(429, "יותר מדי ניסיונות. נסו שוב בעוד דקה")
            if not hmac.compare_digest(str(code or "").encode(), wanted.encode()):
                self.wrong_codes += 1
                if self.wrong_codes >= 5:
                    self.wrong_codes, self.locked_until = 0, time.monotonic() + 60
                raise HttpError(403, "קוד שגוי")
            self.wrong_codes = 0

    def poll_main(self):
        while True:
            if self.config:
                self.refresh()
            time.sleep(5)

    def setup(self, body):
        if self.config:
            raise HttpError(403, "העמדה כבר מוגדרת")
        main = str(body.get("main") or "").strip()
        if not re.fullmatch(r"[\w.-]+(:\d{1,5})?", main):
            raise HttpError(400, "כתובת לא תקינה")
        config = {"main": main, "key": str(body.get("key") or "").strip().upper(),
                  "station": str(body.get("station") or "").strip()[:40] or socket.gethostname()}
        if not config["key"].isalnum() or not config["key"].isascii():
            raise HttpError(400, "קוד החיבור לא תקין")
        try:
            shop = Remote(main, config["key"]).call("GET", "config", timeout=5)
        except ConnectionError as e:
            raise HttpError(502, str(e)) from e
        write_json(self.config_path, config)
        self.config = config
        self.accept(shop)

    def state(self):
        drives = self.drives.now()
        with self.lock:
            if self.drive and self.drive not in drives and not self.sending:
                self.clear()  # card pulled out: forget everything about this customer
            return {"configured": bool(self.config), "station": self.config.get("station"),
                    "online": self.online, "problem": self.problem, "shop": self.shop, "session": self.session,
                    "drives": [{"id": k, "label": d["label"], "path": d["path"]} for k, d in drives.items()],
                    "drive": self.drive, "exit_needs_code": bool(self.config.get("exit_code")), "present": self.drive in drives, "scanned": self.scanned,
                    "count": len(self.files), "sending": self.sending,
                    "fonts": [{k: f[k] for k in ("id", "name")} for f in decor.fonts()]}

    def open(self, drive_id):
        drive = self.drives.now().get(drive_id)
        if not drive:
            raise HttpError(404, "הכרטיס הוצא")
        with self.lock:
            if self.sending and self.sending["state"] == "sending":
                raise HttpError(409, "שליחה בעיצומה")
            self.clear()
            self.drive = drive_id
            session, files = self.session, self.files

        def run():
            scan(drive["path"], files.append, lambda: self.session != session)
            with self.lock:
                if self.session == session:
                    self.scanned = True
        threading.Thread(target=run, daemon=True).start()
        return session

    def file(self, session, n):
        with self.lock:
            if session != self.session or not 0 <= n < len(self.files):
                raise HttpError(404, "הקובץ לא זמין")
            return self.files[n]

    def frame(self, frame_id):
        """Picture of a decorative frame. The main computer draws it, so the shop's own frames show too."""
        if frame_id not in self.frames:
            try:
                data = self.remote().call("GET", "frame/" + urllib.parse.quote(frame_id), timeout=8, raw=True)
            except (ConnectionError, HttpError):
                return None
            if len(self.frames) > 200:
                self.frames.clear()
            self.frames[frame_id] = data
        return self.frames[frame_id]

    def thumbnail(self, session, n, size, edit=None, page=0):
        f = self.file(session, n)
        cache = self.thumbs  # in memory only: nothing of the customer's stays on the station's disk
        key = (n, size, json.dumps(edit, sort_keys=True), page)
        if size > 1000 and edit and f["kind"] == "photo":
            # the edit window asks again on every change: keep the opened picture, not every result
            with self.lock:
                held = self.base if self.base and self.base[0] == (self.session, n) else None
            if not held:
                held = ((session, n), media.open_photo(f["path"], size))
                held[1].thumbnail((size, size))
                with self.lock:
                    if session == self.session:
                        self.base = held
            return media.thumbnail(None, size, edit=edit, base=held[1])
        if key not in cache:
            data = media.thumbnail(f["path"], size, edit=edit if f["kind"] == "photo" else None, page=page)
            if len(cache) > 3000:
                cache.clear()
            cache[key] = data
            return data
        return cache[key]

    # --- sending
    def send(self, body):
        with self.lock:
            if self.sending and self.sending["state"] == "sending":
                raise HttpError(409, "שליחה בעיצומה")
            wanted = body.get("lines")
            if body.get("session") != self.session or not isinstance(wanted, list) or not wanted:
                raise HttpError(400, "לא נבחרו קבצים")
            edits = body.get("edits") if isinstance(body.get("edits"), dict) else {}
            only = body.get("pages") if isinstance(body.get("pages"), dict) else {}  # chosen PDF pages, file -> [page, ...]
            index, files, lines = {}, [], []
            for ln in wanted:
                n = ln.get("file") if isinstance(ln, dict) else None
                if not isinstance(n, int):
                    raise HttpError(400, "בקשה לא תקינה")
                f = self.file(self.session, n)
                if n not in index:
                    index[n] = len(files)
                    files.append(f)
                lines.append({"file": index[n], "product": ln.get("product"), "copies": ln.get("copies"),
                              "crop": ln.get("crop")})
            try:
                cleaned = [media.clean_edit(edits.get(str(n))) for n in index]
            except ValueError:
                raise HttpError(400, "עריכה לא תקינה") from None
            order = {"station": self.config["station"], "name": body.get("name"), "phone": body.get("phone"),
                     "fill": bool(body.get("fill", True)), "paper": body.get("paper"), "border": body.get("border"),
                     "lines": lines,
                     "files": [{"name": f["name"], "size": f["size"], "edit": e, "only": only.get(str(n))}
                               for n, f, e in zip(index, files, cleaned)]}
            self.sending = {"state": "sending", "sent": 0, "total": sum(f["size"] for f in files) or 1,
                            "number": None, "price": None, "error": ""}
            progress = self.sending
        threading.Thread(target=self._send, args=(order, files, progress), daemon=True).start()

    def _send(self, order, files, progress):
        try:
            remote = self.remote()
            oid = remote.call("POST", "orders", order)["id"]
            done = 0
            for n, f in enumerate(files):
                self._send_file(remote, f"orders/{oid}/files/{n}", f, progress, done)
                done += f["size"]
            for attempt in range(4):  # commit is safe to repeat
                try:
                    result = remote.call("POST", f"orders/{oid}/commit")
                    break
                except ConnectionError:
                    if attempt == 3:
                        raise
                    time.sleep(2)
            progress.update(state="done", sent=progress["total"], number=result["number"], price=result["total"])
        except CardError:
            progress.update(state="error", error="לא ניתן לקרוא מהכרטיס. ודאו שהוא מחובר ונסו שוב")
        except (ConnectionError, HttpError) as e:
            progress.update(state="error", error=str(e))
        except Exception:
            log.exception("send failed")
            progress.update(state="error", error="השליחה נכשלה, נסו שוב או פנו לדלפק")

    @staticmethod
    def _send_file(remote, path, f, progress, done):
        for attempt in range(4):
            progress["sent"] = done

            def advance(n):
                progress["sent"] += n
            try:
                body = HashingFile(f["path"], advance)
            except OSError as e:
                raise CardError from e
            try:
                if os.fstat(body.f.fileno()).st_size != f["size"]:
                    raise CardError
                reply = remote.call("PUT", path, body, f["size"])
                if reply["sha256"] == body.digest.hexdigest():
                    return
                log.warning("checksum mismatch, resending")
            except ConnectionError:
                if attempt == 3:
                    raise
            finally:
                body.f.close()
            time.sleep(1 + attempt * 2)
        raise ConnectionError("הקובץ לא הגיע תקין למחשב הראשי")


class StationHandler(Handler):
    st = None
    slots = threading.Semaphore(4)

    def route(self, method, path, query):
        self.require_local()
        st = self.st
        if method == "GET":
            if path == "/":
                return self.send_page("station.html")
            if path == "/logo.png":
                return self.send_page("logo.png")
            if path == "/api/state":
                return self.send_json(st.state())
            if path == "/api/files":
                with st.lock:
                    return self.send_json({"session": st.session, "files": [
                        {k: f[k] for k in ("name", "kind", "folder", "mtime", "size")} for f in st.files]})
            m = re.fullmatch(rf"/api/(frame|font)/({decor.ID})", path)
            if m:
                data = st.frame(m[2]) if m[1] == "frame" else decor.font_sample(m[2])
                if not data:
                    raise HttpError(404, "לא נמצא")
                return self.send_bytes(data, "image/jpeg" if m[1] == "frame" else "image/png", cache=True)
            m = re.fullmatch(r"/api/(thumb|pages|dims)/(\d+)/(\d+)", path)
            if m:
                session, n = int(m[2]), int(m[3])
                f = st.file(session, n)
                can_show = f["kind"] == "photo" or media.is_pdf(f["name"])
                if not can_show:
                    raise HttpError(404, "אין תצוגה")
                with self.slots:
                    try:
                        if m[1] == "pages":
                            return self.send_json({"pages": 1 if f["kind"] == "photo"
                                                   else media.pdf_page_count(f["path"])})
                        if m[1] == "dims":  # for the "low quality for this size" warning
                            if f["kind"] != "photo":
                                raise HttpError(404, "אין מידות")
                            return self.send_json({"size": media.photo_size(f["path"])})
                        try:
                            edit = media.clean_edit(json.loads(query["edit"])) if query.get("edit") else None
                        except ValueError:
                            raise HttpError(400, "עריכה לא תקינה") from None
                        page = int(query["page"]) if query.get("page", "").isdecimal() else 0
                        data = st.thumbnail(session, n, 1400 if query.get("big") else 300, edit, min(page, 100000))
                    except media.MediaError as e:
                        raise HttpError(422, str(e)) from e
                return self.send_bytes(data, "image/jpeg", cache=True)
        if method == "POST":
            body = self.json_body()
            if path == "/api/setup":
                st.setup(body)
            elif path == "/api/open":
                return self.send_json({"session": st.open(body.get("drive"))})
            elif path == "/api/send":
                st.send(body)
            elif path == "/api/exit":
                st.check_exit(body.get("code"))
                self.send_json({"ok": True})
                threading.Thread(target=st.quit, daemon=True).start()
                return
            elif path == "/api/reset":
                with st.lock:
                    if st.sending and st.sending["state"] == "sending":
                        raise HttpError(409, "שליחה בעיצומה")
                    st.clear()
            elif path == "/api/dismiss":
                with st.lock:
                    if st.sending and st.sending["state"] == "error":
                        st.sending = None
            else:
                raise HttpError(404, "לא נמצא")
            return self.send_json({"ok": True})
        raise HttpError(404, "לא נמצא")


def make_server(data, port=PORT, folders=()):
    handler = type("BoundStation", (StationHandler,), {"st": Station(data, folders)})
    return Server(("127.0.0.1", port), handler)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default=ROOT / "station_data")
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--card", action="append", default=[], help="treat this folder as a memory card (testing)")
    ap.add_argument("--window", action="store_true", help="normal browser window instead of full screen")
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--reset", action="store_true", help="forget the connection to the main computer")
    a = ap.parse_args()
    data = Path(a.data).resolve()
    setup_logging(data / "station.log")
    if a.reset:
        (data / "station.json").unlink(missing_ok=True)
    url = f"http://127.0.0.1:{a.port}/"
    profile = None if a.window else data / "browser"
    with socket.socket() as probe:
        running = probe.connect_ex(("127.0.0.1", a.port)) == 0
    if running:
        open_url(url, profile)
        sys.exit(0)
    server = make_server(data, a.port, a.card)
    log.info("station ready: %s", url)
    def leave():
        log.info("closed by staff")
        time.sleep(0.3)  # let the page receive its answer
        if profile:
            close_kiosk(profile)
        os._exit(0)
    server.RequestHandlerClass.st.quit = leave
    if not a.no_browser:
        open_url(url, profile)
    server.serve_forever()


if __name__ == "__main__":
    main()
