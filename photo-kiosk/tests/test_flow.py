"""End-to-end over real HTTP: card folder -> station -> main computer -> printed output."""
import io
import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import decor
import main_app
import media
import printing
import slip
import station_app


def call(url, body=None, headers=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data, {"X-App": "1", **(headers or {})})
    try:
        with urllib.request.urlopen(req) as r:
            raw = r.read()
            return r.status, json.loads(raw) if "json" in r.headers["Content-Type"] else raw
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def wait(check, seconds=60):
    end = time.time() + seconds
    while time.time() < end:
        value = check()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("timed out")


def make_card(card):
    (card / "DCIM").mkdir(parents=True)
    halves = Image.new("RGB", (900, 600), "red")
    halves.paste("blue", (450, 0, 900, 600))
    exif = Image.Exif()
    exif[0x0112] = 6
    halves.save(card / "DCIM" / "תמונה 1.JPG", exif=exif, quality=95)
    halves.save(card / "DCIM" / "a.png")
    halves.save(card / "DCIM" / "b.tif")
    halves.save(card / "DCIM" / "c.webp")
    if media.pillow_heif:
        halves.save(card / "DCIM" / "d.heic")
    halves.save(card / "doc.pdf", save_all=True, append_images=[halves])
    (card / "DCIM" / "clip.mp4").write_bytes(b"video")
    (card / "DCIM" / "broken.jpg").write_bytes(b"not an image")
    (card / "DCIM" / "a.cr2").write_bytes(b"raw twin of a.png")
    (card / "virus.exe").write_bytes(b"MZ")
    (card / "._a.png").write_bytes(b"x")


