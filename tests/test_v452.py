"""
v4.5.2 tests: Telegram by phone (match / waiting / approve / ignore / inactive = unlinked), Settings -> Telegram drivers,
BOL copies in Drive (sign-in paste-back, adds only, "(2)" names, retry, never delete), SMS "RC sent" through the
Android phone (every time / only if no Got it), "PDF scan" wording. Telegram, Google and the phone are fakes.
Run:  DATABASE_URL=postgresql://... python -m tests.test_v452
"""
import ast
import base64
import io
import json
import os
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols452-")
os.environ["APP_ENCRYPTION_KEY"] = "Zm9yLXRlc3RzLW9ubHktMzItYnl0ZXMtbG9uZy1rZXk="
os.environ["TELEGRAM_BOT_TOKEN"] = "123:TEST-TOKEN"
os.environ["BOL_OAUTH_CLIENT_ID"] = "cid.apps.googleusercontent.com"
os.environ["BOL_OAUTH_CLIENT_SECRET"] = "csecret"
os.environ["SMS_URL"] = "192.168.1.50:8080"
os.environ["SMS_USER"] = "sms"
os.environ["SMS_PASSWORD"] = "smspw"
for _k in ("MAIL_USER", "MAIL_PASSWORD", "GEMINI_API_KEY", "MAPS_PROVIDER", "SMS_WHEN", "SMS_TEST_TO"):
    os.environ.pop(_k, None)

import httpx  # noqa: E402

from app import bol_drive, bols, config, db, dispatch, drive, sms, telegram  # noqa: E402


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        raise SystemExit(1)


def q(sql, *a):
    with db.conn() as c:
        return c.execute(sql, a).fetchall()


def pdf_bytes(pages=1) -> bytes:
    from pypdf import PdfWriter
    w = PdfWriter()
    for _ in range(pages):
        w.add_blank_page(612, 792)
    out = io.BytesIO()
    w.write(out)
    return out.getvalue()


# ------------------------------------------------------------------ fake Telegram
SENT = []


def fake_call(method, files=None, http_timeout=30, **params):
    SENT.append((method, params))
    if method == "getMe":
        return {"username": "ft_test_bot"}
    return {"message_id": len(SENT)}


telegram.call = fake_call
drive.download = lambda fid: pdf_bytes(1)


def texts():
    return [p.get("text") or p.get("caption") or "" for m, p in SENT if m in ("sendMessage", "sendDocument")]


def last_markup():
    for m, p in reversed(SENT):
        if m == "sendMessage":
            return p.get("reply_markup") or {}
    return {}


def msg(uid, text=None, contact=None, username=None):
    m = {"message_id": len(SENT) + 1, "chat": {"id": uid, "type": "private"}, "from": {"id": uid, "username": username or f"u{uid}"}}
    if text is not None:
        m["text"] = text
    if contact is not None:
        m["contact"] = contact
    telegram.handle_update({"update_id": len(SENT) + 1, "message": m})


def share(uid, phone, owner=None):
    msg(uid, contact={"phone_number": phone, "user_id": uid if owner is None else owner, "first_name": "X"})


# ------------------------------------------------------------------ fake Google + phone (one fake httpx for both)
class R:
    def __init__(self, code, body):
        self.status_code, self._b = code, body

    def json(self):
        if isinstance(self._b, Exception):
            raise self._b
        return self._b


CALLS = []          # (method, url)
DRIVE = {"files": {}, "n": 0, "down": False}
PHONE = {"n": 0, "state": "Delivered", "down": False}


def _id_token(email):
    p = base64.urlsafe_b64encode(json.dumps({"email": email}).encode()).decode().rstrip("=")
    return f"h.{p}.s"


