"""
v4.4.0 Telegram bot: drivers get their loads (summary + rate con + buttons) and send BOLs back (a PDF scan; photos are still taken).
v5.3.8: 📄 Send BOL asks the stop (several drops) and says "Please use the scan to PDF app…"; 📎 Other document (lumper, scale
ticket… -> the load's Documents); a file sent without a button -> "What is this?"; /help.

The app asks Telegram for new messages itself (long polling, in the `messenger` service), so nothing has to be
opened to the internet. v4.5.2: a driver connects by sharing his phone number (it must match an active driver in the
app; otherwise he waits for your approval in Settings), or with a personal link. Anyone else gets one line saying
it's private, and whatever they send is ignored (not saved).
"""
import html
import json
import logging
import secrets
import string
from datetime import datetime, timedelta, timezone

import httpx

from . import bols, checks, config, db, loadstore

log = logging.getLogger("telegram")
logging.getLogger("httpx").setLevel(logging.WARNING)    # httpx logs every URL at INFO - and ours carry the bot token
API = "https://api.telegram.org"
CODE_HOURS = 24
_replied_groups: dict[int, str] = {}     # chat -> last album (media_group_id) we already answered


class TgError(Exception):
    pass


def enabled() -> bool:
    return bool(config.TELEGRAM_BOT_TOKEN)


def esc(s) -> str:
    return html.escape(str(s or ""), quote=False)


def call(method: str, files: dict | None = None, http_timeout: float = 30, **params) -> dict:
    """One Bot API request -> its 'result'. Raises TgError with Telegram's description."""
    if not enabled():
        raise TgError("Telegram is not set up (bot token in Settings → Connections)")
    url = f"{API}/bot{config.TELEGRAM_BOT_TOKEN}/{method}"
    try:
        if files:
            data = {k: (v if isinstance(v, str) else json.dumps(v)) for k, v in params.items() if v is not None}
            r = httpx.post(url, data=data, files=files, timeout=http_timeout)
        else:
            r = httpx.post(url, json={k: v for k, v in params.items() if v is not None}, timeout=http_timeout)
        body = r.json()
    except httpx.HTTPError as e:
        raise TgError(f"Telegram not reachable ({e.__class__.__name__})") from None
    except ValueError:
        raise TgError(f"Telegram answered HTTP {r.status_code}") from None
    if not body.get("ok"):
        if r.status_code in (401, 404) and method in ("getMe", "getUpdates", "deleteWebhook", "sendMessage", "sendDocument"):
            raise TgError("Telegram doesn't know this bot token - copy it again from @BotFather (Settings → Connections → Telegram bot)")
        raise TgError(body.get("description") or f"HTTP {r.status_code}")
    return body.get("result")


def download(file_id: str) -> bytes:
    f = call("getFile", file_id=file_id)
    try:   # errors never carry the URL: it contains the bot token
        r = httpx.get(f"{API}/file/bot{config.TELEGRAM_BOT_TOKEN}/{f['file_path']}", timeout=60)
    except httpx.HTTPError as e:
        raise TgError(f"Download failed ({e.__class__.__name__})") from None
    if r.status_code != 200:
        raise TgError(f"Download failed (HTTP {r.status_code})")
    return r.content


def _setting(key: str, value: str | None = None) -> str | None:
    with db.conn() as c:
        if value is None:
            row = c.execute("SELECT value FROM settings WHERE key = %s", (key,)).fetchone()
            return row["value"] if row else None
        c.execute("""INSERT INTO settings (key, value) VALUES (%s, %s)
                     ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""", (key, value))
        return value


def bot_username(refresh: bool = False) -> str | None:
    if not enabled():
        return None
    name = None if refresh else _setting("tg_bot_username")
    if not name:
        try:
            name = call("getMe", http_timeout=10).get("username")
            if name:
                _setting("tg_bot_username", name)
        except TgError as e:
            log.warning("Telegram getMe failed: %s", e)
    return name


def mode() -> str:
    return "test" if config.TEST_MODE else "live"


def may_message(d: dict) -> bool:
    """TEST_MODE: only drivers linked in this (test) copy. Otherwise everyone linked."""
    if not d or not d.get("tg_chat_id"):
        return False
    return d.get("tg_mode") == "test" if config.TEST_MODE else True


# --------------------------------------------------------------------------- linking

PRIVATE = "This is a private bot for our drivers. Ask your dispatcher how to connect."
WELCOME = ("Your loads will come here with the rate con. When you deliver, tap <b>📄 Send BOL</b> under the load; "
           "lumper receipts, scale tickets and other papers: <b>📎 Other document</b>. Type /help any time.")


def phone_check() -> bool:
    """On (default): a driver connects only with a phone number that matches an active driver in the app."""
    return _setting("tg_phone_check") != "0"


def open_join() -> bool:
    """On (default): a driver can connect without a personal link, just by sharing his phone."""
    return _setting("tg_open_join") != "0"


def norm_phone(s) -> str | None:
    """'+1 (555) 201-4478' -> '5552014478'. Only digits; a leading US 1 is dropped."""
    digits = "".join(ch for ch in str(s or "") if ch.isdigit())
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return digits if len(digits) >= 7 else None


def show_phone(n: str | None) -> str:
    if not n:
        return ""
    return f"({n[:3]}) {n[3:6]}-{n[6:]}" if len(n) == 10 else n


def new_link(driver_id: int) -> tuple[str, str | None]:
    """A one-time code (24 h). -> (code, t.me link or None if the bot name isn't known)."""
    code = "".join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(10))
    with db.conn() as c:
        c.execute("UPDATE drivers SET tg_link_code = %s, tg_link_expires = now() + make_interval(hours => %s) WHERE id = %s",
                  (code, CODE_HOURS, driver_id))
    return code, link_url(code)


def cached_username() -> str | None:
    """The bot's name as last seen (no Telegram call - for pages). The messenger refreshes it."""
    return _setting("tg_bot_username") if enabled() else None


def link_url(code: str | None = None, cached: bool = False) -> str | None:
    name = cached_username() if cached else bot_username()
    if not name:
        return None
    return f"https://t.me/{name}?start={code}" if code else f"https://t.me/{name}"


