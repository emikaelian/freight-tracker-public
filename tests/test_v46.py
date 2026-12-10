"""
v4.6.0 tests: chat with drivers through the Telegram bot (in: text, voice, photo -> BOL / "Not a BOL", files, location,
answer buttons, urgent words; out: text, quick questions, files, several drivers, from the load page; counts / pop-up
data, Messages page, Settings). Telegram is a fake. Run:  DATABASE_URL=postgresql://... python -m tests.test_v46
"""
import io
import os
import tempfile
from datetime import date, timedelta

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols46-")
os.environ["CHAT_DIR"] = tempfile.mkdtemp(prefix="chat46-")
os.environ["TELEGRAM_BOT_TOKEN"] = "123:TEST-TOKEN"
for _k in ("MAIL_USER", "MAIL_PASSWORD", "GEMINI_API_KEY", "MAPS_PROVIDER", "SMS_URL"):
    os.environ.pop(_k, None)

from app import bols, chat, db, drive, telegram  # noqa: E402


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


SENT, TG_FILES, FAIL = [], {}, {"on": False}


def fake_call(method, files=None, http_timeout=30, **params):
    if FAIL["on"] and method in ("sendMessage", "sendDocument"):
        raise telegram.TgError("Forbidden: bot was blocked by the user")
    SENT.append((method, params, files))
    if method == "getMe":
        return {"username": "ft_test_bot"}
    if method == "getFile":
        return {"file_path": params["file_id"]}
    return {"message_id": 1000 + len(SENT)}


telegram.call = fake_call
telegram.download = lambda fid: TG_FILES[fid]
drive.download = lambda fid: pdf_bytes(1)


def sent(method="sendMessage"):
    return [p for m, p, f in SENT if m == method]


n_upd = [0]


def upd(chat_id, **m):
    n_upd[0] += 1
    m.setdefault("message_id", n_upd[0])
    m["chat"] = {"id": chat_id, "type": "private"}
    m["from"] = {"id": chat_id, "username": f"u{chat_id}"}
    edited = m.pop("_edited", False)
    telegram.handle_update({"update_id": n_upd[0], ("edited_message" if edited else "message"): m})


def tap(chat_id, data, message_id=1):
    n_upd[0] += 1
    telegram.handle_update({"update_id": n_upd[0], "callback_query": {"id": f"cb{n_upd[0]}", "from": {"id": chat_id}, "data": data,
                                                                      "message": {"message_id": message_id, "chat": {"id": chat_id}}}})


