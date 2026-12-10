"""
v5.2 the scanner in a real browser (Chromium) with a FAKE CAMERA that films a made-up BOL lying crooked on a table.
Checks what only a browser can: OpenCV loads, the page edges are found, Auto takes the page, the page is straightened
and cleaned, a document from "Pick from photos", sending, and "no signal -> kept on the phone -> sent later".

Needs: Playwright with Chromium (python3 -m pip install playwright; python3 -m playwright install chromium), ffmpeg,
and the app's venv (.venv) for the server. Uses its own empty database:

    createdb t_scan && DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/t_scan python3 tests/scan_browser_check.py
"""
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = str(ROOT / ".venv" / "bin" / "python") if (ROOT / ".venv" / "bin" / "python").exists() else sys.executable
PORT = int(os.environ.get("SCAN_PORT", "8779"))
B = f"http://127.0.0.1:{PORT}"
FAILS = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


def _page_img():
    from PIL import Image, ImageDraw, ImageFont
    try:
        f1 = ImageFont.truetype("DejaVuSans-Bold.ttf", 40)
        f2 = ImageFont.truetype("DejaVuSans.ttf", 22)
    except OSError:
        f1 = f2 = ImageFont.load_default()
    p = Image.new("RGB", (850, 1100), (246, 244, 238))
    d = ImageDraw.Draw(p)
    d.text((50, 50), "STRAIGHT BILL OF LADING", font=f1, fill=(15, 15, 15))
    d.rectangle([40, 120, 810, 320], outline=(0, 0, 0), width=3)
    for y in range(140, 300, 30):
        d.text((60, y), "Shipper / Consignee / Carrier  info line", font=f2, fill=(30, 30, 30))
    for y in range(350, 950, 34):
        d.line([(40, y + 28), (810, y + 28)], fill=(120, 120, 120), width=1)
        d.text((60, y), "1  PLT  22  Freight all kinds  38,000 lbs", font=f2, fill=(35, 35, 35))
    return p


def _place(bg, page, quad):
    """The page put on the background with its corners at quad (a phone held at an angle)."""
    import numpy as np
    from PIL import Image
    w, h = page.size
    a, b = [], []
    for (x, y), (X, Y) in zip(quad, [(0, 0), (w, 0), (w, h), (0, h)]):
        a += [[x, y, 1, 0, 0, 0, -X * x, -X * y], [0, 0, 0, x, y, 1, -Y * x, -Y * y]]
        b += [X, Y]
    co = list(np.linalg.solve(np.array(a, float), np.array(b, float)))
    warped = page.convert("RGBA").transform(bg.size, Image.PERSPECTIVE, co, Image.BICUBIC)
    bg.paste(warped, (0, 0), warped)
    return bg


def fake_camera(d: Path):
    """Two hard scenes (made up): the page on a dark dashboard with another paper and the steering wheel next to it
    (the camera films it), and a white page on a white desk half in shadow (picked from photos)."""
    from PIL import Image, ImageDraw, ImageFilter
    W, H = 1080, 1440
    random.seed(7)
    bg = Image.new("RGB", (W, H), (45, 45, 50))
    dr = ImageDraw.Draw(bg)
    dr.rectangle([0, 1120, W, H], fill=(70, 70, 75))
    dr.ellipse([680, 1010, 1130, 1460], outline=(20, 20, 20), width=30)
    dr.rectangle([40, 70, 380, 450], fill=(230, 225, 210))
    q1 = [(285, 315), (940, 390), (865, 1290), (180, 1185)]
    cam = _place(bg, _page_img(), q1)
    png1 = d / "dashboard.png"
    cam.save(png1)
    bg2 = Image.new("RGB", (W, H), (236, 236, 234))
    q2 = [(150, 225), (930, 248), (922, 1230), (142, 1215)]
    img = _place(bg2, _page_img().point(lambda v: min(255, v + 4)), q2)
    sh = Image.new("L", (W, H), 0)
    ImageDraw.Draw(sh).polygon([(520, 0), (W, 0), (W, H), (750, H)], fill=90)
    img = Image.composite(Image.new("RGB", (W, H), (0, 0, 0)), img, sh.filter(ImageFilter.GaussianBlur(45)))
    png2 = d / "white.png"
    img.save(png2)
    y4m = d / "doc.y4m"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-loop", "1", "-i", str(png1), "-t", "4", "-r", "10", "-pix_fmt", "yuv420p",
                    str(y4m)], check=True)
    return (png1, q1, W, H), (png2, q2, W, H), y4m


