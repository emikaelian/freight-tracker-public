"""
v4.4.0 email: send loads to drivers and read the BOLs they email back - through a normal mailbox
(Gmail / Google Workspace with an app password: SMTP to send, IMAP to read).

Reading never changes the mailbox: it opens INBOX read-only and remembers the last message it looked at.
It only takes mail FROM a driver's email address (Drivers page) that has a PDF or photo attached, and - when
MAIL_FROM is an alias like bol@ - only mail sent TO that alias.
"""
import email
import email.policy
import imaplib
import logging
import re
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr, getaddresses, make_msgid, parseaddr

from . import bols, config, db

log = logging.getLogger("mail")
TAG = re.compile(r"\[FT-(\d+)\]")
MIN_IMAGE = 25 * 1024          # smaller pictures are logos / signatures, not BOL pages


class MailError(Exception):
    pass


def enabled() -> bool:
    return bool(config.MAIL_USER and config.MAIL_PASSWORD)


def _setting(key: str, value: str | None = None) -> str | None:
    with db.conn() as c:
        if value is None:
            row = c.execute("SELECT value FROM settings WHERE key = %s", (key,)).fetchone()
            return row["value"] if row else None
        c.execute("""INSERT INTO settings (key, value) VALUES (%s, %s)
                     ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""", (key, value))
        return value


# --------------------------------------------------------------------------- sending

def send(to: str, subject: str, body: str, attachments: list[tuple[bytes, str, str]] | None = None,
         in_reply_to: str | None = None, html: str | None = None, cc: str | None = None, bcc: str | None = None) -> tuple[str, str]:
    """Sends one email. TEST_MODE sends it to TEST_EMAIL_TO instead. -> (Message-ID, note)."""
    if not enabled():
        raise MailError("Email is not set up (MAIL_USER and MAIL_PASSWORD in .env)")
    note = ""
    real_to = to
    if config.TEST_MODE:
        if not config.TEST_EMAIL_TO:
            raise MailError("TEST_MODE is on: set TEST_EMAIL_TO in .env (where test emails go)")
        to = config.TEST_EMAIL_TO
        extra = ", ".join(x for x in (f"Cc {cc}" if addresses(cc) else "", f"Bcc {bcc}" if addresses(bcc) else "") if x)
        subject = f"[TEST for {real_to}{' · ' + extra if extra else ''}] {subject}"
        note = f"TEST: sent to {to} instead of {real_to}" + (f" ({extra})" if extra else "")
        cc = bcc = None                                # v4.6.8: nothing reaches anyone else in TEST_MODE
    # v4.6.4: a driver can have several addresses ("a@x.com, b@y.com") - all of them get it
    tos = addresses(to)
    if not tos:
        raise MailError("No email address")
    m = EmailMessage()
    m["From"] = formataddr((config.MAIL_FROM_NAME, config.MAIL_FROM))
    m["To"] = ", ".join(tos)
    # v4.6.1: a copy of every email to another address (e.g. the office) - Bcc by default, so drivers don't see it
    copies = [a.strip() for a in (config.MAIL_COPY_TO or "").replace(";", ",").split(",") if "@" in a]
    ccs, bccs = addresses(cc), addresses(bcc)       # v4.6.8: Cc / Bcc of this email (shipper list)
    shown_cc = ccs + (copies if (config.MAIL_COPY_MODE or "bcc").lower() == "cc" else [])
    if shown_cc:
        m["Cc"] = ", ".join(shown_cc)               # Bcc addresses never go in a header
    copies = list(dict.fromkeys(copies + ccs + bccs))
    m["Reply-To"] = config.MAIL_FROM
    m["Subject"] = subject
    domain = config.MAIL_FROM.split("@")[-1] if "@" in config.MAIL_FROM else None
    mid = make_msgid(domain=domain)
    m["Message-ID"] = mid
    if in_reply_to:
        m["In-Reply-To"] = in_reply_to
        m["References"] = in_reply_to
    m.set_content(body)
    if html:
        m.add_alternative(html, subtype="html")      # mail apps show this one; the plain text stays for the others
    for data, name, mime in attachments or []:
        main, _, sub = (mime or "application/pdf").partition("/")
        m.add_attachment(data, maintype=main, subtype=sub or "octet-stream", filename=name)
    try:
        with smtplib.SMTP(config.SMTP_HOST, config.SMTP_PORT, timeout=30) as s:
            s.starttls(context=ssl.create_default_context())
            s.login(config.MAIL_USER, config.MAIL_PASSWORD)
            s.send_message(m, to_addrs=tos + copies)
    except smtplib.SMTPAuthenticationError:
        raise MailError("The mail server refused the login - check MAIL_USER and the app password") from None
    except (smtplib.SMTPException, OSError) as e:
        raise MailError(f"Sending failed: {e.__class__.__name__}: {str(e)[:150]}") from None
    return mid, note


# --------------------------------------------------------------------------- reading

def _addrs(msg, *headers) -> list[str]:
    vals = []
    for h in headers:
        vals += msg.get_all(h, [])
    return [a.lower() for _, a in getaddresses(vals) if a]


def _attachments(msg) -> list[tuple[bytes, str, str]]:
    out = []
    for part in msg.walk():
        if part.is_multipart():
            continue
        mime = (part.get_content_type() or "").lower()
        name = part.get_filename() or ""
        if not (mime == "application/pdf" or mime.startswith("image/") or name.lower().endswith((".pdf", ".jpg", ".jpeg", ".png", ".heic"))):
            continue
        data = part.get_payload(decode=True) or b""
        if not data:
            continue
        if mime.startswith("image/") and len(data) < MIN_IMAGE:
            continue
        if bols.kind_of(data, name, mime):
            out.append((data, name or "page", mime))
    return out


