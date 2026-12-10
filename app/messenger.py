"""
v4.4.0 messenger service (its own container): talks to the Telegram bot and checks the email inbox for BOLs.

    python -m app.messenger

Telegram: long polling (the app asks Telegram for new messages), so nothing is opened to the internet.
Email: checks the inbox every MAIL_CHECK_SECONDS (read-only).
With neither set up it just waits, so it's safe to run everywhere.
v4.5.2: also copies accepted BOLs to the BOL Drive account (adds only) and sends the "RC sent" texts that wait for
a Got it, through the office Android phone.
"""
import logging
import signal
import time
from datetime import datetime

from . import bol_drive, config, db, mailer, sms, telegram

log = logging.getLogger("messenger")
_stop = False


def _set(key: str, value: str) -> None:
    with db.conn() as c:
        c.execute("""INSERT INTO settings (key, value) VALUES (%s, %s)
                     ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""", (key, value))


def _get(key: str) -> str | None:
    with db.conn() as c:
        row = c.execute("SELECT value FROM settings WHERE key = %s", (key,)).fetchone()
    return row["value"] if row else None


def _now() -> str:
    return datetime.now().astimezone().isoformat()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)      # its log lines would show the bot token
    signal.signal(signal.SIGTERM, lambda *_: globals().__setitem__("_stop", True))
    db.init_schema()
    if config.TEST_MODE:
        log.info("TEST_MODE is on: emails go to %s, Telegram only to drivers linked in this copy",
                 config.TEST_EMAIL_TO or "(TEST_EMAIL_TO not set - emails won't be sent)")
    tg_token, mail_key = None, None      # what we're running with: a change in Settings is picked up here
    offset = int(_get("tg_offset") or 0) or None
    next_mail, next_side, delay = 0.0, 0.0, 1
    while not _stop:
        _set("messenger_heartbeat", _now())
        if time.time() >= next_side:          # every ~30 s: BOL copies in Drive, waiting texts
            next_side = time.time() + 30
            _side_jobs()
        tg_on, mail_on = telegram.enabled(), mailer.enabled()
        if config.TELEGRAM_BOT_TOKEN != tg_token:
            if tg_token is not None:
                log.info("Telegram bot token changed")
                offset = None
            tg_token = config.TELEGRAM_BOT_TOKEN
            if tg_on:
                try:
                    telegram.call("deleteWebhook", http_timeout=15)       # polling doesn't work while a webhook is set
                    name = telegram.bot_username(refresh=True)
                    log.info("Telegram bot: @%s", name)
                    _set("tg_status", f"ok|{_now()}|@{name}")
                except telegram.TgError as e:
                    log.warning("Telegram: %s", e)
                    _set("tg_status", f"error|{_now()}|{e}")
            else:
                log.info("Telegram: off (set the bot token in Settings or .env to turn on)")
        mk = (config.MAIL_USER, config.MAIL_PASSWORD, config.IMAP_HOST, config.MAIL_FROM)
        if mk != mail_key:
            mail_key, next_mail = mk, 0.0
            log.info("Email: %s", f"{config.MAIL_FROM} via {config.IMAP_HOST}" if mail_on else "off (set the mailbox in Settings or .env)")
        if mail_on and time.time() >= next_mail:
            next_mail = time.time() + max(20, config.MAIL_CHECK_SECONDS)
            try:
                n = mailer.check_inbox()
                _set("mail_status", f"ok|{_now()}|{n}")
            except mailer.MailError as e:
                log.warning("Email: %s", e)
                _set("mail_status", f"error|{_now()}|{e}")
            except Exception as e:  # noqa: BLE001
                log.exception("Email check failed")
                _set("mail_status", f"error|{_now()}|{e.__class__.__name__}")
        if tg_on:
            try:
                new = telegram.poll_once(offset, timeout=20)
                if new != offset:
                    offset = new
                    _set("tg_offset", str(offset))
                _set("tg_status", f"ok|{_now()}|@{telegram.bot_username() or ''}")
                delay = 1
            except telegram.TgError as e:
                log.warning("Telegram: %s (retrying in %ss)", e, delay)
                _set("tg_status", f"error|{_now()}|{e}")
                time.sleep(delay)
                delay = min(delay * 2, 120)
            except Exception:  # noqa: BLE001
                log.exception("Telegram polling failed")
                time.sleep(5)
        else:
            for _ in range(10):
                if _stop:
                    break
                time.sleep(3)


def _side_jobs() -> None:
    try:
        n = bol_drive.copy_pending()
        if n:
            log.info("BOL Drive: %s BOL(s) copied", n)
    except Exception:  # noqa: BLE001
        log.exception("BOL Drive copy failed")
    try:
        if sms.enabled():
            sms.due()
            sms.refresh_states()
    except Exception:  # noqa: BLE001
        log.exception("SMS check failed")


if __name__ == "__main__":
    main()
