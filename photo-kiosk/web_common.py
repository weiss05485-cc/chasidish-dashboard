"""Small shared HTTP layer (standard library only)."""
import json
import logging
import logging.handlers
import mimetypes
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
WEB = ROOT / "web"
log = logging.getLogger("photo")


def setup_logging(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    handlers = [logging.handlers.RotatingFileHandler(path, maxBytes=2_000_000, backupCount=3, encoding="utf-8")]
    if sys.stderr:  # None under pythonw.exe
        handlers.append(logging.StreamHandler())
    logging.basicConfig(level=logging.INFO, handlers=handlers, format="%(asctime)s %(levelname)s %(message)s")


def write_json(path, data):
    """Atomic, so a power cut never leaves half a file."""
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def read_json(path, default):
    try:
        return json.loads(path.read_text("utf-8"))
    except FileNotFoundError:
        return default


class HttpError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = sys.platform != "win32"  # on Windows it would let two copies share the port


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 60

    def route(self, method, path, query):
        raise NotImplementedError

    def _run(self):
        from urllib.parse import parse_qs, unquote, urlsplit
        self.body_read = False
        try:
            u = urlsplit(self.path)
            query = {k: v[0] for k, v in parse_qs(u.query).items()}
            self.route(self.command, unquote(u.path), query)
        except HttpError as e:
            self.close_connection |= not self.body_read
            self.send_json({"error": str(e)}, e.status)
        except (ConnectionError, TimeoutError):
            self.close_connection = True
        except Exception:
            log.exception("request failed: %s", self.command)
            self.close_connection = True
            try:
                self.send_json({"error": "שגיאה פנימית"}, 500)
            except OSError:
                pass

    do_GET = do_POST = do_PUT = _run

    def log_message(self, *args):
        pass

    def length(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if n < 0:
            raise HttpError(400, "בקשה לא תקינה")
        return n

    def json_body(self, limit=8_000_000):
        n = self.length()
        if n > limit:
            raise HttpError(413, "הבקשה גדולה מדי")
        data = self.rfile.read(n)
        self.body_read = True
        try:
            body = json.loads(data or b"{}")
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise HttpError(400, "בקשה לא תקינה")
        return body

    def send_bytes(self, data, ctype, status=200, cache=False):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "private, max-age=3600" if cache else "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)

    def send_json(self, data, status=200):
        self.send_bytes(json.dumps(data, ensure_ascii=False).encode(), "application/json; charset=utf-8", status)

    def send_page(self, name):
        ctype = mimetypes.guess_type(name)[0] or "text/html"
        if ctype.startswith("image/"):
            return self.send_bytes((WEB / name).read_bytes(), ctype, cache=True)
        self.send_bytes((WEB / name).read_bytes(), f"{ctype}; charset=utf-8")

    def require_local(self):
        """Only this computer's own pages: blocks the LAN, other websites and DNS rebinding."""
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
        if self.client_address[0] != "127.0.0.1" or host not in ("127.0.0.1", "localhost"):
            raise HttpError(403, "הגישה מותרת רק מהמחשב עצמו")
        if self.command != "GET" and self.headers.get("X-App") != "1":
            raise HttpError(403, "בקשה לא מורשית")


def close_kiosk(profile):
    """Close the full-screen Edge that uses this profile, and no other browser window."""
    import subprocess
    if sys.platform != "win32":
        return
    script = (
        "$p = @(Get-CimInstance Win32_Process -Filter \"Name='msedge.exe'\" | "
        "Where-Object { $_.CommandLine -and $_.CommandLine.Contains($env:KIOSK_PROFILE) } | "
        "ForEach-Object { Get-Process -Id $_.ProcessId -ErrorAction SilentlyContinue });"
        "$p | ForEach-Object { [void]$_.CloseMainWindow() }; Start-Sleep -Milliseconds 1500;"
        "$p | Stop-Process -Force -ErrorAction SilentlyContinue")
    try:
        subprocess.run(["powershell", "-NoProfile", "-Command", script], timeout=40, capture_output=True,
                       env={**os.environ, "KIOSK_PROFILE": str(profile)}, creationflags=subprocess.CREATE_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        log.exception("could not close the kiosk window")


def open_url(url, kiosk_profile=None, app=False):
    """Open in the default browser; full-screen Edge with its own profile for kiosks;
    or (app) an Edge window of its own, without tabs and address bar, like a regular program."""
    import subprocess
    import webbrowser
    if (kiosk_profile or app) and sys.platform == "win32":
        for base in ("ProgramFiles(x86)", "ProgramFiles"):
            edge = Path(os.environ.get(base, ""), "Microsoft", "Edge", "Application", "msedge.exe")
            if edge.exists():
                how = (["--kiosk", url, "--edge-kiosk-type=fullscreen", "--no-first-run", "--disable-pinch",
                        f"--user-data-dir={kiosk_profile}"] if kiosk_profile else [f"--app={url}"])
                subprocess.Popen([str(edge), *how])
                return
    threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
