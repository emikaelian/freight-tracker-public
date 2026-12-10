"""All settings come from environment variables (see .env.example)."""
import os


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


DATABASE_URL = os.environ.get("DATABASE_URL", "postgresql://freight:freight@localhost:5432/freight")

# Gemini

# Google Drive (service account JSON key file, mounted into the container)
GOOGLE_CREDENTIALS_FILE = os.environ.get("GOOGLE_CREDENTIALS_FILE", "/secrets/service-account.json")

# Collector behaviour
POLL_SECONDS = _int("POLL_SECONDS", 120)        # how often to check Drive
# Optional folder for rate cons whose driver isn't known yet. Needs Editor access (the app moves
# and renames the PDFs into the driver's folder when you assign them).
UNASSIGNED_FILES_LIMIT = _int("UNASSIGNED_FILES_LIMIT", 50)
FILES_PER_FOLDER = _int("FILES_PER_FOLDER", 10) # only the N newest PDFs per folder (0 = all)
WORKERS = _int("WORKERS", 4)                    # PDFs read in parallel
MAX_ATTEMPTS = _int("MAX_ATTEMPTS", 3)          # give up on a PDF after this many failures
MAX_PDF_MB = _int("MAX_PDF_MB", 18)

# Date sanity checks (loads outside these limits land in Needs Review)
MAX_TRANSIT_DAYS = _int("MAX_TRANSIT_DAYS", 14)
MAX_DAYS_BEFORE_UPLOAD = _int("MAX_DAYS_BEFORE_UPLOAD", 60)
MAX_DAYS_AFTER_UPLOAD = _int("MAX_DAYS_AFTER_UPLOAD", 30)

# Maps / route miles: MAPS_PROVIDER = google | ors (OpenRouteService) | empty = off
GOOGLE_MAPS_EMBED_KEY = os.environ.get("GOOGLE_MAPS_EMBED_KEY", "")  # browser side: Maps Embed API (restrict to your domain)
ROUTES_PER_CYCLE = _int("ROUTES_PER_CYCLE", 50)  # how many older loads get a route calculated per check

# Diesel price: set by hand on the Equipment page, or refreshed weekly from the
# U.S. EIA if EIA_API_KEY is set (free key: https://www.eia.gov/opendata/register.php).
# EIA_AREA: NUS = U.S. average, R40 = Rocky Mountain, R50 = West Coast, R20 = Midwest, R30 = Gulf, R10 = East Coast

# Business timezone: used for "today", the Mon–Sun week and displayed times.
# The server, containers and database all stay in UTC.
APP_TIMEZONE = os.environ.get("APP_TIMEZONE", "America/Denver")
# Live updates (pages refresh themselves when data changes). Needs HTTPS (HTTP/2) to work well with
# several tabs open: browsers allow only 6 connections per site over plain http.
LIVE_UPDATES = os.environ.get("LIVE_UPDATES", "false").strip().lower() in ("1", "true", "yes", "on")

# Web app
# v5.0: ADMIN_USER / ADMIN_PASSWORD are only used once - the first start makes them the first super admin
# (he signs in with them, gives his email and sets up 2FA). After that everyone signs in with their own email.
ADMIN_USER = os.environ.get("ADMIN_USER", "admin")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
SECRET_KEY = os.environ.get("SECRET_KEY", "")
SECURE_COOKIES = os.environ.get("SECURE_COOKIES", "false").lower() == "true"
# v5.0 Face ID (passkeys) are tied to this name, e.g. app.example.com. Empty = the name in the address bar.
PASSKEY_DOMAIN = os.environ.get("PASSKEY_DOMAIN", "").strip()

# v4.4 ELDs. Keys are entered in Settings → ELD and stored encrypted with APP_ENCRYPTION_KEY
# (generate once: python3 -c "import base64,os;print(base64.urlsafe_b64encode(os.urandom(32)).decode())").
# A token set here wins over the one saved in Settings.
APP_ENCRYPTION_KEY = os.environ.get("APP_ENCRYPTION_KEY", "").strip()
LOGITEX_TOKEN = os.environ.get("LOGITEX_TOKEN", "").strip()
LOGITEX_COMPANY_ID = os.environ.get("LOGITEX_COMPANY_ID", "").strip()
LOGITEX_ACCOUNT_ID = os.environ.get("LOGITEX_ACCOUNT_ID", "").strip()
SHARP_TOKEN = os.environ.get("SHARP_TOKEN", "").strip()