def _text(msg) -> str:
    parts = []
    for part in msg.walk():
        if part.get_content_type() == "text/plain" and not part.get_filename():
            try:
                parts.append(part.get_content())
            except Exception:  # noqa: BLE001
                pass
    return "\n".join(parts)[:5000]


def addresses(s: str | None) -> list[str]:
    """'a@x.com, B@y.com; c@z.com' -> ['a@x.com', 'B@y.com', 'c@z.com'] (commas, semicolons or spaces)."""
    return [a for a in re.split(r"[,;\s]+", s or "") if "@" in a]


def _driver_by_email(addr: str) -> dict | None:
    """The driver with this address among his emails (he can have several, separated by commas)."""
    with db.conn() as c:
        return c.execute("""SELECT * FROM drivers
                             WHERE %s = ANY(regexp_split_to_array(lower(trim(COALESCE(email, ''))), '[,;[:space:]]+'))
                             ORDER BY active DESC, id LIMIT 1""", (addr.lower(),)).fetchone()


def _find_load(d: dict, subject: str, body: str, refs: list[str]) -> int | None:
    m = TAG.search(subject or "")
    with db.conn() as c:
        if m:
            row = c.execute("SELECT id FROM loads WHERE id = %s AND driver_id = %s", (int(m.group(1)), d["id"])).fetchone()
            if row:
                return row["id"]
        if refs:
            row = c.execute("""SELECT load_id FROM driver_messages WHERE ext_id = ANY(%s) AND driver_id = %s
                                 AND load_id IS NOT NULL ORDER BY sent_at DESC LIMIT 1""", (refs, d["id"])).fetchone()
            if row:
                return row["load_id"]
    cands = bols.candidates(d["id"], limit=10)
    hay = f"{subject}\n{body}"
    hits = [r["id"] for r in cands if r["bill_number"] and re.search(r"(?<![\w])" + re.escape(r["bill_number"]) + r"(?![\w])", hay)]
    if len(hits) == 1:
        return hits[0]
    return cands[0]["id"] if len(cands) == 1 else None


def handle_message(raw: bytes) -> int | None:
    """One email -> a BOL waiting for review, or None if it isn't a BOL from a driver. -> BOL id."""
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    sender = parseaddr(msg.get("From", ""))[1].lower()
    if not sender or sender == (config.MAIL_FROM or "").lower() or sender == (config.MAIL_USER or "").lower():
        return None
    alias = (config.MAIL_FROM or "").lower()
    if alias and alias != (config.MAIL_USER or "").lower():
        if alias not in _addrs(msg, "To", "Cc", "Delivered-To", "X-Original-To"):
            return None          # mail to your normal address - not ours to read
    d = _driver_by_email(sender)
    if not d:
        if _attachments(msg):
            _setting("mail_stranger_last", sender)
            log.info("Email with attachments from %s ignored: not a driver's email", sender)
        return None
    files = _attachments(msg)
    if not files:
        return None
    subject = str(msg.get("Subject", ""))
    refs = [x.strip() for x in (str(msg.get("In-Reply-To", "")) + " " + str(msg.get("References", ""))).split() if x.strip()]
    load_id = _find_load(d, subject, _text(msg), refs)
    try:
        bid = bols.create(load_id=load_id, stop_id=None, driver_id=d["id"], source="email", status="review",
                          sender=sender, reply_to=str(msg.get("Message-ID", "")).strip() or None, files=files)
    except bols.BolError as e:
        log.warning("Email BOL from %s not saved: %s", sender, e)
        return None
    if subject:
        with db.conn() as c:
            c.execute("UPDATE bols SET note = %s WHERE id = %s", (f'"{subject[:120]}"', bid))
    log.info("Email: BOL #%s from %s (%s)", bid, d["name"], f"load #{load_id}" if load_id else "load not known")
    return bid


def check_inbox() -> int:
    """New messages since the last check -> BOLs. The first run only remembers where the mailbox is now."""
    if not enabled():
        return 0
    found = 0
    try:
        im = imaplib.IMAP4_SSL(config.IMAP_HOST, timeout=60)
    except (OSError, imaplib.IMAP4.error) as e:
        raise MailError(f"Can't reach {config.IMAP_HOST}: {e.__class__.__name__}") from None
    try:
        try:
            im.login(config.MAIL_USER, config.MAIL_PASSWORD)
        except imaplib.IMAP4.error:
            raise MailError("The mail server refused the login - check MAIL_USER and the app password") from None
        typ, _ = im.select("INBOX", readonly=True)
        if typ != "OK":
            raise MailError("Can't open INBOX")
        uv = (im.untagged_responses.get("UIDVALIDITY") or [b"0"])[0]
        uv = uv.decode() if isinstance(uv, bytes) else str(uv)
        state = _setting("mail_state") or ""
        last_uv, _, last_uid = state.partition(":")
        typ, data = im.uid("search", None, "ALL")
        uids = [int(x) for x in (data[0] or b"").split()] if typ == "OK" else []
        top = max(uids) if uids else 0
        if last_uv != uv or not last_uid:
            _setting("mail_state", f"{uv}:{top}")
            log.info("Email: watching %s from now on", config.MAIL_FROM)
            return 0
        new = [u for u in uids if u > int(last_uid)][:50]
        for u in new:
            typ, msgdata = im.uid("fetch", str(u), "(BODY.PEEK[])")
            raw = next((x[1] for x in msgdata or [] if isinstance(x, tuple)), None)
            if typ == "OK" and raw:
                try:
                    if handle_message(raw):
                        found += 1
                except Exception:  # noqa: BLE001
                    log.exception("Email %s could not be read", u)
            _setting("mail_state", f"{uv}:{u}")
    finally:
        try:
            im.logout()
        except Exception:  # noqa: BLE001
            pass
    return found
