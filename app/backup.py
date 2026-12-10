"""
v5.3.0 Nightly database backup to Google Drive (the example.com Workspace, a Shared drive).

    pg_dump (the whole database, compressed) -> encrypted with BACKUP_PASSWORD (.env only - keep a copy offline:
    without it a backup can't be opened) -> uploaded to the backup folder with its own service account
    (secrets/backup-service-account.json - not the one for the PDFs) -> Settings -> Backup shows "Last backup ✓".

Every night after 2:00 AM office time (collector, checked every 5 minutes); "Back up now" on the Settings page.
Old copies: deleting is OFF by default (the app never deletes in Drive). The owner can turn on "Delete backups older
than 14 days" - then only files this app made, in that folder, are removed, and the newest 3 always stay.
The test copy (TEST_MODE) never uploads.

Restore (README): python -m app.backup decrypt <file.ftbk> <out.dump>  then  pg_restore --clean --if-exists -d <db> <out.dump>
"""
import base64
import io
import json
import logging
import os
import subprocess
import sys
from datetime import datetime, time, timedelta

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from . import config, db, money

log = logging.getLogger("backup")
TZ = money.TZ
MAGIC = b"FTBK1"
KEEP_DAYS = 14
KEEP_NEWEST = 3
HOUR = 2
NAME = "freight-backup"


class BackupError(Exception):
    pass


# --------------------------------------------------------------------------- settings

def _get(key):
    with db.conn() as c:
        r = c.execute("SELECT value FROM settings WHERE key = %s", (key,)).fetchone()
    return r["value"] if r else None


def _put(key, value):
    with db.conn() as c:
        if value is None:
            c.execute("DELETE FROM settings WHERE key = %s", (key,))
        else:
            c.execute("""INSERT INTO settings (key, value) VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""",
                      (key, value))


def password() -> str:
    return os.environ.get("BACKUP_PASSWORD", "")


def key_file() -> str:
    return os.environ.get("BACKUP_GOOGLE_CREDENTIALS_FILE", "/secrets/backup-service-account.json")


def folder_id() -> str:
    return (_get("backup:folder") or "").strip()


def delete_old() -> bool:
    return _get("backup:delete_old") == "1"


def save_settings(folder: str, delete: bool) -> None:
    f = (folder or "").strip()
    if "/folders/" in f:                       # pasted the whole address
        f = f.split("/folders/", 1)[1]
    f = f.split("?")[0].split("/")[0].strip()
    _put("backup:folder", f or None)
    _put("backup:delete_old", "1" if delete else None)


def last() -> dict:
    try:
        return json.loads(_get("backup:last") or "{}")
    except ValueError:
        return {}


def history() -> list[dict]:
    try:
        return json.loads(_get("backup:log") or "[]")
    except ValueError:
        return []


def _record(st: dict) -> None:
    _put("backup:last", json.dumps(st))
    h = [st] + history()
    _put("backup:log", json.dumps(h[:20]))
    if st.get("ok"):
        _put("backup:last_ok", json.dumps(st))


def last_ok() -> dict:
    try:
        return json.loads(_get("backup:last_ok") or "{}")
    except ValueError:
        return {}


# --------------------------------------------------------------------------- the file

def _fernet(pw: str, salt: bytes) -> Fernet:
    k = Scrypt(salt=salt, length=32, n=2 ** 15, r=8, p=1).derive(pw.encode())
    return Fernet(base64.urlsafe_b64encode(k))


def encrypt(data: bytes, pw: str) -> bytes:
    if not pw:
        raise BackupError("BACKUP_PASSWORD is not set in .env")
    salt = os.urandom(16)
    return MAGIC + salt + _fernet(pw, salt).encrypt(data)


def decrypt(blob: bytes, pw: str) -> bytes:
    if not blob.startswith(MAGIC):
        raise BackupError("This isn't a Freight Tracker backup file")
    salt, token = blob[len(MAGIC):len(MAGIC) + 16], blob[len(MAGIC) + 16:]
    try:
        return _fernet(pw, salt).decrypt(token)
    except InvalidToken as e:
        raise BackupError("Wrong backup password (or the file is damaged)") from e