db.init_schema()
today = date.today()
with db.conn() as c:
    c.execute("TRUNCATE chat_messages, bols, driver_messages, stops, loads, files, tg_people, drivers RESTART IDENTITY CASCADE")
    c.execute("""INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""")
    c.execute("DELETE FROM settings WHERE key LIKE 'tg_%' OR key LIKE 'chat_%'")
    c.execute("INSERT INTO settings (key, value) VALUES ('tg_bot_username', 'ft_test_bot')")
    art = c.execute("""INSERT INTO drivers (name, folder_id, phone, tg_chat_id, tg_username, tg_linked_at, tg_mode)
                       VALUES ('Artie Pilson', 'f-a', '555-201-4478', 7001, '@artie_p', now(), 'live') RETURNING id""").fetchone()["id"]
    gus = c.execute("""INSERT INTO drivers (name, folder_id, tg_chat_id, tg_username, tg_linked_at, tg_mode)
                       VALUES ('Gus Sanders', 'f-g', 7002, '@gus', now(), 'live') RETURNING id""").fetchone()["id"]
    nar = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Nolan Avery', 'f-n') RETURNING id").fetchone()["id"]
    lid = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, loaded_at, broker_name)
                       VALUES (%s, '132139962', %s, %s, 2000, now(), 'Flat World') RETURNING id""",
                    (art, today - timedelta(days=1), today + timedelta(days=1))).fetchone()["id"]
    c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 1, 'pickup', 'DENVER', 'CO', %s)", (lid, today))
    c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 2, 'drop', 'DALLAS', 'TX', %s)",
              (lid, today + timedelta(days=1)))

from fastapi.testclient import TestClient  # noqa: E402

from app.web import app  # noqa: E402

cl = TestClient(app)
from tests._auth import login as _login  # v5.0: email + password, then the authenticator code
_login(cl)

# ------------------------------------------------------------------ in: text
SENT.clear()
upd(7001, text="Loaded, leaving the shipper now 👍")
m = q("SELECT * FROM chat_messages WHERE driver_id = %s", art)
check(len(m) == 1 and m[0]["direction"] == "in" and m[0]["kind"] == "text" and m[0]["load_id"] == lid and not m[0]["read_at"]
      and not sent(), "driver's text is saved as a chat message (tied to his current load), no automatic reply")
r = cl.get("/messages/count").json()
check(r["n"] == 1 and r["name"] == "Artie Pilson" and r["load"] == "132139962" and "Loaded" in r["text"] and not r["urgent"],
      "live count: 1 unread, who, which load, first words (for the pop-up)")
page = cl.get("/today").text
check('data-msg-pill' in page and "Chat" in page, "left menu: Chat (v4.8 name) with its count")

upd(7002, text="Flat tire on I-70 near Hays, pulled over safe")
r = cl.get("/messages/count").json()
check(r["urgent"] and r["name"] == "Gus Sanders", "urgent word ('flat') -> urgent pop-up")
check(not chat.is_urgent("I have a flatbed question"), "'flatbed' isn't urgent (whole words only)")

with db.conn() as c:
    c.execute("UPDATE chat_messages SET at = now() - interval '20 minutes' WHERE driver_id = %s", (gus,))
r = cl.get("/messages/count").json()
page = cl.get("/today").text
check(r["unanswered"] == 1 and "unanswered message" in page, "waiting > 10 min: Today → '1 unanswered message'")

# ------------------------------------------------------------------ Messages page
page = cl.get(f"/messages?d={art}").text
check("Loaded, leaving the shipper now" in page and 'data-chat-form' in page and "What&#39;s your ETA?" in page and "Gus Sanders" in page,
      "Messages page: conversations, the chat, quick buttons")
check(not q("SELECT 1 FROM chat_messages WHERE driver_id = %s AND read_at IS NULL", art), "opening the chat marks it read")

# ------------------------------------------------------------------ out: text, quick question with answer buttons
SENT.clear()
r = cl.post(f"/messages/{art}/send", data={"text": "Delivery Fri 9 AM, they're strict."}, headers={"X-FT-Fetch": "1"})
out = q("SELECT * FROM chat_messages WHERE driver_id = %s AND direction = 'out'", art)
check(r.json()["ok"] and sent()[-1]["chat_id"] == 7001 and sent()[-1]["text"].startswith("💬 <b>Dispatch:</b> Delivery Fri")
      and out[-1]["ok"] and out[-1]["tg_msg_id"], "Send: goes to his Telegram as '💬 Dispatch: …', saved as delivered")
cl.post("/settings/messages", data={"chat_name": "Alex (dispatch)", "unanswered": "10", "urgent_words": "accident, flat, help"})
cl.post(f"/messages/{art}/send", data={"quick": "eta"}, headers={"X-FT-Fetch": "1"})
p = sent()[-1]
btns = [b["text"] for row in p["reply_markup"]["inline_keyboard"] for b in row]
check("Alex (dispatch):" in p["text"] and "ETA" in p["text"] and btns == ["On time", "~1 h late", "2+ h late", "📞 Call me"],
      "quick question 'What's your ETA?' comes with answer buttons; your name from Settings")
qid = q("SELECT max(id) AS i FROM chat_messages WHERE direction = 'out'")[0]["i"]
SENT.clear()
tap(7001, f"ans:{qid}:0", message_id=55)
a = q("SELECT * FROM chat_messages WHERE driver_id = %s ORDER BY id DESC LIMIT 1", art)[0]
check(a["direction"] == "in" and a["kind"] == "answer" and a["body"].endswith("On time")
      and any(m == "editMessageReplyMarkup" for m, *_ in SENT), "he taps 'On time': saved as his answer, buttons replaced by '✓ On time'")
tap(7001, f"ans:{qid}:9")
check(q("SELECT count(*) AS n FROM chat_messages WHERE kind = 'answer'")[0]["n"] == 1, "a wrong / old button doesn't add anything")

# from the load page: "Load 132139962:" in front
page = cl.get(f"/loads/{lid}").text
check('id="chat"' in page and "Chat with Artie" in page and "Loaded, leaving the shipper" in page, "load page: chat box with his messages")
SENT.clear()
cl.post(f"/messages/{art}/send", data={"text": "Call the receiver 1 h before", "load_id": str(lid)}, headers={"X-FT-Fetch": "1"})
check("Load 132139962: Call the receiver" in sent()[-1]["text"], "from the load page the message starts with the load number")

# feed for the open chat
last = q("SELECT max(id) AS i FROM chat_messages")[0]["i"]
upd(7001, text="Ok will do")
r = cl.get(f"/messages/{art}/feed", params={"after": last})
check("Ok will do" in r.text and int(r.headers["X-Last-Id"]) > last and "Call the receiver" not in r.text,
      "open chat gets only the new messages (live, no refresh)")

# file to the driver
SENT.clear()
r = cl.post(f"/messages/{art}/send", data={"text": "Directions"}, files={"file": ("map.pdf", pdf_bytes(1), "application/pdf")},
            headers={"X-FT-Fetch": "1"})
d = sent("sendDocument")
fm = q("SELECT * FROM chat_messages WHERE driver_id = %s AND kind = 'file' AND direction = 'out'", art)[0]
check(r.json()["ok"] and d and "Directions" in d[-1]["caption"] and cl.get(f"/messages/file/{fm['id']}").content[:5] == b"%PDF-",
      "📎 a file goes to his Telegram and stays in the chat")

# ------------------------------------------------------------------ in: voice, photo (BOL / not a BOL), other file, location
TG_FILES["v1"] = b"OggS-voice-bytes"
upd(7001, voice={"file_id": "v1", "duration": 14, "mime_type": "audio/ogg", "file_size": 2000})
v = q("SELECT * FROM chat_messages WHERE kind = 'voice'")[0]
r = cl.get(f"/messages/file/{v['id']}")
check(v["duration_s"] == 14 and r.content == b"OggS-voice-bytes" and r.headers["content-type"].startswith("audio/ogg"),
      "🎤 voice message saved and playable in the app")
page = cl.get(f"/messages?d={art}").text
check("<audio controls" in page, "Messages page: voice message player")

TG_FILES["ph1"] = pdf_bytes(1)
SENT.clear()
upd(7001, document={"file_id": "ph1", "file_name": "seal.pdf", "mime_type": "application/pdf", "file_size": 900})
tap(7001, f"what:{q('SELECT id FROM tg_pending ORDER BY id DESC')[0]['id']}:bol")     # v5.3.8: "What is this?" → BOL
b = q("SELECT * FROM bols ORDER BY id DESC LIMIT 1")[0]
line = q("SELECT * FROM chat_messages WHERE kind = 'bol' ORDER BY id DESC LIMIT 1")[0]
kb = [x["callback_data"] for p_ in sent() if p_.get("reply_markup") for row in p_["reply_markup"].get("inline_keyboard", []) for x in row]
check(b["status"] in ("review", "asking") and line["bol_id"] == b["id"] and f"notbol:{b['id']}" in kb,
      "a PDF / photo still becomes a BOL; the chat shows it; the bot offers 'Not a BOL'")
tap(7001, f"notbol:{b['id']}")
line = q("SELECT * FROM chat_messages WHERE id = %s", line["id"])[0]
check(not q("SELECT 1 FROM bols WHERE id = %s", b["id"]) and line["kind"] == "file" and line["file_name"]
      and cl.get(f"/messages/file/{line['id']}").content[:5] == b"%PDF-", "'Not a BOL': removed from BOLs, kept in the chat as a file")

TG_FILES["dx"] = b"PK\x03\x04docx"
upd(7001, document={"file_id": "dx", "file_name": "lumper receipt.docx", "mime_type": "application/vnd.openxmlformats", "file_size": 10})
check(q("SELECT file_name FROM chat_messages ORDER BY id DESC LIMIT 1")[0]["file_name"] == "lumper receipt.docx",
      "a Word file goes to the chat (not BOLs)")

upd(7001, location={"latitude": 39.74, "longitude": -104.99, "live_period": 3600}, message_id=901)
upd(7001, location={"latitude": 39.80, "longitude": -104.90, "live_period": 3600}, message_id=901, _edited=True)
dd = q("SELECT tg_lat, tg_lon, tg_loc_live_until FROM drivers WHERE id = %s", art)[0]
locs = q("SELECT * FROM chat_messages WHERE kind = 'location'")
check(len(locs) == 1 and abs(dd["tg_lat"] - 39.80) < 1e-6 and dd["tg_loc_live_until"] and abs(locs[0]["lat"] - 39.80) < 1e-6,
      "📍 live location: one chat line, his position keeps updating")
page = cl.get(f"/messages?d={art}").text
check("live location" in page and "google.com/maps" in page, "Messages page shows where he is (map link)")

# ------------------------------------------------------------------ several drivers, not connected, Telegram refuses
SENT.clear()
r = cl.post("/messages/broadcast", data={"driver_ids": [str(art), str(gus), str(nar)], "text": "Snow on I-80 tonight, drive safe"},
            follow_redirects=True)
check(len(sent()) == 2 and "Sent to 2 drivers" in r.text and "isn&#39;t connected" in r.text,
      "message several drivers: sent to the 2 on Telegram, says who isn't connected")
FAIL["on"] = True
r = cl.post(f"/messages/{gus}/send", data={"text": "hello?"}, headers={"X-FT-Fetch": "1"})
f_ = q("SELECT * FROM chat_messages WHERE driver_id = %s ORDER BY id DESC LIMIT 1", gus)[0]
check(r.status_code == 400 and "blocked" in r.json()["error"] and not f_["ok"] and "blocked" in f_["error"],
      "Telegram refuses (he blocked the bot): you're told, the message shows 'Not sent'")
FAIL["on"] = False

# strangers are still ignored
upd(9999, text="hi")
check(not q("SELECT 1 FROM chat_messages WHERE body = 'hi'"), "a stranger's message isn't saved in the chat")
page = cl.get("/settings").text
check('id="messages"' in page and "Alex (dispatch)" in page and "Urgent words" in page, "Settings → Messages")
# ------------------------------------------------------------------ v4.6.12: the number next to Factoring = ready to upload
from app import money  # noqa: E402
with db.conn() as c:
    c.execute("UPDATE loads SET delivered_at = now(), pickup_date = CURRENT_DATE - 1, drop_date = CURRENT_DATE WHERE id = %s", (lid,))
    sd_ = c.execute("SELECT id FROM stops WHERE load_id = %s AND kind = 'drop' ORDER BY seq LIMIT 1", (lid,)).fetchone()
    c.execute("UPDATE stops SET stop_date = CURRENT_DATE - 1 WHERE load_id = %s AND kind = 'pickup'", (lid,))
    if not c.execute("SELECT 1 FROM bols WHERE load_id = %s AND status = 'accepted'", (lid,)).fetchone():
        c.execute("INSERT INTO bols (load_id, stop_id, source, status, decided_at) VALUES (%s, %s, 'upload', 'accepted', now())", (lid, sd_["id"]))
n0 = money.open_count()
page = cl.get("/today").text
check(n0 >= 1 and 'href="/factoring"' in page, f"menu: Factoring count = loads with the BOL in, not uploaded ({n0})")
page = cl.get("/factoring").text
check("Ready to upload" in page and "132139962" in page, "Factoring → Ready to upload lists it")
cl.post("/factoring/action", data={"ids": str(lid), "action": "uploaded", "next": "/factoring"})
check(money.open_count() == n0 - 1 and "132139962" not in cl.get("/factoring").text,
      "marked uploaded: it leaves the list and the count goes down")
# ------------------------------------------------------------------ v4.6.3: BOLs → Waiting for BOL, act in the row
with db.conn() as c:
    wl = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, loaded_at, broker_name)
                      VALUES (%s, 'W-777', %s, %s, 1500, now(), 'TQL') RETURNING id""",
                   (art, today - timedelta(days=4), today - timedelta(days=2))).fetchone()["id"]
    c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 1, 'pickup', 'DENVER', 'CO', %s)", (wl, today - timedelta(days=4)))
    c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 2, 'drop', 'CERRITOS', 'CA', %s)", (wl, today - timedelta(days=2)))