def unlink(driver_id: int, note: str | None = None) -> None:
    with db.conn() as c:
        c.execute("""UPDATE drivers SET tg_chat_id = NULL, tg_username = NULL, tg_linked_at = NULL, tg_mode = NULL,
                            tg_link_code = NULL, tg_link_expires = NULL, tg_expect_load = NULL, tg_how = NULL,
                            tg_note = %s WHERE id = %s""", (note, driver_id))


def unlink_inactive(driver_id: int) -> bool:
    """Driver set inactive: tell him once, then unlink. -> True if he was linked."""
    with db.conn() as c:
        d = c.execute("SELECT * FROM drivers WHERE id = %s", (driver_id,)).fetchone()
    if not d or not d["tg_chat_id"]:
        return False
    if enabled() and may_message(d):
        try:
            send_text(d["tg_chat_id"], "You're no longer connected to dispatch.", remove_keyboard=True)
        except TgError as e:
            log.warning("Telegram: couldn't tell driver #%s he's unlinked: %s", driver_id, e)
    was = f" (was {d['tg_username']})" if d["tg_username"] else ""
    unlink(driver_id, f"Telegram unlinked on {datetime.now(timezone.utc).astimezone():%a %m/%d/%Y} "
                      f"when he was set inactive{was}.")
    return True


def _driver_by_chat(chat_id: int) -> dict | None:
    with db.conn() as c:
        return c.execute("SELECT * FROM drivers WHERE tg_chat_id = %s", (chat_id,)).fetchone()


def _who(user: dict) -> str:
    if user.get("username"):
        return "@" + user["username"]
    return " ".join(x for x in (user.get("first_name"), user.get("last_name")) if x) or str(user.get("id"))


def _person(user_id: int) -> dict | None:
    with db.conn() as c:
        return c.execute("SELECT * FROM tg_people WHERE tg_user_id = %s", (user_id,)).fetchone()


def _note_person(user: dict, chat_id: int, what: str, status: str | None = None, phone: str | None = None,
                 want: int | None = None) -> None:
    """Remembers someone who isn't linked (one row per Telegram account). 'ignored' stays ignored."""
    with db.conn() as c:
        c.execute("""INSERT INTO tg_people (tg_user_id, chat_id, who, phone, status, want_driver_id, what)
                     VALUES (%(u)s, %(c)s, %(who)s, %(ph)s, COALESCE(%(st)s, 'stranger'), %(w)s, %(what)s)
                     ON CONFLICT (tg_user_id) DO UPDATE SET
                        chat_id = EXCLUDED.chat_id, who = EXCLUDED.who, what = EXCLUDED.what, last_at = now(),
                        phone = COALESCE(EXCLUDED.phone, tg_people.phone),
                        want_driver_id = CASE WHEN %(st)s = 'asked' THEN EXCLUDED.want_driver_id
                                              ELSE COALESCE(EXCLUDED.want_driver_id, tg_people.want_driver_id) END,
                        status = CASE WHEN tg_people.status = 'ignored' THEN 'ignored'
                                      ELSE COALESCE(%(st)s, tg_people.status) END""",
                  {"u": user.get("id") or chat_id, "c": chat_id, "who": _who(user), "ph": phone, "st": status,
                   "w": want, "what": what[:200]})
    log.info("Telegram: %s (not linked) %s", _who(user), what)


def _ask_phone(chat_id: int, text: str) -> None:
    call("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML",
         reply_markup={"keyboard": [[{"text": "📱 Share my phone number", "request_contact": True}]],
                       "resize_keyboard": True, "one_time_keyboard": True})


def _link(chat_id: int, user: dict, driver_id: int, how: str, phone: str | None = None) -> dict:
    with db.conn() as c:
        c.execute("""UPDATE drivers SET tg_chat_id = NULL, tg_username = NULL, tg_linked_at = NULL, tg_mode = NULL, tg_how = NULL
                      WHERE tg_chat_id = %s AND id <> %s""", (chat_id, driver_id))
        d = c.execute("""UPDATE drivers SET tg_chat_id = %s, tg_username = %s, tg_linked_at = now(), tg_mode = %s,
                                tg_link_code = NULL, tg_link_expires = NULL, tg_how = %s, tg_note = NULL,
                                tg_phone = COALESCE(%s, tg_phone), tg_last_at = now()
                          WHERE id = %s RETURNING id, name""",
                      (chat_id, ("@" + user["username"]) if user.get("username") else _who(user), mode(), how, phone,
                       driver_id)).fetchone()
        c.execute("DELETE FROM tg_people WHERE tg_user_id = %s OR chat_id = %s", (user.get("id") or chat_id, chat_id))
    log.info("Telegram: driver #%s linked by %s (%s)", driver_id, how, _who(user))
    return d


def _welcome(chat_id: int, d: dict, first: str | None = None) -> None:
    send_text(chat_id, (first or f"Hi {esc(d['name'].split()[0])}! 👋 You're connected to dispatch.") + "\n\n" + WELCOME,
              remove_keyboard=True)


def _start(chat_id: int, user: dict, arg: str) -> None:
    d = _driver_by_chat(chat_id)
    if d:
        send_text(chat_id, f"You're linked as <b>{esc(d['name'])}</b>.\n\n" + HELP)
        return
    code = (arg or "").strip().upper()
    by_code = None
    if code:
        with db.conn() as c:
            by_code = c.execute("""SELECT id, name FROM drivers WHERE tg_link_code = %s AND tg_link_expires > now() AND active""",
                                (code,)).fetchone()
    if by_code and not phone_check():
        _welcome(chat_id, _link(chat_id, user, by_code["id"], "link"))
        return
    if by_code or open_join():
        _note_person(user, chat_id, "pressed Start" + (" with his personal link" if by_code else ""), "asked",
                     want=by_code["id"] if by_code else None)
        hi = f"Hi {esc(by_code['name'].split()[0])}! " if by_code else "Hi! This is the dispatch bot for our drivers.\n"
        _ask_phone(chat_id, hi + "To connect, tap <b>📱 Share my phone number</b> below. We check it against our driver list.")
        return
    _note_person(user, chat_id, "pressed Start" + (" with a wrong or old link" if code else ""))
    send_text(chat_id, PRIVATE)


