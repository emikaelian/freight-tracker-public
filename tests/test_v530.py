"""
v5.3.0 tests: push notifications to the driver app (new load, load changed, BOL missing, BOL retake, quiet hours, the
driver's own switches, the office Notifications section) and the nightly database backup (encrypt / decrypt, pg_dump,
upload, deleting old copies only when switched on, the nightly schedule, a real restore). Apple / Google and Google Drive
are replaced by fakes - nothing leaves this computer. All data is made up.

    DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/t_v530 python -m tests.test_v530
"""
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, time, timedelta, timezone

DATA = tempfile.mkdtemp(prefix="ft-v530-")
os.environ["BOL_DIR"] = os.path.join(DATA, "bols")
os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ["BACKUP_PASSWORD"] = "made-up backup password"
KEY = os.path.join(DATA, "backup-service-account.json")
with open(KEY, "w") as f:
    json.dump({"client_email": "backup@made-up-project.iam.gserviceaccount.com"}, f)
os.environ["BACKUP_GOOGLE_CREDENTIALS_FILE"] = KEY
for _k in ("TEST_MODE", "GEMINI_API_KEY", "MAPS_PROVIDER", "TELEGRAM_BOT_TOKEN", "MAIL_USER", "MAIL_PASSWORD"):
    os.environ.pop(_k, None)

import html as _html  # noqa: E402
import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import auth, backup, bols, config, db, driverapp, money, push  # noqa: E402
from tests import _auth  # noqa: E402

_text = httpx.Response.text
httpx.Response.text = property(lambda self: _html.unescape(_text.fget(self)))
from app.web import app  # noqa: E402

FAILS = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


def as_driver(driver_id):
    uid = driverapp.ensure_user(driver_id)
    with db.conn() as c:
        c.execute("UPDATE users SET driver_ready_at = now(), app_off_at = NULL WHERE id = %s", (uid,))
    cl = TestClient(app, headers={"Origin": "http://testserver"})
    u = auth.get_user(uid)
    import base64
    import time as _t
    from itsdangerous import TimestampSigner
    raw = TimestampSigner(config.SECRET_KEY).sign(base64.b64encode(json.dumps(
        {"uid": uid, "sv": u["session_version"], "last": int(_t.time())}).encode())).decode()
    cl.cookies.set("freight_session", raw)
    return cl, uid


# ---- fake Apple / Google push service
SENT = []
GONE = set()


class _Resp:
    def __init__(self, code):
        self.status_code = code


class _PushErr(Exception):
    def __init__(self, code):
        super().__init__(f"push service said {code}")
        self.response = _Resp(code)


def fake_webpush(sub, data):
    if sub["endpoint"] in GONE:
        raise _PushErr(410)
    SENT.append((sub["endpoint"], json.loads(data)))


push._webpush = fake_webpush                      # noqa: SLF001


def sent_titles():
    return [d["title"] for _e, d in SENT]


# ====================================================================== made-up data
db.init_schema()
db.init_schema()
with db.conn() as c:
    c.execute("TRUNCATE login_events, user_passkeys, user_trusted_devices, user_recovery_codes, users, role_permissions, roles "
              "RESTART IDENTITY CASCADE")
    c.execute("TRUNCATE loads, drivers, trucks, files, push_out RESTART IDENTITY CASCADE")
    c.execute("DELETE FROM settings WHERE key LIKE 'driver_%%' OR key LIKE 'push:%%' OR key LIKE 'backup:%%'")
    c.execute("""INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""")
auth._READY["done"] = False      # noqa: SLF001
auth._IP_TRIES.clear()           # noqa: SLF001
auth.forget_roles()
driverapp._CACHE["at"] = 0.0     # noqa: SLF001
T = money.today()
with db.conn() as c:
    sam = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Sam Testdriver', 'f-s') RETURNING id").fetchone()["id"]
    kim = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Kim Otherdriver', 'f-k') RETURNING id").fetchone()["id"]