def fake_request(method, url, headers=None, timeout=None, params=None, json=None, content=None, data=None, auth=None):
    CALLS.append((method, url))
    if url.startswith("https://oauth2.googleapis.com/token"):
        if data.get("grant_type") == "authorization_code":
            if data.get("code") != "GOODCODE":
                return R(400, {"error": "invalid_grant", "error_description": "Bad Request"})
            return R(200, {"access_token": "at1", "expires_in": 3599, "refresh_token": "rt-secret-9876",
                           "scope": "https://www.googleapis.com/auth/drive.file openid https://www.googleapis.com/auth/userinfo.email",
                           "id_token": _id_token("bols.example@gmail.com")})
        return R(200, {"access_token": "at2", "expires_in": 3599})
    if url.startswith("https://oauth2.googleapis.com/revoke"):
        return R(200, {})
    if "googleapis.com" in url:
        if DRIVE["down"]:
            raise httpx.ConnectError("down")
        if url.startswith(bol_drive.UPLOAD.split("?")[0]):
            meta = json_part(content)
            DRIVE["n"] += 1
            fid = f"file{DRIVE['n']}"
            DRIVE["files"][fid] = {"name": meta["name"], "parents": meta["parents"], "pdf": b"%PDF" in content}
            return R(200, {"id": fid, "name": meta["name"]})
        if method == "POST" and url == bol_drive.FILES:
            DRIVE["n"] += 1
            fid = f"folder{DRIVE['n']}"
            DRIVE["files"][fid] = {"name": json["name"], "folder": True}
            return R(200, {"id": fid})
        if method == "GET" and url == bol_drive.FILES:
            qy = params["q"]
            if "in parents" in qy:
                parent = qy.split("'")[1]
                return R(200, {"files": [{"name": f["name"]} for f in DRIVE["files"].values() if parent in (f.get("parents") or [])]})
            return R(200, {"files": [{"id": k} for k, f in DRIVE["files"].items() if f.get("folder")]})
        if method == "GET" and url.startswith(bol_drive.FILES + "/"):
            fid = url.rsplit("/", 1)[1]
            if fid not in DRIVE["files"]:
                return R(404, {"error": {"message": "File not found"}})
            return R(200, {"id": fid, "trashed": False})
        return R(400, {"error": {"message": "unexpected " + url}})
    if "192.168.1.50" in url:
        if PHONE["down"]:
            raise httpx.ConnectError("no route")
        if auth != ("sms", "smspw"):
            return R(401, {})
        if method == "POST":
            PHONE["n"] += 1
            PHONE.setdefault("sent", []).append(json)
            return R(202, {"id": f"sms{PHONE['n']}", "state": "Pending"})
        return R(200, {"id": url.rsplit("/", 1)[1], "state": PHONE["state"]})
    raise AssertionError("unexpected call " + url)


def json_part(content: bytes) -> dict:
    head = content.split(b"\r\n\r\n", 1)[1].split(b"\r\n--", 1)[0]
    return json_mod.loads(head.decode())


json_mod = json


class FakeHttpx:
    HTTPError = httpx.HTTPError
    ConnectError = httpx.ConnectError

    @staticmethod
    def request(method, url, **kw):
        return fake_request(method, url, **kw)

    @staticmethod
    def post(url, **kw):
        return fake_request("POST", url, **kw)

    @staticmethod
    def get(url, **kw):
        return fake_request("GET", url, **kw)


bol_drive.httpx = FakeHttpx
sms.httpx = FakeHttpx

# ------------------------------------------------------------------ data
db.init_schema()
today = date.today()
with db.conn() as c:
    c.execute("TRUNCATE bols, driver_messages, stops, loads, files, tg_people, drivers RESTART IDENTITY CASCADE")
    c.execute("""INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01')
                 ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""")
    c.execute("DELETE FROM settings WHERE key LIKE 'tg_%' OR key LIKE 'bol_drive%' OR key LIKE 'cfg:%' OR key = 'sms_status'")
    c.execute("INSERT INTO settings (key, value) VALUES ('tg_bot_username', 'ft_test_bot')")
    art = c.execute("INSERT INTO drivers (name, folder_id, phone) VALUES ('Artie Pilson', 'f-a', '(555) 201-4478') RETURNING id").fetchone()["id"]
    nar = c.execute("INSERT INTO drivers (name, folder_id, phone) VALUES ('Nolan Avery', 'f-n', '555.330.1187') RETURNING id").fetchone()["id"]
    old = c.execute("INSERT INTO drivers (name, folder_id, phone, active) VALUES ('Vance Gasperi', 'f-v', '555-777-0102', FALSE) RETURNING id").fetchone()["id"]