def _contact(msg: dict) -> None:
    chat_id, user, ct = msg["chat"]["id"], msg.get("from") or {}, msg.get("contact") or {}
    if ct.get("user_id") != user.get("id"):
        _ask_phone(chat_id, "Please tap <b>📱 Share my phone number</b> — it sends the number of your own Telegram account.")
        return
    phone = norm_phone(ct.get("phone_number"))
    p = _person(user.get("id"))
    want = p["want_driver_id"] if p else None
    if not want and not open_join():
        _note_person(user, chat_id, f"shared {show_phone(phone)} (connecting by phone is off)", phone=phone)
        send_text(chat_id, PRIVATE, remove_keyboard=True)
        return
    with db.conn() as c:
        ds = c.execute("SELECT id, name, phone, tg_phone FROM drivers WHERE active").fetchall()
    matches = [d for d in ds if phone and phone in (norm_phone(d["phone"]), d["tg_phone"])]
    hit = None
    if want:
        hit = next((d for d in matches if d["id"] == want), None)
    elif len(matches) == 1:
        hit = matches[0]
    if hit:
        _welcome(chat_id, _link(chat_id, user, hit["id"], "phone", phone),
                 f"✅ Hi {esc(hit['name'].split()[0])}! Your number matches our list — you're connected to dispatch.")
        return
    why = "not on the driver list" if not matches else ("not this driver's number" if want else "matches more than one driver")
    _note_person(user, chat_id, f"shared {show_phone(phone)} · {why}", "waiting", phone=phone)
    send_text(chat_id, "This number isn't on our driver list yet. I've told dispatch — they'll approve you shortly. "
                       "You don't need to do anything else.", remove_keyboard=True)


def approve(person_id: int, driver_id: int) -> str:
    """Waiting for approval -> linked to this driver (his shared number is remembered for him)."""
    with db.conn() as c:
        p = c.execute("SELECT * FROM tg_people WHERE id = %s", (person_id,)).fetchone()
        d = c.execute("SELECT id, name, active FROM drivers WHERE id = %s", (driver_id,)).fetchone()
    if not p or not d:
        raise TgError("Not found - refresh the page.")
    if not d["active"]:
        raise TgError(f"{d['name']} is inactive - make him active first.")
    user = {"id": p["tg_user_id"]}
    if (p["who"] or "").startswith("@"):
        user["username"] = p["who"][1:]
    else:
        user["first_name"] = p["who"]
    _link(p["chat_id"], user, d["id"], "approved", p["phone"])
    try:
        _welcome(p["chat_id"], d, f"✅ Dispatch approved you as <b>{esc(d['name'])}</b>. You're connected.")
    except TgError as e:
        log.warning("Telegram: approved, but couldn't tell him: %s", e)
    return d["name"]


def waiting_count() -> int:
    """Drivers waiting for your approval (Settings -> Telegram drivers). 0 when the bot isn't set up."""
    if not enabled():
        return 0
    try:
        with db.conn() as c:
            return c.execute("SELECT count(*) AS n FROM tg_people WHERE status = 'waiting'").fetchone()["n"]
    except Exception:  # noqa: BLE001  (table not there yet)
        return 0


def waiting_text() -> str | None:
    if not enabled():
        return None
    with db.conn() as c:
        p = c.execute("SELECT who, phone FROM tg_people WHERE status = 'waiting' ORDER BY last_at DESC LIMIT 1").fetchone()
    return f"{p['who']} {show_phone(p['phone'])} wants to connect".replace("  ", " ") if p else None


def ignore(person_id: int) -> None:
    with db.conn() as c:
        c.execute("UPDATE tg_people SET status = 'ignored' WHERE id = %s", (person_id,))


def people(statuses: tuple[str, ...], limit: int = 20) -> list[dict]:
    with db.conn() as c:
        rows = c.execute("""SELECT p.*, d.name AS want_name FROM tg_people p LEFT JOIN drivers d ON d.id = p.want_driver_id
                             WHERE p.status = ANY(%s) ORDER BY p.last_at DESC LIMIT %s""",
                         (list(statuses), limit)).fetchall()
    for r in rows:
        r["phone_text"] = show_phone(r["phone"])
    return rows


# --------------------------------------------------------------------------- sending

def send_text(chat_id: int, text: str, buttons: list[list[dict]] | None = None, remove_keyboard: bool = False) -> dict:
    markup = {"inline_keyboard": buttons} if buttons else ({"remove_keyboard": True} if remove_keyboard else None)
    return call("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML", disable_web_page_preview=True,
                reply_markup=markup)


def send_document(chat_id: int, data: bytes, filename: str, caption: str | None = None,
                  buttons: list[list[dict]] | None = None) -> dict:
    return call("sendDocument", files={"document": (filename, data, "application/pdf")}, http_timeout=60,
                chat_id=str(chat_id), caption=caption, parse_mode="HTML" if caption else None,
                reply_markup={"inline_keyboard": buttons} if buttons else None)


def load_buttons(msg_id: int, load_id: int) -> list[list[dict]]:
    return [[{"text": "✓ Got it", "callback_data": f"ack:{msg_id}"},
             {"text": "Loaded", "callback_data": f"loaded:{load_id}"}],
            [{"text": "📄 Send BOL", "callback_data": f"bol:{load_id}"},
             {"text": "📎 Other document", "callback_data": f"doc:{load_id}"}]]


# --------------------------------------------------------------------------- v5.3.8: what he'll send next

EXPECT_HOURS = 3
HELP = ("<b>How to send paperwork</b>\n"
        "📄 <b>BOL:</b> tap <b>📄 Send BOL</b> under the load. Please use the scan to PDF app to create one and send here.\n"
        "📎 <b>Lumper receipt, scale ticket, in/out times, receipts and other papers:</b> tap <b>📎 Other document</b> "
        "under the load, pick what it is, then send it here.\n"
        "If you just send a file, I'll ask what it is.\n"
        "Anything else you type goes to dispatch.")


def bol_ask(bill) -> str:
    return f"📄 BOL for load <b>{esc(bill)}</b>: Please use the scan to PDF app to create one and send here."


def _kind_label(kind: str) -> str:
    from . import loaddocs
    return loaddocs.KINDS.get(kind, "Document")


def _own_load(d: dict, load_id: int) -> dict | None:
    with db.conn() as c:
        ld = c.execute("SELECT id, bill_number, driver_id FROM loads WHERE id = %s", (load_id,)).fetchone()
    return ld if ld and ld["driver_id"] == d["id"] else None


