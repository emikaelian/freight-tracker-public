"""
v5.3.8 tests: Telegram bot paperwork. 📄 Send BOL (several drops → which stop, then "Please use the scan to PDF app…"),
📎 Other document (kind → amount for lumper / receipt → the file goes to the load's Documents, more pages for 10 min),
a file sent with no button → "What is this?" → which load, "Just a message" → chat, /help. Telegram is a fake, all data
is made up.

    DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/t_v538 python -m tests.test_v538
"""
import io
import os
import sys
import tempfile
from datetime import date, timedelta

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols538-")
os.environ["CHAT_DIR"] = tempfile.mkdtemp(prefix="chat538-")
os.environ["LOADDOCS_DIR"] = tempfile.mkdtemp(prefix="docs538-")
os.environ["TELEGRAM_BOT_TOKEN"] = "123:TEST-TOKEN"
for _k in ("MAIL_USER", "MAIL_PASSWORD", "GEMINI_API_KEY", "MAPS_PROVIDER", "SMS_URL", "TEST_MODE"):
    os.environ.pop(_k, None)

from app import db, driverapp, loaddocs, telegram  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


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


SENT = []


def fake_call(method, files=None, http_timeout=30, **params):
    SENT.append((method, params))
    if method == "getMe":
        return {"username": "ft_test_bot"}
    return {"message_id": 1000 + len(SENT)}


telegram.call = fake_call
telegram.download = lambda fid: pdf_bytes(1)


def texts():
    return [p.get("text") or "" for m, p in SENT if m == "sendMessage"]


def last():
    return [(p.get("text") or "", (p.get("reply_markup") or {}).get("inline_keyboard") or [])
            for m, p in SENT if m == "sendMessage"][-1]


def cbs(kb):
    return [b["callback_data"] for row in kb for b in row]


n = [0]


def pdf_msg(chat_id, name="scan.pdf", caption=None):
    n[0] += 1
    m = {"message_id": n[0], "chat": {"id": chat_id, "type": "private"}, "from": {"id": chat_id},
         "document": {"file_id": f"f{n[0]}", "file_name": name, "mime_type": "application/pdf", "file_size": 1000}}
    if caption:
        m["caption"] = caption
    telegram.handle_update({"update_id": n[0], "message": m})


def say(chat_id, text):
    n[0] += 1
    telegram.handle_update({"update_id": n[0], "message": {"message_id": n[0], "chat": {"id": chat_id, "type": "private"},
                                                           "from": {"id": chat_id}, "text": text}})


def tap(chat_id, data):
    n[0] += 1
    telegram.handle_update({"update_id": n[0], "callback_query": {"id": f"cb{n[0]}", "from": {"id": chat_id}, "data": data,
                                                                  "message": {"message_id": 1, "chat": {"id": chat_id}}}})


def close_windows():
    with db.conn() as c:
        c.execute("UPDATE bols SET open_until = now() - interval '1 minute'")
        c.execute("UPDATE drivers SET tg_doc_until = now() - interval '1 minute'")


