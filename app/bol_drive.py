"""
v4.5.2 BOL copies in Google Drive (a regular Gmail account that keeps the drivers' BOL folders).

The BOL stays on the server as before; after you accept it, a COPY is added to that account's Drive.

  * You sign the app in to that account once (Settings -> BOL copies in Google Drive): a Google page opens, you
    approve, the browser ends on a http://127.0.0.1... page that doesn't load, and you paste that address back.
    That works without a real domain for the server.
  * Permission asked: drive.file = only files and folders THIS APP created. Google itself stops the app from
    seeing, changing or deleting anything else in that Drive. No Gmail permission at all.
  * THE APP ONLY ADDS. This module creates folders and files and reads back what it created - it never deletes,
    trashes, renames, moves or overwrites anything. A corrected BOL becomes a new file "... BOL (2).pdf".
    tests/test_v452.py fails the build if a delete / update call ever appears here.
  * Each driver gets a folder "BOLs - <name>" made by the app. Drag it once into his existing BOL folder:
    the app keeps adding to it wherever it is.
  * Copies are made by the messenger service (retried when Google can't be reached or the sign-in was revoked).
"""
import base64
import hashlib
import json
import logging
import secrets
import time
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

from . import bols, config, db, vault

log = logging.getLogger("bol_drive")
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
FILES = "https://www.googleapis.com/drive/v3/files"
UPLOAD = "https://www.googleapis.com/upload/drive/v3/files?uploadType=multipart&fields=id,name,webViewLink"
SCOPE = "https://www.googleapis.com/auth/drive.file openid email"
REDIRECT = "http://127.0.0.1:53682/"      # nothing listens there: the browser shows an error page with the code in its address
FOLDER_MIME = "application/vnd.google-apps.folder"
MAX_TRIES = 12
_token: dict = {"value": None, "until": 0.0, "for": None}


class DriveCopyError(Exception):
    pass


# --------------------------------------------------------------------------- settings

def _get(key: str) -> str | None:
    with db.conn() as c:
        row = c.execute("SELECT value FROM settings WHERE key = %s", (key,)).fetchone()
    return row["value"] if row else None


def _put(key: str, value: str | None) -> None:
    with db.conn() as c:
        if value is None:
            c.execute("DELETE FROM settings WHERE key = %s", (key,))
        else:
            c.execute("""INSERT INTO settings (key, value) VALUES (%s, %s)
                         ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""", (key, value))


def client_ready() -> bool:
    return bool(config.BOL_OAUTH_CLIENT_ID and config.BOL_OAUTH_CLIENT_SECRET)


def _refresh_token() -> str | None:
    v = _get("bol_drive_token")
    if not v:
        return None
    return vault.decrypt(v[4:]) if v.startswith("enc:") else None


def connected() -> bool:
    return client_ready() and bool(_refresh_token())


def account() -> str | None:
    return _get("bol_drive_account")


def since() -> datetime | None:
    v = _get("bol_drive_since")
    try:
        return datetime.fromisoformat(v) if v else None
    except ValueError:
        return None


def status() -> dict:
    with db.conn() as c:
        n = c.execute("""SELECT count(*) FILTER (WHERE drive_file_id IS NOT NULL) AS copied,
                                count(*) FILTER (WHERE drive_file_id IS NULL AND status = 'accepted'
                                                   AND decided_at >= %s) AS waiting,
                                count(*) FILTER (WHERE drive_file_id IS NULL AND drive_error IS NOT NULL
                                                   AND status = 'accepted') AS failing,
                                max(drive_copied_at) AS last
                           FROM bols""", (since() or datetime.now(timezone.utc),)).fetchone()
    return {"ready": client_ready(), "connected": connected(), "account": account(), "since": since(),
            "copied": n["copied"], "waiting": n["waiting"], "failing": n["failing"], "last": n["last"],
            "error": _get("bol_drive_error")}


# --------------------------------------------------------------------------- sign-in (once)