def _expect(d_id: int, load_id: int | None, kind: str | None, stop: str | None = None, await_: str | None = None) -> None:
    """Remembers what he said he'll send next; closes a BOL / document still taking pages."""
    with db.conn() as c:
        c.execute("""UPDATE drivers SET tg_expect_load = %s, tg_expect_at = CASE WHEN %s::int IS NULL THEN NULL ELSE now() END,
                            tg_expect_kind = %s::text, tg_expect_stop = %s::text, tg_expect_amount = NULL, tg_await = %s::text,
                            tg_doc_id = NULL, tg_doc_until = NULL WHERE id = %s""",
                  (load_id, load_id, kind, stop, await_, d_id))
        c.execute("""UPDATE bols SET open_until = now() WHERE driver_id = %s AND source = 'telegram'
                        AND open_until > now()""", (d_id,))


def _expected(d: dict) -> dict | None:
    if d.get("tg_expect_load") and d.get("tg_expect_at") and \
            d["tg_expect_at"] > datetime.now(timezone.utc) - timedelta(hours=EXPECT_HOURS):
        return {"load_id": d["tg_expect_load"], "kind": d.get("tg_expect_kind") or "bol", "stop": d.get("tg_expect_stop"),
                "amount": d.get("tg_expect_amount"), "await": d.get("tg_await")}
    return None


def _doc_candidates(driver_id: int, limit: int = 6) -> list[dict]:
    """Loads a driver may be sending a lumper receipt / scale ticket for: picked up in the last 3 weeks (or today)."""
    from . import money
    t = money.today()
    with db.conn() as c:
        return c.execute(
            """SELECT l.id, l.bill_number, l.status, l.drop_date, l.pickup_date,
                      (SELECT s.city FROM stops s WHERE s.load_id = l.id AND s.kind = 'pickup' ORDER BY s.seq LIMIT 1) AS pu_city,
                      (SELECT s.city FROM stops s WHERE s.load_id = l.id AND s.kind = 'drop' ORDER BY s.seq DESC LIMIT 1) AS dr_city
                 FROM loads_ext l
                WHERE l.driver_id = %s AND l.status <> 'old' AND l.pickup_date BETWEEN %s AND %s
                ORDER BY (l.status = 'loaded') DESC, l.pickup_date DESC, l.id DESC LIMIT %s""",
            (driver_id, t - timedelta(days=21), t + timedelta(days=1), limit)).fetchall()


def _save_doc(chat_id: int, d: dict, load_id: int, kind: str, data: list, amount=None, caption: str | None = None) -> None:
    """A lumper receipt / scale ticket… from Telegram -> the load's Documents (not BOLs). More pages for 10 minutes."""
    from . import loaddocs
    ld = _own_load(d, load_id)
    if not ld:
        send_text(chat_id, "That load isn't yours anymore - I sent the file to dispatch instead.")
        _to_chat(d, data, caption)
        return
    try:
        did = loaddocs.create(load_id=load_id, kind=kind, stop_id=None, title=(caption or None) if kind == "other" else None,
                              amount=amount, driver_id=d["id"], user_id=None, source="telegram", files=data)
    except loaddocs.DocError as e:
        send_text(chat_id, f"⚠ {esc(e)}")
        return
    with db.conn() as c:
        c.execute("""UPDATE drivers SET tg_expect_load = NULL, tg_expect_at = NULL, tg_expect_kind = NULL, tg_expect_stop = NULL,
                            tg_expect_amount = NULL, tg_await = NULL, tg_doc_id = %s,
                            tg_doc_until = now() + make_interval(mins => %s) WHERE id = %s""",
                  (did, config.BOL_PAGES_MINUTES, d["id"]))
        pages = c.execute("SELECT pages FROM load_docs WHERE id = %s", (did,)).fetchone()["pages"]
    send_text(chat_id, f"✅ {esc(_kind_label(kind))} saved for load <b>{esc(ld['bill_number'] or load_id)}</b> — "
                       f"{pages} page{'s' if pages != 1 else ''}.\nMore pages? Just send them in the next "
                       f"{config.BOL_PAGES_MINUTES} min.")
    log.info("Telegram: %s for load %s from %s", kind, load_id, d["name"])


def _to_chat(d: dict, data: list, caption: str | None) -> None:
    """Files that aren't a BOL or a load document: to dispatch as a chat message."""
    from . import chat
    for blob, name, mime in data:
        chat.save_in(d["id"], "file", caption, data=blob, file_name=name or "file", mime=mime or None)


def _ask_what(chat_id: int, pid: int) -> None:
    rows = [[{"text": "📄 BOL", "callback_data": f"what:{pid}:bol"}, {"text": "🧾 Lumper", "callback_data": f"what:{pid}:lumper"}],
            [{"text": "⚖️ Scale ticket", "callback_data": f"what:{pid}:scale"}, {"text": "🧾 Receipt", "callback_data": f"what:{pid}:receipt"}],
            [{"text": "📎 Other document", "callback_data": f"what:{pid}:other"}, {"text": "💬 Just a message", "callback_data": f"what:{pid}:msg"}]]
    send_text(chat_id, "Got it. <b>What is this?</b>", rows)


def _pending(pid: int, driver_id: int) -> dict | None:
    with db.conn() as c:
        return c.execute("SELECT * FROM tg_pending WHERE id = %s AND driver_id = %s AND used_at IS NULL", (pid, driver_id)).fetchone()


def _pending_data(p: dict) -> list:
    return [(download(fid), name, mime) for fid, name, mime in (p["files"] or [])]


# --------------------------------------------------------------------------- BOLs from the driver

def _open_bol(driver_id: int) -> dict | None:
    with db.conn() as c:
        return c.execute("""SELECT * FROM bols WHERE driver_id = %s AND source = 'telegram'
                               AND status IN ('asking', 'review') AND open_until > now()
                             ORDER BY id DESC LIMIT 1""", (driver_id,)).fetchone()


def _files_of(msg: dict) -> list[tuple[str, str, str]]:
    """(file_id, filename, mime) of the photo / document in a message."""
    if msg.get("photo"):
        p = msg["photo"][-1]       # the largest size
        return [(p["file_id"], f"photo_{msg['message_id']}.jpg", "image/jpeg")]
    doc = msg.get("document")
    if doc:
        mime = (doc.get("mime_type") or "").lower()
        name = doc.get("file_name") or f"file_{msg['message_id']}"
        if mime == "application/pdf" or mime.startswith("image/") or name.lower().endswith((".pdf", ".jpg", ".jpeg", ".png", ".heic")):
            return [(doc["file_id"], name, mime)]
    return []