page = cl.get("/bols?tab=waiting").text
blk = page.split(f'id="bw-{wl}"')[1].split("</details>")[0]
check("Denver, CO → Cerritos, CA" in blk and "Upload BOL" in blk and "Received, no file" in blk and "Ask driver" in blk
      and "2 days ago" in blk, "Waiting for BOL: route, how late, Upload / Received, no file / Ask driver right in the row")
SENT.clear()
r = cl.post(f"/loads/{wl}/ask-bol", data={"next": "/bols#waiting"}, follow_redirects=False)
p_ = sent()[-1]
check(r.status_code == 303 and r.headers["location"].endswith("/bols#waiting") and "BOL" in p_["text"] and "W-777" in p_["text"]
      and p_["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == f"bol:{wl}", "Ask driver: Telegram 'please send the BOL' with the Send BOL button")
page = cl.get("/bols?tab=waiting").text
check("asked the driver" in page.split(f'id="bw-{wl}"')[1].split("</details>")[0], "the row shows when he was asked")
r = cl.post(f"/loads/{wl}/bols/received", data={"next": "/bols#waiting"}, follow_redirects=False)
check(r.headers["location"].endswith("/bols#waiting") and q("SELECT delivered_at FROM loads WHERE id = %s", wl)[0]["delivered_at"]
      and f'id="bw-{wl}"' not in cl.get("/bols?tab=waiting").text, "Received, no file from the list: Delivered, leaves the list, you stay on BOLs")
# ------------------------------------------------------------------ v4.6.4: BOLs saved into the BOL folders in Drive
from app import bol_watch, config as _cfg  # noqa: E402
with db.conn() as c:
    c.execute("INSERT INTO settings (key, value) VALUES ('cfg:BOL_WATCH_FOLDER_ID', 'ROOT') ON CONFLICT (key) DO UPDATE SET value = 'ROOT'")
    c.execute("INSERT INTO settings (key, value) VALUES ('cfg:BOL_WATCH_AUTO', '0') ON CONFLICT (key) DO UPDATE SET value = '0'")   # review first
    two = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, loaded_at, broker_name)
                       VALUES (%s, '5512301', %s, %s, 2200, now(), 'TQL') RETURNING id""", (art, today - timedelta(days=3), today - timedelta(days=1))).fetchone()["id"]
    c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 1, 'pickup', 'DENVER', 'CO', %s)", (two, today))
    c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 2, 'drop', 'OMAHA', 'NE', %s)", (two, today))
    c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 3, 'drop', 'DES MOINES', 'IA', %s)", (two, today))
_cfg.forget_cache()
TREE = {"ROOT": [{"id": "F-ART", "name": "Artie BOLs", "mimeType": "application/vnd.google-apps.folder"}], "F-ART": []}
FILES_IN = {"ROOT": [], "F-ART": [
    {"id": "d1", "name": "DENVER CO-OMAHA NE TRUCK 3450 5512301 BOL2.pdf", "mimeType": "application/pdf", "webViewLink": "https://drive/d1"},
    {"id": "d2", "name": "scan 0042.pdf", "mimeType": "application/pdf", "webViewLink": "https://drive/d2"},
    {"id": "d3", "name": "notes.txt", "mimeType": "text/plain"}]}
CALLS_W = []
def _lc(fid, folders=False, since=None):
    CALLS_W.append((fid, folders, since))
    return [x for x in TREE.get(fid, [])] if folders else list(FILES_IN.get(fid, []))
drive.list_children = _lc
drive.download = lambda fid: pdf_bytes(1)
r = bol_watch.scan(force=True)
b2 = q("SELECT * FROM bols WHERE load_id = %s", two)
d2s = [x["id"] for x in bols.drops(two)]
check(r["review"] == 1 and r["no_load"] == 1 and len(b2) == 1 and b2[0]["source"] == "drive" and b2[0]["status"] == "review"
      and b2[0]["stop_id"] == d2s[1], "Drive BOL folder: '… 5512301 BOL2.pdf' → BOLs to review, matched to the load and its 2nd drop")
first_since = [s_ for f_, fo, s_ in CALLS_W if not fo][0]
check(first_since and first_since[:10] in {str(today - timedelta(days=120 + k))[:10] for k in (-1, 0, 1)},   # UTC vs office day
      "a folder's first look goes back 120 days (v4.6.14)")
page = cl.get("/bols").text + cl.get("/bols?tab=unmatched").text   # v4.8: Not matched in Drive is its own tab
check("In the Drive BOL folders, not matched" in page and "scan 0042.pdf" in page and "Drive folder" in page,
      "BOLs page: the BOL from Drive (source 'Drive folder') + the file that wasn't matched, with why")
r = bol_watch.scan(force=True)
check(r["new"] == 0 and len(q("SELECT * FROM bols WHERE load_id = %s", two)) == 1, "the next look doesn't take the same files again")
cl.post(f"/bols/{b2[0]['id']}/accept", data={"next": "/bols"})
check(bols.for_load(two)["accepted"] == 1 and not q("SELECT delivered_at FROM loads WHERE id = %s", two)[0]["delivered_at"],
      "Accept: stop 2 has its BOL, still waiting for stop 1")
print("\nALL V4.6 TESTS PASSED")
# ------------------------------------------------------------------ v4.6.12: BOLs in the Drive folder are accepted right away
with db.conn() as c:
    c.execute("DELETE FROM settings WHERE key = 'cfg:BOL_WATCH_AUTO'")                 # the default: accept
    one = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, loaded_at, broker_name)
                       VALUES (%s, '7712345', %s, %s, 1800, now(), 'TQL') RETURNING id""", (art, today - timedelta(days=3), today - timedelta(days=1))).fetchone()["id"]
    c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 1, 'pickup', 'DENVER', 'CO', %s)", (one, today))
    c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 2, 'drop', 'OMAHA', 'NE', %s)", (one, today))
    three = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, loaded_at, broker_name)
                         VALUES (%s, '7799001', %s, %s, 2600, now(), 'TQL') RETURNING id""", (art, today - timedelta(days=3), today - timedelta(days=1))).fetchone()["id"]
    c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 1, 'pickup', 'DENVER', 'CO', %s)", (three, today))
    c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 2, 'drop', 'OMAHA', 'NE', %s)", (three, today))
    c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 3, 'drop', 'AMES', 'IA', %s)", (three, today))
_cfg.forget_cache()
check(str(_cfg.BOL_WATCH_AUTO) == "1", "accepting right away is the default")
FILES_IN["F-ART"] += [
    {"id": "d4", "name": "TRUCK 3450 7712345 BOL.pdf", "mimeType": "application/pdf", "webViewLink": "https://drive/d4"},
    {"id": "d5", "name": "7799001 BOL.pdf", "mimeType": "application/pdf", "webViewLink": "https://drive/d5"},
    {"id": "d6", "name": "7799001 BOL1.pdf", "mimeType": "application/pdf", "webViewLink": "https://drive/d6"}]
r = bol_watch.scan(force=True)
b4 = q("SELECT * FROM bols WHERE load_id = %s", one)
check(len(b4) == 1 and b4[0]["status"] == "accepted" and q("SELECT delivered_at FROM loads WHERE id = %s", one)[0]["delivered_at"],
      "one drop: accepted right away, the load is Delivered")
b3 = {b["note"].split('"')[1]: b for b in q("SELECT * FROM bols WHERE load_id = %s", three)}
check(b3["7799001 BOL.pdf"]["status"] == "review" and b3["7799001 BOL1.pdf"]["status"] == "accepted",
      "two drops: 'BOL1' is accepted for drop 1; a file that doesn't say the drop goes to review")
check(not q("SELECT delivered_at FROM loads WHERE id = %s", three)[0]["delivered_at"], "still waiting for drop 2's BOL")
check(r["accepted"] == 2 and r["review"] == 1, f"scan counts: {r}")
check(b4[0]["drive_file_id"] == "d4", "remembered as already in Drive (never copied there again)")
with db.conn() as c:
    pending = c.execute("""SELECT count(*) AS n FROM bols WHERE status = 'accepted' AND drive_file_id IS NULL
                             AND source NOT IN ('manual', 'drive')""").fetchone()["n"]
h = cl.get("/settings").text
check("BOL_WATCH_AUTO" in h and "Accepted right away" in h, "Settings → Google Drive: the switch")
print("\nALL V4.6.12 TESTS PASSED")

