"""
v4.5.2 Text messages ("RC sent") through the office Android phone.

The phone runs the free app "SMS Gateway for Android" with Local Server on: our app sends
    POST http://<phone>:8080/message   (basic auth)   {"textMessage": {"text": ...}, "phoneNumbers": ["+1..."]}
and the phone sends the text from its own number. Everything stays on the local network.

When (Settings -> Connections -> Text messages): every time right after the RC goes out, only if he hasn't pressed
"Got it" within 15 minutes (the messenger service checks), or off. TEST copy: every text goes to SMS_TEST_TO only.
"""
import logging

import httpx

from . import auth, config, db, telegram

log = logging.getLogger("sms")
WAIT_MINUTES = 15


class SmsError(Exception):
    pass


def enabled() -> bool:
    return bool(config.SMS_URL and config.SMS_USER and config.SMS_PASSWORD)


def when() -> str:
    w = (config.SMS_WHEN or "every").lower()
    return w if w in ("every", "nogotit", "off") else "every"


def e164(phone) -> str | None:
    n = telegram.norm_phone(phone)
    if not n:
        return None
    return "+1" + n if len(n) == 10 else "+" + n


def text_for(load_bill: str, where: str, driver: str = "") -> str:
    t = config.SMS_TEXT or "RC for load {load} sent to your {where}."
    return t.replace("{load}", str(load_bill)).replace("{where}", where).replace("{driver}", (driver or "").split(" ")[0])[:600]


def _base() -> str:
    u = (config.SMS_URL or "").strip().rstrip("/")
    if u and "://" not in u:
        u = "http://" + u
    return u


def _status(ok: bool, info: str) -> None:
    from datetime import datetime
    with db.conn() as c:
        c.execute("""INSERT INTO settings (key, value) VALUES ('sms_status', %s)
                     ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""",
                  (f"{'ok' if ok else 'error'}|{datetime.now().astimezone().isoformat()}|{info[:200]}",))


def send(phone, text: str) -> tuple[str, str | None]:
    """-> (gateway message id, note). TEST copy: sent to SMS_TEST_TO instead."""
    try:
        out = _send(phone, text)
    except SmsError as e:
        if "reachable" in str(e) or "refused" in str(e) or "HTTP" in str(e):
            _status(False, str(e))
        raise
    _status(True, "last text sent")
    return out


def _send(phone, text: str) -> tuple[str, str | None]:
    if not enabled():
        raise SmsError("Text messages aren't set up (Settings → Connections → Text messages).")
    to, note = e164(phone), None
    if config.TEST_MODE:
        test_to = e164(config.SMS_TEST_TO)
        if not test_to:
            raise SmsError("TEST copy: set 'Test copy: every text goes to' first - nothing was sent.")
        note = f"TEST: sent to {config.SMS_TEST_TO} instead of {phone}"
        to = test_to
    if not to:
        raise SmsError("No phone number.")
    try:
        r = httpx.post(_base() + "/message", auth=(config.SMS_USER, config.SMS_PASSWORD), timeout=20,
                       json={"textMessage": {"text": text}, "phoneNumbers": [to]})
    except httpx.HTTPError as e:
        raise SmsError(f"phone not reachable ({e.__class__.__name__}) - is it on, on Wi-Fi, with Local Server Online?") from None
    if r.status_code == 401:
        raise SmsError("the phone refused the user / password (Settings → Connections → Text messages).")
    if r.status_code >= 300:
        raise SmsError(f"the phone answered HTTP {r.status_code}")
    try:
        body = r.json()
    except ValueError:
        body = {}
    return str(body.get("id") or ""), note


def state(msg_id: str) -> str | None:
    """Pending / Processed / Sent / Delivered / Failed (as the phone reports it)."""
    try:
        r = httpx.get(f"{_base()}/message/{msg_id}", auth=(config.SMS_USER, config.SMS_PASSWORD), timeout=10)
        if r.status_code == 200:
            return r.json().get("state")
    except (httpx.HTTPError, ValueError):
        pass
    return None


def _record(driver_id, load_id, kind, ok, detail, ext_id=None) -> int:
    with db.conn() as c:
        return c.execute("""INSERT INTO driver_messages (driver_id, load_id, channel, kind, ok, detail, ext_id, user_id)
                            VALUES (%s, %s, 'sms', %s, %s, %s, %s, %s) RETURNING id""",
                         (driver_id, load_id, kind, ok, detail, ext_id, auth.current_id())).fetchone()["id"]