def corner_err(page, truth, W, H):
    """Worst corner distance, % of the picture's diagonal (the page's quad is in its own kept picture's pixels)."""
    import math
    kx, ky = W / page["w"], H / page["h"]
    got = [(p["x"] * kx, p["y"] * ky) for p in page["quad"]]
    return max(min(math.hypot(gx - tx, gy - ty) for gx, gy in got) for tx, ty in truth) / math.hypot(W, H) * 100


SETUP = r'''
import base64, json, time
from datetime import timedelta
from itsdangerous import TimestampSigner
from app import auth, config, db, driverapp, money
db.init_schema(); auth.ready()
T = money.today()
with db.conn() as c:
    c.execute("TRUNCATE loads, drivers RESTART IDENTITY CASCADE")
    c.execute("INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
    sam = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Sam Testdriver', 'f-s') RETURNING id").fetchone()["id"]
    lid = c.execute("INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, loaded_at) VALUES (%s, 'SCAN-1', %s, %s, now()) RETURNING id",
                    (sam, T - timedelta(days=1), T)).fetchone()["id"]
    c.execute("""INSERT INTO stops (load_id, seq, kind, location_name, city, state, stop_date) VALUES
                 (%s, 1, 'pickup', 'Shipper Inc', 'Denver', 'CO', %s), (%s, 2, 'drop', 'Receiver LLC', 'Dallas', 'TX', %s),
                 (%s, 3, 'drop', 'Second Drop Co', 'Fort Worth', 'TX', %s)""", (lid, T, lid, T, lid, T))
    c.execute("INSERT INTO driver_messages (driver_id, load_id, channel, kind, ok) VALUES (%s, %s, 'email', 'load', TRUE)", (sam, lid))
uid = driverapp.ensure_user(sam)
with db.conn() as c:
    c.execute("UPDATE users SET driver_ready_at = now() WHERE id = %s", (uid,))
u = auth.get_user(uid)
raw = TimestampSigner(config.SECRET_KEY).sign(base64.b64encode(json.dumps({"uid": uid, "sv": u["session_version"],
                                                                            "last": int(time.time())}).encode())).decode()
print(json.dumps({"cookie": raw, "lid": lid}))
'''

COUNT = r'''
import json
from app import db
with db.conn() as c:
    print(json.dumps({"bols": [dict(r) for r in c.execute("SELECT source, status, pages, stop_id, client_ref IS NOT NULL AS ref FROM bols ORDER BY id").fetchall()],
                      "docs": [dict(r) for r in c.execute("SELECT kind, pages, amount::float AS amount FROM load_docs ORDER BY id").fetchall()]}))
'''