def _target_text(b: dict) -> str:
    b = bols.get(b["id"])
    if not b or not b["load_id"]:
        return ""
    stop = ""
    if b.get("all_stops"):
        stop = " · all stops"
    elif b["stop_id"]:
        stop = " · " + bols.stop_label({"city": b["stop_city"], "state": b["stop_state"], "location_name": b["stop_name"]},
                                       b["drop_no"], b["drop_count"])
    return f"load <b>{esc(b['bill_number'] or b['load_id'])}</b>{esc(stop)}"


def _ask_load(chat_id: int, bol_id: int, cands: list[dict]) -> None:
    rows = [[{"text": bols.load_title(r)[:60], "callback_data": f"pick:{bol_id}:{r['id']}"}] for r in cands]
    rows.append([{"text": "Other / not sure", "callback_data": f"pick:{bol_id}:0"}])
    rows.append([{"text": "✖ Not a BOL (just a photo / file)", "callback_data": f"notbol:{bol_id}"}])
    send_text(chat_id, "Got it. <b>Which load is this BOL for?</b>", rows)


def _ask_stop(chat_id: int, bol_id: int, load_id: int) -> bool:
    info = bols.for_load(load_id)
    if info["total"] <= 1:
        return False
    rows = [[{"text": ("✓ " if x["ok"] else "") + x["label"][:60], "callback_data": f"stop:{bol_id}:{x['stop']['id']}"}]
            for x in info["drops"]]
    rows.append([{"text": "✖ Not a BOL (just a photo / file)", "callback_data": f"notbol:{bol_id}"}])
    send_text(chat_id, "<b>Which stop is this BOL for?</b>", rows)
    return True


def _confirm(chat_id: int, b: dict, pages: int) -> None:
    send_text(chat_id, f"✅ Got it: BOL for {_target_text(b)} — {pages} page{'s' if pages != 1 else ''}.\n"
                       f"More pages? Just send them in the next {config.BOL_PAGES_MINUTES} min. Dispatch will check it.",
              [[{"text": "➕ New BOL (another stop / load)", "callback_data": f"new:{b['id']}"}],
               [{"text": "✖ Not a BOL (just a photo / file)", "callback_data": f"notbol:{b['id']}"}]])


def _bol_files(msg: dict, d: dict) -> None:
    """v5.3.8: a picture / PDF from a driver. It's a BOL or a load document when he tapped 📄 Send BOL / 📎 Other document
    (or it's the next page of one sent a moment ago); otherwise the bot asks "What is this?" first."""
    chat_id = msg["chat"]["id"]
    files = _files_of(msg)
    if not files:                       # v4.6: not a PDF / picture (e.g. a Word file): it goes to the chat
        doc = msg.get("document") or {}
        from . import chat
        try:
            data = download(doc["file_id"]) if doc.get("file_id") and (doc.get("file_size") or 0) <= 20 * 1024 * 1024 else None
        except TgError:
            data = None
        chat.save_in(d["id"], "file", (msg.get("caption") or "").strip() or None, data=data,
                     file_name=doc.get("file_name") or "file", mime=doc.get("mime_type"), tg_msg_id=msg.get("message_id"))
        return
    group = msg.get("media_group_id")
    caption = (msg.get("caption") or "").strip() or None
    quiet = bool(group) and _replied_groups.get(chat_id) == group
    open_b = _open_bol(d["id"])
    open_doc = d.get("tg_doc_id") if (d.get("tg_doc_until") and d["tg_doc_until"] > datetime.now(timezone.utc)) else None
    exp = _expected(d)
    if exp and exp["await"] == "amount":          # he sent the file instead of the amount: no amount then
        exp["await"] = None
    if not open_b and not open_doc and not exp:   # nothing asked for: "What is this?" (an album asks once)
        with db.conn() as c:
            p = c.execute("""SELECT id FROM tg_pending WHERE driver_id = %s AND used_at IS NULL
                               AND created_at > now() - interval '2 minutes'
                               AND (media_group IS NOT DISTINCT FROM %s::text OR %s::text IS NULL)
                             ORDER BY id DESC LIMIT 1""", (d["id"], group, group)).fetchone()
            if p:
                c.execute("UPDATE tg_pending SET files = files || %s::jsonb WHERE id = %s", (json.dumps([list(f) for f in files]), p["id"]))
                return
            pid = c.execute("""INSERT INTO tg_pending (driver_id, files, caption, media_group) VALUES (%s, %s, %s, %s)
                               RETURNING id""", (d["id"], json.dumps([list(f) for f in files]), caption, group)).fetchone()["id"]
        _ask_what(chat_id, pid)
        return
    try:
        data = [(download(fid), name, mime) for fid, name, mime in files]
    except Exception as e:  # noqa: BLE001
        log.warning("Telegram download failed: %s", e)
        send_text(chat_id, "⚠ I couldn't download that file. Please send it again.")
        return
    if open_doc and not open_b:
        from . import loaddocs
        try:
            pages = loaddocs.add_pages(open_doc, data)
        except loaddocs.DocError as e:
            send_text(chat_id, f"⚠ {esc(e)}")
            return
        with db.conn() as c:
            c.execute("UPDATE drivers SET tg_doc_until = now() + make_interval(mins => %s) WHERE id = %s",
                      (config.BOL_PAGES_MINUTES, d["id"]))
        if not quiet:
            send_text(chat_id, f"➕ Page added — {pages} page{'s' if pages != 1 else ''}.")
        if group:
            _replied_groups[chat_id] = group
        return
    if exp and exp["kind"] != "bol" and not open_b:
        _save_doc(chat_id, d, exp["load_id"], exp["kind"], data, exp["amount"], caption)
        if group:
            _replied_groups[chat_id] = group
        return
    _new_bol(chat_id, d, data, msg, exp, open_b, quiet, group)