def dump() -> bytes:
    """The whole database (pg_dump custom format - compressed, restores with pg_restore)."""
    try:
        r = subprocess.run(["pg_dump", "--format=custom", "--no-owner", "--no-privileges", "--dbname", config.DATABASE_URL],
                           capture_output=True, timeout=1800, check=False)
    except FileNotFoundError as e:
        raise BackupError("pg_dump isn't installed in the app (rebuild: docker compose up -d --build)") from e
    if r.returncode != 0 or not r.stdout:
        err = r.stderr.decode(errors="replace").strip().splitlines()
        msg = (err[-1] if err else f"exit {r.returncode}")
        if config.DATABASE_URL and "@" in config.DATABASE_URL:
            msg = msg.replace(config.DATABASE_URL, "(database)")
        raise BackupError(f"pg_dump failed: {msg}"[:300])
    return r.stdout


# --------------------------------------------------------------------------- Google Drive (its own service account)

def _svc():
    from google.oauth2 import service_account
    from googleapiclient.discovery import build
    kf = key_file()
    if not os.path.exists(kf):
        raise BackupError("The backup key isn't on the server yet (secrets/backup-service-account.json)")
    creds = service_account.Credentials.from_service_account_file(kf, scopes=["https://www.googleapis.com/auth/drive"])
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def account_email() -> str | None:
    try:
        with open(key_file()) as f:
            return json.load(f).get("client_email")
    except (OSError, ValueError):
        return None


def upload(name: str, data: bytes) -> dict:
    from googleapiclient.http import MediaIoBaseUpload
    media = MediaIoBaseUpload(io.BytesIO(data), mimetype="application/octet-stream", resumable=True)
    return _svc().files().create(body={"name": name, "parents": [folder_id()], "appProperties": {"ft": "backup"}},
                                 media_body=media, fields="id, name, size, createdTime", supportsAllDrives=True).execute()


def list_backups() -> list[dict]:
    """Backups this app made in the backup folder, newest first."""
    out, token = [], None
    q = f"'{folder_id()}' in parents and appProperties has {{ key='ft' and value='backup' }} and trashed = false"
    while True:
        r = _svc().files().list(q=q, fields="nextPageToken, files(id, name, size, createdTime)", orderBy="createdTime desc",
                                pageSize=100, pageToken=token, supportsAllDrives=True, includeItemsFromAllDrives=True).execute()
        out += r.get("files", [])
        token = r.get("nextPageToken")
        if not token:
            return out


def prune(now: datetime | None = None) -> list[str]:
    """Only when "Delete backups older than 14 days" is on: removes this app's own backup files older than 14 days from the
    backup folder, always keeping the newest 3. -> names removed."""
    if not delete_old():
        return []
    now = now or datetime.now(TZ)
    files = list_backups()
    gone = []
    for f in files[KEEP_NEWEST:]:
        made = datetime.fromisoformat(f["createdTime"].replace("Z", "+00:00"))
        if made < now - timedelta(days=KEEP_DAYS) and f["name"].startswith(NAME):
            _svc().files().delete(fileId=f["id"], supportsAllDrives=True).execute()
            gone.append(f["name"])
    return gone


def problems() -> list[str]:
    """What's missing before a backup can run (shown on the Settings page)."""
    out = []
    if config.TEST_MODE:
        out.append("This is the test copy (TEST_MODE) - it never uploads backups.")
    if not password():
        out.append("BACKUP_PASSWORD isn't set in the server's .env.")
    if not os.path.exists(key_file()):
        out.append("The backup key isn't on the server yet: secrets/backup-service-account.json.")
    if not folder_id():
        out.append("The backup folder isn't set (paste its address or ID below).")
    return out