db.init_schema()
today = date.today()
with db.conn() as c:
    c.execute("TRUNCATE chat_messages, bols, load_docs, tg_pending, driver_messages, stops, loads, files, tg_people, drivers RESTART IDENTITY CASCADE")
    c.execute("INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
    c.execute("DELETE FROM settings WHERE key LIKE 'tg_%'")
    c.execute("INSERT INTO settings (key, value) VALUES ('tg_bot_username', 'ft_test_bot')")
    drv = c.execute("""INSERT INTO drivers (name, folder_id, tg_chat_id, tg_username, tg_linked_at, tg_mode)
                       VALUES ('Test Driverone', 'f-t', 8001, '@testd', now(), 'live') RETURNING id""").fetchone()["id"]
    two = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, loaded_at, broker_name)
                       VALUES (%s, 'TST-200', %s, %s, 2000, now(), 'MADE UP BROKER') RETURNING id""",
                    (drv, today - timedelta(days=1), today + timedelta(days=1))).fetchone()["id"]
    c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 1, 'pickup', 'TESTVILLE', 'TX', %s)", (two, today))
    s1 = c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 2, 'drop', 'SAMPLETON', 'CO', %s) RETURNING id",
                   (two, today)).fetchone()["id"]
    s2 = c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 3, 'drop', 'MOCKBURG', 'KS', %s) RETURNING id",
                   (two, today + timedelta(days=1))).fetchone()["id"]

kb = telegram.load_buttons(5, two)
check(cbs(kb) == ["ack:5", f"loaded:{two}", f"bol:{two}", f"doc:{two}"] and kb[1][1]["text"] == "📎 Other document",
      "buttons under a load: ✓ Got it · Loaded / 📄 Send BOL · 📎 Other document")

# ---- 📄 Send BOL on a load with two drops: which stop first, then the scan-to-PDF message
SENT.clear()
tap(8001, f"bol:{two}")
t, k = last()
check("which stop" in t and f"bs:{two}:{s1}" in cbs(k) and f"bs:{two}:{s2}" in cbs(k) and f"bs:{two}:all" in cbs(k),
      "several drops: asks which stop (+ One BOL for all stops)")
tap(8001, f"bs:{two}:{s2}")
t, k = last()
check("Please use the scan to PDF app to create one and send here" in t and "TST-200" in t, "then: 'Please use the scan to PDF app…' with the load #")
pdf_msg(8001)
b = q("SELECT * FROM bols")
check(len(b) == 1 and b[0]["load_id"] == two and b[0]["stop_id"] == s2 and b[0]["source"] == "telegram" and b[0]["status"] == "review",
      "the PDF becomes a BOL for that load and stop")
check(not q("SELECT 1 FROM drivers WHERE id = %s AND tg_expect_load IS NOT NULL", drv), "what he was asked for is cleared")

# ---- one load, one drop: no stop question
with db.conn() as c:
    one = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, loaded_at, broker_name)
                       VALUES (%s, 'TST-100', %s, %s, 1500, now(), 'MADE UP BROKER') RETURNING id""",
                    (drv, today - timedelta(days=2), today)).fetchone()["id"]
    c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 1, 'pickup', 'TESTVILLE', 'TX', %s)", (one, today))
    s3 = c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 2, 'drop', 'FAKETON', 'NE', %s) RETURNING id",
                   (one, today)).fetchone()["id"]
close_windows()
SENT.clear()
tap(8001, f"bol:{one}")
t, k = last()
check("Please use the scan to PDF app" in t and "TST-100" in t and not k, "one drop: straight to the scan-to-PDF message")
pdf_msg(8001)
check(q("SELECT stop_id FROM bols WHERE load_id = %s", one)[0]["stop_id"] == s3, "…and the BOL lands on its only drop")

# ---- 📎 Other document → Lumper → amount → file → Documents, more pages within 10 min
close_windows()
SENT.clear()
tap(8001, f"doc:{one}")
t, k = last()
check("what are you sending" in t and {f"dk:{one}:{x}" for x in ("lumper", "scale", "times", "receipt", "photos", "other")} <= set(cbs(k)),
      "📎 Other document: Lumper / Scale ticket / In-out times / Receipt / Photos / Other")
tap(8001, f"dk:{one}:lumper")
t, k = last()
check("what's the amount" in t and cbs(k) == [f"dsk:{one}"], "lumper: asks the amount (Skip button)")
say(8001, "abc")
check("Type just the amount" in last()[0], "not a number: asks again")
say(8001, "$125.50")
check("$125.50 - got it" in last()[0], "amount taken")
pdf_msg(8001, caption="lumper")
d = q("SELECT * FROM load_docs")
check(len(d) == 1 and d[0]["load_id"] == one and d[0]["kind"] == "lumper" and float(d[0]["amount"]) == 125.50
      and d[0]["source"] == "telegram" and d[0]["driver_id"] == drv and d[0]["pages"] == 1, "saved in the load's Documents with the amount")
check("Lumper receipt saved for load" in last()[0] and "TST-100" in last()[0], "confirmation to the driver")
check(len(q("SELECT 1 FROM bols")) == 2, "not a BOL")
pdf_msg(8001)
d = q("SELECT * FROM load_docs")
check(len(d) == 1 and d[0]["pages"] == 2 and "Page added" in last()[0] and loaddocs.pdf_path(d[0]["id"]).exists(),
      "a second file in 10 min = page 2 of the same document")
check(loaddocs.new_count() >= 1, "Telegram documents count as new for the office")

# ---- Receipt with Skip: no amount
close_windows()
tap(8001, f"doc:{one}")
tap(8001, f"dk:{one}:receipt")
tap(8001, f"dsk:{one}")
check("send it here now" in last()[0], "Skip: just send it")
pdf_msg(8001)
r = q("SELECT * FROM load_docs WHERE kind = 'receipt'")
check(len(r) == 1 and r[0]["amount"] is None, "receipt saved without an amount")

# ---- Scale ticket: no amount question
close_windows()
tap(8001, f"doc:{two}")
tap(8001, f"dk:{two}:scale")
check("send it here now" in last()[0] and not last()[1], "scale ticket: no amount question")
pdf_msg(8001)
check(len(q("SELECT 1 FROM load_docs WHERE kind = 'scale' AND load_id = %s", two)) == 1, "scale ticket saved")