def main():
    if not os.environ.get("DATABASE_URL"):
        sys.exit("Set DATABASE_URL to an empty test database.")
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("SKIP: Playwright isn't installed for this python.")
        return
    if not shutil.which("ffmpeg"):
        print("SKIP: ffmpeg isn't installed.")
        return
    tmp = Path(tempfile.mkdtemp(prefix="ft-scan-"))
    env = dict(os.environ, SECRET_KEY="test", ADMIN_PASSWORD="pw", ADMIN_USER="admin", PYTHONPATH=str(ROOT),
               BOL_DIR=str(tmp / "bols"), LOADDOCS_DIR=str(tmp / "docs"), RC_DIR=str(tmp / "rc"))
    for k in ("TEST_MODE", "MAIL_USER", "TELEGRAM_BOT_TOKEN", "GEMINI_API_KEY"):
        env.pop(k, None)
    info = json.loads(subprocess.run([PY, "-c", SETUP], env=env, cwd=ROOT, capture_output=True, text=True, check=True).stdout.strip().splitlines()[-1])
    cam_scene, photo_scene, y4m = fake_camera(tmp)
    png = photo_scene[0]
    srv = subprocess.Popen([PY, "-m", "uvicorn", "app.web:app", "--port", str(PORT)], env=env, cwd=ROOT,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(60):
            try:
                urllib.request.urlopen(B + "/d/login", timeout=1)
                break
            except Exception:  # noqa: BLE001
                time.sleep(0.25)
        lid = info["lid"]
        with sync_playwright() as p:
            br = p.chromium.launch(args=["--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream",
                                         f"--use-file-for-fake-video-capture={y4m}"])
            ctx = br.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True, permissions=["camera"])
            ctx.add_cookies([{"name": "freight_session", "value": info["cookie"], "url": B}])
            pg = ctx.new_page()
            errs = []
            pg.on("pageerror", lambda e: errs.append(str(e)))
            pg.on("dialog", lambda d: d.accept())

            # 1) BOL: the camera finds the page, Auto takes it, cleaned, sent
            pg.goto(f"{B}/d/loads/{lid}")
            pg.click("a.dapp-scan >> nth=0")
            pg.wait_for_selector('[data-step="camera"]:not([hidden])', timeout=60000)
            check(True, "the camera opens (OpenCV loaded from the app)")
            pg.wait_for_function("window.FTScan && FTScan.S.pages.length >= 1 && FTScan.S.pages[0].url", timeout=30000)
            pg0 = pg.evaluate("({found: FTScan.S.pages[0].found, sure: FTScan.S.pages[0].sure, sharp: FTScan.S.pages[0].sharp,"
                              " light: FTScan.S.pages[0].light, warn: FTScan.S.pages[0].warn.length, ml: FTScan.S.ml,"
                              " quad: FTScan.S.pages[0].quad, w: FTScan.S.pages[0].w, h: FTScan.S.pages[0].h})")
            check(pg0["ml"] is True, "the page-finding network loaded (from the app)")
            e1 = corner_err(pg0, cam_scene[1], cam_scene[2], cam_scene[3])
            check(e1 < 1.0 and pg0["sure"], f"dashboard + other paper + wheel: corners found exactly ({e1:.2f}% of the picture)")
            check(pg0["found"], "Auto: the page edges were found and the page was taken by itself")
            check(pg0["warn"] == 0 and pg0["sharp"] > 35 and pg0["light"] > 70,
                  f"sharp and bright enough, no warning ({ {k: pg0[k] for k in ('sharp', 'light', 'warn')} })")
            pg.click(".scn-done")
            pg.wait_for_selector('[data-step="review"]:not([hidden])')
            size = pg.evaluate("new Promise(r => { const i = document.querySelector('[data-big]'); "
                               "(i.complete ? Promise.resolve() : new Promise(x => i.onload = x)).then(() => r([i.naturalWidth, i.naturalHeight])); })")
            check(size[1] > size[0] and 0.72 < size[0] / size[1] < 0.83, f"straightened to the page's shape (portrait, letter-like) {size}")
            white = pg.evaluate("""new Promise(r => { const i = document.querySelector('[data-big]'); const c = document.createElement('canvas');
                c.width = 60; c.height = 60; const g = c.getContext('2d'); g.drawImage(i, i.naturalWidth * .85, i.naturalHeight * .45, 60, 60, 0, 0, 60, 60);
                const d = g.getImageData(0, 0, 60, 60).data; let s = 0; for (let k = 0; k < d.length; k += 4) s += d[k]; r(s / (d.length / 4)); })""")
            check(white > 235, f"Clean B&W: the paper is white ({round(white)})")
            pg.click('[data-act="rotate"]')
            pg.wait_for_timeout(800)
            pg.click('[data-act="rotate"]'); pg.click('[data-act="rotate"]'); pg.click('[data-act="rotate"]')
            pg.wait_for_timeout(800)
            pg.click('[data-act="send"]')
            pg.wait_for_url("**sent=bol", timeout=30000)
            check("BOL sent" in pg.content(), "sent: 'BOL sent - dispatch will check it'")

            # 2) a lumper receipt from photos
            pg.goto(f"{B}/d/loads/{lid}/scan?what=doc")
            pg.click("label.scn-kind:has-text('Lumper')")
            pg.fill("input[name=amount]", "85")
            with pg.expect_file_chooser() as fc:
                pg.click('[data-start="photos"]')
            fc.value.set_files(str(png))
            pg.wait_for_selector('[data-step="review"]:not([hidden]), [data-step="crop"]:not([hidden])', timeout=60000)
            p2 = pg.evaluate("({quad: FTScan.S.pages[0].quad, w: FTScan.S.pages[0].w, h: FTScan.S.pages[0].h, sure: FTScan.S.pages[0].sure})")
            if not p2["sure"]:
                check(pg.inner_text("[data-crop-title]") == "Check the corners", "not sure: 'Check the corners' opens by itself")
                pg.click('[data-act="crop-done"]')
                pg.wait_for_selector('[data-step="review"]:not([hidden])')
                p2["sure"] = False
            e2 = corner_err(p2, photo_scene[1], photo_scene[2], photo_scene[3])
            # the hardest case: exact corners, or (if the scanner isn't sure) it asks the driver to check them - never a quiet bad crop
            check((e2 < 1.0 and p2["sure"]) or not p2["sure"],
                  f"white page on a white desk, half in shadow (from photos): exact or 'Check the corners' ({e2:.2f}%, sure={p2['sure']})")
            pg.click('[data-act="send"]')
            pg.wait_for_url("**sent=doc", timeout=30000)

            # 3) no signal: kept on the phone, sent when back online
            pg.goto(f"{B}/d/loads/{lid}/scan?what=bol")
            pg.wait_for_function("window.FTScan && FTScan.S.pages.length >= 1 && FTScan.S.pages[0].url", timeout=30000)
            pg.click(".scn-done")
            pg.wait_for_selector('[data-step="review"]:not([hidden])')
            ctx.set_offline(True)
            pg.click('[data-act="send"]')
            pg.wait_for_selector('[data-step="queued"]:not([hidden])', timeout=20000)
            check(pg.evaluate("FTOutbox.all().then(a => a.length)") == 1, "no signal: saved on the phone")
            ctx.set_offline(False)
            pg.goto(f"{B}/d/loads/{lid}")
            pg.wait_for_function("FTOutbox.all().then(a => a.length === 0)", timeout=20000)
            check(True, "back online: sent by itself")
            # 4) iPhone: "Scan BOL" opens the iPhone's own camera (full photo); live camera only on request
            ip = br.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True,
                                user_agent="Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 "
                                           "(KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1")
            ip.add_cookies([{"name": "freight_session", "value": info["cookie"], "url": B}])
            ipg = ip.new_page()
            ipg.on("pageerror", lambda e: errs.append(str(e)))
            ipg.goto(f"{B}/d/loads/{lid}/scan?what=bol")
            ipg.wait_for_function("document.querySelector('#scan').getAttribute('data-ready') === '1'", timeout=60000)
            first = ipg.locator(".scn-start[data-step='start'] button").first
            check(first.get_attribute("data-start") == "native" and first.inner_text().strip() == "Scan BOL"
                  and "dapp-primary" in (first.get_attribute("class") or ""), "iPhone: the main button is Scan BOL = the iPhone camera")
            check(ipg.is_hidden('[data-step="camera"]') and "Live scan" in ipg.inner_text('[data-start="camera"]'),
                  "iPhone: no live video on open; 'Live scan (outline + Auto)' is the 2nd choice")
            with ipg.expect_file_chooser() as fc:
                first.click()
            check(ipg.get_attribute("[data-file]", "capture") == "environment", "it asks for the camera (not the photo library)")
            fc.value.set_files(str(png))
            ipg.wait_for_selector('[data-step="review"]:not([hidden]), [data-step="crop"]:not([hidden])', timeout=60000)
            sure = ipg.evaluate("FTScan.S.pages[0].sure")
            if not sure:
                check(ipg.is_visible('[data-step="crop"]') and ipg.inner_text("[data-crop-title]") == "Check the corners",
                      "corners not sure: straight to 'Check the corners'")
                ipg.click('[data-act="crop-done"]')
            ipg.wait_for_selector('[data-step="review"]:not([hidden])')
            check(ipg.evaluate("FTScan.S.native") is True, "Add page opens the iPhone camera again")
            ip.close()
            check(not errs, f"no script errors {errs[:3]}")
            br.close()
        got = json.loads(subprocess.run([PY, "-c", COUNT], env=env, cwd=ROOT, capture_output=True, text=True, check=True).stdout)
        check(len(got["bols"]) == 2 and all(b["source"] == "app" and b["status"] == "review" and b["ref"] for b in got["bols"]),
              f"2 BOLs saved from the app, for review ({got['bols']})")
        check(got["docs"] == [{"kind": "lumper", "pages": 1, "amount": 85.0}], f"the lumper receipt saved ({got['docs']})")
    finally:
        srv.terminate()
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
