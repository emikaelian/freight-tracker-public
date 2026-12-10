"""Google Drive access through a service account: list and download PDFs, and (for the
Unassigned workflow) move PDFs between folders and rename them. Nothing is ever deleted."""
import io
import threading

from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload

from . import config

# Full Drive scope is needed to move/rename. The service account still only sees the folders you
# share with it, and only changes what you share as Editor.
_SCOPES = ["https://www.googleapis.com/auth/drive"]
_local = threading.local()   # the Drive client is not thread-safe: one per thread


def _creds_source():
    """The service account key: the mounted file (secrets/service-account.json) wins, else the one uploaded in
    Settings -> Connections -> Google Drive. -> ('file', path) / ('info', dict) / (None, None)"""
    import json
    import os
    if os.path.exists(config.GOOGLE_CREDENTIALS_FILE):
        return "file", config.GOOGLE_CREDENTIALS_FILE
    raw = config.saved_values().get("GOOGLE_SA_JSON")
    if raw:
        try:
            return "info", json.loads(raw)
        except ValueError:
            pass
    return None, None


def _credentials(scopes=None):
    kind, src = _creds_source()
    if kind == "file":
        return service_account.Credentials.from_service_account_file(src, scopes=scopes)
    if kind == "info":
        return service_account.Credentials.from_service_account_info(src, scopes=scopes)
    raise FileNotFoundError("No Google service account key (secrets/service-account.json, or upload it in Settings)")


def _service():
    kind, src = _creds_source()
    key = (kind, src if kind == "file" else (src or {}).get("private_key_id"))
    svc = getattr(_local, "svc", None)
    if svc is None or getattr(_local, "key", None) != key:
        svc = build("drive", "v3", credentials=_credentials(_SCOPES), cache_discovery=False)
        _local.svc, _local.key = svc, key
    return svc


def service_account_email() -> str | None:
    try:
        return _credentials().service_account_email
    except Exception:  # noqa: BLE001
        return None


def credentials_source() -> str | None:
    """'file' / 'app' / None - for the Settings page."""
    kind, _ = _creds_source()
    return {"file": "file", "info": "app"}.get(kind)


def list_pdfs(folder_id: str, limit: int = 0) -> list[dict]:
    """PDFs directly inside the folder (not trashed), newest upload first.
    limit > 0 returns only that many of the newest; 0 returns all of them."""
    files, token = [], None
    q = f"'{folder_id}' in parents and mimeType='application/pdf' and trashed=false"
    while True:
        resp = _service().files().list(
            q=q,
            fields="nextPageToken, files(id, name, webViewLink, createdTime, size)",
            orderBy="createdTime desc",
            pageSize=min(limit, 1000) if limit > 0 else 1000,
            pageToken=token,
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        ).execute()
        files.extend(resp.get("files", []))
        token = resp.get("nextPageToken")
        if limit > 0 and len(files) >= limit:
            return files[:limit]
        if not token:
            return files


def list_children(folder_id: str, folders: bool = False, since: str | None = None) -> list[dict]:
    """v4.6.4: what's directly in a folder - its sub-folders (folders=True) or its files (optionally changed since
    an RFC 3339 time). Read-only."""
    q = f"'{folder_id}' in parents and trashed=false and mimeType " + ("=" if folders else "!=") + " 'application/vnd.google-apps.folder'"
    if since and not folders:
        q += f" and (modifiedTime > '{since}' or createdTime > '{since}')"
    out, token = [], None
    while True:
        resp = _service().files().list(q=q, fields="nextPageToken, files(id, name, mimeType, webViewLink, modifiedTime, createdTime, size)",
                                       pageSize=1000, pageToken=token, supportsAllDrives=True,
                                       includeItemsFromAllDrives=True).execute()
        out.extend(resp.get("files", []))
        token = resp.get("nextPageToken")
        if not token:
            return out


def check_folder(folder_id: str) -> str:
    """Returns the folder name, or raises if the service account can't see it."""
    meta = _service().files().get(fileId=folder_id, fields="name, mimeType",
                                  supportsAllDrives=True).execute()
    if meta.get("mimeType") != "application/vnd.google-apps.folder":
        raise ValueError("That ID is a file, not a folder")
    return meta["name"]


def download(file_id: str) -> bytes:
    req = _service().files().get_media(fileId=file_id, supportsAllDrives=True)
    buf = io.BytesIO()
    dl = MediaIoBaseDownload(buf, req, chunksize=8 * 1024 * 1024)
    done = False
    while not done:
        _, done = dl.next_chunk()
    return buf.getvalue()


def update_file(file_id: str, folder_id: str | None = None, name: str | None = None) -> dict:
    """Moves the file into folder_id (out of every other folder) and/or renames it."""
    kwargs, body = {}, {}
    if folder_id:
        meta = _service().files().get(fileId=file_id, fields="parents", supportsAllDrives=True).execute()
        old = [p for p in meta.get("parents", []) if p != folder_id]
        kwargs["addParents"] = folder_id
        if old:
            kwargs["removeParents"] = ",".join(old)
    if name:
        body["name"] = name
    return _service().files().update(fileId=file_id, body=body, fields="id, name, parents, webViewLink",
                                     supportsAllDrives=True, **kwargs).execute()