# ---- a file without a button: What is this? → Scale ticket → which load
close_windows()
SENT.clear()
pdf_msg(8001, caption="ticket")
t, k = last()
p = q("SELECT * FROM tg_pending ORDER BY id DESC LIMIT 1")[0]
check("What is this?" in t and {f"what:{p['id']}:{x}" for x in ("bol", "lumper", "scale", "receipt", "other", "msg")} == set(cbs(k)),
      "no button: 'What is this?' BOL / Lumper / Scale ticket / Receipt / Other document / Just a message")
check(len(q("SELECT 1 FROM load_docs")) == 3 and len(q("SELECT 1 FROM bols")) == 2, "nothing saved before he answers")
pdf_msg(8001)
check(len(q("SELECT 1 FROM tg_pending")) == 1 and len(q("SELECT files FROM tg_pending")[0]["files"]) == 2 and texts().count(t) == 1,
      "a second file right after joins it (asked once)")
tap(8001, f"what:{p['id']}:scale")
t, k = last()
check("Which load" in t and f"wl:{p['id']}:scale:{one}" in cbs(k) and f"wl:{p['id']}:scale:0" in cbs(k), "two loads: asks which one")
tap(8001, f"wl:{p['id']}:scale:{two}")
s = q("SELECT * FROM load_docs WHERE kind = 'scale' ORDER BY id DESC LIMIT 1")[0]
check(s["load_id"] == two and s["pages"] == 2 and s["source"] == "telegram", "saved for the chosen load (both files)")
tap(8001, f"wl:{p['id']}:scale:{two}")
check(len(q("SELECT 1 FROM load_docs WHERE kind = 'scale'")) == 2, "a second tap does nothing")

# ---- What is this? → Just a message → chat
close_windows()
pdf_msg(8001, caption="look at this")
p = q("SELECT * FROM tg_pending ORDER BY id DESC LIMIT 1")[0]
tap(8001, f"what:{p['id']}:msg")
m = q("SELECT * FROM chat_messages WHERE kind = 'file' ORDER BY id DESC LIMIT 1")
check(m and m[0]["body"] == "look at this" and "sent to dispatch as a message" in last()[0], "Just a message → the chat")

# ---- What is this? → Other / not sure → chat with the kind
close_windows()
pdf_msg(8001)
p = q("SELECT * FROM tg_pending ORDER BY id DESC LIMIT 1")[0]
tap(8001, f"what:{p['id']}:lumper")
tap(8001, f"wl:{p['id']}:lumper:0")
m = q("SELECT * FROM chat_messages WHERE kind = 'file' ORDER BY id DESC LIMIT 1")
check(m and "[Lumper receipt]" in (m[0]["body"] or ""), "not sure which load → chat, marked [Lumper receipt]")

# ---- What is this? → BOL
close_windows()
pdf_msg(8001)
p = q("SELECT * FROM tg_pending ORDER BY id DESC LIMIT 1")[0]
nb = len(q("SELECT 1 FROM bols"))
tap(8001, f"what:{p['id']}:bol")
check(len(q("SELECT 1 FROM bols")) == nb + 1, "BOL → a BOL (asks the load as before)")

# ---- another driver's load / a Word file / help
with db.conn() as c:
    other = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Other Person', 'f-o') RETURNING id").fetchone()["id"]
    olid = c.execute("INSERT INTO loads (driver_id, bill_number, pickup_date) VALUES (%s, 'TST-900', %s) RETURNING id",
                     (other, today)).fetchone()["id"]
tap(8001, f"doc:{olid}")
check(not any("TST-900" in x for x in texts()), "someone else's load: nothing")
SENT.clear()
say(8001, "/help")
t = last()[0]
check("How to send paperwork" in t and "scan to PDF app" in t and "📎 Other document" in t and "photo" not in t.lower(), "/help explains")
check("📎 Other document" in telegram.WELCOME and "/help" in telegram.WELCOME, "welcome text mentions both buttons and /help")

# ---- the CHECK copies
src = open("app/schema.sql").read()
check(src.count("'app', 'office', 'telegram'") >= 2, "load_docs source: both copies of the CHECK allow telegram")

V = driverapp.VERSION
check(tuple(map(int, V.split("."))) >= (5, 3, 8) and f"?v={V}" in open("app/templates/base.html").read()
      and f"ft-static-{V}" in open("app/static/sw.js").read(), "version 5.3.8")

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
