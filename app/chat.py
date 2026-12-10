"""
v4.6.0 Chat with drivers through the Telegram bot.

The driver writes to the same bot that sends him his loads; his text, voice messages, photos, files and location
are saved here (table chat_messages, files under CHAT_DIR) and show up live in the app (Messages page, the chat box
on the load page, a pop-up on any page). Dispatch answers from the app and the bot delivers it to his Telegram.

A PDF or photo he sends still becomes a BOL (BOLs to review) - the chat shows it, and a "Not a BOL" button under the
bot's answer moves it into the chat instead. Telegram doesn't tell a bot when a message was read: the app shows
"Delivered" once Telegram took it.
"""
import logging
import mimetypes
import re
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import auth, config, db, telegram
from .telegram import esc

log = logging.getLogger("chat")

URGENT_DEFAULT = "accident, crash, breakdown, broke down, police, flat, blowout, injured, hurt, help, emergency, fire, stuck, towing"

# Quick questions: (key, button text in the app, text to the driver, answer buttons)
QUICK = [
    ("eta", "What's your ETA?", "What's your ETA?", ["On time", "~1 h late", "2+ h late", "📞 Call me"]),
    ("loaded", "Are you loaded?", "Are you loaded?", ["Yes, loaded", "Not yet", "📞 Call me"]),
    ("call", "Call me when you can", "Please call me when you can 📞", []),
    ("bol", "Send the BOL please", "Please send the BOL (PDF scan) for this load 📄", []),
]
QUICK_BY_KEY = {q[0]: q for q in QUICK}


class ChatError(Exception):
    pass


# --------------------------------------------------------------------------- settings

def _setting(key: str, default: str = "") -> str:
    with db.conn() as c:
        row = c.execute("SELECT value FROM settings WHERE key = %s", (key,)).fetchone()
    return row["value"] if row and row["value"] is not None else default


def sender_name() -> str:
    return _setting("chat_name", "Dispatch") or "Dispatch"


def unanswered_minutes() -> int:
    try:
        return max(1, int(_setting("chat_unanswered_min", "10")))
    except ValueError:
        return 10


def urgent_words() -> list[str]:
    return [w.strip().lower() for w in _setting("chat_urgent_words", URGENT_DEFAULT).split(",") if w.strip()]


def is_urgent(text: str | None) -> bool:
    t = (text or "").lower()
    return any(re.search(r"\b" + re.escape(w) + r"\b", t) for w in urgent_words())


def folder(msg_id: int) -> Path:
    p = Path(config.CHAT_DIR) / str(msg_id)
    p.mkdir(parents=True, exist_ok=True)
    return p


def file_path(m: dict) -> Path | None:
    if not m.get("file_name"):
        return None
    p = Path(config.CHAT_DIR) / str(m["id"]) / m["file_name"]
    return p if p.exists() else None


# --------------------------------------------------------------------------- saving

def _current_load(driver_id: int) -> int | None:
    """The load he's on (loaded), else his next booked one - so a message can be shown on that load's page."""
    with db.conn() as c:
        r = c.execute("""SELECT id FROM loads WHERE driver_id = %s AND loaded_at IS NOT NULL AND delivered_at IS NULL
                          ORDER BY loaded_at DESC LIMIT 1""", (driver_id,)).fetchone()
        if not r:
            r = c.execute("""SELECT id FROM loads WHERE driver_id = %s AND loaded_at IS NULL AND delivered_at IS NULL
                                AND pickup_date >= CURRENT_DATE - 3 ORDER BY pickup_date, id LIMIT 1""", (driver_id,)).fetchone()
    return r["id"] if r else None