def rc_sent(d: dict, load_id: int, bill: str, where: str) -> tuple[bool, str]:
    """After the load went out: text him now, or (setting) only if no Got it in 15 min. -> (ok, message for you)."""
    if not enabled():
        return False, "Text not sent: text messages aren't set up."
    if not (d.get("phone") or "").strip():
        return False, f"Text not sent: {d['name']} has no phone number."
    w = when()
    if w == "off":
        return True, ""
    body = text_for(bill, where, d.get("name"))
    if w == "nogotit":
        # the text waits in ext_id until the messenger sends it (or drops it after a Got it)
        _record(d["id"], load_id, "sms_wait", True, f"text if no Got it in {WAIT_MINUTES} min", body)
        return True, f"He gets a text if he doesn't press Got it in {WAIT_MINUTES} min."
    try:
        mid, note = send(d["phone"], body)
        _record(d["id"], load_id, "sms", True, note or "sent to the phone", mid)
        return True, f"Texted {d['name']} \"RC sent\"."
    except SmsError as e:
        _record(d["id"], load_id, "sms", False, str(e)[:300])
        return False, f"Text not sent: {e}"


def due() -> int:
    """Messenger: 'only if no Got it' texts whose 15 minutes are up. -> how many were handled."""
    if not enabled():
        return 0
    with db.conn() as c:
        rows = c.execute(f"""SELECT m.*, d.phone, d.name FROM driver_messages m JOIN drivers d ON d.id = m.driver_id
                              WHERE m.channel = 'sms' AND m.kind = 'sms_wait'
                                AND m.sent_at < now() - interval '{WAIT_MINUTES} minutes' ORDER BY m.id LIMIT 20""").fetchall()
    n = 0
    for m in rows:
        with db.conn() as c:
            acked = c.execute("""SELECT 1 FROM driver_messages WHERE load_id = %s AND kind IN ('load', 'resend')
                                    AND acked_at IS NOT NULL AND sent_at >= %s - interval '1 minute' LIMIT 1""",
                              (m["load_id"], m["sent_at"])).fetchone()
        if acked:
            with db.conn() as c:
                c.execute("UPDATE driver_messages SET kind = 'sms_skip', detail = 'not needed - he pressed Got it' WHERE id = %s",
                          (m["id"],))
            n += 1
            continue
        try:
            mid, note = send(m["phone"], m["ext_id"] or "")
            with db.conn() as c:
                c.execute("""UPDATE driver_messages SET kind = 'sms', sent_at = now(), ok = TRUE, detail = %s, ext_id = %s
                              WHERE id = %s""", (note or "no Got it in 15 min - sent to the phone", mid, m["id"]))
        except SmsError as e:
            with db.conn() as c:
                c.execute("UPDATE driver_messages SET kind = 'sms', ok = FALSE, detail = %s WHERE id = %s",
                          (str(e)[:300], m["id"]))
        n += 1
    return n


def refresh_states() -> None:
    """Messenger: updates 'sent to the phone' -> Sent / Delivered / Failed for texts of the last 2 hours."""
    if not enabled():
        return
    with db.conn() as c:
        rows = c.execute("""SELECT id, ext_id, detail FROM driver_messages
                             WHERE channel = 'sms' AND kind = 'sms' AND ok AND ext_id <> ''
                               AND sent_at > now() - interval '2 hours' AND COALESCE(detail, '') NOT LIKE '%%✓%%'
                               AND COALESCE(detail, '') NOT LIKE 'TEST:%%' LIMIT 20""").fetchall()
    for m in rows:
        st = state(m["ext_id"])
        if not st:
            continue
        with db.conn() as c:
            if st == "Failed":
                c.execute("UPDATE driver_messages SET ok = FALSE, detail = 'the phone could not send it' WHERE id = %s", (m["id"],))
            elif st == "Delivered":
                c.execute("UPDATE driver_messages SET detail = 'delivered ✓' WHERE id = %s", (m["id"],))
            elif st == "Sent":
                c.execute("UPDATE driver_messages SET detail = 'sent by the phone' WHERE id = %s", (m["id"],))
