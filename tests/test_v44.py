"""
v4.4.0 tests: BOLs (upload, PDF from photos, Delivered when every drop has one), Telegram bot (linking, loads,
BOL photos with questions, buttons), email (TEST_MODE redirect, BOL replies), pages.
Telegram, SMTP and Drive are fakes. Run:  DATABASE_URL=postgresql://... python -m tests.test_v44
"""
import io
import os
import random
import tempfile
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols-")
os.environ["TELEGRAM_BOT_TOKEN"] = "123:TEST-TOKEN"
os.environ["MAIL_USER"] = "me@example.com"
os.environ["MAIL_PASSWORD"] = "abcd efgh ijkl mnop"

from PIL import Image  # noqa: E402

from app import bols, config, db, dispatch, drive, mailer, telegram  # noqa: E402


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        raise SystemExit(1)


def q(sql, *a):
    with db.conn() as c:
        return c.execute(sql, a).fetchall()


def jpeg(seed=1, w=900, h=1200) -> bytes:
    rnd = random.Random(seed)
    im = Image.new("RGB", (w, h), "white")
    px = im.load()
    for _ in range(40000):
        px[rnd.randrange(w), rnd.randrange(h)] = (rnd.randrange(256), rnd.randrange(256), rnd.randrange(256))
    out = io.BytesIO()
    im.save(out, "JPEG", quality=90)
    return out.getvalue()


def pdf_bytes(pages=1) -> bytes:
    from pypdf import PdfWriter
    w = PdfWriter()
    for _ in range(pages):
        w.add_blank_page(612, 792)
    out = io.BytesIO()
    w.write(out)
    return out.getvalue()


# ------------------------------------------------------------------ fakes
SENT = []           # (method, params)
TG_FILES = {}       # file_id -> bytes


def fake_call(method, files=None, http_timeout=30, **params):
    SENT.append((method, params, files))
    if method == "getMe":
        return {"username": "ft_test_bot"}
    if method == "getFile":
        return {"file_path": params["file_id"]}
    return {"message_id": len(SENT)}


telegram.call = fake_call
telegram.download = lambda fid: TG_FILES[fid]
drive.download = lambda fid: pdf_bytes(1)

MAILS = []


class FakeSMTP:
    def __init__(self, host, port, timeout=None):
        self.host = host

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def starttls(self, context=None):
        pass

    def login(self, u, p):
        if p != "abcdefghijklmnop":
            import smtplib
            raise smtplib.SMTPAuthenticationError(535, b"bad")

    def send_message(self, m, to_addrs=None):
        m._to_addrs = to_addrs
        MAILS.append(m)


mailer.smtplib.SMTP = FakeSMTP


def texts():
    return [p.get("text") or p.get("caption") or "" for m, p, f in SENT if m in ("sendMessage", "sendDocument")]


def last_buttons():
    for m, p, f in reversed(SENT):
        if m in ("sendMessage", "sendDocument") and p.get("reply_markup"):
            rm = p["reply_markup"]
            if isinstance(rm, str):
                import json
                rm = json.loads(rm)
            return [b for row in rm["inline_keyboard"] for b in row]
    return []


# ------------------------------------------------------------------ data
db.init_schema()
today = date.today()
with db.conn() as c:
    c.execute("TRUNCATE bols, driver_messages, stops, loads, files, drivers RESTART IDENTITY CASCADE")
    c.execute("""INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01')
                 ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""")
    c.execute("DELETE FROM settings WHERE key LIKE 'tg_%' OR key LIKE 'mail_%'")
    ar = c.execute("INSERT INTO drivers (name, folder_id, email, phone) VALUES ('Ariel Griffin', 'f-ar', 'Ariel@Example.com', '555-1000') RETURNING id").fetchone()["id"]
    bo = c.execute("INSERT INTO drivers (name, folder_id, email) VALUES ('Bruno Palmer', 'f-bo', 'bruno@example.com') RETURNING id").fetchone()["id"]