def start_url() -> str:
    """The Google sign-in address. Saves a one-time state + PKCE verifier for finish()."""
    if not client_ready():
        raise DriveCopyError("Fill in the Client ID and secret first.")
    state = secrets.token_urlsafe(16)
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    _put("bol_drive_pending", f"{state}|{verifier}|{int(time.time())}")
    return AUTH_URL + "?" + urlencode({
        "client_id": config.BOL_OAUTH_CLIENT_ID, "redirect_uri": REDIRECT, "response_type": "code", "scope": SCOPE,
        "access_type": "offline", "prompt": "consent", "state": state,
        "code_challenge": challenge, "code_challenge_method": "S256"})


def _email_from_id_token(tok: str | None) -> str | None:
    try:
        part = tok.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))).get("email")
    except Exception:  # noqa: BLE001
        return None


def finish(pasted: str) -> str:
    """The address the browser ended on (or just the code) -> saves the sign-in. -> the account's email."""
    pending = (_get("bol_drive_pending") or "").split("|")
    if len(pending) != 3 or time.time() - int(pending[2]) > 1800:
        raise DriveCopyError("Press Connect again - the sign-in started more than 30 minutes ago (or never).")
    state, verifier = pending[0], pending[1]
    pasted = (pasted or "").strip()
    q = parse_qs(urlparse(pasted).query) if "?" in pasted else {}
    if q.get("error"):
        raise DriveCopyError(f"Google said: {q['error'][0]}. Press Connect and approve again.")
    code = (q.get("code") or [pasted if pasted and "/" not in pasted else ""])[0]
    if not code:
        raise DriveCopyError("Paste the whole address from the browser's address bar (it has ?code=... in it).")
    if q.get("state") and q["state"][0] != state:
        raise DriveCopyError("That address is from an older sign-in. Press Connect again.")
    try:
        r = httpx.post(TOKEN_URL, data={"code": code, "client_id": config.BOL_OAUTH_CLIENT_ID,
                                        "client_secret": config.BOL_OAUTH_CLIENT_SECRET, "redirect_uri": REDIRECT,
                                        "grant_type": "authorization_code", "code_verifier": verifier}, timeout=20)
        body = r.json()
    except (httpx.HTTPError, ValueError) as e:
        raise DriveCopyError(f"Google not reachable ({e.__class__.__name__}).") from None
    if r.status_code != 200 or not body.get("refresh_token"):
        raise DriveCopyError(f"Google refused the code ({body.get('error_description') or body.get('error') or r.status_code}). "
                             "Press Connect and try again.")
    granted = set((body.get("scope") or "").split())
    if "https://www.googleapis.com/auth/drive.file" not in granted:
        raise DriveCopyError("The Drive permission wasn't granted - tick it on Google's page.")
    if not vault.available():
        raise DriveCopyError("Set APP_ENCRYPTION_KEY in .env first - the sign-in is saved encrypted.")
    email = _email_from_id_token(body.get("id_token")) or "Google account"
    _put("bol_drive_token", "enc:" + vault.encrypt(body["refresh_token"]))
    _put("bol_drive_account", email)
    _put("bol_drive_since", datetime.now(timezone.utc).isoformat())
    _put("bol_drive_pending", None)
    _put("bol_drive_error", None)
    _token.update(value=body.get("access_token"), until=time.time() + int(body.get("expires_in", 3000)) - 60, **{"for": email})
    with db.conn() as c:          # folders made under another account can't be used by this one
        if c.execute("SELECT value FROM settings WHERE key = 'bol_drive_folders_for'").fetchone() not in (None, {"value": email}):
            c.execute("UPDATE drivers SET bol_drive_folder = NULL")
        c.execute("""INSERT INTO settings (key, value) VALUES ('bol_drive_folders_for', %s)
                     ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""", (email,))
    return email


def disconnect() -> None:
    """Forgets the sign-in (and tells Google to cancel it). Nothing in the Drive is touched."""
    tok = _refresh_token()
    if tok:
        try:
            httpx.post(REVOKE_URL, data={"token": tok}, timeout=15)
        except httpx.HTTPError:
            pass
    for k in ("bol_drive_token", "bol_drive_account", "bol_drive_since", "bol_drive_pending", "bol_drive_error"):
        _put(k, None)
    _token.update(value=None, until=0.0)