# v4.4.0 (test build): BOLs and sending loads to drivers.
# TEST_MODE=1: red TEST bar on every page; every email goes to TEST_EMAIL_TO instead of the driver, and Telegram
# only messages drivers who linked the (test) bot in this copy. Use it on the laptop copy.
TEST_MODE = os.environ.get("TEST_MODE", "").strip().lower() in ("1", "true", "yes", "on")
# BOL PDFs are kept on the server (a Docker volume), not in Google Drive. Back this folder up with the database.
BOL_DIR = os.environ.get("BOL_DIR", "/data/bols")
CHAT_DIR = os.environ.get("CHAT_DIR", os.path.join(os.path.dirname(BOL_DIR.rstrip("/")) or "/data", "chat"))  # v4.6: chat files
DOCS_DIR = os.environ.get("DOCS_DIR", os.path.join(os.path.dirname(BOL_DIR.rstrip("/")) or "/data", "driver-docs"))  # v4.8: driver documents
LOADDOCS_DIR = os.environ.get("LOADDOCS_DIR", os.path.join(os.path.dirname(BOL_DIR.rstrip("/")) or "/data", "load-docs"))  # v5.2: other documents of a load
RC_DIR = os.environ.get("RC_DIR", os.path.join(os.path.dirname(BOL_DIR.rstrip("/")) or "/data", "ratecons"))  # v5.1.1: rate cons attached by hand
MAX_UPLOAD_MB = _int("MAX_UPLOAD_MB", 25)
# Telegram bot (from @BotFather). Keep the token secret: whoever has it controls the bot.
# Email through a normal mailbox (Gmail / Google Workspace: an app password, not your real password).
MAIL_CHECK_SECONDS = _int("MAIL_CHECK_SECONDS", 60)
# Photos sent within this many minutes after the first one are pages of the same BOL.
BOL_PAGES_MINUTES = _int("BOL_PAGES_MINUTES", 10)