def mk_load(driver, bill, drops=(("Grand Prairie", "TX"),), loaded=True, pu=today - timedelta(days=2), dr=today - timedelta(days=1)):
    with db.conn() as c:
        lid = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, loaded_at, broker_name)
                           VALUES (%s, %s, %s, %s, 2000, %s, 'Flat World') RETURNING id""",
                        (driver, bill, pu, dr, datetime.now(timezone.utc) if loaded else None)).fetchone()["id"]
        c.execute("""INSERT INTO stops (load_id, seq, kind, location_name, address, city, state, stop_date, date_text)
                     VALUES (%s, 1, 'pickup', 'Acme', '1011 Industrial Dr', 'JEFFERSON CITY', 'MO', %s, '10/14/2026 0800-1400')""", (lid, pu))
        for i, (city, st) in enumerate(drops, 2):
            c.execute("""INSERT INTO stops (load_id, seq, kind, location_name, address, city, state, stop_date)
                         VALUES (%s, %s, 'drop', 'Rcvr', '2617 N Great Southwest Pkwy', %s, %s, %s)""", (lid, i, city.upper(), st, dr))
        c.execute("""INSERT INTO files (drive_file_id, driver_id, name, status, load_id, uploaded_at)
                     VALUES (%s, %s, %s, 'done', %s, now())""",
                  (f"rc-{bill}", driver, f"JEFFERSON CITY MO-GRAND PRAIRIE TX TRUCK 3450 {bill}.pdf", lid))
    return lid


# ------------------------------------------------------------------ PDF
pdf, n = bols.build_pdf([jpeg(1), jpeg(2, 1600, 900), pdf_bytes(2)])
check(pdf[:5] == b"%PDF-" and n == 4, f"two photos + a 2-page PDF -> one PDF with 4 pages ({n})")
try:
    bols.build_pdf([b"hello"])
    check(False, "junk is refused")
except bols.BolError:
    check(True, "junk (not a PDF or picture) is refused")
check(bols.kind_of(b"\x89PNG\r\n\x1a\n....") == "image" and bols.kind_of(b"%PDF-1.7") == "pdf" and bols.kind_of(b"PK\x03\x04") is None,
      "file kind from its first bytes (not the name)")

# ------------------------------------------------------------------ web: upload -> accepted -> Delivered
from fastapi.testclient import TestClient  # noqa: E402

from app.web import app  # noqa: E402

cl = TestClient(app)
from tests._auth import login as _login  # v5.0: email + password, then the authenticator code
_login(cl)

one = mk_load(ar, "132139962")
r = cl.post(f"/loads/{one}/bols", files=[("files", ("p1.jpg", jpeg(3), "image/jpeg")), ("files", ("p2.jpg", jpeg(4), "image/jpeg"))],
            follow_redirects=False)
b = q("SELECT * FROM bols WHERE load_id = %s", one)
ld = q("SELECT delivered_at FROM loads WHERE id = %s", one)[0]
check(r.status_code == 303 and len(b) == 1 and b[0]["status"] == "accepted" and b[0]["pages"] == 2 and ld["delivered_at"],
      "upload 2 photos on a 1-drop load: one 2-page BOL, accepted, load Delivered")
check(bols.pdf_path(b[0]["id"]).exists() and str(bols.pdf_path(b[0]["id"])).startswith(config.BOL_DIR), "BOL PDF saved on the server (BOL_DIR)")
r = cl.get(f"/bols/{b[0]['id']}/file?download=1")
check(r.status_code == 200 and r.headers["content-type"] == "application/pdf"
      and "JEFFERSON CITY MO-GRAND PRAIRIE TX TRUCK 3450 132139962 BOL.pdf" in __import__("urllib.parse").parse.unquote(r.headers.get("content-disposition", "")),
      "download name = rate con name + BOL")
r = cl.get(f"/loads/{one}")
check(r.status_code == 200 and 'id="bol"' in r.text and "all in" in r.text and 'id="send"' in r.text, "load page: BOL card + Send to driver card")

two = mk_load(ar, "5512301", drops=(("Oklahoma City", "OK"), ("Grand Prairie", "TX")))
d1, d2 = [s["id"] for s in bols.drops(two)]
cl.post(f"/loads/{two}/bols", data={"stop_id": str(d1)}, files=[("files", ("a.pdf", pdf_bytes(1), "application/pdf"))])
check(not q("SELECT delivered_at FROM loads WHERE id = %s", two)[0]["delivered_at"] and bols.for_load(two)["accepted"] == 1,
      "2-drop load: BOL for stop 1 -> 1 of 2, not Delivered yet")
w = [x["id"] for x in bols.waiting()]
check(two in w and one not in w, "Waiting for BOL: still-Loaded load past its drop date is listed; delivered one isn't")
cl.post(f"/loads/{two}/bols", data={"stop_id": str(d2)}, files=[("files", ("b.pdf", pdf_bytes(1), "application/pdf"))])
check(q("SELECT delivered_at FROM loads WHERE id = %s", two)[0]["delivered_at"] is not None and bols.for_load(two)["complete"],
      "BOL for stop 2 -> all stops have one -> Delivered")
names = sorted(bols.file_name(bols.get(x["id"])) for x in q("SELECT id FROM bols WHERE load_id = %s", two))
check(names[0].endswith("5512301 BOL 2.pdf") and names[1].endswith("5512301 BOL.pdf"), f"2nd drop's file is '... BOL 2.pdf' ({names})")

# ------------------------------------------------------------------ Telegram: linking
# (4.5.2 asks for the phone by default - tests/test_v452.py covers that; here the old link-only way)
with db.conn() as _c:
    for _k in ('tg_phone_check', 'tg_open_join'):
        _c.execute("INSERT INTO settings (key, value) VALUES (%s, '0') ON CONFLICT (key) DO UPDATE SET value = '0'", (_k,))
code, url = telegram.new_link(ar)
check(url == f"https://t.me/ft_test_bot?start={code}" and len(code) == 10, "driver page link: t.me/<bot>?start=<one-time code>")
SENT.clear()
telegram.handle_update({"update_id": 1, "message": {"message_id": 1, "chat": {"id": 555, "type": "private"},
                                                    "from": {"id": 555, "username": "ariel_g"}, "text": f"/start {code}"}})
d = q("SELECT * FROM drivers WHERE id = %s", ar)[0]
check(d["tg_chat_id"] == 555 and d["tg_username"] == "@ariel_g" and d["tg_link_code"] is None and d["tg_mode"] == "live"
      and "connected" in texts()[-1], "Start with the code links him (code used up)")
telegram.handle_update({"update_id": 2, "message": {"message_id": 2, "chat": {"id": 999, "type": "private"},
                                                    "from": {"id": 999, "username": "stranger"}, "text": f"/start {code}"}})
check("private bot" in texts()[-1] and q("SELECT tg_chat_id FROM drivers WHERE id = %s", ar)[0]["tg_chat_id"] == 555,
      "a stranger (or a used code) gets 'private bot' only")
TG_FILES["x"] = jpeg(9)
n0 = q("SELECT count(*) AS n FROM bols")[0]["n"]
telegram.handle_update({"update_id": 3, "message": {"message_id": 3, "chat": {"id": 999, "type": "private"},
                                                    "from": {"id": 999}, "photo": [{"file_id": "x"}]}})
check(q("SELECT count(*) AS n FROM bols")[0]["n"] == n0, "a stranger's photos are ignored")
telegram.handle_update({"update_id": 4, "message": {"message_id": 4, "chat": {"id": -100, "type": "group"},
                                                    "from": {"id": 555}, "photo": [{"file_id": "x"}]}})
check(q("SELECT count(*) AS n FROM bols")[0]["n"] == n0, "groups are ignored")

# ------------------------------------------------------------------ Telegram: send the load, buttons
three = mk_load(ar, "2249562", loaded=False, pu=today, dr=today + timedelta(days=1))
SENT.clear()
res = dispatch.send_load(three, ["telegram"])
docs = [x for x in SENT if x[0] == "sendDocument"]
check(res[0][0] and docs and docs[0][2]["document"][0].endswith("2249562.pdf") and "Load 2249562" in texts()[0]
      and "PICKUP" in texts()[0] and "Jefferson City, MO" in texts()[0], "Send to driver: summary + the rate con PDF by Telegram")
btns = last_buttons()
check([b["text"] for b in btns] == ["✓ Got it", "Loaded", "📄 Send BOL", "📎 Other document"], "buttons: Got it / Loaded / Send BOL / Other document (v5.3.8)")
msg = q("SELECT * FROM driver_messages WHERE load_id = %s", three)[0]
telegram.handle_update({"update_id": 5, "callback_query": {"id": "c1", "from": {"id": 555}, "data": btns[0]["callback_data"],
                                                           "message": {"chat": {"id": 555}}}})
check(q("SELECT acked_at FROM driver_messages WHERE id = %s", msg["id"])[0]["acked_at"] is not None, "Got it -> 'Got it 9:45 PM' on the load page")
telegram.handle_update({"update_id": 6, "callback_query": {"id": "c2", "from": {"id": 555}, "data": btns[1]["callback_data"],
                                                           "message": {"chat": {"id": 555}}}})
check(q("SELECT loaded_at FROM loads WHERE id = %s", three)[0]["loaded_at"] is not None, "Loaded button marks the load Loaded")
res = dispatch.send_load(three, ["telegram"])
check("UPDATED" in texts()[-2] and q("SELECT count(*) AS n FROM driver_messages WHERE load_id = %s AND kind = 'resend'", three)[0]["n"] == 1,
      "sending again = 'UPDATED' (resend)")
telegram.handle_update({"update_id": 7, "callback_query": {"id": "c3", "from": {"id": 999}, "data": f"loaded:{three}",
                                                           "message": {"chat": {"id": 999}}}})
check(any(m == "answerCallbackQuery" and p.get("text") == "This bot is private." for m, p, f in SENT), "buttons from a stranger do nothing")

# ------------------------------------------------------------------ Telegram: BOL photos
# Ariel has 'three' (loaded, 1 drop) as the only open load now ('one' and 'two' are complete)
SENT.clear()
TG_FILES.update({"p1": jpeg(11), "p2": jpeg(12), "p3": jpeg(13)})
telegram.handle_update({"update_id": 10, "message": {"message_id": 10, "chat": {"id": 555, "type": "private"}, "from": {"id": 555},
                                                     "photo": [{"file_id": "small"}, {"file_id": "p1"}]}})
check("What is this?" in texts()[-1] and not q("SELECT 1 FROM bols WHERE source = 'telegram'"), "v5.3.8: a photo without a button: the bot asks what it is first")
telegram.handle_update({"update_id": 101, "callback_query": {"id": "w101", "from": {"id": 555}, "data": f"what:{q("SELECT id FROM tg_pending ORDER BY id DESC")[0]["id"]}:bol", "message": {"chat": {"id": 555}}}})
b = q("SELECT * FROM bols WHERE source = 'telegram' ORDER BY id DESC")[0]
check(b["load_id"] == three and b["status"] == "review" and b["pages"] == 1 and "2249562" in texts()[-1],
      "one open load: the photo becomes its BOL right away (waits for review), driver told which load")
telegram.handle_update({"update_id": 11, "message": {"message_id": 11, "chat": {"id": 555, "type": "private"}, "from": {"id": 555},
                                                     "photo": [{"file_id": "p2"}], "media_group_id": "g1"}})
telegram.handle_update({"update_id": 12, "message": {"message_id": 12, "chat": {"id": 555, "type": "private"}, "from": {"id": 555},
                                                     "photo": [{"file_id": "p3"}], "media_group_id": "g1"}})
b2 = q("SELECT * FROM bols WHERE id = %s", b["id"])[0]
added = [t for t in texts() if "Page added" in t]
check(b2["pages"] == 3 and len(added) == 1, "more photos within 10 min = more pages of the same BOL (one reply per album)")
r = cl.get("/bols/count").json()
check(r["n"] >= 1 and r["last"] == b["id"] and "2249562" in (r["text"] or ""), "/bols/count for the live badge")
r = cl.get("/bols")
check(r.status_code == 200 and f'id="bol-{b["id"]}"' in r.text and "Telegram" in r.text and "✓ Accept" in r.text, "BOLs to review page lists it")
SENT.clear()
r = cl.post(f"/bols/{b['id']}/accept", data={"next": "/bols"}, follow_redirects=False)
check(q("SELECT status FROM bols WHERE id = %s", b["id"])[0]["status"] == "accepted"
      and q("SELECT delivered_at FROM loads WHERE id = %s", three)[0]["delivered_at"] is not None
      and any("BOL accepted" in t and "delivered" in t for t in texts()), "Accept -> load Delivered, driver told in Telegram")

# 2 open loads -> the bot asks which one; multi-drop -> which stop
four = mk_load(ar, "7730415")
five = mk_load(ar, "8800001", drops=(("Salina", "KS"), ("Denver", "CO")))
SENT.clear()
TG_FILES["p4"] = jpeg(14)
telegram.handle_update({"update_id": 20, "message": {"message_id": 20, "chat": {"id": 555, "type": "private"}, "from": {"id": 555},
                                                     "photo": [{"file_id": "p4"}]}})
telegram.handle_update({"update_id": 201, "callback_query": {"id": "w201", "from": {"id": 555}, "data": f"what:{q('SELECT id FROM tg_pending ORDER BY id DESC')[0]['id']}:bol", "message": {"chat": {"id": 555}}}})
b = q("SELECT * FROM bols WHERE source = 'telegram' ORDER BY id DESC")[0]
btns = last_buttons()
check(b["status"] == "asking" and b["load_id"] is None and "Which load" in texts()[-1]
      and {f"pick:{b['id']}:{four}", f"pick:{b['id']}:{five}"} <= {x["callback_data"] for x in btns}, "2 open loads: the bot asks which load")
telegram.handle_update({"update_id": 21, "callback_query": {"id": "c4", "from": {"id": 555}, "data": f"pick:{b['id']}:{five}",
                                                            "message": {"chat": {"id": 555}}}})
btns = last_buttons()
check("Which stop" in texts()[-1] and len([x for x in btns if x["callback_data"].startswith("stop:")]) == 2 and q("SELECT load_id FROM bols WHERE id = %s", b["id"])[0]["load_id"] == five,
      "a 2-drop load: then which stop")
telegram.handle_update({"update_id": 22, "callback_query": {"id": "c5", "from": {"id": 555}, "data": btns[1]["callback_data"],
                                                            "message": {"chat": {"id": 555}}}})
bb = bols.get(b["id"])
check(bb["status"] == "review" and bb["drop_no"] == 2 and "Denver" in texts()[-1], "stop picked -> waits for review, confirmed to the driver")
SENT.clear()
cl.post(f"/bols/{b['id']}/reject", data={"reason": "Page blurry", "next": "/bols"})
check(q("SELECT status, reject_reason FROM bols WHERE id = %s", b["id"])[0]["reject_reason"] == "Page blurry"
      and any("again" in t and "<b>Page blurry</b>" in t for t in texts()), "Reject -> the driver is asked to resend, with the reason")
# "Send BOL" button -> his next photos go to that load
SENT.clear()
telegram.handle_update({"update_id": 23, "callback_query": {"id": "c6", "from": {"id": 555}, "data": f"bol:{four}",
                                                            "message": {"chat": {"id": 555}}}})
TG_FILES["p5"] = jpeg(15)
telegram.handle_update({"update_id": 24, "message": {"message_id": 24, "chat": {"id": 555, "type": "private"}, "from": {"id": 555},
                                                     "document": {"file_id": "p5", "file_name": "bol.jpg", "mime_type": "image/jpeg"}}})
b = q("SELECT * FROM bols WHERE source = 'telegram' ORDER BY id DESC")[0]
check(b["load_id"] == four and b["status"] == "review", "after 'Send BOL' on a load, his photos go to that load (no question)")

# ------------------------------------------------------------------ email
MAILS.clear()
res = dispatch.send_load(four, ["email"])
m = MAILS[-1]
pu4 = q("SELECT pickup_date FROM loads WHERE id = %s", four)[0]["pickup_date"]
check(res[0][0] and m["To"] == "Ariel@Example.com" and m["Subject"] == f"JEFFERSON CITY MO-GRAND PRAIRIE TX PU {pu4:%m/%d}"
      and m["From"].endswith("<me@example.com>")
      and any(p.get_filename() and p.get_filename().endswith("7730415.pdf") for p in m.iter_attachments()),
      f"v4.6.2 email: subject like the rate con name without the truck + PU day ({m['Subject']}), rate con attached")
check("PRELOAD" not in m.get_body(("plain",)).get_content(), "no preload: no PRELOAD line")
with db.conn() as _c:
    _tp = _c.execute("INSERT INTO trailers (trailer_number) VALUES ('A2824') RETURNING id").fetchone()["id"]
    _c.execute("UPDATE loads SET preloaded_trailer_id = %s WHERE id = %s", (_tp, four))
MAILS.clear()
dispatch.send_load(four, ["email"])
m = MAILS[-1]
hb, tb = m.get_body(("html",)).get_content(), m.get_body(("plain",)).get_content()
check(m["Subject"].startswith("UPDATED JEFFERSON CITY MO") and tb.startswith("PRELOAD # A2824") and "PRELOAD # A2824" in hb
      and "font-size:34px" in hb and "#fde047" in hb, "preloaded: big yellow 'PRELOAD # A2824' on top of the email (and in the plain text)")
with db.conn() as _c:
    _c.execute("UPDATE loads SET preloaded_trailer_id = NULL WHERE id = %s", (four,))
# v4.6.2: a note to the driver on the Send card -> top of the Telegram message and the email, kept for a resend
MAILS.clear(); SENT.clear()
cl.post(f"/loads/{four}/send", data={"via": ["email", "telegram"], "note": "Check in at the guard shack, they need the PO"})
m = MAILS[-1]
tg = [t for t in texts() if "Load 7730415" in t][-1]
check(tg.startswith("📝 <b>Note:</b> Check in at the guard shack") and m.get_body(("plain",)).get_content().startswith("NOTE: Check in")
      and "<b>Note:</b> Check in at the guard shack" in m.get_body(("html",)).get_content(),
      "note to the driver: at the top of the Telegram message and the email")
check("Check in at the guard shack" in cl.get(f"/loads/{four}").text, "the note stays in the box for a resend")
cl.post(f"/loads/{four}/send", data={"via": ["email"], "note": ""})
check("NOTE" not in MAILS[-1].get_body(("plain",)).get_content(), "empty box: no note")
config.TEST_MODE, config.TEST_EMAIL_TO = True, ""
try:
    mailer.send("x@y.com", "s", "b")
    check(False, "TEST_MODE without TEST_EMAIL_TO refuses")
except mailer.MailError:
    check(True, "TEST_MODE without TEST_EMAIL_TO: nothing is sent")
config.TEST_EMAIL_TO = "me+test@gmail.com"
MAILS.clear()
mid, note = mailer.send("driver@real.com", "Load 1", "hi")
check(MAILS[-1]["To"] == "me+test@gmail.com" and MAILS[-1]["Subject"].startswith("[TEST for driver@real.com]") and "instead of" in note,
      "TEST_MODE: email goes to TEST_EMAIL_TO, never to the driver")
SENT.clear()
res = dispatch.send_load(four, ["telegram"])
check(not res[0][0] and "TEST_MODE" in res[0][1] and not [x for x in SENT if x[0] == "sendMessage"],
      "TEST_MODE: a driver linked to the real bot gets no Telegram")
config.TEST_MODE = False

def mail(frm, to, subject, files, reply_to=None):
    e = EmailMessage()
    e["From"], e["To"], e["Subject"], e["Message-ID"] = frm, to, subject, "<abc@mail.example.com>"
    if reply_to:
        e["In-Reply-To"] = reply_to
    e.set_content("BOL attached")
    for data, name, mime in files:
        mt, st = mime.split("/")
        e.add_attachment(data, maintype=mt, subtype=st, filename=name)
    return e.as_bytes()

bid = mailer.handle_message(mail("Bruno <bruno@example.com>", "me@example.com", "Re: Load 7730415 [FT-%s]" % four,
                                 [(jpeg(20), "IMG_1.jpg", "image/jpeg"), (b"tiny" * 10, "logo.png", "image/png")]))
check(bid and bols.get(bid)["load_id"] is None, "email tagged with another driver's load isn't put on that load (you pick it)")
six = mk_load(bo, "6600006")
bid = mailer.handle_message(mail("Bruno <BRUNO@example.com>", "me@example.com", f"Re: Load 6600006 [FT-{six}]",
                                 [(jpeg(21), "IMG_1.jpg", "image/jpeg"), (b"\x89PNG\r\n\x1a\n" + b"0" * 100, "logo.png", "image/png")]))
bb = bols.get(bid)
check(bb and bb["load_id"] == six and bb["source"] == "email" and bb["pages"] == 1 and bb["reply_to"] == "<abc@mail.example.com>",
      "email reply from the driver: BOL on that load (tiny logo skipped), waits for review")
check(mailer.handle_message(mail("someone@else.com", "me@example.com", "BOL", [(jpeg(22), "a.jpg", "image/jpeg")])) is None,
      "email from an address that isn't a driver's: ignored")
config.MAIL_FROM = "bol@example.com"
check(mailer.handle_message(mail("bruno@example.com", "me@example.com", "BOL 6600006", [(jpeg(23), "a.jpg", "image/jpeg")])) is None,
      "with an alias (bol@): mail to your normal address isn't read")
bid2 = mailer.handle_message(mail("bruno@example.com", "bol@example.com", "BOL for 6600006", [(pdf_bytes(1), "bol.pdf", "application/pdf")]))
check(bid2 and bols.get(bid2)["load_id"] == six, "mail to the alias with the load # in the subject: matched")
config.MAIL_FROM = "me@example.com"
MAILS.clear()
cl.post(f"/bols/{bid}/reject", data={"reason": "", "other": "Receiver signature cut off", "next": "/bols"})
m = MAILS[-1]
check(m["To"] == "bruno@example.com" and m["In-Reply-To"] == "<abc@mail.example.com>" and "Receiver signature cut off" in m.get_content(),
      "Reject an emailed BOL: the driver gets an email reply with the reason")

# ------------------------------------------------------------------ pages, settings, safety
r = cl.get(f"/drivers/{ar}")
check(r.status_code == 200 and 'id="telegram"' in r.text and "@ariel_g" in r.text and "Unlink" in r.text, "driver page: Telegram linked + Unlink")
cl.post(f"/drivers/{bo}/telegram", data={"action": "link"})
r = cl.get(f"/drivers/{bo}")
check("https://t.me/ft_test_bot?start=" in r.text and 'data-copy="tg-link"' in r.text, "driver page: personal link to copy")
r = cl.get("/settings")
check("Telegram bot" in r.text and "Email (BOLs, loads)" in r.text, "Settings lists Telegram and Email")
r = cl.get("/today")
check('data-bol-pill' in r.text and "BOLs" in r.text and "to review" in r.text, "menu: BOLs with the count; Today: 'BOLs to review'")
check('class="test-bar"' not in r.text, "no TEST bar normally")
config.TEST_MODE = True
check('class="test-bar"' in cl.get("/today").text, "TEST_MODE: red TEST bar")
config.TEST_MODE = False
import logging  # noqa: E402
check(logging.getLogger("httpx").level >= logging.WARNING, "httpx request logging off (URLs carry the bot token)")
telegram.unlink(ar)
check(q("SELECT tg_chat_id FROM drivers WHERE id = %s", ar)[0]["tg_chat_id"] is None, "Unlink")
# v4.6.1: Settings → Email → Test also sends a test email
import imaplib  # noqa: E402


class _FakeIMAP:
    def __init__(self, host, timeout=None):
        pass

    def login(self, u, p):
        pass

    def logout(self):
        pass


imaplib.IMAP4_SSL = _FakeIMAP
MAILS.clear()
r = cl.post("/settings/connection/email/test", follow_redirects=True)
check(MAILS and MAILS[-1]["Subject"].endswith("Freight Tracker test email") and "test email was sent to" in r.text,
      "Settings → Email → Test signs in AND sends a test email (you see it arrive and in Sent)")
with db.conn() as _c:
    _c.execute("INSERT INTO settings (key, value) VALUES ('cfg:MAIL_COPY_TO', 'office@gmail.com') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
config.forget_cache()
MAILS.clear()
mailer.send("driver@example.com", "Load 1", "hi")
check(MAILS[-1]._to_addrs == ["driver@example.com", "office@gmail.com"] and "office@gmail.com" not in str(MAILS[-1]["Cc"] or "")
      and "office" not in str(MAILS[-1]), "'Also send a copy to': every email also goes to the office address (Bcc - the driver doesn't see it)")
with db.conn() as _c:
    _c.execute("INSERT INTO settings (key, value) VALUES ('cfg:MAIL_COPY_MODE', 'cc') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
config.forget_cache()
mailer.send("driver@example.com", "Load 1", "hi")
check(MAILS[-1]["Cc"] == "office@gmail.com", "Cc instead: the driver sees the copy address")
# v4.6.4: every PDF of the load goes to the driver; a PDF can be removed from the load in the app only
with db.conn() as _c:
    _c.execute("""INSERT INTO files (drive_file_id, driver_id, name, status, load_id, uploaded_at)
                  VALUES ('extra-sheet', %s, 'LOAD SHEET 7730415.pdf', 'done', %s, now())""", (ar, four))
MAILS.clear(); SENT.clear()
with db.conn() as _c:
    _c.execute("UPDATE drivers SET tg_chat_id = 555, tg_mode = 'live' WHERE id = %s", (ar,))
_res = dispatch.send_load(four, ["email", "telegram"])
names = sorted(p.get_filename() for p in MAILS[-1].iter_attachments())
docs = [p for m_, p, f in SENT if m_ == "sendDocument"]
print("DEBUG", _res) if not docs else None
check(len(names) == 2 and "LOAD SHEET 7730415.pdf" in names and len(docs) == 2 and docs[-1].get("reply_markup") and not docs[0].get("reply_markup"),
      "all PDFs of the load go to the driver (email: both attached; Telegram: both, buttons on the last)")
r = cl.get(f"/loads/{four}").text
check("Attach all 2 PDFs of this load" in r and "/files/extra-sheet/hide" in r, "load page: 'Attach all 2 PDFs', each PDF has Remove")
cl.post("/files/extra-sheet/hide", data={"load_id": str(four)})
r = cl.get(f"/loads/{four}").text
check(q("SELECT hidden_at FROM files WHERE drive_file_id = 'extra-sheet'")[0]["hidden_at"] and "Put back" in r
      and "Attach all" not in r, "Remove: off the load in the app (the file row stays, Drive untouched), listed under Removed")
MAILS.clear()
dispatch.send_load(four, ["email"])
check(len(list(MAILS[-1].iter_attachments())) == 1, "a removed PDF isn't sent")
cl.post("/files/extra-sheet/hide", data={"load_id": str(four), "undo": "1"})
check(not q("SELECT hidden_at FROM files WHERE drive_file_id = 'extra-sheet'")[0]["hidden_at"], "Put back works")
# v4.6.4: several emails for a driver (commas)
with db.conn() as _c:
    _c.execute("UPDATE drivers SET email = 'Ariel@Example.com, office.ariel@gmail.com' WHERE id = %s", (ar,))
MAILS.clear()
dispatch.send_load(four, ["email"])
check(MAILS[-1]._to_addrs[:2] == ["Ariel@Example.com", "office.ariel@gmail.com"] and "office.ariel@gmail.com" in MAILS[-1]["To"],
      "a driver with 2 emails: the load goes to both")
check(mailer._driver_by_email("office.ariel@gmail.com")["id"] == ar and mailer._driver_by_email("ariel@example.com")["id"] == ar,
      "a BOL from either of his addresses is his")
check(mailer.addresses("a@x.com; b@y.com  c@z.com,") == ["a@x.com", "b@y.com", "c@z.com"], "commas, semicolons or spaces")
print("\nALL V4.4 TESTS PASSED")