def load(d, bill, sent=True, day=T + timedelta(days=1)):
    with db.conn() as c:
        lid = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd)
                           VALUES (%s, %s, %s, %s, 4321) RETURNING id""", (d, bill, day, day + timedelta(days=1))).fetchone()["id"]
        c.execute("""INSERT INTO stops (load_id, seq, kind, location_name, address, city, state, stop_date, appt_time)
                     VALUES (%s, 1, 'pickup', 'Shipper Inc', '1 Test St', 'DENVER', 'CO', %s, '08:00')""", (lid, day))
        c.execute("""INSERT INTO stops (load_id, seq, kind, location_name, address, city, state, stop_date, appt_time)
                     VALUES (%s, 2, 'drop', 'Receiver LLC', '2 Sample Ave', 'DALLAS', 'TX', %s, '14:00')""", (lid, day + timedelta(days=1)))
        if sent:
            c.execute("INSERT INTO driver_messages (driver_id, load_id, channel, kind, ok) VALUES (%s, %s, 'email', 'load', TRUE)", (d, lid))
    return lid


old = load(sam, "SAM-OLD")
SUB = {"endpoint": "https://push.example.invalid/sam-phone-1", "keys": {"p256dh": "BMadeUpKeyForTests" + "A" * 60, "auth": "madeupauth123"}}

with TestClient(app, headers={"Origin": "http://testserver"}) as oc:
    _auth.login(oc)
    dc, duid = as_driver(sam)

    # ------------------------------------------------------------------ the driver turns notifications on
    r = dc.get("/d/push/key")
    check(r.status_code == 200 and len(r.json()["key"]) == 87, "the server's push key (made once, kept encrypted)")
    check(push.public_key() == r.json()["key"], "…the same key next time")
    h = dc.get("/d/settings").text
    check('id="push"' in h and "data-push-turn-on" in h and 'data-push-state="homescreen"' in h and "Add to Home Screen" in h,
          "⚙ Settings: Turn on notifications / Home Screen steps (the phone decides which shows)")
    h = dc.get("/d/today").text
    check("data-push-offer" in h and "Not now" in h, "Today: the one-time offer")
    check("/static/push.js?v=" in h, "push.js on every driver page")
    r = dc.post("/d/push/state", json={"mode": "browser", "platform": "iPhone", "perm": "default"})
    check(r.json()["ok"] and push.overview()[0]["state"] == "cant", "Safari on iPhone: the office sees 'Can't yet - needs the Home Screen app'")
    r = oc.post("/d/push/subscribe", json={"sub": SUB, "platform": "iPhone"}, follow_redirects=False)
    check(not push.active_subs(sam) and '"ok"' not in r.text, "the office can't turn on notifications as a driver (no access)")
    r = dc.post("/d/push/subscribe", json={"sub": {"endpoint": "http://not-https", "keys": {}}, "platform": "iPhone"})
    check(r.status_code == 400, "a broken subscription is refused")
    dc.post("/d/push/state", json={"mode": "home", "platform": "iPhone", "perm": "granted"})
    r = dc.post("/d/push/subscribe", json={"sub": SUB, "platform": "iPhone"})
    check(r.status_code == 200 and len(push.active_subs(sam)) == 1, "Allow -> the phone is saved")
    check(push.overview()[0]["state"] == "on" and push.overview()[0]["app_mode"] == "home", "office: Home Screen app, On ✓")

    push.tick()
    check(SENT == [], "turning it on doesn't send news about loads he already has")

    # ------------------------------------------------------------------ test
    r = dc.post("/d/push/test")
    check(r.status_code == 200 and sent_titles() == ["Test notification ✓"], "Send me a test")
    SENT.clear()

    # ------------------------------------------------------------------ new load
    new = load(sam, "SAM-NEW")
    unsent = load(sam, "SAM-NOT-SENT", sent=False)
    push.tick()
    check(sent_titles() == ["New load · SAM-NEW"], "a load sent to him -> 'New load' (not one still unsent)")
    d0 = SENT[0][1]
    check(d0["url"] == f"/d/loads/{new}" and "Pickup" in d0["body"] and "Denver, CO" in d0["body"] and "Dallas, TX" in d0["body"]
          and "8:00 AM" in d0["body"], "…pickup day + time, from -> to; tap opens the load")
    check("4321" not in json.dumps(SENT) and "$" not in json.dumps(SENT), "never the rate / money")
    SENT.clear()
    push.tick()
    check(SENT == [], "…only once")

    # ------------------------------------------------------------------ load changed
    with db.conn() as c:
        c.execute("UPDATE stops SET appt_time = '16:30' WHERE load_id = %s AND kind = 'drop'", (new,))
    push.tick()
    check(sent_titles() == ["Delivery time changed · SAM-NEW"] and "4:30 PM" in SENT[0][1]["body"], "drop time changed -> 'Delivery time changed', new time")
    SENT.clear()
    with db.conn() as c:
        c.execute("UPDATE stops SET address = '9 Other Rd' WHERE load_id = %s AND kind = 'pickup'", (new,))
    push.tick()
    check(sent_titles() == ["Address changed · SAM-NEW"] and "9 Other Rd" in SENT[0][1]["body"], "address changed")
    SENT.clear()

    # his own switch: 'Load changed' off
    dc.post("/d/settings/push", data={"new": "1", "bol_missing": "1", "retake": "1"})
    check(push.prefs(sam)["changed"] is False and push.prefs(sam)["new"] is True, "the driver turns 'Load changed' off for himself")
    with db.conn() as c:
        c.execute("UPDATE stops SET appt_time = '17:00' WHERE load_id = %s AND kind = 'drop'", (new,))
    push.tick()
    check(SENT == [], "…then no 'Load changed'")
    dc.post("/d/settings/push", data={"new": "1", "changed": "1", "bol_missing": "1", "retake": "1"})

    # ------------------------------------------------------------------ BOL retake
    b = bols.save_upload(new, None, b"%PDF-1.4 made up", "bol.pdf", source="app") if hasattr(bols, "save_upload") else None
    with db.conn() as c:
        if not b:
            bid = c.execute("INSERT INTO bols (load_id, source, status) VALUES (%s, 'app', 'review') RETURNING id", (new,)).fetchone()["id"]
        else:
            bid = b["id"] if isinstance(b, dict) else b
    bols.reject(bid, "Too dark - please scan it again")
    push.tick()
    check(sent_titles() == ["BOL needs a retake · SAM-NEW"] and SENT[0][1]["body"] == "Too dark - please scan it again"
          and SENT[0][1]["url"] == f"/d/loads/{new}/scan?what=bol", "rejected BOL -> 'BOL needs a retake' with the reason, opens the scanner")
    SENT.clear()
    push.tick()
    check(SENT == [], "…only once")

    # ------------------------------------------------------------------ BOL missing
    with db.conn() as c:
        c.execute("UPDATE loads SET loaded_at = now(), delivered_at = now() - interval '1 hour' WHERE id = %s", (new,))
    push.tick()
    check(SENT == [], "delivered 1 h ago: not yet (default 2 h)")
    with db.conn() as c:
        c.execute("UPDATE loads SET delivered_at = now() - interval '3 hours' WHERE id = %s", (new,))
    push.tick()
    check(sent_titles() == ["BOL missing · SAM-NEW"], "delivered 3 h ago, no BOL in -> 'BOL missing'")
    SENT.clear()
    push.tick()
    check(SENT == [], "…only once")

    # ------------------------------------------------------------------ company switches + quiet hours
    r = oc.post("/settings/driver-app/push", data={"k_new": "1", "k_changed": "1", "k_retake": "1", "bol_hours": "4",
                                                   "quiet": "1", "quiet_from": "22:00", "quiet_to": "05:00"})
    s = push.settings()
    check(s["kinds"]["bol_missing"] is False and s["bol_hours"] == 4 and s["quiet"] and s["quiet_from"] == "22:00", "office: company switches + quiet hours saved")
    late = datetime.combine(T, time(23, 30), push.TZ)
    nb = push._quiet_until(late, s)                                   # noqa: SLF001
    check(nb == datetime.combine(T + timedelta(days=1), time(5, 0), push.TZ), "quiet hours: 11:30 PM waits until 5:00 AM")
    check(push._quiet_until(datetime.combine(T, time(12, 0), push.TZ), s) is None, "…noon goes right away")
    check(push.queue(sam, "bol_missing", "x") is None, "a kind switched off for the company isn't sent")
    oc.post("/settings/driver-app/push", data={"k_new": "1", "k_changed": "1", "k_bol_missing": "1", "k_retake": "1", "bol_hours": "2"})

    # ------------------------------------------------------------------ the phone was removed: 410 -> gone
    GONE.add(SUB["endpoint"])
    push.test(sam)
    push.flush()
    check(push.active_subs(sam) == [], "Apple / Google say the phone is gone -> not used again")
    check(push.overview()[0]["state"] != "on", "…the office sees it isn't on any more")

    # ------------------------------------------------------------------ office page
    h = oc.get("/settings/driver-app").text
    check('id="push"' in h and "Sam Testdriver" in h and "What sends a notification" in h and "Quiet hours" in h,
          "Settings -> Driver app -> Notifications")
    oc.post(f"/settings/driver-app/push/{sam}/remind")
    r = dc.post("/d/push/state", json={"mode": "home", "platform": "iPhone", "perm": "default"})
    check(r.json()["remind"] is True, "Remind him -> the card shows again next time he opens the app")
    GONE.clear()
    dc.post("/d/push/subscribe", json={"sub": SUB, "platform": "iPhone"})
    check(auth.get_user(duid)["push_remind"] is False, "…and goes away once he turns it on")
    SENT.clear()
    oc.post(f"/settings/driver-app/push/{sam}/test")
    check(sent_titles() == ["Test notification ✓"], "office: Send test")
    SENT.clear()
    r = oc.post("/settings/driver-app/push/test-all", follow_redirects=True)
    check("Test sent to 1 driver" in r.text, "office: Send a test to everyone with notifications on")
    SENT.clear()
    r = oc.post("/d/push/test")
    oc.post("/d/settings/push", data={})
    check(SENT == [] and push.prefs(sam)["new"] is True, "view as driver can't send / change anything")
    check("addEventListener('push'" in open("app/static/sw.js").read() and "notificationclick" in open("app/static/sw.js").read(),
          "the service worker shows notifications and opens the right page")
    check(auth.area_for("/settings/driver-app/push") == "settings" and auth.area_for("/d/push/subscribe") == "driver"
          and auth.area_for("/settings/backup") == "super", "new routes have their areas")

    # ==================================================================== backup
    blob = backup.encrypt(b"made up database", "pw1")
    check(blob.startswith(b"FTBK1") and b"made up" not in blob and backup.decrypt(blob, "pw1") == b"made up database",
          "backup file: encrypted, opens with the password")
    try:
        backup.decrypt(blob, "wrong")
        check(False, "wrong password refused")
    except backup.BackupError as e:
        check("Wrong backup password" in str(e), "wrong password refused")

    check(any("backup folder isn't set" in p for p in backup.problems()), "before setup: 'the backup folder isn't set'")
    h = oc.get("/settings/backup").text
    check("Before the first backup" in h and "backup@made-up-project.iam.gserviceaccount.com" in h and "Content manager" in h,
          "Settings -> Backup: what's missing + which address to share the folder with")
    oc.post("/settings/backup", data={"folder": "https://drive.google.com/drive/folders/1MadeUpFolderId?usp=sharing"})
    check(backup.folder_id() == "1MadeUpFolderId" and not backup.delete_old(), "the folder from a pasted address; deleting OFF by default")

    class FakeReq:
        def __init__(self, fn):
            self.fn = fn

        def execute(self):
            return self.fn()

    class FakeFiles:
        def __init__(self, store):
            self.s = store

        def create(self, body, media_body, fields, supportsAllDrives):
            data = media_body.getbytes(0, media_body.size())
            f = {"id": f"f{len(self.s['files']) + 1}", "name": body["name"], "size": str(len(data)),
                 "createdTime": datetime.now(timezone.utc).replace(tzinfo=None).isoformat() + "Z", "parents": body["parents"], "data": data}
            return FakeReq(lambda: (self.s["files"].append(f), f)[1])

        def list(self, **kw):
            fs = sorted([f for f in self.s["files"] if f["name"].startswith("freight-backup") or f.get("ours")],
                        key=lambda f: f["createdTime"], reverse=True)
            return FakeReq(lambda: {"files": fs})

        def delete(self, fileId, supportsAllDrives):
            return FakeReq(lambda: (self.s["deleted"].append(fileId),
                                    self.s.__setitem__("files", [f for f in self.s["files"] if f["id"] != fileId]))[0])

        def get(self, fileId, fields, supportsAllDrives):
            return FakeReq(lambda: {"id": fileId, "name": "Freight Tracker backups", "mimeType": "application/vnd.google-apps.folder",
                                    "capabilities": {"canAddChildren": True}})

    STORE = {"files": [], "deleted": []}

    class FakeSvc:
        def files(self):
            return FakeFiles(STORE)

    backup._svc = lambda: FakeSvc()                       # noqa: SLF001
    check(backup.check_folder().startswith("OK"), "Check the folder")
    r = oc.post("/settings/backup/now", follow_redirects=True)
    st = backup.last()
    check(st.get("ok") and st["name"].startswith("freight-backup-") and len(STORE["files"]) == 1 and "Backup saved" in r.text,
          "Back up now: dump -> encrypt -> uploaded")
    data = STORE["files"][0]["data"]
    raw = backup.decrypt(data, os.environ["BACKUP_PASSWORD"])
    check(raw[:5] == b"PGDMP" and b"Sam Testdriver" not in data, "the uploaded file is a real database dump, encrypted (no names readable)")

    # a real restore into an empty database
    base = config.DATABASE_URL.rsplit("/", 1)[0]
    rdb = "t_v530_restore"
    env = dict(os.environ, PGPASSWORD="freight")
    subprocess.run(["dropdb", "-h", "127.0.0.1", "-U", "freight", "--if-exists", rdb], env=env, capture_output=True)
    subprocess.run(["createdb", "-h", "127.0.0.1", "-U", "freight", rdb], env=env, capture_output=True)
    dumpf = os.path.join(DATA, "x.dump")
    with open(os.path.join(DATA, "x.ftbk"), "wb") as f:
        f.write(data)
    out = subprocess.run([sys.executable, "-m", "app.backup", "decrypt", os.path.join(DATA, "x.ftbk"), dumpf], capture_output=True,
                         text=True, env=os.environ.copy())
    r_ = subprocess.run(["pg_restore", "--no-owner", "-d", f"{base}/{rdb}", dumpf], env=env, capture_output=True, text=True)
    cnt = subprocess.run(["psql", f"{base}/{rdb}", "-tAc", "SELECT name FROM drivers ORDER BY id"], env=env, capture_output=True, text=True)
    check(out.returncode == 0 and "Sam Testdriver" in cnt.stdout and "Kim Otherdriver" in cnt.stdout,
          "restore: python -m app.backup decrypt + pg_restore -> the drivers are back")
    subprocess.run(["dropdb", "-h", "127.0.0.1", "-U", "freight", "--if-exists", rdb], env=env, capture_output=True)

    # old copies: kept while the switch is off; then only ours, older than 14 days, newest 3 always stay
    old_t = (datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=20)).isoformat() + "Z"
    for i in range(4):
        STORE["files"].append({"id": f"o{i}", "name": f"freight-backup-old-{i}.ftbk", "size": "1", "createdTime": old_t})
    backup.run("test")
    check(STORE["deleted"] == [], "deleting OFF: nothing is deleted in Drive")
    oc.post("/settings/backup", data={"folder": "1MadeUpFolderId", "delete_old": "1"})
    backup.run("test")
    check(sorted(STORE["deleted"]) == ["o0", "o1", "o2", "o3"] and len(STORE["files"]) == 3,
          "deleting ON: the 4 copies older than 14 days go, the 3 new ones stay")
    check("Removed 4 backups older than 14 days" in oc.get("/settings/backup").text, "…and the page says so")

    # the nightly schedule
    STORE["files"].clear()
    with db.conn() as c:
        c.execute("DELETE FROM settings WHERE key LIKE 'backup:last%%'")
    check(backup.nightly(datetime.combine(T, time(1, 30), backup.TZ)) is None, "before 2 AM: nothing")
    st = backup.nightly(datetime.combine(T, time(2, 5), backup.TZ))
    check(st and st["ok"] and len(STORE["files"]) == 1, "after 2 AM: tonight's backup")
    check(backup.nightly(datetime.combine(T, time(3, 0), backup.TZ)) is None, "…once a night")
    h = oc.get("/settings/backup").text
    check("Last backup ✓" in h and "freight-backup-" in h, "Settings -> Backup: Last backup ✓ + the files in the folder")

    # nothing set up / test copy
    os.environ.pop("BACKUP_PASSWORD")
    st = backup.run("test")
    check(not st["ok"] and "BACKUP_PASSWORD" in st["error"], "no password in .env: no backup, and it says why")
    os.environ["BACKUP_PASSWORD"] = "made-up backup password"
    config.TEST_MODE = True
    check(backup.nightly(datetime.combine(T + timedelta(days=1), time(2, 5), backup.TZ)) is None
          and any("test copy" in p for p in backup.problems()), "the test copy never uploads")
    config.TEST_MODE = False

V = driverapp.VERSION
check(V.startswith("5.") and f"?v={V}" in open("app/templates/base.html").read()
      and f"ft-static-{V}" in open("app/static/sw.js").read(), "version 5.3.0 or later")
check("pywebpush" in open("requirements.txt").read() and "postgresql-client-16" in open("Dockerfile").read()
      and "./secrets:/secrets:ro" in open("docker-compose.yml").read(), "pywebpush, pg_dump 16 in the image, the secrets folder mounted")

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
