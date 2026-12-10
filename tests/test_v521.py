"""
v5.2.1 tests: scanner quality - scanned pages go into the PDF exactly as the phone made them (no second compression,
no shrinking), sized like a letter page; other pictures as before; how a scan was taken is kept (camera size /
phone camera / photos); the phone-camera button and the bigger pages are in the scanner. All data is made up.

    DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/t_v521 python -m tests.test_v521
"""
import io
import os
import sys
import tempfile

DATA = tempfile.mkdtemp(prefix="ft-v521-")
os.environ["BOL_DIR"] = os.path.join(DATA, "bols")
os.environ["LOADDOCS_DIR"] = os.path.join(DATA, "load-docs")
os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.pop("TEST_MODE", None)

from PIL import Image, ImageDraw  # noqa: E402
from pypdf import PdfReader  # noqa: E402

from app import bols, db, driverapp, loaddocs, money  # noqa: E402

FAILS = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


def jpeg(size, mode="RGB", exif_rot=None, q=92):
    im = Image.new(mode, size, "white" if mode == "RGB" else 255)
    ImageDraw.Draw(im).text((50, 50), "BILL OF LADING", fill="black" if mode == "RGB" else 0)
    out = io.BytesIO()
    if exif_rot:
        ex = Image.Exif()
        ex[0x0112] = exif_rot
        im.save(out, "JPEG", quality=q, exif=ex)
    else:
        im.save(out, "JPEG", quality=q)
    return out.getvalue()


def image_of(pdf_bytes, page=0):
    pg = PdfReader(io.BytesIO(pdf_bytes)).pages[page]
    x = pg["/Resources"]["/XObject"]
    return pg, x[list(x.keys())[0]].get_object()


# ------------------------------------------------------------------ the PDF keeps scanner pages as they are
page = jpeg((2318, 3000))
pdf, n = bols.build_pdf([page, jpeg((2318, 3000), "L")])
pg, im = image_of(pdf)
check(n == 2 and page in pdf and im["/Filter"] == "/DCTDecode" and im.get_data() == page,
      "a scanner page goes into the PDF byte for byte (no second compression)")
check(abs(float(pg.mediabox.width) - 612) < 2 and abs(float(pg.mediabox.height) - 792) < 2, "sized like a letter page (8.5 × 11 in)")
check(int(im["/Width"]) == 2318 and int(im["/Height"]) == 3000, "full size kept (not shrunk to 2200)")
pg2, im2 = image_of(pdf, 1)
check(im2["/ColorSpace"] == "/DeviceGray", "a black & white page stays gray")
big = jpeg((4032, 3024))
pg, im = image_of(bols.build_pdf([big])[0])
check(max(int(im["/Width"]), int(im["/Height"])) <= bols.MAX_SIDE, "a big photo (Telegram / email) is still made smaller, as before")
rot = jpeg((1200, 900), exif_rot=6)
pg, im = image_of(bols.build_pdf([rot])[0])
check(int(im["/Width"]) == 900 and int(im["/Height"]) == 1200, "a photo that needs turning is still turned the right way up")
png = io.BytesIO()
Image.new("RGB", (800, 1000), "white").save(png, "PNG")
check(bols.build_pdf([png.getvalue()])[1] == 1, "PNG pictures work as before")
check(open(os.path.join(os.path.dirname(__file__), "..", "app", "bols.py")).read().count("_jpeg_as_is(data, im)") == 1, "one place decides")

# ------------------------------------------------------------------ the scanner (what the phone runs)
js = open("app/static/scan.js").read()
tpl = open("app/templates/driver/scan.html").read()
check("LONG = 3000" in js and "JPEG_Q = 0.92" in js and "INTER_CUBIC" in js and "function sharpen" in js,
      "pages at 3000 px, one high-quality JPEG, better resizing, light sharpening")
check("takePhoto()" in js and "ImageCapture" in js and "width: {ideal: 4096}, height: {ideal: 3072}" in js,
      "Android: a real photo; the biggest 4:3 camera picture otherwise")
check("setAttribute('capture', 'environment')" in js and 'data-start="native"' in tpl and 'data-act="native"' in tpl,
      "iPhone camera (sharpest): the phone's own camera, from the start screen and the camera view")
check('data-res' in tpl and "Camera ' + w + '×' + h" in js, "the camera size shows in the corner")

# ------------------------------------------------------------------ how it was taken is kept
from fastapi.testclient import TestClient  # noqa: E402
from datetime import timedelta  # noqa: E402
from app import auth  # noqa: E402
from app.web import app  # noqa: E402

db.init_schema()
with db.conn() as c:
    c.execute("TRUNCATE users, role_permissions, roles RESTART IDENTITY CASCADE")
    c.execute("TRUNCATE loads, drivers RESTART IDENTITY CASCADE")
    c.execute("INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
auth._READY["done"] = False      # noqa: SLF001
auth.forget_roles()
auth.ready()
T = money.today()
with db.conn() as c:
    sam = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Sam Testdriver', 'f-s') RETURNING id").fetchone()["id"]
    lid = c.execute("INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, loaded_at) VALUES (%s, 'Q-1', %s, %s, now()) RETURNING id",
                    (sam, T, T)).fetchone()["id"]
    c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 1, 'pickup', 'Denver', 'CO', %s), (%s, 2, 'drop', 'Dallas', 'TX', %s)",
              (lid, T, lid, T))
    c.execute("INSERT INTO driver_messages (driver_id, load_id, channel, kind, ok) VALUES (%s, %s, 'email', 'load', TRUE)", (sam, lid))


def as_driver(driver_id):
    import base64
    import json
    import time
    from itsdangerous import TimestampSigner
    from app import config
    uid = driverapp.ensure_user(driver_id)
    with db.conn() as c:
        c.execute("UPDATE users SET driver_ready_at = now() WHERE id = %s", (uid,))
    cl = TestClient(app, headers={"Origin": "http://testserver"})
    raw = TimestampSigner(config.SECRET_KEY).sign(base64.b64encode(json.dumps(
        {"uid": uid, "sv": auth.get_user(uid)["session_version"], "last": int(time.time())}).encode())).decode()
    cl.cookies.set("freight_session", raw)
    return cl


dc = as_driver(sam)
r = dc.post(f"/d/loads/{lid}/bols", data={"stop": "", "ref": "ref-q-0001", "cam": "3024x4032+photo"},
            files=[("pages", ("p01.jpg", page, "image/jpeg"))])
b = bols.get(r.json()["id"])
check(b["scan_info"] == "3024x4032+photo", "the camera size is kept with the BOL")
check(bols.pdf_path(b["id"]).read_bytes().count(page) == 1, "the BOL PDF holds the page exactly as sent")
r = dc.post(f"/d/loads/{lid}/docs", data={"kind": "scale", "stop": "", "ref": "ref-q-0002", "cam": "phone-camera<script>"},
            files=[("pages", ("p01.jpg", page, "image/jpeg"))])
check(loaddocs.get(r.json()["id"])["scan_info"] == "phone-camerascript", "documents too (only safe characters kept)")
check(driverapp.VERSION.startswith("5."), "version 5.2.1 or later")

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