def _new_bol(chat_id: int, d: dict, data: list, msg: dict | None, exp: dict | None, open_b: dict | None = None,
             quiet: bool = False, group: str | None = None) -> None:
    try:
        if open_b:
            pages = bols.add_pages(open_b["id"], data)
            with db.conn() as c:
                c.execute("UPDATE bols SET open_until = now() + make_interval(mins => %s) WHERE id = %s",
                          (config.BOL_PAGES_MINUTES, open_b["id"]))
            if not quiet and open_b["status"] == "review":
                send_text(chat_id, f"➕ Page added — {pages} page{'s' if pages != 1 else ''} for {_target_text(open_b)}.")
            if group:
                _replied_groups[chat_id] = group
            return
        load_id = exp["load_id"] if exp else None
        all_stops, stop_id = False, None
        if load_id and exp.get("stop"):
            if exp["stop"] == "all":
                all_stops = True
            elif str(exp["stop"]).isdigit():
                stop_id = int(exp["stop"])
        cands = [] if load_id else bols.candidates(d["id"])
        if not load_id and len(cands) == 1:
            load_id = cands[0]["id"]
        if load_id and not stop_id and not all_stops:
            stop_id = bols.only_drop(load_id)
        multi = bool(load_id) and not stop_id and not all_stops and len(bols.drops(load_id)) > 1
        status = "review" if (load_id and not multi) or (not load_id and not cands) else "asking"
        bid = bols.create(load_id=load_id, stop_id=stop_id, all_stops=all_stops, driver_id=d["id"], source="telegram",
                          status=status, sender=d.get("tg_username"), reply_to=str(chat_id), files=data)
    except bols.BolError as e:
        send_text(chat_id, f"⚠ {esc(e)}")
        return
    with db.conn() as c:
        c.execute("UPDATE bols SET open_until = now() + make_interval(mins => %s) WHERE id = %s",
                  (config.BOL_PAGES_MINUTES, bid))
        c.execute("""UPDATE drivers SET tg_expect_load = NULL, tg_expect_at = NULL, tg_expect_kind = NULL, tg_expect_stop = NULL,
                            tg_await = NULL WHERE id = %s""", (d["id"],))
    if group:
        _replied_groups[chat_id] = group
    b = bols.get(bid)
    if multi:
        _ask_stop(chat_id, bid, load_id)
    elif status == "asking":
        _ask_load(chat_id, bid, cands)
    elif load_id:
        _confirm(chat_id, b, b["pages"])
    else:
        send_text(chat_id, "✅ Got it. Dispatch will match it to the load and check it.",
                  [[{"text": "✖ Not a BOL (just a photo / file)", "callback_data": f"notbol:{bid}"}]])
    try:   # v4.6: the chat shows it too
        from . import chat
        chat.save_in(d["id"], "bol", ((msg or {}).get("caption") or "").strip() or None, bol_id=bid, load_id=load_id,
                     tg_msg_id=(msg or {}).get("message_id"))
    except Exception:  # noqa: BLE001
        log.exception("chat: BOL line not saved")
    log.info("Telegram: BOL #%s from %s (%s)", bid, d["name"], status)


# --------------------------------------------------------------------------- buttons

