"""
v5.2 Other documents of a load: lumper receipt, scale ticket, in/out times, receipt, photos, other.
Sent from the driver app (the scanner) or uploaded in the office (load page -> Documents). Kept on the server
(LOADDOCS_DIR/<id>/p001.jpg ... + doc.pdf), never in Google Drive. "New" until someone in the office opens it.
"""
import logging
import shutil
from pathlib import Path

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import Response
from starlette.concurrency import run_in_threadpool

from . import auth, bols, checks, config, db, loadstore

log = logging.getLogger("loaddocs")
router = APIRouter()

KINDS = {"pu_bol": "BOL PU", "lumper": "Lumper receipt", "scale": "Scale ticket", "times": "In / out times", "receipt": "Receipt",
         "photos": "Photos", "other": "Other"}
ICONS = {"pu_bol": "📄", "lumper": "🧾", "scale": "⚖️", "times": "⏱", "receipt": "🧾", "photos": "📷", "other": "📄"}
WITH_AMOUNT = ("lumper", "receipt")
MAX_PAGES = 30


class DocError(Exception):
    pass


def _web():
    from . import web
    return web


def folder(doc_id: int) -> Path:
    return Path(config.LOADDOCS_DIR) / str(int(doc_id))


def pdf_path(doc_id: int) -> Path:
    return folder(doc_id) / "doc.pdf"


def name_of(d: dict) -> str:
    return (d.get("title") or KINDS.get(d["kind"], "Document")) if d["kind"] == "other" else KINDS.get(d["kind"], "Document")


def stop_choices(load_id: int) -> list[dict]:
    """Pickup 1 / Drop 1 ... of a load, for the 'For which stop?' choice."""
    with db.conn() as c:
        st = c.execute("SELECT id, kind, city, state, location_name FROM stops WHERE load_id = %s ORDER BY seq",
                       (load_id,)).fetchall()
    npu = sum(1 for s in st if s["kind"] == "pickup")
    ndr = len(st) - npu
    out, cp, cd = [], 0, 0
    for s in st:
        if s["kind"] == "pickup":
            cp += 1
            short = "Pickup" + (f" {cp}" if npu > 1 else "")
        else:
            cd += 1
            short = "Drop" + (f" {cd}" if ndr > 1 else "")
        place = ", ".join(x for x in ((s["city"] or "").title() or s["location_name"] or "", s["state"] or "") if x)
        out.append({"id": s["id"], "short": short, "text": short + (f" · {place}" if place else "")})
    return out


def create(*, load_id: int, kind: str, stop_id: int | None, title: str | None, amount, driver_id: int | None,
           user_id: int | None, source: str, files: list[tuple[bytes, str, str]], client_ref: str | None = None) -> int:
    """Saves one document (its pages -> one PDF). A repeat of the same client_ref returns the first one."""
    if kind not in KINDS:
        raise DocError("Pick what kind of document it is.")
    good = [(d, n, m) for d, n, m in files if d and bols.kind_of(d, n, m)]
    if not good:
        raise DocError("No PDF or picture in it.")
    if len(good) > MAX_PAGES:
        raise DocError(f"Up to {MAX_PAGES} pages in one document.")
    for d, _, _ in good:
        if len(d) > config.MAX_UPLOAD_MB * 1024 * 1024:
            raise DocError(f"A file is over {config.MAX_UPLOAD_MB} MB.")
    if client_ref:
        with db.conn() as c:
            same = c.execute("SELECT id FROM load_docs WHERE client_ref = %s", (client_ref,)).fetchone()
        if same:
            return same["id"]
    stops = {s["id"]: s for s in stop_choices(load_id)}
    if stop_id not in stops:
        stop_id = None
    amt = checks.to_number(amount) if amount not in (None, "") else None
    if amt is not None and (amt < 0 or amt > 100000):
        raise DocError("The amount doesn't look right.")
    with db.conn() as c:
        did = c.execute("""INSERT INTO load_docs (load_id, stop_id, stop_text, kind, title, amount, driver_id, user_id,
                                                  source, client_ref)
                           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (client_ref) DO NOTHING RETURNING id""",
                        (load_id, stop_id, stops[stop_id]["text"] if stop_id else "Whole load", kind,
                         checks.clean_text(title)[:60] if (title and kind == "other") else None,
                         amt if kind in WITH_AMOUNT else None, driver_id, user_id, source, client_ref)).fetchone()
        if not did:                                          # the same send arrived twice at the same moment
            return c.execute("SELECT id FROM load_docs WHERE client_ref = %s", (client_ref,)).fetchone()["id"]
        did = did["id"]
    try:
        dest = folder(did)
        dest.mkdir(parents=True, exist_ok=True)
        for i, (d, name, mime) in enumerate(good, start=1):
            ext = ".pdf" if bols.kind_of(d, name, mime) == "pdf" else (Path(name or "").suffix.lower()[:6] or ".jpg")
            (dest / f"p{i:03d}{ext}").write_bytes(d)
        pdf, pages = bols.build_pdf([d for d, _, _ in good])
        pdf_path(did).write_bytes(pdf)
    except Exception as e:
        remove(did)
        raise DocError(str(e) if isinstance(e, bols.BolError) else f"The file couldn't be saved ({e.__class__.__name__}).") from e
    with db.conn() as c:
        c.execute("UPDATE load_docs SET pages = %s, size_bytes = %s WHERE id = %s", (pages, len(pdf), did))
    return did


