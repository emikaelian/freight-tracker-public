"""
v4.6.6 tests: send many loads in one click from the Today page (Today / Tomorrow lists): checkboxes on pickup rows,
"N not sent yet", Send N loads -> each driver the way he gets loads, "📨 ✓" on sent rows, "📨 changed" after a new PDF,
the Needs attention chip, rows that can't be sent. Telegram, SMTP and Drive are fakes.
Run:  DATABASE_URL=postgresql://... python -m tests.test_v466
"""
import io
import os
import tempfile
from datetime import timedelta

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols466-")
os.environ["CHAT_DIR"] = tempfile.mkdtemp(prefix="chat466-")
os.environ["TELEGRAM_BOT_TOKEN"] = "123:TEST-TOKEN"
os.environ["MAIL_USER"] = "me@example.com"
os.environ["MAIL_PASSWORD"] = "abcd efgh ijkl mnop"
for _k in ("GEMINI_API_KEY", "MAPS_PROVIDER", "SMS_URL", "TEST_MODE"):
    os.environ.pop(_k, None)

from app import board, db, dispatch, drive, mailer, telegram  # noqa: E402


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        raise SystemExit(1)


def q(sql, *a):
    with db.conn() as c:
        return c.execute(sql, a).fetchall()


def pdf_bytes() -> bytes:
    from pypdf import PdfWriter
    w = PdfWriter()
    w.add_blank_page(612, 792)
    out = io.BytesIO()
    w.write(out)
    return out.getvalue()


SENT, MAILS = [], []
telegram.call = lambda method, files=None, http_timeout=30, **p: (SENT.append((method, p)) or {"message_id": len(SENT), "username": "ft_test_bot"})
drive.download = lambda fid: pdf_bytes()


class FakeSMTP:
    def __init__(self, *a, **k): pass
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def starttls(self, context=None): pass
    def login(self, u, p): pass
    def send_message(self, m, to_addrs=None): m._to_addrs = to_addrs; MAILS.append(m)


mailer.smtplib.SMTP = FakeSMTP

db.init_schema()
t = board.today()
tm = t + timedelta(days=1)
with db.conn() as c:
    c.execute("TRUNCATE bols, driver_messages, stops, loads, files, drivers RESTART IDENTITY CASCADE")
    c.execute("""INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01')
                 ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""")
    em = c.execute("INSERT INTO drivers (name, folder_id, email) VALUES ('Elliot Harlow', 'f-1', 'eh@example.com') RETURNING id").fetchone()["id"]
    tg = c.execute("INSERT INTO drivers (name, folder_id, tg_chat_id) VALUES ('Allen Usher', 'f-2', 777) RETURNING id").fetchone()["id"]
    no = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Artie Pilson', 'f-3') RETURNING id").fetchone()["id"]