def _callback(cq: dict) -> None:
    chat_id = cq["message"]["chat"]["id"] if cq.get("message") else cq["from"]["id"]
    d = _driver_by_chat(chat_id)
    answer = ""
    try:
        if not d:
            answer = "This bot is private."
            return
        with db.conn() as c:
            c.execute("UPDATE drivers SET tg_last_at = now() WHERE id = %s", (d["id"],))
        kind, _, rest = (cq.get("data") or "").partition(":")
        if kind == "ack":
            with db.conn() as c:
                c.execute("""UPDATE driver_messages SET acked_at = COALESCE(acked_at, now())
                              WHERE id = %s AND driver_id = %s""", (int(rest), d["id"]))
            answer = "Thanks! 👍"
        elif kind == "loaded":
            load_id = int(rest)
            with db.conn() as c:
                ld = c.execute("SELECT id, bill_number, driver_id, loaded_at, delivered_at FROM loads WHERE id = %s",
                               (load_id,)).fetchone()
            if not ld or ld["driver_id"] != d["id"]:
                answer = "That load isn't yours anymore."
            elif ld["loaded_at"]:
                answer = "Already marked Loaded."
            else:
                loadstore.set_status(load_id, "loaded")
                with db.conn() as c:
                    c.execute("""UPDATE driver_messages SET loaded_tap = now() WHERE id = (
                                     SELECT id FROM driver_messages WHERE load_id = %s AND driver_id = %s
                                      ORDER BY sent_at DESC LIMIT 1)""", (load_id, d["id"]))
                answer = "Marked Loaded ✓"
                send_text(chat_id, f"🚚 Load <b>{esc(ld['bill_number'] or load_id)}</b> marked <b>Loaded</b>. Drive safe!")
        elif kind == "bol":         # v5.3.8: which stop first (several drops), then "use the scan to PDF app"
            load_id = int(rest)
            ld = _own_load(d, load_id)
            if not ld:
                answer = "That load isn't yours anymore."
                return
            ds = bols.drops(load_id)
            if len(ds) > 1:
                info = bols.for_load(load_id)
                rows = [[{"text": ("✓ " if x["ok"] else "") + x["label"][:60], "callback_data": f"bs:{load_id}:{x['stop']['id']}"}]
                        for x in info["drops"]]
                rows.append([{"text": "One BOL for all stops", "callback_data": f"bs:{load_id}:all"}])
                _expect(d["id"], None, None)
                send_text(chat_id, f"📄 Load <b>{esc(ld['bill_number'] or load_id)}</b>: <b>which stop is this BOL for?</b>", rows)
            else:
                _expect(d["id"], load_id, "bol", str(ds[0]["id"]) if ds else None)
                send_text(chat_id, bol_ask(ld["bill_number"] or load_id))
        elif kind == "bs":
            lid_s, _, stop = rest.partition(":")
            ld = _own_load(d, int(lid_s))
            if not ld:
                answer = "That load isn't yours anymore."
                return
            _expect(d["id"], ld["id"], "bol", stop if (stop == "all" or stop.isdigit()) else None)
            send_text(chat_id, bol_ask(ld["bill_number"] or ld["id"]))
        elif kind == "doc":         # v5.3.8 📎 Other document: what kind
            ld = _own_load(d, int(rest))
            if not ld:
                answer = "That load isn't yours anymore."
                return
            from . import loaddocs
            ks = list(loaddocs.KINDS.items())
            rows = [[{"text": f"{loaddocs.ICONS.get(k, '📄')} {lab}", "callback_data": f"dk:{ld['id']}:{k}"} for k, lab in ks[i:i + 2]]
                    for i in range(0, len(ks), 2)]
            send_text(chat_id, f"📎 Load <b>{esc(ld['bill_number'] or ld['id'])}</b>: <b>what are you sending?</b>", rows)
        elif kind == "dk":
            from . import loaddocs
            lid_s, _, dk = rest.partition(":")
            ld = _own_load(d, int(lid_s))
            if not ld or dk not in loaddocs.KINDS:
                answer = "That load isn't yours anymore." if not ld else ""
                return
            bill = esc(ld["bill_number"] or ld["id"])
            if dk in loaddocs.WITH_AMOUNT:
                _expect(d["id"], ld["id"], dk, None, "amount")
                send_text(chat_id, f"{loaddocs.ICONS.get(dk, '📄')} {esc(loaddocs.KINDS[dk])} for load <b>{bill}</b>: "
                                   f"<b>what's the amount?</b> Type it (like 125.50) or tap Skip.",
                          [[{"text": "Skip", "callback_data": f"dsk:{ld['id']}"}]])
            else:
                _expect(d["id"], ld["id"], dk)
                send_text(chat_id, f"{loaddocs.ICONS.get(dk, '📄')} {esc(loaddocs.KINDS[dk])} for load <b>{bill}</b>: "
                                   f"send it here now.")
        elif kind == "dsk":
            with db.conn() as c:
                c.execute("UPDATE drivers SET tg_await = NULL WHERE id = %s", (d["id"],))
            send_text(chat_id, "OK - send it here now.")
        elif kind == "what":        # v5.3.8 a file sent without a button: he says what it is
            pid_s, _, choice = rest.partition(":")
            p = _pending(int(pid_s), d["id"])
            if not p:
                answer = "Already done."
                return
            with db.conn() as c:
                c.execute("UPDATE tg_pending SET used_at = now() WHERE id = %s", (p["id"],))
            try:
                data = _pending_data(p)
            except Exception as e:  # noqa: BLE001
                log.warning("Telegram download failed: %s", e)
                send_text(chat_id, "⚠ I couldn't download that file. Please send it again.")
                return
            if choice == "msg":
                _to_chat(d, data, p["caption"])
                send_text(chat_id, "👍 OK — sent to dispatch as a message.")
            elif choice == "bol":
                _new_bol(chat_id, d, data, {"caption": p["caption"]}, None)
            else:
                from . import loaddocs
                if choice not in loaddocs.KINDS:
                    return
                cands = _doc_candidates(d["id"])
                if len(cands) == 1:
                    _save_doc(chat_id, d, cands[0]["id"], choice, data, None, p["caption"])
                else:
                    with db.conn() as c:     # keep the files for the load question
                        c.execute("UPDATE tg_pending SET used_at = NULL WHERE id = %s", (p["id"],))
                    rows = [[{"text": bols.load_title(r)[:60], "callback_data": f"wl:{p['id']}:{choice}:{r['id']}"}] for r in cands]
                    rows.append([{"text": "Other / not sure", "callback_data": f"wl:{p['id']}:{choice}:0"}])
                    send_text(chat_id, f"<b>Which load is this {esc(loaddocs.KINDS[choice].lower())} for?</b>", rows)
        elif kind == "wl":
            parts = rest.split(":")
            p = _pending(int(parts[0]), d["id"]) if len(parts) == 3 and parts[0].isdigit() else None
            if not p:
                answer = "Already done."
                return
            with db.conn() as c:
                c.execute("UPDATE tg_pending SET used_at = now() WHERE id = %s", (p["id"],))
            data = _pending_data(p)
            if parts[2] == "0" or not parts[2].isdigit():
                _to_chat(d, data, (p["caption"] or "") + f" [{_kind_label(parts[1])}]")
                send_text(chat_id, "👍 OK — sent to dispatch, they'll put it on the right load.")
            else:
                _save_doc(chat_id, d, int(parts[2]), parts[1], data, None, p["caption"])
        elif kind == "ans":           # v4.6: answer button under a quick question from dispatch
            from . import chat
            mid_s, _, idx = rest.partition(":")
            txt = chat.answer(int(mid_s), int(idx or -1), d)
            if txt:
                answer = f"Sent: {txt}"
                try:
                    call("editMessageReplyMarkup", chat_id=chat_id, message_id=cq["message"]["message_id"],
                         reply_markup={"inline_keyboard": [[{"text": f"✓ {txt}", "callback_data": "noop"}]]}, http_timeout=10)
                except (TgError, KeyError):
                    pass
            else:
                answer = "Already answered."
        elif kind == "notbol":        # v4.6: it wasn't a BOL - move it into the chat
            from . import chat
            b = bols.get(int(rest))
            if not b or b["driver_id"] != d["id"] or b["status"] not in ("asking", "review"):
                answer = "Already checked by dispatch."
                return
            data = bols.pdf_path(b["id"]).read_bytes() if bols.pdf_path(b["id"]).exists() else None
            with db.conn() as c:
                line = c.execute("SELECT id FROM chat_messages WHERE bol_id = %s", (b["id"],)).fetchone()
            if line:
                with db.conn() as c:
                    c.execute("UPDATE chat_messages SET kind = 'file', bol_id = NULL, mime = 'application/pdf', size_bytes = %s, "
                              "file_name = %s WHERE id = %s", (len(data) if data else None, "photo.pdf" if data else None, line["id"]))
                if data:
                    (chat.folder(line["id"]) / "photo.pdf").write_bytes(data)
            else:
                chat.save_in(d["id"], "file", None, data=data, file_name="photo.pdf", mime="application/pdf")
            bols.remove(b["id"])
            answer = "OK - sent to dispatch as a message, not a BOL."
            send_text(chat_id, "👍 OK — sent to dispatch as a message (not a BOL).")
        elif kind == "noop":
            answer = ""
        elif kind == "new":
            with db.conn() as c:
                c.execute("UPDATE bols SET open_until = now() WHERE id = %s AND driver_id = %s", (int(rest), d["id"]))
            send_text(chat_id, "OK — for which load? Tap <b>📄 Send BOL</b> under it, or just send the BOL and I'll ask.")
        elif kind in ("pick", "stop"):
            bid_s, _, val = rest.partition(":")
            b = bols.get(int(bid_s))
            if not b or b["driver_id"] != d["id"] or b["status"] not in ("asking", "review"):
                answer = "Already done."
                return
            if kind == "pick":
                load_id = int(val) or None
                if load_id:
                    with db.conn() as c:
                        own = c.execute("SELECT 1 FROM loads WHERE id = %s AND driver_id = %s", (load_id, d["id"])).fetchone()
                    if not own:
                        answer = "That load isn't yours anymore."
                        return
                    bols.set_target(b["id"], load_id, None)
                    if _ask_stop(chat_id, b["id"], load_id):
                        return
                else:
                    with db.conn() as c:
                        c.execute("UPDATE bols SET status = 'review', updated_at = now() WHERE id = %s", (b["id"],))
                    send_text(chat_id, "✅ Got it. Dispatch will match it to the load and check it.")
                    return
            else:
                bols.set_target(b["id"], b["load_id"], int(val))
            with db.conn() as c:
                c.execute("UPDATE bols SET status = 'review', updated_at = now() WHERE id = %s", (b["id"],))
            b = bols.get(b["id"])
            _confirm(chat_id, b, b["pages"])
    finally:
        try:
            call("answerCallbackQuery", callback_query_id=cq["id"], text=answer or None, http_timeout=10)
        except TgError:
            pass


