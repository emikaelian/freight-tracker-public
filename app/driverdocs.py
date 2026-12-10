"""v4.8.0: a driver's documents (CDL, medical card, MVR, drug test, lease, W-9...) with an expiry date.
The files are kept on the server in DOCS_DIR/<driver id>/ (not in Google Drive)."""
import os
import re
import uuid
from datetime import date, timedelta

from . import config, db

KINDS = ["CDL", "Medical card", "MVR", "Drug test", "Lease agreement", "W-9", "Insurance card", "Other"]
SOON_DAYS = 30
ALLOWED = (".pdf", ".jpg", ".jpeg", ".png", ".heic", ".webp", ".doc", ".docx")


def state(expires: date | None, today: date | None = None) -> str:
    """expired / soon (in 30 days) / ok / none"""
    if not expires:
        return "none"
    today = today or date.today()
    if expires < today:
        return "expired"
    return "soon" if expires <= today + timedelta(days=SOON_DAYS) else "ok"


def of_driver(driver_id: int, today: date | None = None) -> list[dict]:
    with db.conn() as c:
        rows = c.execute("""SELECT * FROM driver_docs WHERE driver_id = %s
                             ORDER BY expires_on NULLS LAST, kind, uploaded_at DESC""", (driver_id,)).fetchall()
    for r in rows:
        r["state"] = state(r["expires_on"], today)
        r["days"] = (r["expires_on"] - (today or date.today())).days if r["expires_on"] else None
    return rows


def expiring(today: date | None = None, driver_id: int | None = None) -> list[dict]:
    """Expired or expiring in 30 days (active drivers) - for Needs attention."""
    today = today or date.today()
    with db.conn() as c:
        rows = c.execute("""SELECT x.*, d.name AS driver FROM driver_docs x JOIN drivers d ON d.id = x.driver_id
                             WHERE d.active AND x.expires_on IS NOT NULL AND x.expires_on <= %s
                               AND (%s::int IS NULL OR x.driver_id = %s)
                             ORDER BY x.expires_on""", (today + timedelta(days=SOON_DAYS), driver_id, driver_id)).fetchall()
    for r in rows:
        r["state"] = state(r["expires_on"], today)
        r["days"] = (r["expires_on"] - today).days
    return rows


def _safe_name(name: str) -> str:
    base = os.path.basename(name or "document")
    return re.sub(r"[^A-Za-z0-9._ -]+", "_", base)[:120] or "document"


def add(driver_id: int, kind: str, expires: date | None, note: str | None, data: bytes | None, filename: str | None) -> int:
    kind = kind if kind in KINDS else "Other"
    path = None
    name = None
    if data:
        name = _safe_name(filename or "")
        ext = os.path.splitext(name)[1].lower()
        if ext not in ALLOWED:
            raise ValueError("A PDF or a photo (JPG, PNG) please.")
        folder = os.path.join(config.DOCS_DIR, str(int(driver_id)))
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, f"{uuid.uuid4().hex}{ext}")
        with open(path, "wb") as f:
            f.write(data)
    if not path and not expires:
        raise ValueError("Pick the file or type the expiry date.")
    with db.conn() as c:
        return c.execute("""INSERT INTO driver_docs (driver_id, kind, note, expires_on, file_path, file_name, size_bytes)
                            VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id""",
                         (driver_id, kind, (note or "").strip()[:200] or None, expires, path, name, len(data or b""))).fetchone()["id"]


def update(doc_id: int, expires: date | None, note: str | None) -> None:
    with db.conn() as c:
        c.execute("UPDATE driver_docs SET expires_on = %s, note = %s WHERE id = %s", (expires, (note or "").strip()[:200] or None, doc_id))


def get(doc_id: int) -> dict | None:
    with db.conn() as c:
        return c.execute("SELECT * FROM driver_docs WHERE id = %s", (doc_id,)).fetchone()


def remove(doc_id: int) -> int | None:
    """Takes the document off (and its file off the server). -> the driver id."""
    r = get(doc_id)
    if not r:
        return None
    with db.conn() as c:
        c.execute("DELETE FROM driver_docs WHERE id = %s", (doc_id,))
    if r["file_path"] and os.path.abspath(r["file_path"]).startswith(os.path.abspath(config.DOCS_DIR)):
        try:
            os.remove(r["file_path"])
        except OSError:
            pass
    return r["driver_id"]