# --------------------------------------------------------------------------- Drive calls (create + read only)

def _access() -> str:
    if _token["value"] and time.time() < _token["until"] and _token["for"] == account():
        return _token["value"]
    rt = _refresh_token()
    if not rt or not client_ready():
        raise DriveCopyError("Not connected.")
    try:
        r = httpx.post(TOKEN_URL, data={"refresh_token": rt, "client_id": config.BOL_OAUTH_CLIENT_ID,
                                        "client_secret": config.BOL_OAUTH_CLIENT_SECRET,
                                        "grant_type": "refresh_token"}, timeout=20)
        body = r.json()
    except (httpx.HTTPError, ValueError) as e:
        raise DriveCopyError(f"Google not reachable ({e.__class__.__name__})") from None
    if r.status_code != 200:
        if body.get("error") == "invalid_grant":
            raise DriveCopyError("The sign-in was cancelled or expired - connect the account again in Settings.")
        raise DriveCopyError(f"Google refused the sign-in ({body.get('error') or r.status_code})")
    _token.update(value=body["access_token"], until=time.time() + int(body.get("expires_in", 3000)) - 60, **{"for": account()})
    return _token["value"]


def _req(method: str, url: str, content_type: str | None = None, **kw) -> dict:
    """GET / POST only. (No DELETE, PATCH or PUT anywhere in this file - on purpose.)"""
    if method not in ("GET", "POST"):
        raise DriveCopyError("Only reading and creating are allowed.")
    headers = {"Authorization": f"Bearer {_access()}"}
    if content_type:
        headers["Content-Type"] = content_type
    try:
        r = httpx.request(method, url, headers=headers, timeout=120, **kw)
    except httpx.HTTPError as e:
        raise DriveCopyError(f"Google Drive not reachable ({e.__class__.__name__})") from None
    if r.status_code == 404:
        raise FileNotFoundError(url)
    if r.status_code >= 400:
        try:
            msg = r.json().get("error", {}).get("message")
        except ValueError:
            msg = None
        raise DriveCopyError(f"Google Drive: {msg or r.status_code}")
    return r.json()


def _q(s: str) -> str:
    return s.replace("\\", "\\\\").replace("'", "\\'")


def folder_name(driver_name: str) -> str:
    return ("FT TEST - " if config.TEST_MODE else "") + f"BOLs - {driver_name}"


def _usable(folder_id: str) -> bool:
    try:
        f = _req("GET", f"{FILES}/{folder_id}", params={"fields": "id,trashed"})
    except FileNotFoundError:
        return False
    return not f.get("trashed")


def driver_folder(driver_id: int) -> str:
    """His "BOLs - name" folder (made by the app the first time; made again if you deleted it)."""
    with db.conn() as c:
        d = c.execute("SELECT id, name, bol_drive_folder FROM drivers WHERE id = %s", (driver_id,)).fetchone()
    if not d:
        raise DriveCopyError("Driver not found.")
    if d["bol_drive_folder"] and _usable(d["bol_drive_folder"]):
        return d["bol_drive_folder"]
    f = _req("POST", FILES, params={"fields": "id"}, json={"name": folder_name(d["name"]), "mimeType": FOLDER_MIME})
    with db.conn() as c:
        c.execute("UPDATE drivers SET bol_drive_folder = %s WHERE id = %s", (f["id"], driver_id))
    log.info("BOL Drive: made folder for driver #%s", driver_id)
    return f["id"]


def _free_name(folder_id: str, name: str) -> str:
    """"x.pdf" or, when the app already put one with that name there, "x (2).pdf", "x (3).pdf"..."""
    stem, dot, ext = name.rpartition(".")
    if not dot:
        stem, ext = name, ""
    taken = {f["name"] for f in _req("GET", FILES, params={
        "q": f"'{_q(folder_id)}' in parents and trashed = false and name contains '{_q(stem)}'",
        "fields": "files(name)", "pageSize": 100}).get("files", [])}
    if name not in taken:
        return name
    n = 2
    while f"{stem} ({n}){dot}{ext}" in taken:
        n += 1
    return f"{stem} ({n}){dot}{ext}"