# --------------------------------------------------------------------------- v4.5.1: settings you can change in the app
# These can be set in .env (a value there wins) or in Settings -> Connections (saved in the database; keys and
# passwords encrypted with APP_ENCRYPTION_KEY, only the last 4 characters are ever shown). Read them as config.NAME:
# the value is looked up when it's used, so a change in the app works in every container within ~20 seconds.
APP_SETTINGS = {
    # name: (default, secret)
    "GEMINI_API_KEY": ("", True),
    "GEMINI_MODEL": ("gemini-3.5-flash-lite", False),
    "GEMINI_CHECK_MODEL": ("gemini-3.5-flash", False),   # v5.3.3: second look at dates/times that don't add up (empty = off)
    "UNASSIGNED_FOLDER_ID": ("", False),
    "BOL_WATCH_AUTO": ("1", False),        # v4.6.12: BOLs found in the Drive BOL folders are accepted right away (0 = To review)
    "BOL_WATCH_FOLDER_ID": ("", False),    # v4.6.4: main BOL folder in Drive (a folder per driver inside) - new BOLs there -> To review
    "MAPS_PROVIDER": ("", False),           # google | ors | empty = off
    "GOOGLE_MAPS_API_KEY": ("", True),      # server side: Routes API
    "ORS_API_KEY": ("", True),
    "EIA_API_KEY": ("", True),
    "EIA_AREA": ("R40", False),
    "TEST_EMAIL_TO": ("", False),
    "TELEGRAM_BOT_TOKEN": ("", True),
    "MAIL_USER": ("", False),               # the mailbox you sign in with
    "MAIL_PASSWORD": ("", True),            # Gmail / Workspace: an APP PASSWORD
    "MAIL_FROM": ("", False),               # optional alias, e.g. bol@yourcompany.com (empty = MAIL_USER)
    "MAIL_FROM_NAME": ("Dispatch", False),
    "SMTP_HOST": ("smtp.gmail.com", False),
    "SMTP_PORT": ("587", False),
    "IMAP_HOST": ("imap.gmail.com", False),
    "MAIL_COPY_TO": ("", False),            # v4.6.1: a copy of every email the app sends (comma-separated addresses)
    "MAIL_COPY_MODE": ("bcc", False),       # bcc (drivers don't see it) | cc
    # v4.5.2: BOL copies in the BOL Google account's Drive (a "Desktop app" OAuth client in Google Cloud)
    "BOL_OAUTH_CLIENT_ID": ("", False),
    "BOL_OAUTH_CLIENT_SECRET": ("", True),
    # v4.5.2: SMS through the office Android phone (app "SMS Gateway for Android", Local Server)
    "SMS_URL": ("", False),                 # e.g. http://192.168.1.50:8080
    "SMS_USER": ("", False),
    "SMS_PASSWORD": ("", True),
    # v5.4.0: OTR Solutions (factoring) - Send to OTR from the Factoring page
    "OTR_USERNAME": ("", False),
    "OTR_PASSWORD": ("", True),
    "OTR_SUBSCRIPTION_KEY": ("", True),
    "OTR_ENV": ("stage", False),            # stage (OTR's test system) | live
    "OTR_LIVE_URL": ("", False),            # given by OTR when you go live (stage is built in)
    "OTR_CHECK_FILES": ("1", False),        # 1 = open every file before sending (one load at a time)
    "OTR_SEND_EMAIL": ("1", False),         # OTR's "SendEmail" on each upload
    # v5.4.0: FMCSA QCMobile webKey - Find a broker's MC # by name
    "FMCSA_WEBKEY": ("", True),
    "SMS_WHEN": ("every", False),           # every | nogotit (no Got it in 15 min) | off
    "SMS_TEXT": ("RC for load {load} sent to your {where}. Please check it and press Got it.", False),
    "SMS_TEST_TO": ("", False),             # test copy: every text goes to this number
}
_CACHE: dict = {"at": 0.0, "vals": {}}
_CACHE_SECONDS = 20


def env_value(name: str) -> str:
    return os.environ.get(name, "").strip()


def saved_values(force: bool = False) -> dict:
    """{NAME: plain value} saved in the app (decrypted). Cached for a few seconds."""
    import time
    now = time.time()
    if not force and now - _CACHE["at"] < _CACHE_SECONDS:
        return _CACHE["vals"]
    vals = {}
    try:
        from . import db, vault
        with db.conn() as c:
            rows = c.execute("SELECT key, value FROM settings WHERE key LIKE 'cfg:%%'").fetchall()
        for r in rows:
            name, v = r["key"][4:], r["value"] or ""
            if v.startswith("enc:"):
                v = vault.decrypt(v[4:]) or ""
            vals[name] = v
    except Exception:  # noqa: BLE001  (database not ready yet: use .env and defaults)
        vals = _CACHE["vals"]
    _CACHE.update(at=now, vals=vals)
    return vals


def forget_cache() -> None:
    _CACHE["at"] = 0.0


def setting_source(name: str) -> str:
    """'env' (from .env - wins), 'app' (saved in Settings) or 'default'."""
    if env_value(name):
        return "env"
    return "app" if saved_values().get(name) else "default"


def _value(name: str) -> str:
    default, _secret = APP_SETTINGS[name]
    return env_value(name) or saved_values().get(name) or default


def __getattr__(name: str):
    if name not in APP_SETTINGS:
        raise AttributeError(f"module 'app.config' has no attribute {name!r}")
    v = _value(name)
    if name == "MAIL_PASSWORD":
        return v.replace(" ", "")
    if name == "TELEGRAM_BOT_TOKEN":       # pasted with quotes, spaces or a "bot" in front -> Telegram says "Not Found"
        v = v.strip().strip("'\"").strip().replace(" ", "")
        return v[3:] if v.lower().startswith("bot") and ":" in v else v
    if name == "MAIL_FROM":
        return v or _value("MAIL_USER")
    if name == "MAPS_PROVIDER":
        return v.lower()
    if name == "SMTP_PORT":
        try:
            return int(v)
        except ValueError:
            return 587
    return v