def add_pages(doc_id: int, files: list[tuple[bytes, str, str]]) -> int:
    """v5.3.8 (Telegram): more pages for a document sent a moment ago. -> the page count now."""
    good = [(d, n, m) for d, n, m in files if d and bols.kind_of(d, n, m)]
    if not good:
        raise DocError("No PDF or picture in it.")
    dest = folder(doc_id)
    have = sorted(p for p in dest.glob("p[0-9][0-9][0-9]*") if p.is_file())
    if len(have) + len(good) > MAX_PAGES:
        raise DocError(f"Up to {MAX_PAGES} pages in one document.")
    for i, (d, name, mime) in enumerate(good, start=len(have) + 1):
        ext = ".pdf" if bols.kind_of(d, name, mime) == "pdf" else (Path(name or "").suffix.lower()[:6] or ".jpg")
        (dest / f"p{i:03d}{ext}").write_bytes(d)
    parts = [p.read_bytes() for p in sorted(p for p in dest.glob("p[0-9][0-9][0-9]*") if p.is_file())]
    pdf, pages = bols.build_pdf(parts)
    pdf_path(doc_id).write_bytes(pdf)
    with db.conn() as c:
        c.execute("UPDATE load_docs SET pages = %s, size_bytes = %s WHERE id = %s", (pages, len(pdf), doc_id))
    return pages


def get(doc_id: int) -> dict | None:
    with db.conn() as c:
        return c.execute("""SELECT x.*, d.name AS driver_name, u.full_name AS user_name, s.full_name AS seen_name
                              FROM load_docs x LEFT JOIN drivers d ON d.id = x.driver_id
                              LEFT JOIN users u ON u.id = x.user_id LEFT JOIN users s ON s.id = x.seen_by
                             WHERE x.id = %s""", (doc_id,)).fetchone()


def for_load(load_id: int) -> list[dict]:
    with db.conn() as c:
        rows = c.execute("""SELECT x.*, d.name AS driver_name, u.full_name AS user_name
                              FROM load_docs x LEFT JOIN drivers d ON d.id = x.driver_id LEFT JOIN users u ON u.id = x.user_id
                             WHERE x.load_id = %s ORDER BY x.created_at""", (load_id,)).fetchall()
    for r in rows:
        r["name"] = name_of(r)
        r["icon"] = ICONS.get(r["kind"], "📄")
        r["by"] = (f"{(r['driver_name'] or 'Driver').split(' ')[0]} (app)" if r["source"] == "app"
                   else (r["user_name"] or "Office"))
    return rows


def new_count() -> int:
    with db.conn() as c:
        return c.execute("SELECT count(*) AS n FROM load_docs WHERE seen_at IS NULL AND source IN ('app', 'telegram')").fetchone()["n"]


def remove(doc_id: int) -> None:
    with db.conn() as c:
        c.execute("DELETE FROM load_docs WHERE id = %s", (doc_id,))
    shutil.rmtree(folder(doc_id), ignore_errors=True)


def pdf_response(d: dict, download: bool = False) -> Response:
    try:
        data = pdf_path(d["id"]).read_bytes()
    except OSError:
        return Response("The file isn't there any more.", status_code=404)
    name = checks.file_name_part(f"{name_of(d)} {d['id']}") + ".pdf"
    return Response(data, media_type="application/pdf",
                    headers={"Content-Disposition": f"{'attachment' if download else 'inline'}; filename=\"{name}\"",
                             "Cache-Control": "private, no-store"})


# --------------------------------------------------------------------------- office: load page -> Documents