def check_folder() -> str:
    """-> 'OK: <folder name>' or raises BackupError with what's wrong."""
    if problems():
        raise BackupError(problems()[0])
    try:
        f = _svc().files().get(fileId=folder_id(), fields="id, name, mimeType, capabilities(canAddChildren, canDelete)",
                               supportsAllDrives=True).execute()
    except Exception as e:  # noqa: BLE001
        raise BackupError(f"Can't open the folder with the backup account ({account_email() or 'no key'}): "
                          f"share it with that address as Content manager. ({e.__class__.__name__})") from e
    if f.get("mimeType") != "application/vnd.google-apps.folder":
        raise BackupError("That ID is a file, not a folder.")
    if not (f.get("capabilities") or {}).get("canAddChildren"):
        raise BackupError(f"The backup account can see \"{f.get('name')}\" but can't add files - make it Content manager.")
    return f"OK: \"{f.get('name')}\""


# --------------------------------------------------------------------------- run

def run(by: str = "night") -> dict:
    """One backup: dump -> encrypt -> upload -> (prune). -> the status saved for the Settings page."""
    at = datetime.now(TZ)
    st = {"at": at.isoformat(), "by": by, "ok": False}
    try:
        p = problems()
        if p:
            raise BackupError(p[0])
        raw = dump()
        blob = encrypt(raw, password())
        name = f"{NAME}-{at:%Y-%m-%d-%H%M}.ftbk"
        f = upload(name, blob)
        st.update(ok=True, name=name, size=len(blob), db_size=len(raw), file_id=f.get("id"))
        try:
            gone = prune()
            if gone:
                st["deleted"] = gone
        except Exception as e:  # noqa: BLE001 - a failed clean-up doesn't fail the backup
            st["prune_error"] = f"{e.__class__.__name__}: {e}"[:200]
    except BackupError as e:
        st["error"] = str(e)
    except Exception as e:  # noqa: BLE001
        log.exception("Backup failed")
        st["error"] = f"{e.__class__.__name__}: {e}"[:300]
    _record(st)
    return st


def nightly(now: datetime | None = None) -> dict | None:
    """Collector, every 5 minutes: after 2 AM, once a night; a failed night tries again after an hour."""
    now = (now or datetime.now(TZ)).astimezone(TZ)
    if config.TEST_MODE or not folder_id() or now.time() < time(HOUR, 0):
        return None
    ok = last_ok()
    if ok.get("at") and datetime.fromisoformat(ok["at"]).astimezone(TZ).date() == now.date() and ok.get("by") == "night":
        return None
    lt = last()
    if lt.get("at") and not lt.get("ok") and lt.get("by") == "night" and \
            datetime.fromisoformat(lt["at"]) > now - timedelta(hours=1):
        return None
    return run("night")


def status() -> dict:
    """For the Settings page: last result, the last good one, and whether last night was missed."""
    ok, lt = last_ok(), last()
    now = datetime.now(TZ)
    stale = True
    if ok.get("at"):
        stale = datetime.fromisoformat(ok["at"]) < now - timedelta(hours=30)
    return {"last": lt, "ok": ok, "stale": stale, "problems": problems(), "folder": folder_id(), "delete_old": delete_old(),
            "account": account_email(), "history": history()}


# --------------------------------------------------------------------------- command line (restore)

def main(argv: list[str]) -> int:
    if argv[:1] == ["decrypt"] and len(argv) == 3:
        pw = password() or os.environ.get("PW", "")
        if not pw:
            import getpass
            pw = getpass.getpass("Backup password: ")
        with open(argv[1], "rb") as f:
            data = decrypt(f.read(), pw)
        with open(argv[2], "wb") as f:
            f.write(data)
        print(f"Wrote {argv[2]} ({len(data):,} bytes). Restore: pg_restore --clean --if-exists --no-owner -d <database> {argv[2]}")
        return 0
    if argv[:1] == ["now"]:
        st = run("command")
        print("Backup OK: " + st["name"] if st["ok"] else "Backup failed: " + st.get("error", ""))
        return 0 if st["ok"] else 1
    if argv[:1] == ["check"]:
        try:
            print(check_folder())
            return 0
        except BackupError as e:
            print(e)
            return 1
    print(__doc__)
    print("Commands: python -m app.backup now | check | decrypt <file.ftbk> <out.dump>")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