class Flow(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.dir = Path(self.tmp.name)
        self.card = self.dir / "card"
        make_card(self.card)
        self.printed = []
        fake = lambda pages, p, copies, fill, title, out: self.printed.append(
            (p["id"], copies, [g().size for g in pages], fill))
        patch = mock.patch.object(printing, "print_pages", fake)
        patch.start()
        self.addCleanup(patch.stop)
        self.main, self.m = self.serve(main_app.make_server(self.dir / "main", 0, "127.0.0.1"))
        self.station, self.s = self.serve(station_app.make_server(self.dir / "st", 0, [str(self.card)]))
        self.shop = self.main.RequestHandlerClass.shop
        self.shop.settings["jpg_dir"] = str(self.dir / "jpg")
        for p in self.shop.settings["products"]:
            p["printer"] = ""

    def serve(self, server):
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server, f"http://127.0.0.1:{server.server_port}"

    def connect(self):
        return call(self.s + "/api/setup", {"main": self.m[7:], "key": self.shop.settings["key"], "station": "עמדה 1"})

    def scan(self):
        call(self.s + "/api/open", {"drive": str(self.card)})
        wait(lambda: call(self.s + "/api/state")[1]["scanned"])
        d = call(self.s + "/api/files")[1]
        return d["session"], {f["name"]: i for i, f in enumerate(d["files"])}

    def order(self, lines, session, **extra):
        self.assertEqual(call(self.s + "/api/send", {"session": session, "lines": lines, "name": "לקוח", "phone": "0501234567",
                                                     **extra})[0], 200)
        return wait(lambda: (x := call(self.s + "/api/state")[1]["sending"])["state"] != "sending" and x)

    def test_whole_flow(self):
        self.assertEqual(self.connect()[0], 200)
        session, files = self.scan()
        self.assertIn("תמונה 1.JPG", files)
        for hidden in ("virus.exe", "a.cr2", "._a.png"):
            self.assertNotIn(hidden, files)
        for name in ("תמונה 1.JPG", "a.png", "b.tif", "c.webp", "doc.pdf", *(["d.heic"] if media.pillow_heif else [])):
            self.assertEqual(call(f"{self.s}/api/thumb/{session}/{files[name]}")[0], 200, name)
        self.assertEqual(call(f"{self.s}/api/thumb/{session}/{files['broken.jpg']}")[0], 422)
        self.assertEqual(call(f"{self.s}/api/pages/{session}/{files['doc.pdf']}")[1]["pages"], 2)
        for p in self.shop.settings["products"]:
            p["price"] = 2
        result = self.order([
            {"file": files["תמונה 1.JPG"], "product": "10x15", "copies": 3},
            {"file": files["תמונה 1.JPG"], "product": "20x30", "copies": 1},
            {"file": files["doc.pdf"], "product": "a4bw", "copies": 2}], session, fill=False)
        self.assertEqual((result["state"], result["number"]), ("done", 1), result)
        o = wait(lambda: (x := call(self.m + "/api/orders")[1]) and x[0]["total"] is not None and x[0])
        self.assertEqual(o["total"], 2 * (3 + 1 + 2 * 2))
        self.assertEqual(self.printed, [])  # waits for the operator
        stored = self.shop.file_path(self.shop.get(o["id"]), 0)
        self.assertEqual(stored.read_bytes(), (self.card / "DCIM" / "תמונה 1.JPG").read_bytes())
        call(f"{self.m}/api/orders/{o['id']}/print", {})
        wait(lambda: call(self.m + "/api/orders")[1][0]["status"] == "printed")
        self.assertEqual([x[:2] for x in self.printed], [("10x15", 3), ("20x30", 1), ("a4bw", 2)])
        self.assertEqual(self.printed[0][2], [(600, 900)])  # EXIF rotation applied
        self.assertEqual(len(self.printed[2][2]), 2)

    def test_chosen_pdf_pages_and_warning_on_slip(self):
        """The customer prints only page 2 of a PDF: one sheet is printed and paid for; the slip warns about PDF quality."""
        self.connect()
        session, files = self.scan()
        n = files["doc.pdf"]
        self.assertEqual(call(f"{self.s}/api/thumb/{session}/{n}?big=1&page=1")[0], 200)
        self.assertEqual(call(f"{self.s}/api/thumb/{session}/{n}?page=7")[0], 422)
        self.order([{"file": n, "product": "a4bw", "copies": 3}], session, pages={str(n): [1]})
        o = wait(lambda: (x := call(self.m + "/api/orders")[1]) and x[0]["files"][0]["pages"] and x[0])
        self.assertEqual((o["files"][0]["only"], o["files"][0]["pages"]), ([1], 1))  # the price counts one page, not two
        self.assertEqual(slip.summary(o)[0], [("A4 שחור־לבן", 3)])
        call(f"{self.m}/api/orders/{o['id']}/print", {})
        wait(lambda: call(self.m + "/api/orders")[1][0]["status"] == "printed")
        self.assertEqual([(x[0], x[1], len(x[2])) for x in self.printed], [("a4bw", 3, 1)])
        self.assertTrue(slip.has_pdf(o))
        plain = {**o, "files": [{**o["files"][0], "name": "a.png"}]}
        self.assertGreater(slip.render(o, self.shop.settings, 576).height, slip.render(plain, self.shop.settings, 576).height)
        key = {"X-Key": self.shop.settings["key"]}
        bad = {"files": [{"name": "x.pdf", "size": 1, "only": ["a"]}], "lines": [{"file": 0, "product": "a4bw", "copies": 1}]}
        self.assertEqual(call(self.m + "/api/station/orders", bad, key)[0], 400)

    def test_any_phone_number_is_accepted(self):
        self.connect()
        session, files = self.scan()
        self.assertEqual(self.order([{"file": files["a.png"], "product": "10x15", "copies": 1}], session, phone="12")["state"], "done")
        self.assertNotIn("לא נראה שלם", (main_app.ROOT / "web" / "station.html").read_text(encoding="utf-8"))
        self.assertNotIn("לא נראה שלם", (main_app.ROOT / "web" / "phone.html").read_text(encoding="utf-8"))

    def test_auto_print_broken_and_manual_files(self):
        self.connect()
        self.shop.settings["auto_print"] = True
        session, files = self.scan()
        self.order([{"file": files["broken.jpg"], "product": "10x15", "copies": 1},
                    {"file": files["clip.mp4"], "product": "other", "copies": 1},
                    {"file": files["a.png"], "product": "10x15", "copies": 1}], session)
        states = lambda: [x["state"] for x in call(self.m + "/api/orders")[1][0]["lines"]]
        wait(lambda: states() == ["error", "manual", "printed"])

    def test_card_removed_clears_customer(self):
        self.connect()
        self.scan()
        self.card.rename(self.dir / "gone")
        s = call(self.s + "/api/state")[1]
        self.assertEqual((s["drive"], s["count"], s["drives"]), (None, 0, []))

    def test_card_removed_before_send(self):
        self.connect()
        session, files = self.scan()
        self.card.rename(self.dir / "gone")
        r = self.order([{"file": files["a.png"], "product": "10x15", "copies": 1}], session)
        self.assertEqual(r["state"], "error")
        self.assertEqual(call(self.m + "/api/orders")[1], [])

    def test_access(self):
        self.assertEqual(call(self.m + "/api/station/config")[0], 401)
        self.assertEqual(call(self.m + "/api/orders", headers={"Host": "evil.example"})[0], 403)
        self.assertEqual(call(self.m + "/api/settings", {}, {"X-App": "0"})[0], 403)
        self.assertEqual(call(self.s + "/api/setup", {"main": self.m[7:], "key": "BAD", "station": "x"})[0], 401)
        key = {"X-Key": self.shop.settings["key"]}
        order = lambda name: {"files": [{"name": name, "size": 1}], "lines": [{"file": 0, "product": "10x15", "copies": 1}]}
        self.assertEqual(call(self.m + "/api/station/orders", order("x.exe"), key)[0], 400)
        _, made = call(self.m + "/api/station/orders", order("..\\..\\../x.jpg"), key)
        path = self.shop.file_path(self.shop.get(made["id"]), 0).resolve()
        self.assertEqual(path.parent, (self.shop.orders / made["id"] / "files").resolve())
        self.assertEqual(call(f"{self.m}/api/station/orders/{made['id']}/commit", {}, key)[0], 409)

    def test_every_type_becomes_jpg_and_slip(self):
        self.connect()
        slips = []
        with mock.patch.object(printing, "print_slip", lambda printer, render, *a: slips.append(render(576))):
            settings = {**self.shop.settings, "slip_printer": "קופה", "jpg_dir": str(self.dir / "out")}
            settings["products"] = [{**p, "printer": printing.JPG} for p in settings["products"]]
            self.assertEqual(call(self.m + "/api/settings", settings)[0], 200)
            self.assertEqual(call(self.m + "/api/settings", {**settings, "jpg_dir": "relative"})[0], 400)
            session, files = self.scan()
            names = ["תמונה 1.JPG", "a.png", "b.tif", "c.webp", *(["d.heic"] if media.pillow_heif else [])]
            self.order([*({"file": files[n], "product": "10x15", "copies": 1} for n in names),
                        {"file": files["a.png"], "product": "13x18", "copies": 2},
                        {"file": files["doc.pdf"], "product": "a4bw", "copies": 1}], session)
            wait(lambda: slips)  # as soon as the customer has closed the order
            o = call(self.m + "/api/orders")[1][0]
            self.assertEqual(o["lines"][0]["state"], "pending")
            call(f"{self.m}/api/orders/{o['id']}/print", {})
            wait(lambda: call(self.m + "/api/orders")[1][0]["status"] == "printed")
            call(f"{self.m}/api/orders/{o['id']}/slip", {})
            wait(lambda: len(slips) == 2)
        out = self.dir / "out" / o["id"]
        made = sorted(p.relative_to(out).as_posix() for p in out.rglob("*.*"))
        self.assertEqual(len(made), len(names) + 2 + 2)
        self.assertTrue(all(n.endswith(".jpg") and n.isascii() for n in made), made)
        self.assertEqual(self.printed, [])
        for n in made:
            with Image.open(out / n) as im:
                self.assertEqual((im.format, im.mode, im.info["dpi"]), ("JPEG", "RGB", (300, 300)))
        # the lab printer writes the file name on the back of the print: it must carry the order number
        with Image.open(out / "10x15_glossy" / f"1^{o['number']:05d}_001.jpg") as im:
            self.assertEqual(im.size, (1205, 1795))   # upright photo stays upright
        with Image.open(out / "10x15_glossy" / f"a^{o['number']:05d}_002.jpg") as im:
            self.assertEqual(im.size, (1795, 1205))
        self.assertEqual(slips[0].width, 576)
        self.assertEqual(slip.summary(o)[0], [("10×15", len(names)), ("13×18", 2), ("A4 שחור־לבן", 2)])
        call(f"{self.m}/api/orders/{o['id']}/delete", {})
        self.assertFalse(out.exists())
        self.assertTrue(out.parent.exists())

    def test_staff_exit(self):
        st = self.station.RequestHandlerClass.st
        left = threading.Event()
        st.quit = left.set
        self.connect()
        call(self.m + "/api/settings", {**self.shop.settings, "exit_code": "2468"})
        self.assertEqual(call(self.m + "/api/settings", {**self.shop.settings, "exit_code": "12"})[0], 400)
        st.refresh()
        state = call(self.s + "/api/state")[1]
        self.assertTrue(state["exit_needs_code"])
        self.assertNotIn("2468", json.dumps(state))
        self.assertEqual(json.loads(st.config_path.read_text("utf-8"))["exit_code"], "2468")
        for _ in range(5):
            self.assertEqual(call(self.s + "/api/exit", {"code": "1111"})[0], 403)
        self.assertEqual(call(self.s + "/api/exit", {"code": "2468"})[0], 429)
        self.assertFalse(left.is_set())
        st.locked_until = 0
        self.assertEqual(call(self.s + "/api/exit", {"code": "2468"})[0], 200)
        self.assertTrue(left.wait(5))

    def test_crop(self):
        self.connect()
        session, files = self.scan()
        n = files["תמונה 1.JPG"]  # upright: 600x900, red on top, blue below
        self.order([{"file": n, "product": "10x15", "copies": 1, "crop": [0.25, 0.5, 0.5, 0.5]},
                    {"file": n, "product": "13x18", "copies": 1}], session, fill=False)
        o = call(self.m + "/api/orders")[1][0]
        thumb = lambda q: Image.open(io.BytesIO(call(f"{self.m}/api/orders/{o['id']}/thumb/0?{q}")[1])).convert("RGB")
        top = lambda im: im.getpixel((im.width // 2, im.height // 10))
        self.assertGreater(top(thumb("line=0"))[2], 200)  # blue
        self.assertGreater(top(thumb("line=1"))[0], 200)  # red
        call(f"{self.m}/api/orders/{o['id']}/print", {})
        wait(lambda: len(self.printed) == 2)
        self.assertEqual([(x[2], x[3]) for x in self.printed], [([(300, 450)], True), ([(600, 900)], False)])
        for bad in ([0, 0, 2, 1], [0, 0, 0, 0], ["x", 0, 1, 1], [float("nan"), 0, 1, 1], "all", [0.9, 0, 0.5, 1]):
            with self.assertRaises(main_app.HttpError):
                main_app.crop_rect(bad)

    def test_phone_order(self):
        phone = {"X-Key": self.shop.settings["phone_key"]}
        api = self.m + "/api/phone/"
        body = {"name": "רות", "phone": "050-1234567", "files": [{"name": "image.jpg", "size": 5}],
                "lines": [{"file": 0, "product": "10x15", "copies": 2}]}
        self.assertEqual(call(f"{self.m}/p/{phone['X-Key']}")[0], 200)
        self.assertEqual(call(self.m + "/p/wrong")[0], 403)
        self.assertEqual(call(self.m + "/logo.png", headers={"Host": "192.168.1.10:8377"})[0], 200)
        self.assertEqual(call(self.s + "/logo.png")[0], 200)
        self.assertEqual(call(api + "config", headers={"X-Key": "wrong"})[0], 403)
        self.assertNotIn("phone", call(api + "config", headers=phone)[1])
        self.assertEqual(call(self.m + "/api/station/config", headers=phone)[0], 401)  # QR key is not a station key
        self.assertEqual(call(api + "orders", {**body, "name": ""}, phone)[0], 400)
        self.assertEqual(call(api + "orders", {**body, "phone": ""}, phone)[0], 400)  # the shop asks for both
        self.assertEqual(call(api + "orders", {**body, "files": [{"name": "a.jpg", "size": 2**31}]}, phone)[0], 400)
        made = call(api + "orders", body, phone)[1]

        def put(headers):
            req = urllib.request.Request(f"{api}orders/{made['id']}/files/0", b"12345", {**phone, **headers}, method="PUT")
            try:
                return urllib.request.urlopen(req).status
            except urllib.error.HTTPError as e:
                return e.code
        self.assertEqual(put({}), 404)
        self.assertEqual(put({"X-Order": made["secret"]}), 200)
        self.assertEqual(call(f"{api}orders/{made['id']}/commit", {}, phone)[0], 404)
        done = call(f"{api}orders/{made['id']}/commit", {}, {**phone, "X-Order": made["secret"]})
        self.assertEqual((done[0], done[1]["number"]), (200, 1))
        self.assertEqual(call(self.m + "/api/orders")[1][0]["station"], "טלפון")
        station = self.shop.create({"files": body["files"], "lines": body["lines"]})
        self.assertEqual(call(f"{api}orders/{station['id']}/commit", {}, {**phone, "X-Order": ""})[0], 404)
        self.shop.settings["phone_enabled"] = False
        self.assertEqual(call(api + "config", headers=phone)[0], 403)
        self.assertIsNone(call(self.m + "/api/station/config", headers={"X-Key": self.shop.settings["key"]})[1]["phone"])

    def test_old_system_features(self):
        """Running number, paper type, white frame with a black line, the customer's edits, the full slip."""
        self.connect()
        slips = []
        with mock.patch.object(printing, "print_slip", lambda printer, render, *a: slips.append(render(576))):
            settings = {**self.shop.settings, "slip_printer": "קופה", "slip_copies": 2, "slip_note": "מבצע: 20 תמונות במתנה",
                        "jpg_dir": str(self.dir / "out")}
            settings["products"] = [{**p, "printer": printing.JPG} for p in settings["products"]]
            settings.pop("next_number")  # the settings page sends it only when staff changed it
            self.assertEqual(call(self.m + "/api/settings", settings)[0], 200)
            self.assertEqual(call(self.m + "/api/station/config", headers={"X-Key": self.shop.settings["key"]})[1]["papers"],
                             ["מבריק", "מט"])
            session, files = self.scan()
            n = files["a.png"]  # 900x600, red left half, blue right half
            self.assertEqual(call(f"{self.s}/api/dims/{session}/{files['תמונה 1.JPG']}")[1]["size"], [600, 900])
            edit = {"rot": 1, "light": 0, "tone": "bw", "eyes": [[0.5, 0.5, 0.05]]}
            q = urllib.parse.quote(json.dumps(edit))
            self.assertEqual(call(f"{self.s}/api/thumb/{session}/{n}?edit={q}")[0], 200)
            self.assertEqual(call(f"{self.s}/api/thumb/{session}/{n}?edit=%7B%22rot%22%3A9%7D")[0], 400)
            first = self.order([{"file": n, "product": "10x15", "copies": 1}], session,
                               paper="מט", border="line", edits={str(n): edit})
            call(self.s + "/api/reset", {})
            session, files = self.scan()
            second = self.order([{"file": files["b.tif"], "product": "10x15", "copies": 1}], session)
            self.assertEqual((first["number"], second["number"]), (1, 2))  # one count for every station and day
            call(self.m + "/api/settings", {**settings, "next_number": 3065})
            call(self.s + "/api/reset", {})
            session, files = self.scan()
            self.assertEqual(self.order([{"file": files["b.tif"], "product": "10x15", "copies": 1}], session)["number"], 3065)
            self.assertEqual(self.shop.settings["next_number"], 3066)
            call(self.m + "/api/settings", settings)  # a page that did not touch the count leaves it alone
            self.assertEqual(self.shop.settings["next_number"], 3066)
            wait(lambda: len(slips) == 6)  # two copies of each slip
        o = next(x for x in call(self.m + "/api/orders")[1] if x["number"] == 1)
        self.assertEqual((o["paper"], o["border"], o["edited"], o["files"][0]["edit"]), ("מט", "line", True, {**edit, "fx": "none", "texts": []}))
        self.assertEqual(slip.options(o), ["נייר מט", "מילוי הנייר", "שוליים לבנים וקו שחור", "בוצעה עריכה בתמונות"])
        self.assertEqual(next(x for x in call(self.m + "/api/orders")[1] if x["number"] == 2)["paper"], "מבריק")
        call(f"{self.m}/api/orders/{o['id']}/print", {})
        wait(lambda: call(self.m + "/api/orders")[1][-1]["status"] == "printed")
        with Image.open(self.dir / "out" / o["id"] / "10x15_matte" / "a^00001_001.jpg") as im:
            im = im.convert("RGB")
            self.assertEqual(im.size, (1205, 1795))  # turned to portrait
            self.assertEqual(im.getpixel((10, 10)), (255, 255, 255))  # white frame
            self.assertLess(max(im.getpixel((44, 900))), 40)  # thin black line
            r, g, b = im.getpixel((300, 300))
            self.assertLess(max(r, g, b) - min(r, g, b), 8)  # black and white
        key = {"X-Key": self.shop.settings["key"]}
        bad = {"files": [{"name": "x.jpg", "size": 1, "edit": {"rot": "x"}}], "lines": [{"file": 0, "product": "10x15", "copies": 1}]}
        self.assertEqual(call(self.m + "/api/station/orders", bad, key)[0], 400)
        self.assertEqual(call(self.m + "/api/station/orders", {**bad, "files": [{"name": "x.jpg", "size": 1}], "border": "gold"}, key)[0], 400)

    def test_decorative_frames_text_and_effects(self):
        """A decorative frame for the order, text and an effect on one picture, all the way to the JPG."""
        self.connect()
        key = {"X-Key": self.shop.settings["key"]}
        own = Image.new("RGBA", (300, 200), (0, 128, 0, 255))  # the shop's own frame: green with a clear middle
        own.paste((0, 0, 0, 0), (30, 30, 270, 170))
        own.save(decor.FRAME_DIR / "ירוק שלי.png")
        Image.new("RGB", (30, 20), "green").save(decor.FRAME_DIR / "solid.png")  # nothing see-through: not a frame
        ids = [f["id"] for f in call(self.m + "/api/station/config", headers=key)[1]["frames"]]
        self.assertEqual((ids[0], ids[-1], "solid" in ids), ("zigzag", "ירוק-שלי", False))
        self.assertEqual(call(self.m + "/api/phone/frame/zigzag", headers={"X-Key": self.shop.settings["phone_key"]})[0], 404)
        self.station.RequestHandlerClass.st.refresh()
        for path, code in (("frame/zigzag", 200), ("frame/" + urllib.parse.quote("ירוק-שלי"), 200), ("frame/nope", 404), ("font/nope", 404)):
            self.assertEqual(call(f"{self.s}/api/{path}")[0], code, path)
        fonts = call(self.s + "/api/state")[1]["fonts"]
        self.assertTrue(fonts)
        self.assertEqual(call(f"{self.s}/api/font/{fonts[0]['id']}")[0], 200)
        text = {"t": "מזל טוב", "x": 0.5, "y": 0.5, "s": 0.3, "font": fonts[0]["id"], "color": "#ffffff", "edge": False}
        edit = {"fx": "negative", "texts": [text, {**text, "t": "  "}]}
        session, files = self.scan()
        n = files["a.png"]  # 900x600, red left half, blue right half
        q = urllib.parse.quote(json.dumps(edit))
        self.assertEqual(call(f"{self.s}/api/thumb/{session}/{n}?big=1&edit={q}")[0], 200)
        self.assertEqual(call(f"{self.s}/api/thumb/{session}/{n}?big=1&edit={urllib.parse.quote(json.dumps({'fx': 'x'}))}")[0], 400)
        self.shop.settings["jpg_dir"] = str(self.dir / "out")
        for p in self.shop.settings["products"]:
            p["printer"] = printing.JPG
        made = self.order([{"file": n, "product": "10x15", "copies": 1}], session, border="f:polaroid", edits={str(n): edit})
        o = next(x for x in call(self.m + "/api/orders")[1] if x["number"] == made["number"])
        self.assertEqual((o["border"], o["frame"], len(o["files"][0]["edit"]["texts"])), ("f:polaroid", "פולארויד", 1))
        self.assertIn("מסגרת פולארויד", slip.options(o))
        call(f"{self.m}/api/orders/{o['id']}/print", {})
        wait(lambda: call(self.m + "/api/orders")[1][0]["status"] == "printed")
        with Image.open(next((self.dir / "out" / o["id"]).rglob("a^*_001.jpg"))) as im:
            im = im.convert("RGB")
            self.assertEqual(im.size, (1795, 1205))
            self.assertGreater(min(im.getpixel((900, 1100))), 240)  # the wide white foot of the frame
            r, g, b = im.getpixel((300, 300))
            self.assertTrue(r < 60 and g > 200 and b > 200, (r, g, b))  # red became its negative
            self.assertGreater(sum(1 for x in range(500, 1300, 4) if min(im.getpixel((x, 600))) > 230), 3)  # white letters
        body = {"files": [{"name": "x.jpg", "size": 1}], "lines": [{"file": 0, "product": "10x15", "copies": 1}]}
        self.assertEqual(call(self.m + "/api/station/orders", {**body, "border": "f:nope"}, key)[0], 400)
        self.assertEqual(call(self.m + "/api/station/orders", {**body, "border": "f:ירוק-שלי"}, key)[0], 200)

    def test_restart_keeps_orders_and_flags_interrupted_print(self):
        self.connect()
        session, files = self.scan()
        self.order([{"file": files["a.png"], "product": "10x15", "copies": 1}], session)
        o = next(iter(self.shop.live.values()))
        wait(lambda: self.shop.jobs.empty())
        o["lines"][0]["state"] = "printing"
        self.shop.save(o)
        again = main_app.Shop(self.dir / "main")
        self.assertEqual(again.live[o["id"]]["lines"][0]["state"], "error")
        self.assertEqual(self.printed, [])


class Rendering(unittest.TestCase):
    def test_fill_and_fit(self):
        img = Image.new("RGB", (900, 600), "red")
        self.assertEqual(media.compose(img, 400, 600, True).getpixel((0, 0)), (255, 0, 0))
        fit = media.compose(img, 500, 600, False)
        self.assertEqual((fit.size, fit.getpixel((0, 300))), ((500, 600), (255, 255, 255)))

    def test_true_size_on_larger_paper(self):
        a4 = (0, 0, 2480, 3508)
        x, y, w, h = printing.place(a4, (102, 152), (300, 300))
        self.assertEqual((w, h), (1204, 1795))
        self.assertAlmostEqual(x, (2480 - w) / 2, delta=1)
        self.assertEqual(printing.place(a4, (210, 297), (300, 300)), a4)

    def test_frame_and_edits(self):
        img = Image.new("RGB", (300, 200), "red")
        framed = media.compose(img, 300, 200, True, "white", 2)
        self.assertEqual((framed.getpixel((3, 3)), framed.getpixel((150, 100))), ((255, 255, 255), (255, 0, 0)))
        lined = media.compose(img, 300, 200, False, "line", 10)
        self.assertEqual(lined.getpixel((0, 0)), (255, 255, 255))
        eye = Image.new("RGB", (200, 200), (200, 180, 160))
        eye.paste((220, 20, 20), (90, 90, 110, 110))
        fixed = media.apply_edit(eye, media.clean_edit({"eyes": [[0.5, 0.5, 0.08]]}))
        r, g, b = fixed.getpixel((100, 100))
        self.assertLess(r, 60)
        self.assertEqual(fixed.getpixel((10, 10)), (200, 180, 160))  # skin outside the circle stays
        turned = media.apply_edit(Image.new("RGB", (30, 20)), media.clean_edit({"rot": 1}))
        self.assertEqual(turned.size, (20, 30))
        self.assertIsNone(media.clean_edit({"rot": 0, "light": 0, "tone": "color", "eyes": []}))
        for bad in ({"rot": 4}, {"light": 1.5}, {"tone": "pink"}, {"eyes": [[2, 0, 0.1]]}, "x"):
            with self.assertRaises(ValueError):
                media.clean_edit(bad)

    def test_frames_text_and_effects_drawing(self):
        pic = Image.new("RGB", (600, 400), (200, 60, 60))
        for f in decor.frames():
            sheet = media.compose(pic, 600, 400, True, "f:" + f["id"], 4)
            self.assertEqual(sheet.size, (600, 400), f["id"])
            self.assertNotEqual(sheet.tobytes(), pic.tobytes(), f["id"])
        zig = media.compose(pic, 600, 400, True, "f:zigzag", 4)
        self.assertEqual((zig.getpixel((3, 200)), zig.getpixel((300, 200))), ((255, 255, 255), (200, 60, 60)))
        self.assertEqual(media.compose(pic, 400, 600, True, "f:gone", 4).size, (400, 600))  # a deleted frame: plain print
        for name in decor.EFFECTS:
            out = decor.effect(pic, name)
            self.assertEqual((out.size, out.mode), (pic.size, "RGB"), name)
        ok = {"t": "שלום", "x": 0.5, "y": 0.5, "s": 0.2, "font": "any-font", "color": "#FFFFFF"}
        written = media.apply_edit(pic, media.clean_edit({"texts": [ok]}))
        self.assertNotEqual(written.tobytes(), pic.tobytes())  # an unknown font falls back to another one
        self.assertIsNone(media.clean_edit({"texts": [{**ok, "t": " "}]}))
        for bad in ({"x": 2}, {"s": 0}, {"font": "../x"}, {"color": "red"}, {"t": 5}):
            with self.assertRaises(ValueError):
                media.clean_edit({"texts": [{**ok, **bad}]})
        with self.assertRaises(ValueError):
            media.clean_edit({"texts": [ok] * 5})

    def test_more_file_types(self):
        self.assertEqual([media.kind(n) for n in ("logo.ai", "flyer.pub", "plan.vsdx", "old.pcx", "x.wmf")],
                         ["doc", "doc", "doc", "photo", "other"])
        self.assertTrue(media.is_pdf("logo.AI"))
        with tempfile.TemporaryDirectory() as d:  # a metafile renamed to .jpg is still refused
            Path(d, "x.jpg").write_bytes(b"\xd7\xcd\xc6\x9a" + bytes(40))
            with self.assertRaises(media.MediaError):
                media.open_photo(Path(d, "x.jpg"))
        self.assertFalse({"WMF", "EPS"} & (set(Image.OPEN) | set(Image.ID)))  # gone for wrapper formats too
        self.assertNotIn("IPTC", media._formats())

    def test_slip_text_order(self):
        self.assertEqual(slip.visual("10×15"), "10×15")
        self.assertEqual(slip.visual("הזמנה 12"), "12 הנמזה")

    def test_16_bit_scan_is_not_white(self):
        with tempfile.TemporaryDirectory() as d:
            Image.new("I;16", (50, 50), 32768).save(Path(d, "s.tif"))
            self.assertAlmostEqual(media.open_photo(Path(d, "s.tif")).getpixel((5, 5))[0], 128, delta=2)

    @unittest.skipUnless(media.find_soffice(), "LibreOffice not installed")
    def test_office(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "מסמך.txt").write_text("שלום", "utf-8")
            pdf = media.office_to_pdf(Path(d, "מסמך.txt"), Path(d, "out", "0.pdf"))
            self.assertEqual(media.pdf_page_count(pdf), 1)

    @unittest.skipUnless(sys.platform == "win32", "Windows only")
    def test_main_screen_opens_in_its_own_window(self):
        import subprocess
        import web_common
        with mock.patch.object(subprocess, "Popen") as popen:
            web_common.open_url("http://127.0.0.1:1/", app=True)
        if popen.called:  # Edge is installed
            self.assertEqual(popen.call_args[0][0][1:], ["--app=http://127.0.0.1:1/"])

    def test_install_makes_named_shortcuts_with_icons(self):
        script = (main_app.ROOT / "_shortcut.ps1").read_bytes()
        self.assertTrue(script.startswith(b"\xef\xbb\xbf"), "Windows PowerShell needs the BOM to read Hebrew")
        for kind in ("main", "station"):
            self.assertIn(f"-Kind {kind}", (main_app.ROOT / f"install_{kind}.bat").read_text())
            with Image.open(main_app.ROOT / "icons" / f"{kind}.ico") as icon:
                self.assertEqual(icon.format, "ICO")

    @unittest.skipUnless(sys.platform == "win32", "Windows only")
    def test_windows_kiosk_window_closes(self):
        import subprocess
        import web_common
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            profile = Path(d).resolve() / "browser"

            def running():
                out = subprocess.run(["powershell", "-NoProfile", "-Command",
                    "(Get-CimInstance Win32_Process -Filter \"Name='msedge.exe'\").CommandLine"],
                    capture_output=True, text=True).stdout
                return str(profile) in out
            web_common.open_url("about:blank", profile)
            wait(running)
            time.sleep(3)
            web_common.close_kiosk(profile)
            wait(lambda: not running(), 15)

    @unittest.skipUnless(sys.platform == "win32", "Windows only")
    def test_windows_printer_and_drives(self):
        self.assertIsInstance(station_app.Drives([]).now(), dict)
        name = "Microsoft Print to PDF"
        if name not in printing.printers():
            self.skipTest("no PDF printer")
        self.assertIn("A4", printing.papers(name))
        import pywintypes, win32con, win32gui, win32print, win32ui
        with tempfile.TemporaryDirectory() as d:
            out = Path(d, "out.pdf")
            real = win32ui.CreateDCFromHandle

            class ToFile:  # this printer asks for a file name unless StartDoc gets one
                def __init__(self, h): self.dc = real(h)
                def StartDoc(self, title): self.dc.StartDoc(title, str(out))
                def __getattr__(self, k): return getattr(self.dc, k)
            p = main_app.product("a4", "A4", "photo", 210, 297, printer=name, paper="A4")
            with mock.patch.object(win32ui, "CreateDCFromHandle", ToFile):
                printing.print_pages([lambda: Image.new("RGB", (600, 900), "red")], p, 2, True, "בדיקה", d)
            wait(lambda: out.exists() and out.stat().st_size > 0)
            time.sleep(2)
            self.assertEqual(media.pdf_page_count(out), 2)
            page = media.pdf_page(out, 0, 1000)
            self.assertAlmostEqual(page.height / page.width, 297 / 210, delta=0.02)
            out2 = Path(d, "slip.pdf")
            out = out2
            with mock.patch.object(win32ui, "CreateDCFromHandle", ToFile):
                printing.print_slip(name, lambda w: Image.new("L", (w, w), 0), "פתק", d)
            wait(lambda: out2.exists() and out2.stat().st_size > 0)
            r, g, b = page.getpixel((page.width // 2, page.height // 2))
            self.assertTrue(r > 200 and g < 60 and b < 60, (r, g, b))


if __name__ == "__main__":
    unittest.main()