def mk_load(driver, bill):
    with db.conn() as c:
        lid = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, loaded_at, broker_name)
                           VALUES (%s, %s, %s, %s, 2000, now(), 'Flat World') RETURNING id""",
                        (driver, bill, today - timedelta(days=2), today - timedelta(days=1))).fetchone()["id"]
        c.execute("""INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 1, 'pickup', 'DENVER', 'CO', %s)""",
                  (lid, today - timedelta(days=2)))
        c.execute("""INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 2, 'drop', 'DALLAS', 'TX', %s)""",
                  (lid, today - timedelta(days=1)))
        c.execute("""INSERT INTO files (drive_file_id, driver_id, name, status, load_id, uploaded_at)
                     VALUES (%s, %s, %s, 'done', %s, now())""", (f"rc-{bill}", driver, f"DENVER CO-DALLAS TX TRUCK 3450 {bill}.pdf", lid))
    return lid


# ------------------------------------------------------------------ Telegram: by phone
check(telegram.phone_check() and telegram.open_join(), "defaults: phone check on, connecting without a link on")
SENT.clear()
msg(1000, "hi")
mk = last_markup()
check(mk.get("keyboard") and mk["keyboard"][0][0].get("request_contact") and "private bot" not in texts()[-1],
      "writing 'hi' instead of pressing Start also gets the Share my phone number button")
with db.conn() as c:
    c.execute("DELETE FROM tg_people WHERE tg_user_id = 1000")
check(telegram.norm_phone("+1 (555) 201-4478") == "5552014478" == telegram.norm_phone("555.201.4478")
      and telegram.show_phone("5552014478") == "(555) 201-4478", "phone numbers compared by digits (+1, dots, dashes don't matter)")

SENT.clear()
msg(1001, "/start")
mk = last_markup()
check(q("SELECT status FROM tg_people WHERE tg_user_id = 1001")[0]["status"] == "asked"
      and mk.get("keyboard") and mk["keyboard"][0][0].get("request_contact"), "Start without a link: asks to share the phone (button)")
share(1001, "+15550000000", owner=42)
check(not q("SELECT 1 FROM drivers WHERE tg_chat_id = 1001") and "your own" in texts()[-1],
      "someone else's contact card is refused (must be his own number)")
share(1001, "+1 555 201 4478")
d = q("SELECT * FROM drivers WHERE id = %s", art)[0]
check(d["tg_chat_id"] == 1001 and d["tg_how"] == "phone" and d["tg_phone"] == "5552014478"
      and not q("SELECT 1 FROM tg_people WHERE tg_user_id = 1001"), "number matches an active driver -> connected right away")
check("matches our list" in texts()[-1] and "📄 Send BOL" in texts()[-1] and "📎 Other document" in texts()[-1]
      and last_markup().get("remove_keyboard"), "welcome: connected, how to send the BOL / other papers (v5.3.8), button removed")

msg(1002, "/start")
share(1002, "555-999-1234")
p = q("SELECT * FROM tg_people WHERE tg_user_id = 1002")[0]
check(p["status"] == "waiting" and p["phone"] == "5559991234" and "isn't on our driver list" in texts()[-1],
      "unknown number -> Waiting for approval, he's told dispatch will approve")
msg(1002, "hello?")
check("waiting for dispatch" in texts()[-1], "while waiting, messages get 'waiting for approval' (nothing saved)")

msg(1003, "/start")
share(1003, "555-777-0102")
check(q("SELECT status FROM tg_people WHERE tg_user_id = 1003")[0]["status"] == "waiting"
      and not q("SELECT tg_chat_id FROM drivers WHERE id = %s", old)[0]["tg_chat_id"],
      "an inactive driver's number doesn't connect (only active drivers match)")

# personal link + phone check
code, url = telegram.new_link(nar)
msg(1004, f"/start {code}")
check(q("SELECT want_driver_id FROM tg_people WHERE tg_user_id = 1004")[0]["want_driver_id"] == nar and "Hi Nolan" in texts()[-1],
      "personal link with the phone check on: asks for the phone too")
share(1004, "+1 555 123 0000")
check(q("SELECT status FROM tg_people WHERE tg_user_id = 1004")[0]["status"] == "waiting"
      and not q("SELECT tg_chat_id FROM drivers WHERE id = %s", nar)[0]["tg_chat_id"],
      "link + a different number -> waiting (not linked)")

# Settings page + approve / ignore
from fastapi.testclient import TestClient  # noqa: E402

from app.web import app  # noqa: E402

cl = TestClient(app)
from tests._auth import login as _login  # v5.0: email + password, then the authenticator code
_login(cl)
r = cl.get("/settings")
check(r.status_code == 200 and 'id="tg-drivers"' in r.text and "Waiting for approval" in r.text and "(555) 999-1234" in r.text
      and "Artie Pilson" in r.text and "phone ✓ matches" in r.text and "Text him the bot" in r.text
      and "sms:" in r.text and "ft_test_bot" in r.text,
      "Settings → Telegram drivers: waiting, linked (phone matched), not linked + 'Text him the bot'")
pid = q("SELECT id FROM tg_people WHERE tg_user_id = 1004")[0]["id"]
SENT.clear()
r = cl.post(f"/telegram/people/{pid}/approve", data={"driver_id": str(nar)}, follow_redirects=False)
d = q("SELECT * FROM drivers WHERE id = %s", nar)[0]
check(r.status_code == 303 and d["tg_chat_id"] == 1004 and d["tg_how"] == "approved" and d["tg_phone"] == "5551230000"
      and "approved you as" in texts()[-1], "Approve as… -> connected, his number remembered, he's told")
telegram.unlink(nar)
msg(1004, "/start")
share(1004, "+1 555 123 0000")
check(q("SELECT tg_chat_id FROM drivers WHERE id = %s", nar)[0]["tg_chat_id"] == 1004, "the remembered number connects him next time")

pid2 = q("SELECT id FROM tg_people WHERE tg_user_id = 1002")[0]["id"]
cl.post(f"/telegram/people/{pid2}/ignore")
msg(1002, "/start")
share(1002, "555-999-1234")
check(q("SELECT status FROM tg_people WHERE tg_user_id = 1002")[0]["status"] == "ignored", "Ignore: stays ignored even if he tries again")
r = cl.get("/settings")
check("ignored" in r.text and "Recent strangers" in r.text, "ignored people show in Recent strangers")

# switches
cl.post("/settings/telegram", data={"phone_check": "on"})
check(telegram.phone_check() and not telegram.open_join(), "switch: connecting without a link off")
SENT.clear()
msg(1005, "/start")
check("private bot" in texts()[-1] and q("SELECT status FROM tg_people WHERE tg_user_id = 1005")[0]["status"] == "stranger",
      "without a link (switch off): stranger gets 'private bot', listed in Recent strangers")
cl.post("/settings/telegram", data={"open_join": "on"})
with db.conn() as c:
    c.execute("UPDATE drivers SET active = TRUE WHERE id = %s", (old,))
code, _u = telegram.new_link(old)
msg(1006, f"/start {code}")
check(q("SELECT tg_chat_id, tg_how FROM drivers WHERE id = %s", old)[0]["tg_how"] == "link",
      "phone check off: the personal link connects him right away (old way)")
cl.post("/settings/telegram", data={"phone_check": "on", "open_join": "on"})

# inactive = unlinked
SENT.clear()
r = cl.post(f"/drivers/{old}", data={"name": "Vance Gasperi", "folder": "f-v", "next": f"/drivers/{old}"}, follow_redirects=False)
d = q("SELECT * FROM drivers WHERE id = %s", old)[0]
check(not d["tg_chat_id"] and "set inactive" in (d["tg_note"] or "") and "no longer connected" in texts()[-1],
      "set inactive -> Telegram unlinked by itself, he's told once, note on his page")
r = cl.get(f"/drivers/{old}")
check("set inactive" in r.text and "Inactive drivers can't use the bot" in r.text, "driver page shows why")
r = cl.get(f"/drivers/{nar}")
check("TELEGRAM_BOT_TOKEN" not in r.text and ("approved by you" in r.text or "matches" in r.text),
      "driver page: no more 'TELEGRAM_BOT_TOKEN in .env', shows how he connected")

# wording
one = mk_load(art, "132139962")
s = dispatch.summary(one)
for t in (dispatch.text_telegram(s), dispatch.text_email(s)):
    check("photo" not in t.lower() and "PDF scan" in t, "load message asks for the BOL as a PDF scan, never photos")
src = Path("app/telegram.py").read_text() + Path("app/dispatch.py").read_text()
said = [n.value for n in ast.walk(ast.parse(src)) if isinstance(n, ast.Constant) and isinstance(n.value, str)
        and ("photo" in n.value.lower()) and not n.value.startswith(("photo_", "\n", "(file_id"))]
check(not [x for x in said if "send" in x.lower()], f"no driver-facing text tells them to send photos ({said[:2]})")

# ------------------------------------------------------------------ BOL copies in Drive
tree = ast.parse(Path("app/bol_drive.py").read_text())
bad = []
for n in ast.walk(tree):
    if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in ("delete", "patch", "put"):
        bad.append(n.func.attr)
    if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "_req" and n.args and isinstance(n.args[0], ast.Constant) \
            and n.args[0].value not in ("GET", "POST"):
        bad.append(n.args[0].value)
    if isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value.upper() in ("DELETE", "PATCH", "PUT"):
        bad.append(n.value)
    if isinstance(n, ast.Dict) and any(isinstance(k, ast.Constant) and k.value in ("trashed", "removeParents", "addParents") for k in n.keys):
        bad.append("trash/move")
check(not bad, f"BOL Drive code can only create and read: no delete / trash / update / move calls ({bad})")
check(bol_drive.SCOPE.split()[0].endswith("/drive.file") and "gmail" not in bol_drive.SCOPE,
      "permission asked: only files this app created (drive.file), nothing for Gmail")

r = cl.get("/settings")
check('id="bol-drive"' in r.text and "Connect BOL account" in r.text and "Adds files only" in r.text, "Settings: BOL copies card with Connect")
r = cl.post("/settings/bol-drive/connect", follow_redirects=False)
loc = r.headers.get("location", "")
check(r.status_code == 303 and loc.startswith("https://accounts.google.com/") and "drive.file" in loc and "code_challenge" in loc
      and "access_type=offline" in loc and "127.0.0.1" in loc, "Connect opens Google's sign-in (offline, PKCE, drive.file)")
state = loc.split("state=")[1].split("&")[0]
r = cl.post("/settings/bol-drive/finish", data={"pasted": f"http://127.0.0.1:53682/?state={state}&code=BADCODE&scope=x"})
check(not bol_drive.connected(), "a wrong code isn't saved")
r = cl.post("/settings/bol-drive/finish", data={"pasted": f"http://127.0.0.1:53682/?state={state}&code=GOODCODE&scope=x"})
raw = q("SELECT value FROM settings WHERE key = 'bol_drive_token'")[0]["value"]
check(bol_drive.connected() and bol_drive.account() == "bols.example@gmail.com" and raw.startswith("enc:") and "rt-secret" not in raw,
      "pasting the address back connects the account (sign-in saved encrypted)")

# BOL accepted before the account was connected isn't copied; one accepted after is
with db.conn() as c:
    c.execute("UPDATE settings SET value = %s WHERE key = 'bol_drive_since'", ((datetime.now(timezone.utc) - timedelta(seconds=2)).isoformat(),))
cl.post(f"/loads/{one}/bols", files=[("files", ("bol.pdf", pdf_bytes(2), "application/pdf"))])
b1 = q("SELECT * FROM bols WHERE load_id = %s", one)[0]
r = cl.get(f"/loads/{one}")
check(b1["status"] == "accepted" and "Drive: waiting" in r.text, "accepted BOL: 'Drive: waiting' until the messenger copies it")
CALLS.clear()
n = bol_drive.copy_pending()
b1 = q("SELECT * FROM bols WHERE id = %s", b1["id"])[0]
f = DRIVE["files"].get(b1["drive_file_id"] or "")
fold = q("SELECT bol_drive_folder FROM drivers WHERE id = %s", art)[0]["bol_drive_folder"]
check(n == 1 and f and f["name"] == "DENVER CO-DALLAS TX TRUCK 3450 132139962 BOL.pdf" and f["parents"] == [fold]
      and DRIVE["files"][fold]["name"] == "BOLs - Artie Pilson" and f["pdf"],
      "copied: folder 'BOLs - Artie Pilson' made by the app, file named like the RC + BOL")
check(all(m in ("GET", "POST") for m, u in CALLS), "only GET / POST were sent to Google")
r = cl.get(f"/loads/{one}")
check("In Drive ✓" in r.text and f"drive.google.com/file/d/{b1['drive_file_id']}" in r.text, "load page: In Drive ✓ with a link")
r = cl.get(f"/drivers/{art}")
check(f"drive/folders/{fold}" in r.text and "drag it once" in r.text, "driver page: his BOL folder link + drag it once")

# a corrected BOL for the same stop -> new file "(2)", never over the old one
cl.post(f"/loads/{one}/bols", files=[("files", ("bol2.pdf", pdf_bytes(1), "application/pdf"))])
bol_drive.copy_pending()
names = sorted(x["name"] for x in DRIVE["files"].values() if not x.get("folder"))
check(names == ["DENVER CO-DALLAS TX TRUCK 3450 132139962 BOL (2).pdf", "DENVER CO-DALLAS TX TRUCK 3450 132139962 BOL.pdf"],
      f"corrected BOL is a new file '... BOL (2)' next to the old one ({names})")
n_files = len(DRIVE["files"])
r = cl.post(f"/bols/{b1['id']}/undo", data={"next": f"/loads/{one}"})
check("still in Drive" in r.text and len(DRIVE["files"]) == n_files, "Undo: the Drive copy stays (you're told where it is)")
r = cl.get(f"/loads/{one}")
check("Still in Drive" in r.text, "load page: 'Still in Drive' after Undo")
r = cl.post(f"/bols/{b1['id']}/delete", data={"next": f"/loads/{one}"})
check(len(DRIVE["files"]) == n_files and "still in Drive" in r.text, "Delete in the app: nothing deleted in Drive")

# folder you deleted in Drive -> made again; Google down -> retried
DRIVE["files"].pop(fold)
two = mk_load(art, "5512301")
cl.post(f"/loads/{two}/bols", files=[("files", ("x.pdf", pdf_bytes(1), "application/pdf"))])
DRIVE["down"] = True
bol_drive.copy_pending()
b2 = q("SELECT * FROM bols WHERE load_id = %s", two)[0]
r = cl.get("/bols?tab=accepted")
check(b2["drive_error"] and not b2["drive_file_id"] and "not copied (retrying)" in r.text, "Google not reachable: 'not copied (retrying)'")
DRIVE["down"] = False
check(bol_drive.copy_pending() == 0, "retries wait a little (no hammering)")
cl.post(f"/bols/{b2['id']}/drive-retry", data={"next": "/bols?tab=accepted"})
b2 = q("SELECT * FROM bols WHERE id = %s", b2["id"])[0]
newf = q("SELECT bol_drive_folder FROM drivers WHERE id = %s", art)[0]["bol_drive_folder"]
check(b2["drive_file_id"] and newf != fold and DRIVE["files"][newf]["name"] == "BOLs - Artie Pilson",
      "Retry copies it; a folder deleted in Drive is made again")
r = cl.post("/settings/connection/boldrive/test", follow_redirects=True)
check("Signed in to bols.example@gmail.com" in r.text, "Test: lists only the app's own folders")
CALLS.clear()
cl.post("/settings/bol-drive/disconnect")
check(not bol_drive.connected() and [u for m, u in CALLS if "revoke" in u] and not [u for m, u in CALLS if "googleapis.com/drive" in u],
      "Disconnect: sign-in cancelled, nothing in Drive touched")

# ------------------------------------------------------------------ SMS
check(sms.e164("(555) 201-4478") == "+15552014478", "phone -> +1 format for the gateway")
r = cl.get(f"/loads/{one}")
check('name="text_driver"' in r.text and "(555) 201-4478" in r.text, "load page: 'Text him \"RC sent\"' with his number")
SENT.clear()
cl.post(f"/loads/{one}/send", data={"via": "telegram", "attach_rc": "on", "text_driver": "on"})
sent = PHONE.get("sent", [])
m = q("SELECT * FROM driver_messages WHERE load_id = %s AND channel = 'sms'", one)
check(sent and sent[-1]["phoneNumbers"] == ["+15552014478"] and "RC for load 132139962 sent to your Telegram" in sent[-1]["textMessage"]["text"]
      and m and m[0]["kind"] == "sms" and m[0]["ok"] and m[0]["ext_id"] == "sms1",
      "every time: texted right after the RC went out (through the phone), logged")
sms.refresh_states()
r = cl.get(f"/loads/{one}")
check("delivered ✓" in r.text and '"RC sent"' in r.text, "the phone's status shows on the load page (delivered ✓)")

with db.conn() as c:
    c.execute("INSERT INTO settings (key, value) VALUES ('cfg:SMS_WHEN', 'nogotit') ON CONFLICT (key) DO UPDATE SET value = 'nogotit'")
config.forget_cache()
n0 = PHONE["n"]
cl.post(f"/loads/{two}/send", data={"via": "telegram", "text_driver": "on"})
w = q("SELECT * FROM driver_messages WHERE load_id = %s AND channel = 'sms'", two)
check(w and w[0]["kind"] == "sms_wait" and PHONE["n"] == n0, "only if no Got it: nothing sent yet, waits 15 min")
sms.due()
check(PHONE["n"] == n0, "before 15 min: still waiting")
with db.conn() as c:
    c.execute("UPDATE driver_messages SET sent_at = now() - interval '20 minutes' WHERE load_id = %s", (two,))
sms.due()
w = q("SELECT * FROM driver_messages WHERE load_id = %s AND channel = 'sms'", two)[0]
check(PHONE["n"] == n0 + 1 and w["kind"] == "sms" and w["ok"], "no Got it after 15 min -> texted")
three = mk_load(art, "777")
cl.post(f"/loads/{three}/send", data={"via": "telegram", "text_driver": "on"})
with db.conn() as c:
    c.execute("UPDATE driver_messages SET sent_at = now() - interval '20 minutes' WHERE load_id = %s", (three,))
    c.execute("UPDATE driver_messages SET acked_at = now() WHERE load_id = %s AND kind = 'load'", (three,))
sms.due()
w = q("SELECT * FROM driver_messages WHERE load_id = %s AND channel = 'sms'", three)[0]
check(PHONE["n"] == n0 + 1 and w["kind"] == "sms_skip", "he pressed Got it -> no text")

with db.conn() as c:
    c.execute("UPDATE settings SET value = 'every' WHERE key = 'cfg:SMS_WHEN'")
config.forget_cache()
PHONE["down"] = True
res = dispatch.send_load(one, ["telegram"], True, True)
check(any(ok for ok, _ in res) and any((not ok) and "phone not reachable" in m for ok, m in res),
      "phone off: the load still goes out by Telegram; 'Text not sent - phone not reachable'")
r = cl.get("/settings")
check("Text messages (SMS)" in r.text and "Problem" in r.text, "Settings shows the phone problem")
PHONE["down"] = False

config.TEST_MODE = True
try:
    with db.conn() as c:
        c.execute("DELETE FROM settings WHERE key = 'cfg:SMS_TEST_TO'")
    config.forget_cache()
    try:
        sms.send("(555) 201-4478", "x")
        check(False, "test copy without a test number must not text drivers")
    except sms.SmsError:
        check(True, "TEST copy without a test number: nothing is texted")
    with db.conn() as c:
        c.execute("INSERT INTO settings (key, value) VALUES ('cfg:SMS_TEST_TO', '555-000-1111')")
    config.forget_cache()
    mid, note = sms.send("(555) 201-4478", "x")
    check(PHONE["sent"][-1]["phoneNumbers"] == ["+15550001111"] and note.startswith("TEST"), "TEST copy: texts go only to your own number")
finally:
    config.TEST_MODE = False

r = cl.post("/settings/connection/sms/test", follow_redirects=True)
check("Test text sent to 555-000-1111" in r.text, "Settings: Test sends a text to your own number")
print("\nALL V4.5.2 TESTS PASSED\n")

# ------------------------------------------------------------------ v4.5.3: alerts for waiting drivers, BOL received without a file
msg(2001, "/start")
share(2001, "555-444-0001")
r = cl.get("/bols/count").json()
check(r["tg"] >= 1 and "wants to connect" in (r["tg_text"] or ""), "live count: drivers waiting for Telegram approval (for the sound + notification)")
r = cl.get("/today")
check("waiting for Telegram approval" in r.text and "data-tg-count" in r.text and "/settings#tg-drivers" in r.text,
      "Today → Needs attention: 'N waiting for Telegram approval' → Settings")
check('data-tg-pill' in r.text, "left menu: count on Settings")

four = mk_load(art, "4440001")
r = cl.post(f"/loads/{four}/bols/received", data={"note": "paper BOL in the office"}, follow_redirects=True)
b4 = q("SELECT * FROM bols WHERE load_id = %s", four)
ld = q("SELECT delivered_at FROM loads WHERE id = %s", four)[0]
check(len(b4) == 1 and b4[0]["source"] == "manual" and b4[0]["status"] == "accepted" and b4[0]["note"] == "paper BOL in the office"
      and ld["delivered_at"] and "Delivered" in r.text, "BOL received without a file: counts as accepted, load Delivered")
r = cl.get(f"/loads/{four}")
check("Received, no file" in r.text and f'/bols/{b4[0]["id"]}/file' not in r.text, "load page: 'Received, no file' (no broken PDF link)")
r = cl.get("/bols?tab=accepted")
check("no file" in r.text and f'/bols/{b4[0]["id"]}/file' not in r.text, "BOLs page: no Open / download for it")
with db.conn() as c:
    c.execute("UPDATE settings SET value = now()::text WHERE key = 'bol_drive_since'")
check(dispatch.tell_driver(b4[0]["id"], True) is None, "the driver isn't messaged about it")
from app import money  # noqa: E402
_zip, probs = money.bol_zip([four])
check(any("without a file" in p for p in probs), "factoring BOL zip: says it was received without a file")
five = mk_load(art, "4440002")
with db.conn() as c:
    c.execute("""INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 3, 'drop', 'AUSTIN', 'TX', %s)""",
              (five, today))
r = cl.post(f"/loads/{five}/bols/received", data={}, follow_redirects=True)
check(not q("SELECT 1 FROM bols WHERE load_id = %s", five) and "Pick which stop" in r.text, "2 drops: has to say which stop")
s1, s2 = [x["id"] for x in bols.drops(five)]
cl.post(f"/loads/{five}/bols/received", data={"stop_id": str(s1)})
check(not q("SELECT delivered_at FROM loads WHERE id = %s", five)[0]["delivered_at"] and bols.for_load(five)["accepted"] == 1,
      "stop 1 received: 1 of 2, not Delivered yet")
r = cl.get(f"/loads/{five}")
check(f'id="rcv-{s2}"' in r.text and f'id="rcv-{s1}"' not in r.text, "the 'Received, no file' button stays only on the stop without a BOL")
cl.post(f"/bols/{b4[0]['id']}/delete", data={"next": f"/loads/{four}"})
check(not q("SELECT 1 FROM bols WHERE load_id = %s", four), "Undo takes it back")
r = cl.get("/search/suggest", params={"q": "5512"}).json()
check(r["items"][0]["kind"] == "load" and "5512301" in r["items"][0]["label"] and r["items"][-1]["kind"] == "all",
      "search suggestions: matching load first, 'Search everything' last")
r = cl.get("/search/suggest", params={"q": "artie"}).json()
check(r["items"][0]["kind"] == "driver" and r["items"][0]["label"] == "Artie Pilson"
      and any(i["kind"] == "load" for i in r["items"]), "v4.6.3 search: typing a driver's name puts the driver first (Enter opens his page), then his loads")
r = cl.get("/search/suggest", params={"q": "pil"}).json()
check(r["items"][0]["label"] == "Artie Pilson", "the last name works too")
r = cl.get("/search/suggest", params={"q": "dal"}).json()
check(any(i["kind"] == "load" and "Dallas" in i["sub"] for i in r["items"]), "search suggestions: loads by city")
r = cl.get("/search/suggest", params={"q": "sett"}).json()  # v4.8: "settle" isn't an action word (the page comes first)
check(r["items"][0] == {"kind": "page", "label": "Settlements", "sub": "page", "url": "/settlements"}, "search suggestions: pages by name")
check(cl.get("/search/suggest", params={"q": "  "}).json()["items"] == [], "empty box: no suggestions")
print("\nALL V4.5.3 TESTS PASSED")