def _upload(folder_id: str, name: str, data: bytes) -> dict:
    boundary = "ftbol" + secrets.token_hex(8)
    meta = json.dumps({"name": name, "parents": [folder_id], "mimeType": "application/pdf"})
    body = (f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n{meta}\r\n"
            f"--{boundary}\r\nContent-Type: application/pdf\r\n\r\n").encode() + data + f"\r\n--{boundary}--\r\n".encode()
    return _req("POST", UPLOAD, content_type=f"multipart/related; boundary={boundary}", content=body)


def copy_bol(bol_id: int) -> str:
    """Adds this accepted BOL to the driver's folder. -> Drive file id. Never replaces anything."""
    b = bols.get(bol_id)
    if not b or b["status"] != "accepted":
        raise DriveCopyError("Only accepted BOLs are copied.")
    if b["source"] == "manual":
        raise DriveCopyError("Marked received without a file - nothing to copy.")
    if b["source"] == "drive" and not b["drive_file_id"]:
        raise DriveCopyError("It came from the Drive BOL folder - it's already there.")
    if b["drive_file_id"]:
        return b["drive_file_id"]
    driver_id = b["load_driver_id"] or b["driver_id"]
    if not driver_id:
        raise DriveCopyError("The load has no driver - assign one and it's copied next time.")
    data = bols.pdf_path(bol_id).read_bytes()
    folder = driver_folder(driver_id)
    f = _upload(folder, _free_name(folder, bols.file_name(b)), data)
    with db.conn() as c:
        c.execute("""UPDATE bols SET drive_file_id = %s, drive_copied_at = now(), drive_error = NULL WHERE id = %s""",
                  (f["id"], bol_id))
    log.info("BOL Drive: BOL #%s copied", bol_id)
    return f["id"]


def copy_pending(limit: int = 20) -> int:
    """Copies accepted BOLs that aren't in Drive yet (accepted after the account was connected). -> how many."""
    if not connected():
        return 0
    with db.conn() as c:
        rows = c.execute("""SELECT id, drive_tries FROM bols
                             WHERE status = 'accepted' AND drive_file_id IS NULL AND decided_at >= %s AND source NOT IN ('manual', 'drive')
                               AND drive_tries < %s
                               AND (drive_tried_at IS NULL OR drive_tried_at < now() - make_interval(mins => LEAST(60, 2 * drive_tries)))
                             ORDER BY decided_at LIMIT %s""", (since(), MAX_TRIES, limit)).fetchall()
    n = 0
    for r in rows:
        try:
            copy_bol(r["id"])
            n += 1
            _put("bol_drive_error", None)
        except Exception as e:  # noqa: BLE001
            msg = str(e)[:300] or e.__class__.__name__
            with db.conn() as c:
                c.execute("""UPDATE bols SET drive_error = %s, drive_tries = drive_tries + 1, drive_tried_at = now()
                              WHERE id = %s""", (msg, r["id"]))
            log.warning("BOL Drive: BOL #%s not copied: %s", r["id"], msg)
            if isinstance(e, DriveCopyError) and ("sign-in" in msg or "Not connected" in msg):
                _put("bol_drive_error", msg)
                break
    return n


def retry(bol_id: int) -> None:
    with db.conn() as c:
        c.execute("UPDATE bols SET drive_tries = 0, drive_error = NULL, drive_tried_at = NULL WHERE id = %s", (bol_id,))


def test() -> str:
    """Checks the sign-in by listing what the app made (nothing is created)."""
    files = _req("GET", FILES, params={"q": f"mimeType = '{FOLDER_MIME}' and trashed = false", "fields": "files(id)",
                                       "pageSize": 100}).get("files", [])
    return f"Signed in to {account()}. The app sees only its own {len(files)} folder{'s' if len(files) != 1 else ''} there."


def file_link(file_id: str | None) -> str | None:
    return f"https://drive.google.com/file/d/{file_id}/view" if file_id else None


def folder_link(folder_id: str | None) -> str | None:
    return f"https://drive.google.com/drive/folders/{folder_id}" if folder_id else None