def save_in(driver_id: int, kind: str, body: str | None = None, *, data: bytes | None = None, file_name: str | None = None,
            mime: str | None = None, duration: int | None = None, lat: float | None = None, lon: float | None = None,
            tg_msg_id: int | None = None, bol_id: int | None = None, load_id: int | None = None) -> int:
    with db.conn() as c:
        mid = c.execute("""INSERT INTO chat_messages (driver_id, load_id, direction, kind, body, mime, size_bytes, duration_s,
                                                      lat, lon, tg_msg_id, urgent, bol_id)
                           VALUES (%s, %s, 'in', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
                        (driver_id, load_id or _current_load(driver_id), kind, body, mime, len(data) if data else None, duration,
                         lat, lon, tg_msg_id, is_urgent(body), bol_id)).fetchone()["id"]
    if data:
        name = re.sub(r"[^\w.\- ]", "_", file_name or f"file{mimetypes.guess_extension(mime or '') or ''}")[:120] or "file"
        (folder(mid) / name).write_bytes(data)
        with db.conn() as c:
            c.execute("UPDATE chat_messages SET file_name = %s WHERE id = %s", (name, mid))
    return mid


def _record_out(driver_id: int, load_id: int | None, kind: str, body: str | None, ok: bool, error: str | None,
                tg_msg_id: int | None = None, broadcast: bool = False, file_name: str | None = None,
                mime: str | None = None, size: int | None = None) -> int:
    with db.conn() as c:
        return c.execute("""INSERT INTO chat_messages (driver_id, load_id, direction, kind, body, ok, error, tg_msg_id,
                                                       broadcast, sent_by, read_at, file_name, mime, size_bytes, user_id)
                            VALUES (%s, %s, 'out', %s, %s, %s, %s, %s, %s, %s, now(), %s, %s, %s, %s) RETURNING id""",
                         (driver_id, load_id, kind, body, ok, error, tg_msg_id, broadcast,
                          auth.current_name() or config.ADMIN_USER, file_name, mime, size, auth.current_id())).fetchone()["id"]


# --------------------------------------------------------------------------- sending

def _driver(driver_id: int) -> dict:
    with db.conn() as c:
        d = c.execute("SELECT * FROM drivers WHERE id = %s", (driver_id,)).fetchone()
    if not d:
        raise ChatError("Driver not found.")
    return d


def can_chat(d: dict) -> str | None:
    """None when he can get messages, else why not."""
    if not telegram.enabled():
        return "The Telegram bot isn't set up (Settings → Connections)."
    if not d.get("tg_chat_id"):
        return f"{d['name']} isn't connected to the bot yet."
    if not telegram.may_message(d):
        return "TEST copy: he's connected to the real bot, not this test copy."
    return None


def send(driver_id: int, text: str, *, load_id: int | None = None, quick: str | None = None,
         file: tuple[bytes, str, str] | None = None, broadcast: bool = False) -> int:
    """Sends a message to the driver's Telegram. -> chat message id (saved even when it failed, with the error)."""
    d = _driver(driver_id)
    q = QUICK_BY_KEY.get(quick or "")
    text = (text or "").strip()
    if q and not text:
        text = q[2]
    if not text and not file:
        raise ChatError("Type a message.")
    if len(text) > 3500:
        raise ChatError("That's too long for one message (3,500 characters max).")
    why = can_chat(d)
    bill = None
    if load_id:
        with db.conn() as c:
            r = c.execute("SELECT bill_number FROM loads WHERE id = %s", (load_id,)).fetchone()
        bill = (r["bill_number"] if r else None) or f"#{load_id}"
    shown = (f"Load {bill}: " if bill and not text.lower().startswith("load ") else "") + text
    kind = "file" if file else ("question" if q and q[3] else "text")
    if why:
        _record_out(d["id"], load_id, kind, shown, False, why, broadcast=broadcast)
        raise ChatError(why)
    html = f"💬 <b>{esc(sender_name())}:</b> {esc(shown)}" if shown else f"💬 <b>{esc(sender_name())}</b>"
    mid = None
    try:
        if file:
            data, name, mime = file
            safe = re.sub(r"[^\w.\- ]", "_", name)[:120] or "file"
            mid = _record_out(d["id"], load_id, "file", shown, True, None, broadcast=broadcast, file_name=safe, mime=mime, size=len(data))
            (folder(mid) / safe).write_bytes(data)
            r = telegram.call("sendDocument", files={"document": (name, data, mime or "application/octet-stream")}, http_timeout=90,
                              chat_id=str(d["tg_chat_id"]), caption=html[:1000], parse_mode="HTML")
        else:
            mid = _record_out(d["id"], load_id, kind, shown, True, None, broadcast=broadcast)
            buttons = None
            if q and q[3]:
                with db.conn() as c:
                    c.execute("UPDATE chat_messages SET quick = %s WHERE id = %s", (q[0], mid))
                row = [{"text": a, "callback_data": f"ans:{mid}:{i}"} for i, a in enumerate(q[3])]
                buttons = [row[:2], row[2:]] if len(row) > 2 else [row]
            elif q and q[0] == "bol" and load_id:
                buttons = [[{"text": "📄 Send BOL", "callback_data": f"bol:{load_id}"}]]
            r = telegram.send_text(d["tg_chat_id"], html, buttons)
        with db.conn() as c:
            c.execute("UPDATE chat_messages SET tg_msg_id = %s WHERE id = %s", ((r or {}).get("message_id"), mid))
        return mid
    except telegram.TgError as e:
        with db.conn() as c:
            c.execute("UPDATE chat_messages SET ok = FALSE, error = %s WHERE id = %s", (str(e)[:300], mid))
        raise ChatError(f"Telegram: {e}") from None


def broadcast(driver_ids: list[int], text: str) -> tuple[int, list[str]]:
    """Same message to several drivers. -> (sent, problems)."""
    ok, problems = 0, []
    for did in dict.fromkeys(driver_ids):
        try:
            send(did, text, broadcast=True)
            ok += 1
        except ChatError as e:
            problems.append(f"{_driver(did)['name']}: {e}")
    return ok, problems


def answer(msg_id: int, idx: int, d: dict) -> str | None:
    """He tapped an answer button under a quick question. -> the answer text (saved as his message)."""
    with db.conn() as c:
        m = c.execute("SELECT * FROM chat_messages WHERE id = %s AND driver_id = %s AND direction = 'out'", (msg_id, d["id"])).fetchone()
    q = QUICK_BY_KEY.get((m or {}).get("quick") or "")
    if not m or not q or not (0 <= idx < len(q[3])):
        return None
    txt = q[3][idx]
    save_in(d["id"], "answer", f"{q[1]} → {txt}", load_id=m["load_id"])
    return txt


# --------------------------------------------------------------------------- reading

def mark_read(driver_id: int) -> None:
    with db.conn() as c:
        c.execute("UPDATE chat_messages SET read_at = now() WHERE driver_id = %s AND direction = 'in' AND read_at IS NULL",
                  (driver_id,))


def conversations(q: str | None = None, limit: int = 80) -> list[dict]:
    """Drivers with a chat (newest first), then linked drivers without one yet."""
    like = f"%{q.strip()}%" if q and q.strip() else None
    with db.conn() as c:
        rows = c.execute("""
            SELECT d.id, d.name, d.active, d.tg_chat_id, d.tg_username,
                   m.at, m.body, m.kind, m.direction, m.urgent,
                   (SELECT count(*) FROM chat_messages u WHERE u.driver_id = d.id AND u.direction = 'in' AND u.read_at IS NULL) AS unread,
                   (SELECT l.bill_number FROM loads l WHERE l.driver_id = d.id AND l.delivered_at IS NULL
                     ORDER BY (l.loaded_at IS NULL), l.pickup_date LIMIT 1) AS bill
              FROM drivers d
              LEFT JOIN LATERAL (SELECT * FROM chat_messages x WHERE x.driver_id = d.id ORDER BY x.id DESC LIMIT 1) m ON TRUE
             WHERE (m.id IS NOT NULL OR (d.tg_chat_id IS NOT NULL AND d.active))
               AND (%(like)s::text IS NULL OR d.name ILIKE %(like)s
                    OR EXISTS (SELECT 1 FROM chat_messages s WHERE s.driver_id = d.id AND s.body ILIKE %(like)s))
             ORDER BY m.at DESC NULLS LAST, d.name LIMIT %(n)s""", {"like": like, "n": limit}).fetchall()
    for r in rows:
        r["preview"] = preview(r)
    return rows


def preview(m: dict) -> str:
    if not m.get("kind"):
        return "No messages yet"
    p = {"voice": "🎤 Voice message", "photo": "📷 Photo", "file": "📎 File", "location": "📍 Location",
         "bol": "📄 BOL"}.get(m["kind"])
    txt = m.get("body") or ""
    if m["kind"] in ("photo", "file", "bol") and txt:
        p = f"{p} · {txt}"
    out = p or txt
    return ("You: " if m.get("direction") == "out" else "") + (out or "")


def messages(driver_id: int, after: int = 0, limit: int = 200, load_id: int | None = None) -> list[dict]:
    with db.conn() as c:
        rows = c.execute(f"""SELECT m.*, l.bill_number FROM chat_messages m LEFT JOIN loads l ON l.id = m.load_id
                              WHERE m.driver_id = %s AND m.id > %s {"AND (m.load_id = %s OR m.load_id IS NULL)" if load_id else ""}
                              ORDER BY m.id DESC LIMIT %s""",
                         (driver_id, after, load_id, limit) if load_id else (driver_id, after, limit)).fetchall()
    return list(reversed(rows))


def unread() -> dict:
    """For the live count / pop-up: unread messages from drivers."""
    if not telegram.enabled():
        return {"n": 0, "last": 0, "unanswered": 0}
    mins = unanswered_minutes()
    with db.conn() as c:
        n = c.execute("SELECT count(*) AS n FROM chat_messages WHERE direction = 'in' AND read_at IS NULL").fetchone()["n"]
        last = c.execute("""SELECT m.id, m.driver_id, m.kind, m.body, m.urgent, m.duration_s, d.name, l.bill_number
                              FROM chat_messages m JOIN drivers d ON d.id = m.driver_id LEFT JOIN loads l ON l.id = m.load_id
                             WHERE m.direction = 'in' ORDER BY m.id DESC LIMIT 1""").fetchone()
        late = c.execute("""SELECT count(DISTINCT driver_id) AS n FROM chat_messages m
                             WHERE direction = 'in' AND read_at IS NULL AND at < now() - make_interval(mins => %s)
                               AND NOT EXISTS (SELECT 1 FROM chat_messages o WHERE o.driver_id = m.driver_id
                                                  AND o.direction = 'out' AND o.id > m.id)""", (mins,)).fetchone()["n"]
    out = {"n": n, "last": last["id"] if last else 0, "unanswered": late}
    if last:
        out.update(driver_id=last["driver_id"], name=last["name"], urgent=bool(last["urgent"]),
                   load=last["bill_number"], text=preview(dict(last, direction="in")))
    return out


def unanswered_count() -> int:
    try:
        return unread()["unanswered"]
    except Exception:  # noqa: BLE001
        return 0


def remove_files(msg_id: int) -> None:
    shutil.rmtree(Path(config.CHAT_DIR) / str(msg_id), ignore_errors=True)


def maps_link(lat, lon) -> str | None:
    return f"https://www.google.com/maps/search/?api=1&query={lat:.5f},{lon:.5f}" if lat is not None and lon is not None else None


def location_age(d: dict) -> str | None:
    if not d.get("tg_loc_at"):
        return None
    mins = int((datetime.now(timezone.utc) - d["tg_loc_at"]).total_seconds() // 60)
    live = d.get("tg_loc_live_until") and d["tg_loc_live_until"] > datetime.now(timezone.utc)
    when = "just now" if mins < 1 else (f"{mins} min ago" if mins < 90 else f"{mins // 60} h ago" if mins < 48 * 60 else d["tg_loc_at"].strftime("%m/%d"))
    return ("live location · " if live else "location · ") + when


def save_location(d: dict, lat: float, lon: float, live_period: int | None, tg_msg_id: int | None, edited: bool) -> None:
    with db.conn() as c:
        c.execute("""UPDATE drivers SET tg_lat = %s, tg_lon = %s, tg_loc_at = now(),
                            tg_loc_live_until = CASE WHEN %s::int IS NOT NULL THEN now() + make_interval(secs => %s)
                                                     ELSE tg_loc_live_until END WHERE id = %s""",
                  (lat, lon, live_period, live_period or 0, d["id"]))
        if edited:          # live location moving: update the same chat line, no new message
            c.execute("""UPDATE chat_messages SET lat = %s, lon = %s WHERE id = (
                             SELECT max(id) FROM chat_messages WHERE driver_id = %s AND kind = 'location' AND tg_msg_id = %s)""",
                      (lat, lon, d["id"], tg_msg_id))
            return
    save_in(d["id"], "location", "Live location" if live_period else "Location", lat=lat, lon=lon, tg_msg_id=tg_msg_id)