# --------------------------------------------------------------------------- updates

def handle_update(upd: dict) -> None:
    if upd.get("callback_query"):
        _callback(upd["callback_query"])
        return
    msg = upd.get("message") or upd.get("edited_message")
    edited = bool(upd.get("edited_message"))
    if not msg or (msg.get("chat") or {}).get("type") != "private":
        return            # groups / channels: the bot doesn't work there
    if edited and not msg.get("location"):
        return            # an edited text: we keep what he first sent
    chat_id, user = msg["chat"]["id"], msg.get("from") or {}
    text = (msg.get("text") or "").strip()
    if text.startswith("/start"):
        _start(chat_id, user, text[6:].strip())
        return
    d = _driver_by_chat(chat_id)
    if not d:
        if msg.get("contact"):
            _contact(msg)
            return
        p = _person(user.get("id") or chat_id)
        if p and p["status"] == "waiting":
            send_text(chat_id, "You're waiting for dispatch to approve you. Nothing else to do — we'll message you here.")
        elif p and p["status"] == "asked":
            _ask_phone(chat_id, "To connect, tap <b>📱 Share my phone number</b> below.")
        elif open_join() and not (p and p["status"] == "ignored"):
            # he wrote something instead of pressing Start (or Start isn't shown anymore): ask for the phone anyway
            _note_person(user, chat_id, "sent a message", "asked")
            _ask_phone(chat_id, "Hi! This is the dispatch bot for our drivers.\n"
                                "To connect, tap <b>📱 Share my phone number</b> below. We check it against our driver list.")
        else:
            _note_person(user, chat_id, "sent a message")
            send_text(chat_id, PRIVATE)
        return
    if config.TEST_MODE and d.get("tg_mode") != "test":
        return
    with db.conn() as c:
        c.execute("UPDATE drivers SET tg_last_at = now() WHERE id = %s", (d["id"],))
    from . import chat     # v4.6: everything else he sends is a chat message to dispatch
    if msg.get("contact"):
        send_text(chat_id, f"You're already connected as <b>{esc(d['name'])}</b>.", remove_keyboard=True)
    elif msg.get("location"):
        loc = msg["location"]
        chat.save_location(d, loc["latitude"], loc["longitude"], loc.get("live_period"), msg.get("message_id"), edited)
    elif msg.get("photo") or msg.get("document"):
        _bol_files(msg, d)
    elif msg.get("voice") or msg.get("audio") or msg.get("video_note"):
        v = msg.get("voice") or msg.get("audio") or msg.get("video_note")
        try:
            data = download(v["file_id"]) if (v.get("file_size") or 0) <= 20 * 1024 * 1024 else None
        except TgError as e:
            log.warning("Telegram: voice download failed: %s", e)
            data = None
        mime = v.get("mime_type") or ("video/mp4" if msg.get("video_note") else "audio/ogg")
        ext = {"audio/ogg": ".ogg", "audio/mpeg": ".mp3", "audio/mp4": ".m4a", "video/mp4": ".mp4"}.get(mime, ".ogg")
        chat.save_in(d["id"], "voice", (msg.get("caption") or "").strip() or None, data=data, file_name="voice" + ext,
                     mime=mime, duration=v.get("duration"), tg_msg_id=msg.get("message_id"))
    elif text.lower() in ("/help", "help", "/start help"):
        send_text(chat_id, HELP)
    elif text and (_expected(d) or {}).get("await") == "amount":     # v5.3.8: the amount of a lumper receipt / receipt
        amt = checks.to_number(text.replace("$", "").replace(",", ""))
        if amt is None or amt < 0 or amt > 100000 or not any(ch.isdigit() for ch in text):
            send_text(chat_id, "Type just the amount, like <b>125.50</b>, or tap Skip.", [[{"text": "Skip", "callback_data": f"dsk:{d['tg_expect_load']}"}]])
        else:
            with db.conn() as c:
                c.execute("UPDATE drivers SET tg_expect_amount = %s, tg_await = NULL, tg_expect_at = now() WHERE id = %s", (amt, d["id"]))
            send_text(chat_id, f"${amt:,.2f} - got it. Now send it here.")
    elif text:
        chat.save_in(d["id"], "text", text[:4000], tg_msg_id=msg.get("message_id"))
    elif msg.get("sticker"):
        chat.save_in(d["id"], "text", msg["sticker"].get("emoji") or "[sticker]", tg_msg_id=msg.get("message_id"))


def poll_once(offset: int | None, timeout: int = 25) -> int | None:
    """Gets new updates (waits up to `timeout` s) and handles them. -> next offset."""
    ups = call("getUpdates", http_timeout=timeout + 15, offset=offset, timeout=timeout,
               allowed_updates=["message", "edited_message", "callback_query"])
    for u in ups or []:
        offset = u["update_id"] + 1
        try:
            handle_update(u)
        except Exception:  # noqa: BLE001
            log.exception("Telegram update failed")
    return offset