def mk(driver, bill, day, loaded=False):
    with db.conn() as c:
        lid = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, broker_name, loaded_at)
                           VALUES (%s, %s, %s, %s, 2000, 'Landstar', CASE WHEN %s THEN now() END) RETURNING id""",
                        (driver, bill, day, day + timedelta(days=2), loaded)).fetchone()["id"]
        c.execute("""INSERT INTO stops (load_id, seq, kind, location_name, city, state, stop_date)
                     VALUES (%s, 1, 'pickup', 'Shipper', 'NORTH PLATTE', 'NE', %s)""", (lid, day))
        c.execute("""INSERT INTO stops (load_id, seq, kind, location_name, city, state, stop_date)
                     VALUES (%s, 2, 'drop', 'Rcvr', 'FORT WORTH', 'TX', %s)""", (lid, day + timedelta(days=2)))
        c.execute("""INSERT INTO files (drive_file_id, driver_id, name, status, load_id, uploaded_at)
                     VALUES (%s, %s, %s, 'done', %s, now() - interval '1 hour')""", (f"rc-{bill}", driver, f"NORTH PLATTE NE-FORT WORTH TX {bill}.pdf", lid))
    return lid


a = mk(em, "9001", tm)
b = mk(tg, "9002", tm)
c_ = mk(no, "9003", tm)            # no Telegram, no email
d = mk(None, "9004", tm)           # no driver
e = mk(em, "9005", t)              # today
f = mk(tg, "9006", t, loaded=True)  # today, already loaded

check(dispatch.default_via(q("SELECT * FROM drivers WHERE id = %s", em)[0]) == ["email"], "driver with only email -> email")
check(dispatch.default_via(q("SELECT * FROM drivers WHERE id = %s", tg)[0]) == ["telegram"], "driver linked to the bot -> Telegram")
check(dispatch.default_via(q("SELECT * FROM drivers WHERE id = %s", no)[0]) == [], "driver with neither -> can't send")

from fastapi.testclient import TestClient  # noqa: E402

from app.web import app  # noqa: E402

cl = TestClient(app)
from tests._auth import login as _login  # v5.0: email + password, then the authenticator code
_login(cl)

h = cl.get("/today").text
check('id="sa-tomorrow"' in h and 'id="sa-today"' in h, "Today and Tomorrow lists each have a send bar")
nb = h.count('class="sa-box"')
check(nb == 3, f"checkboxes only on pickups that can go (2 tomorrow + 1 today): {nb}")
check(f'name="load_id" value="{a}"' in h and f'name="load_id" value="{b}"' in h and f'value="{e}"' in h, "sendable loads have a box")
check(f'value="{c_}" class="sa-box"' not in h and f'value="{d}" class="sa-box"' not in h and f'value="{f}" class="sa-box"' not in h,
      "no box: driver without Telegram/email, no driver, already loaded")
check("assign a driver first" in h and "no Telegram or email" in h, "why it can't be sent is shown (in sending mode)")
check("2 not sent yet" in h and "1 not sent yet" in h, "'N not sent yet' in each list head")
check("2 loads not sent for tomorrow" in h, "Needs attention: loads not sent for tomorrow")
check('data-todo="1"' in h, "not-sent loads are pre-ticked when sending starts")
check("📨 ✓" not in h, "nothing marked sent yet")

SENT.clear()
MAILS.clear()
r = cl.post("/loads/send-many", data={"load_id": [str(a), str(b)], "next": "/today#tomorrow"}, follow_redirects=False)
check(r.status_code in (302, 303) and r.headers["location"].startswith("/today"), "send-many goes back to the Today page")
check(len(MAILS) == 1 and "eh@example.com" in str(MAILS[0]["To"]), "Elliot got it by email")
check(any(m == "sendDocument" and str(p.get("chat_id")) == "777" for m, p in SENT), "Allen got it by Telegram with the PDF")
check(MAILS[0]["Subject"].startswith("NORTH PLATTE NE-FORT WORTH TX") or "Load" in MAILS[0]["Subject"], f"email subject as usual: {MAILS[0]['Subject']}")
sent = q("SELECT load_id, channel FROM driver_messages WHERE ok AND kind = 'load' ORDER BY load_id")
check([(x["load_id"], x["channel"]) for x in sent] == [(a, "email"), (b, "telegram")], "both written to the load's Send log")

h = cl.get("/today").text
check(h.count("📨 ✓") == 2, "sent rows show 📨 ✓ <time>")
check("all sent" in h and "1 not sent yet" in h, "Tomorrow: all sent · Today still 1 not sent")
check("not sent for tomorrow" not in h, "the attention chip is gone")

# a new PDF on a sent load -> "changed", ticked again
with db.conn() as c:
    c.execute("""INSERT INTO files (drive_file_id, driver_id, name, status, load_id, uploaded_at)
                 VALUES ('rc-new', %s, 'NORTH PLATTE NE-FORT WORTH TX 9001 rev.pdf', 'done', %s, now() + interval '1 minute')""", (em, a))
h = cl.get("/today").text
check("📨 changed" in h and "1 not sent yet" in h and "1 load not sent for tomorrow" in h, "new PDF after sending -> 📨 changed, counted as not sent")
st = dispatch.sent_state([a, b])
check(st[a]["changed"] == "new PDF" and not st[b]["changed"], "sent_state: new PDF")
with db.conn() as c:
    c.execute("UPDATE loads SET driver_id = %s WHERE id = %s", (em, b))
check(dispatch.sent_state([b])[b]["changed"] == "driver changed", "sent_state: another driver since")

# resend is an UPDATED one; problems are listed, the rest still go
MAILS.clear()
r = cl.post("/loads/send-many", data={"load_id": [str(a), str(c_), str(d)]}, follow_redirects=False)
check(len(MAILS) == 1 and MAILS[0]["Subject"].startswith("UPDATED "), "resend -> UPDATED subject")
res = dispatch.send_many([c_, d])
check(res["sent"] == 0 and len(res["problems"]) == 2 and "no driver" in res["problems"][1][1], "bad loads are reported, not sent")
r = cl.post("/loads/send-many", data={}, follow_redirects=False)
check(r.status_code in (302, 303), "nothing ticked -> back with a message")

# ------------------------------------------------------------------ the shipper list -> email to the shipper
import json  # noqa: E402

from app import shipper  # noqa: E402

y = q("SELECT * FROM yards WHERE kind = 'shipper' ORDER BY id LIMIT 1")[0]
with db.conn() as c:
    c.execute("UPDATE yards SET city = 'North Platte', state = 'NE', ship_emails = NULL, ship_message = NULL WHERE id = %s", (y["id"],))
    c.execute("DELETE FROM shipper_list_sends")
h = cl.get(f"/shipper-list?yard={y['id']}&day={tm.isoformat()}").text
check('id="sl-mail-open"' in h and 'id="sl-mail"' in h, "Shipper list: ✉ Email to shipper + the email form")
check("not sent to the shipper yet" in h and "our loads for" in h and "here are our trucks for tomorrow" in h,
      "not sent yet · subject and message filled in")
h2 = cl.get("/settings").text
check('name="ship_emails"' in h2, "Settings → Yards: shipper email(s)")
r = cl.post(f"/yards/{y['id']}", data={"name": y["name"], "city": "North Platte", "state": "NE", "ship_emails": "a@ship.example; b@ship.example"},
            follow_redirects=False)
check(q("SELECT ship_emails FROM yards WHERE id = %s", y["id"])[0]["ship_emails"] == "a@ship.example, b@ship.example", "yard emails saved (several)")

sl = shipper.rows(y["id"], tm)
page = [[str(x["n"]), x["load_no"], "R-1" if i == 0 else x["ref"], x["stops"], x["driver"], x["phone"], x["equip"], x["pe"]] for i, x in enumerate(sl["rows"])]
MAILS.clear()
r = cl.post("/shipper-list/email", data={"yard_id": y["id"], "day": tm.isoformat(), "to": "a@ship.example, b@ship.example",
                                         "subject": "", "message": "Hi team", "rows": json.dumps(page), "xlsx": "on"}, follow_redirects=False)
check(r.status_code in (302, 303) and len(MAILS) == 1, "the list is emailed")
m = MAILS[0]
check("a@ship.example" in m["To"] and "b@ship.example" in m["To"], "to both shipper addresses")
check(m["Subject"].startswith(y["name"] + " · our loads for") and f"{len(page)} trucks" in m["Subject"], f"subject: {m['Subject']}")
html = m.get_body(("html",)).get_content()
check("Hi team" in html and "<table" in html and "R-1" in html and "9001" in html, "message + the table as typed on the page in the email")
atts = [a.get_filename() for a in m.iter_attachments()]
check(len(atts) == 1 and atts[0].endswith(".xlsx"), "Excel attached")
check(q("SELECT ship_message FROM yards WHERE id = %s", y["id"])[0]["ship_message"] == "Hi team", "message remembered for the yard")
h = cl.get(f"/shipper-list?yard={y['id']}&day={tm.isoformat()}").text
check("✉ Sent to shipper" in h and "Changed since" not in h and "UPDATED " in h, "page: sent · next subject is UPDATED")

# a change after sending -> marked, Send update
with db.conn() as c:
    c.execute("UPDATE loads SET driver_id = %s WHERE id = %s", (no, a))
h = cl.get(f"/shipper-list?yard={y['id']}&day={tm.isoformat()}").text
check("Changed since you sent it" in h and "9001 driver" in h and "changed since" in h and 'class="sl-chg"' in h, "changed since sent: row marked, Send update")
nl = mk(tg, "9010", tm)
ch = shipper.changes(shipper.last_send(y["id"], tm), shipper.rows(y["id"], tm)["rows"])
check(ch["loads"].get("9010") == "new" and "+1 load (9010)" in ch["text"], "a new load on the list is shown")
MAILS.clear()
r = cl.post("/shipper-list/email", data={"yard_id": y["id"], "day": tm.isoformat(), "to": "a@ship.example", "message": "Hi team",
                                         "rows": json.dumps(page)}, follow_redirects=False)
check(len(MAILS) == 1 and MAILS[0]["Subject"].startswith("UPDATED ") and not list(MAILS[0].iter_attachments()), "update: UPDATED subject, no Excel when unticked")
check(q("SELECT ship_emails FROM yards WHERE id = %s", y["id"])[0]["ship_emails"] == "a@ship.example, b@ship.example",
      "a different To this time doesn't replace the saved addresses unless asked")
MAILS.clear()
r = cl.post("/shipper-list/email", data={"yard_id": y["id"], "day": tm.isoformat(), "to": "", "rows": json.dumps(page)}, follow_redirects=False)
check(not MAILS, "no address -> not sent")
r = cl.post("/shipper-list.xlsx", data={"rows": json.dumps(page), "title": "NP 2026"})
check(r.status_code == 200 and r.content[:2] == b"PK", "Excel download still works")

# ------------------------------------------------------------------ v4.6.7: No BOL needed
from app import bols, money  # noqa: E402

old_day = t - timedelta(days=5)
w1 = mk(em, "9101", old_day - timedelta(days=2), loaded=True)          # loaded, drop passed -> waiting
with db.conn() as c:
    c.execute("UPDATE stops SET stop_date = %s WHERE load_id = %s AND kind = 'drop'", (old_day, w1))
    c.execute("UPDATE loads SET drop_date = %s WHERE id = %s", (old_day, w1))
check(any(x["id"] == w1 for x in bols.waiting()), "loaded load past its drop is waiting for a BOL")
h = cl.get("/bols?tab=waiting").text   # v4.8: Waiting for BOL is its own tab
check(f'action="/loads/{w1}/bol-skip"' in h, "Waiting for BOL row has ✕ No BOL needed")
r = cl.post(f"/loads/{w1}/bol-skip", data={"next": "/bols#waiting"}, follow_redirects=False)
check(r.status_code in (302, 303) and not any(x["id"] == w1 for x in bols.waiting()), "No BOL needed -> off the waiting list")
ld = q("SELECT status, bol_skip_at FROM loads_ext WHERE id = %s", w1)[0]
check(ld["status"] == "delivered" and ld["bol_skip_at"], "a loaded load becomes Delivered")
ws = money.week_of(old_day) if hasattr(money, "week_of") else None
# its week, or the next one when the test runs after that Tuesday's 2:00 PM deadline (the BOL rule)
fr = [r_ for wk in (money.week_start(old_day), money.week_start(old_day) + timedelta(days=7)) for r_ in money.week_loads(wk) if r_["id"] == w1]
check(fr and fr[0]["bol_skip"] and fr[0]["bol_ok"], "Factoring: counted as fine, tag 'No BOL needed'")
h = cl.get(f"/loads/{w1}").text
check("No BOL needed ·" in h and 'name="action" value="undo"' in h, "load page: No BOL needed + Undo")
cl.post(f"/loads/{w1}/bol-skip", data={"action": "undo"}, follow_redirects=False)
check(q("SELECT bol_skip_at FROM loads WHERE id = %s", w1)[0]["bol_skip_at"] is None, "Undo: waiting for its BOL again")
h = cl.get(f"/loads/{w1}").text
check(f'action="/loads/{w1}/bol-skip"' in h and "waiting for BOL" in h, "delivered without a BOL: the button is on the load page")

# ------------------------------------------------------------------ v4.6.7: each driver's BOL folder is watched
from app import bol_watch, config  # noqa: E402

check(not config.BOL_WATCH_FOLDER_ID and not bol_watch.enabled(), "no main folder, no driver folders -> watch off")
drive.check_folder = lambda fid: "BOLs Elliot"
r = cl.post(f"/drivers/{em}", data={"name": "Elliot Harlow", "folder": "f-1", "active": "on", "phone": "", "email": "eh@example.com",
                                    "notes": "", "bol_folder": "https://drive.google.com/drive/folders/1AbcEugeneBolFolderXYZ?usp=sharing",
                                    "next": f"/drivers/{em}"}, follow_redirects=False)
check(q("SELECT bol_watch_folder FROM drivers WHERE id = %s", em)[0]["bol_watch_folder"] == "1AbcEugeneBolFolderXYZ",
      "driver page: BOL folder link saved as the folder id")
check(bol_watch.enabled() and bol_watch.status()["drivers"] == 1, "watch on with one driver folder")
h = cl.get(f"/drivers/{em}").text
check('name="bol_folder"' in h and "1AbcEugeneBolFolderXYZ" in h and "BOL folder <a" in h, "driver page shows the BOL folder")
lb = mk(em, "77123456", t - timedelta(days=3), loaded=True)
TREE = {"1AbcEugeneBolFolderXYZ": [{"id": "sub-oct", "name": "October"}]}
FILES = {"1AbcEugeneBolFolderXYZ": [{"id": "fx1", "name": "Scan 77123456 BOL.pdf", "mimeType": "application/pdf"}],
         "sub-oct": [{"id": "fx2", "name": "random scan.pdf", "mimeType": "application/pdf"}]}
drive.list_children = lambda fid, folders=False, since=None: list(TREE.get(fid, [])) if folders else list(FILES.get(fid, []))
res = bol_watch.scan(force=True)
bb = q("SELECT * FROM bols WHERE load_id = %s AND source = 'drive'", lb)
check(res["accepted"] == 1 and res["no_load"] == 1 and len(bb) == 1 and bb[0]["status"] == "accepted"
      and "Elliot Harlow" in (bb[0]["sender"] or ""),
      "his folder (and the folder inside it) is scanned: matched file -> accepted (v4.6.12), the other listed")
fold = q("SELECT folder_name FROM drive_bol_files WHERE drive_file_id = 'fx2'")[0]["folder_name"]
check(fold == "Elliot Harlow/October", f"the folder shown is the driver's: {fold}")
r = cl.post(f"/drivers/{em}", data={"name": "Elliot Harlow", "folder": "f-1", "active": "on", "phone": "", "email": "eh@example.com",
                                    "notes": "", "bol_folder": "", "next": f"/drivers/{em}"}, follow_redirects=False)
check(q("SELECT bol_watch_folder FROM drivers WHERE id = %s", em)[0]["bol_watch_folder"] is None and not bol_watch.enabled(),
      "emptying the field stops watching his folder")

# ------------------------------------------------------------------ v4.6.8: delete a BOL to review (no load) for good
bid = bols.create(load_id=None, stop_id=None, driver_id=tg, source="telegram", status="review", sender="@test", files=[(pdf_bytes(), "x.pdf", "application/pdf")])
h = cl.get("/bols").text
check(f'id="del-{bid}"' in h and f'action="/bols/{bid}/delete"' in h, "To review: 🗑 Delete (with a confirm) even when the load isn't known")
SENT.clear()
r = cl.post(f"/bols/{bid}/delete", data={"next": "/bols"}, follow_redirects=False)
check(not q("SELECT 1 FROM bols WHERE id = %s", bid) and not bols.folder(bid).exists() and not SENT, "deleted: gone with its file, driver not told")
acc = q("SELECT id FROM bols WHERE status = 'accepted' AND source <> 'manual' LIMIT 1")
if acc:
    cl.post(f"/bols/{acc[0]['id']}/delete", data={}, follow_redirects=False)
    check(q("SELECT 1 FROM bols WHERE id = %s", acc[0]["id"]), "an accepted BOL isn't deleted (Undo first)")

# ------------------------------------------------------------------ v4.6.8: Cc / Bcc on the shipper email
MAILS.clear()
r = cl.post("/shipper-list/email", data={"yard_id": y["id"], "day": tm.isoformat(), "to": "a@ship.example, b@ship.example",
                                         "cc": "boss@ship.example", "bcc": "office@office.example; me2@office.example",
                                         "message": "Hi team", "rows": json.dumps(page)}, follow_redirects=False)
m = MAILS[-1]
check(m["Cc"] == "boss@ship.example" and "office@office.example" not in str(m), "Cc shows on the email, Bcc never in the headers")
check({"a@ship.example", "b@ship.example", "boss@ship.example", "office@office.example", "me2@office.example"} <= set(m._to_addrs),
      "To + Cc + Bcc all get it")
yy = q("SELECT ship_cc, ship_bcc FROM yards WHERE id = %s", y["id"])[0]
check(yy["ship_cc"] == "boss@ship.example" and yy["ship_bcc"] == "office@office.example, me2@office.example", "Cc / Bcc remembered for the yard")
h = cl.get(f"/shipper-list?yard={y['id']}&day={tm.isoformat()}").text
check('name="cc" value="boss@ship.example"' in h and "Cc boss@ship.example" in h, "next time filled in; the sent line shows Cc / Bcc")

# ------------------------------------------------------------------ v4.6.8: a restart with a BOL from Drive in the database
check(q("SELECT count(*) AS n FROM bols WHERE source = 'drive'")[0]["n"] >= 1, "there is a BOL from a Drive folder")
try:
    db.init_schema()
    db.init_schema()
    check(True, "the app starts again (schema runs twice) with a Drive BOL in the database")
except Exception as e:  # noqa: BLE001
    check(False, f"restart failed: {e}")

# ------------------------------------------------------------------ v4.6.9: send in the background
import time as _t  # noqa: E402

bg1 = mk(em, "9301", tm)
bg2 = mk(no, "9302", tm)               # can't go: no Telegram / email
MAILS.clear()
r = cl.post("/loads/send-many", data={"load_id": [str(bg1), str(bg2)]}, headers={"X-Background": "1"})
j = r.json()
check(r.status_code == 200 and j["total"] == 2 and j["id"], "background: answers right away with a job")
for _ in range(50):
    j = cl.get(f"/loads/send-many/{j['id']}").json()
    if j["done"]:
        break
    _t.sleep(0.1)
check(j["done"] and j["sent"] == 1 and len(j["problems"]) == 1 and "no Telegram or email" in j["problems"][0], f"job finished: 1 sent, 1 problem ({j})")
check(j["finished"][str(bg1)]["ok"] and not j["finished"][str(bg2)]["ok"], "each load's result is in the job")
check(len(MAILS) == 1, "the email went out from the background")
check(cl.get("/loads/send-many/nope").status_code == 404, "unknown job -> 404")

# a failed try shows on the row; busy loads show "sending…" and aren't sent twice
with db.conn() as c:
    c.execute("INSERT INTO driver_messages (driver_id, load_id, channel, kind, ok, detail) VALUES (%s, %s, 'email', 'load', FALSE, 'mailbox full')", (em, bg1))
st = dispatch.sent_state([bg1])[bg1]
check(st["failed"] and "mailbox full" in st["failed"], "a failed try after the last good send -> failed")
h = cl.get("/today").text
check("📨 failed" in h and "mailbox full" in h, "row shows 📨 failed with why")
import threading as _th  # noqa: E402
gate = _th.Event()
_orig = dispatch.send_load
dispatch.send_load = lambda *a, **k: (gate.wait(5), _orig(*a, **k))[1]
j1 = dispatch.start_send_many([bg1])
check(bg1 in dispatch.busy_ids(), "while sending, the load is busy")
j2 = dispatch.start_send_many([bg1])
check(j2["total"] == 0 and j2["skipped"] == [bg1] and j2["done"], "a second Send skips loads already being sent")
h = cl.get("/today").text
check("📨 sending…" in h, "the row shows 📨 sending… (after a refresh too)")
gate.set()
for _ in range(50):
    if dispatch.job_view(j1["id"])["done"]:
        break
    _t.sleep(0.1)
dispatch.send_load = _orig
check(dispatch.job_view(j1["id"])["sent"] == 1 and bg1 not in dispatch.busy_ids(), "done: not busy any more")
r = cl.post("/loads/send-many", data={"load_id": [str(bg1)]}, follow_redirects=False)
check(r.status_code in (302, 303), "without the background header it still works the old way")
print("ALL PASS")