def _back(request: Request, load_id: int, msg: str, kind: str = "ok"):
    w = _web()
    w.flash(request, msg, kind)
    return w.back(f"/loads/{load_id}#docs")


def _doc(load_id: int, doc_id: int) -> dict | None:
    d = get(doc_id)
    return d if d and d["load_id"] == load_id else None


@router.post("/loads/{load_id}/docs")
async def office_upload(request: Request, load_id: int, kind: str = Form("other"), stop_id: str = Form(""),
                        title: str = Form(""), amount: str = Form(""), files: list[UploadFile] = File(...)):
    data = []
    for f in files[:MAX_PAGES + 1]:
        content = await f.read(config.MAX_UPLOAD_MB * 1024 * 1024 + 1)
        if content:
            data.append((content, f.filename or "page", f.content_type or ""))
    def _save():
        with db.conn() as c:
            if not c.execute("SELECT 1 FROM loads WHERE id = %s", (load_id,)).fetchone():
                return "Load not found.", "error"
        try:
            create(load_id=load_id, kind=kind, stop_id=int(stop_id) if stop_id.isdigit() else None, title=title,
                   amount=amount, driver_id=None, user_id=auth.current_id(), source="office", files=data)
        except DocError as e:
            return str(e), "error"
        return f"{KINDS.get(kind, 'Document')} added.", "ok"
    msg, k = await run_in_threadpool(_save)
    return _back(request, load_id, msg, k)


@router.get("/loads/{load_id}/docs/{doc_id}")
def office_open(request: Request, load_id: int, doc_id: int, download: str = ""):
    d = _doc(load_id, doc_id)
    if not d:
        return Response("Document not found.", status_code=404)
    if not d["seen_at"]:
        with db.conn() as c:
            c.execute("UPDATE load_docs SET seen_at = now(), seen_by = %s WHERE id = %s AND seen_at IS NULL",
                      (auth.current_id(), doc_id))
    return pdf_response(d, download == "1")


@router.post("/loads/{load_id}/docs/{doc_id}/edit")
def office_edit(request: Request, load_id: int, doc_id: int, kind: str = Form(...), stop_id: str = Form(""),
                title: str = Form(""), amount: str = Form("")):
    d = _doc(load_id, doc_id)
    if not d:
        return _back(request, load_id, "Document not found.", "error")
    if kind not in KINDS:
        return _back(request, load_id, "Pick a type.", "error")
    stops = {s["id"]: s for s in stop_choices(load_id)}
    sid = int(stop_id) if stop_id.isdigit() and int(stop_id) in stops else None
    amt = checks.to_number(amount) if amount.strip() else None
    with db.conn() as c:
        c.execute("""UPDATE load_docs SET kind = %s, stop_id = %s, stop_text = %s, title = %s, amount = %s WHERE id = %s""",
                  (kind, sid, stops[sid]["text"] if sid else "Whole load",
                   checks.clean_text(title)[:60] if (title.strip() and kind == "other") else None,
                   amt if kind in WITH_AMOUNT else None, doc_id))
    return _back(request, load_id, "Document changed.")


@router.post("/loads/{load_id}/docs/{doc_id}/remove")
def office_remove(request: Request, load_id: int, doc_id: int):
    d = _doc(load_id, doc_id)
    if d:
        remove(doc_id)
    return _back(request, load_id, f"{name_of(d)} removed." if d else "Document not found.", "ok" if d else "error")


@router.post("/loads/{load_id}/docs/{doc_id}/charge")
def office_charge(request: Request, load_id: int, doc_id: int):
    """A lumper (or receipt) amount -> a charge on the load (counted in the total, like '+ Add a charge')."""
    d = _doc(load_id, doc_id)
    if not d or d["amount"] is None:
        return _back(request, load_id, "This document has no amount.", "error")
    if d["charge_id"]:
        return _back(request, load_id, "Already on the load's charges.", "error")
    kind = "lumper" if d["kind"] == "lumper" else "other"
    with db.conn() as c:
        cid = c.execute("""INSERT INTO load_charges (load_id, kind, description, amount, source, counts)
                           VALUES (%s, %s, %s, %s, 'manual', TRUE) RETURNING id""",
                        (load_id, kind, f"{name_of(d)} ({d['stop_text'] or 'load'})"[:120], d["amount"])).fetchone()["id"]
        c.execute("UPDATE load_docs SET charge_id = %s WHERE id = %s", (cid, doc_id))
    return _back(request, load_id, f"{loadstore.CHARGE_LABELS[kind]} ${float(d['amount']):,.2f} added to the load's charges.")
