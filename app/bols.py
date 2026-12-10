"""
v4.4.0 BOLs (bills of lading). A BOL is one PDF for one drop of a load, kept on the server (BOL_DIR), not in Drive.

They come from three places: uploaded on the load page (accepted right away), sent by the driver to the Telegram
bot, or emailed by the driver (both wait in "BOLs to review"). Photos become pages of one PDF.
A load is Delivered when every drop has an accepted BOL.

Files on disk:  BOL_DIR/<bol id>/p001.jpg, p002.pdf ...   (what was received, in order)
                BOL_DIR/<bol id>/bol.pdf                  (all pages in one PDF - what you open and download)
"""
import io
import logging
import shutil
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from . import auth, config, db, loadstore

log = logging.getLogger("bols")
TZ = ZoneInfo(config.APP_TIMEZONE)
IMAGE_TYPES = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/gif": ".gif",
               "image/heic": ".heic", "image/heif": ".heif", "image/tiff": ".tif"}
EXT_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp",
             ".gif": "image/gif", ".heic": "image/heic", ".heif": "image/heif", ".tif": "image/tiff",
             ".tiff": "image/tiff", ".pdf": "application/pdf"}
MAX_SIDE = 2200          # photos are scaled down to this many pixels on the long side (still sharp when printed)
REJECT_REASONS = ["Page blurry", "Page missing", "No receiver signature", "Wrong load", "Not a BOL"]


class BolError(Exception):
    pass


def _today() -> date:
    return datetime.now(TZ).date()


def folder(bol_id: int) -> Path:
    return Path(config.BOL_DIR) / str(int(bol_id))


def pdf_path(bol_id: int) -> Path:
    return folder(bol_id) / "bol.pdf"


def drive_url(b: dict, download: bool = False) -> str | None:
    """v4.6.14: a BOL from the Drive BOL folders stays in Drive (not copied to the server) - it opens there."""
    if b.get("source") != "drive" or not b.get("drive_file_id"):
        return None
    fid = b["drive_file_id"]
    return (f"https://drive.google.com/uc?export=download&id={fid}" if download
            else f"https://drive.google.com/file/d/{fid}/view")


def kind_of(data: bytes, filename: str = "", mime: str = "") -> str | None:
    """'pdf', 'image' or None (not something we can put in a BOL)."""
    if data[:5] == b"%PDF-":
        return "pdf"
    head = data[:16]
    if head[:3] == b"\xff\xd8\xff" or head[:8] == b"\x89PNG\r\n\x1a\n" or head[:4] in (b"RIFF", b"GIF8", b"II*\x00", b"MM\x00*"):
        return "image"
    if head[4:12] in (b"ftypheic", b"ftypheix", b"ftypmif1", b"ftyphevc", b"ftypmsf1"):
        return "image"
    m = (mime or "").lower()
    ext = Path(filename or "").suffix.lower()
    if m.startswith("image/") or EXT_TYPES.get(ext, "").startswith("image/"):
        return "image"
    return None


# --------------------------------------------------------------------------- PDF

KEEP_JPEG_SIDE = 3400      # v5.2.1: a JPEG up to this size goes into the PDF as it is (scanner pages: no 2nd compression)


def _jpeg_as_is(data: bytes, im) -> bytes | None:
    """A one-page PDF holding the JPEG unchanged (no re-compression), sized like a letter page. None = can't."""
    if im.format != "JPEG" or im.mode not in ("RGB", "L") or max(im.size) > KEEP_JPEG_SIDE:
        return None
    try:
        if (im.getexif() or {}).get(0x0112, 1) not in (1, None):      # needs turning: let Pillow do it
            return None
    except Exception:  # noqa: BLE001
        return None
    w, h = im.size
    dpi = max(150.0, max(w, h) / 11.0)                                # the long side = 11 inches
    pw, ph = w * 72.0 / dpi, h * 72.0 / dpi
    cs = "/DeviceRGB" if im.mode == "RGB" else "/DeviceGray"
    content = f"q {pw:.2f} 0 0 {ph:.2f} 0 0 cm /Im0 Do Q".encode()
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            (f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {pw:.2f} {ph:.2f}] /Resources << /XObject << /Im0 4 0 R >> >> "
             f"/Contents 5 0 R >>").encode(),
            (f"<< /Type /XObject /Subtype /Image /Width {w} /Height {h} /ColorSpace {cs} /BitsPerComponent 8 "
             f"/Filter /DCTDecode /Length {len(data)} >>\nstream\n").encode() + data + b"\nendstream",
            f"<< /Length {len(content)} >>\nstream\n".encode() + content + b"\nendstream"]
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offs = []
    for i, o in enumerate(objs, start=1):
        offs.append(out.tell())
        out.write(f"{i} 0 obj\n".encode() + o + b"\nendobj\n")
    xref = out.tell()
    out.write(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode())
    for o in offs:
        out.write(f"{o:010d} 00000 n \n".encode())
    out.write(f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return out.getvalue()


def _image_pdf(data: bytes) -> bytes:
    from PIL import Image, ImageOps
    try:
        im = Image.open(io.BytesIO(data))
    except Exception as e:  # noqa: BLE001
        raise BolError(f"Can't read this picture ({e.__class__.__name__}). Send it as JPG or PNG.") from e
    same = _jpeg_as_is(data, im)
    if same:
        return same
    im = ImageOps.exif_transpose(im)          # phone photos: turn them the right way up
    if im.mode not in ("RGB", "L"):
        bg = Image.new("RGB", im.size, "white")
        if im.mode in ("RGBA", "LA", "P"):
            im = im.convert("RGBA")
            bg.paste(im, mask=im.split()[-1])
            im = bg
        else:
            im = im.convert("RGB")
    if max(im.size) > MAX_SIDE:
        im.thumbnail((MAX_SIDE, MAX_SIDE))
    # a scanned letter page at ~200 dpi; the PDF page gets the picture's proportions
    out = io.BytesIO()
    im.save(out, "PDF", resolution=200.0, quality=82)
    return out.getvalue()


def build_pdf(parts: list[bytes]) -> tuple[bytes, int]:
    """Pages received (PDFs and pictures, in order) -> one PDF. Returns (pdf bytes, page count)."""
    from pypdf import PdfReader, PdfWriter
    w = PdfWriter()
    for data in parts:
        k = kind_of(data)
        if k == "pdf":
            try:
                r = PdfReader(io.BytesIO(data))
                for p in r.pages:
                    w.add_page(p)
            except Exception as e:  # noqa: BLE001
                raise BolError(f"This PDF can't be opened ({e.__class__.__name__}).") from e
        else:
            for p in PdfReader(io.BytesIO(_image_pdf(data))).pages:
                w.add_page(p)
    out = io.BytesIO()
    w.write(out)
    return out.getvalue(), len(w.pages)


def _parts(bol_id: int) -> list[Path]:
    d = folder(bol_id)
    return sorted(p for p in d.glob("p*") if p.is_file()) if d.exists() else []


def add_pages(bol_id: int, files: list[tuple[bytes, str, str]]) -> int:
    """Adds received files (data, filename, mime) as pages and rebuilds the PDF. -> total pages."""
    good = [(d, n, m) for d, n, m in files if d and kind_of(d, n, m)]
    if not good:
        raise BolError("No PDF or picture in it.")
    for d, _, _ in good:
        if len(d) > config.MAX_UPLOAD_MB * 1024 * 1024:
            raise BolError(f"A file is over {config.MAX_UPLOAD_MB} MB.")
    dest = folder(bol_id)
    dest.mkdir(parents=True, exist_ok=True)
    n = len(_parts(bol_id))
    for d, name, mime in good:
        n += 1
        ext = ".pdf" if kind_of(d, name, mime) == "pdf" else (Path(name or "").suffix.lower() or IMAGE_TYPES.get(mime, ".jpg"))
        (dest / f"p{n:03d}{ext}").write_bytes(d)
    return rebuild(bol_id)


def rebuild(bol_id: int) -> int:
    parts = [p.read_bytes() for p in _parts(bol_id)]
    pdf, pages = build_pdf(parts)
    tmp = folder(bol_id) / "bol.pdf.tmp"
    tmp.write_bytes(pdf)
    tmp.replace(pdf_path(bol_id))
    with db.conn() as c:
        c.execute("UPDATE bols SET pages = %s, size_bytes = %s, updated_at = now() WHERE id = %s",
                  (pages, len(pdf), bol_id))
    return pages


# --------------------------------------------------------------------------- rows

def create(*, load_id: int | None, stop_id: int | None, driver_id: int | None, source: str, all_stops: bool = False,
           status: str = "review", sender: str | None = None, reply_to: str | None = None,
           files: list[tuple[bytes, str, str]] | None = None) -> int:
    if load_id and all_stops:                    # v4.6.15: one BOL for every stop - it sits on the 1st drop
        ds = drops(load_id)
        stop_id = ds[0]["id"] if ds else None
        all_stops = len(ds) > 1
    if load_id and not stop_id:
        stop_id = only_drop(load_id)
    with db.conn() as c:
        bid = c.execute("""INSERT INTO bols (load_id, stop_id, driver_id, source, status, sender, reply_to,
                                             decided_at, all_stops)
                           VALUES (%s, %s, %s, %s, %s, %s, %s, CASE WHEN %s = 'accepted' THEN now() END, %s)
                           RETURNING id""",
                        (load_id, stop_id, driver_id, source, status, sender, reply_to, status, bool(all_stops))).fetchone()["id"]
    if files:
        try:
            add_pages(bid, files)
        except Exception:
            remove(bid)
            raise
    return bid


def mark_received(load_id: int, stop_id: int | None, note: str | None, who: str | None = None) -> tuple[int, dict]:
    """v4.5.3: BOL received without a file (paper, handled outside the app) -> counts like an accepted BOL."""
    ds = drops(load_id)
    if not ds:
        raise BolError("This load has no delivery stop.")
    if len(ds) > 1 and not stop_id:
        raise BolError("Pick which stop it's for.")
    if stop_id and stop_id not in [d["id"] for d in ds]:
        raise BolError("That stop isn't on this load.")
    bid = create(load_id=load_id, stop_id=stop_id, driver_id=None, source="manual", status="review", sender=who)
    with db.conn() as c:
        c.execute("UPDATE bols SET note = %s WHERE id = %s",
                  ((note or "").strip()[:200] or "received without a file", bid))
    return bid, accept(bid)


def get(bol_id: int) -> dict | None:
    with db.conn() as c:
        return c.execute(f"SELECT {_COLS} FROM {_FROM} WHERE b.id = %s", (bol_id,)).fetchone()


_COLS = """b.*, l.bill_number, l.driver_id AS load_driver_id, d.name AS driver, l.delivered_at,
           s.seq AS stop_seq, s.city AS stop_city, s.state AS stop_state, s.location_name AS stop_name,
           (SELECT count(*) FROM stops x WHERE x.load_id = b.load_id AND x.kind = 'drop') AS drop_count,
           (SELECT count(*) FROM stops x WHERE x.load_id = b.load_id AND x.kind = 'drop'
                AND x.seq <= s.seq) AS drop_no"""
_FROM = """bols b LEFT JOIN loads l ON l.id = b.load_id
           LEFT JOIN drivers d ON d.id = COALESCE(b.driver_id, l.driver_id)
           LEFT JOIN stops s ON s.id = b.stop_id"""


def drops(load_id: int) -> list[dict]:
    with db.conn() as c:
        return c.execute("""SELECT id, seq, city, state, location_name, stop_date FROM stops
                             WHERE load_id = %s AND kind = 'drop' ORDER BY seq""", (load_id,)).fetchall()


def only_drop(load_id: int) -> int | None:
    ds = drops(load_id)
    return ds[0]["id"] if len(ds) == 1 else None


def stop_label(s: dict, n: int | None = None, total: int | None = None) -> str:
    place = ", ".join(x for x in ((s.get("city") or "").title() if s.get("city") else (s.get("location_name") or ""),
                                  s.get("state") or "") if x) or "drop"
    return (f"Stop {n} of {total} · " if n and total and total > 1 else "") + place


def for_load(load_id: int) -> dict:
    """The BOL picture of one load: every drop with its BOLs, and whether it's complete."""
    ds = drops(load_id)
    with db.conn() as c:
        rows = c.execute(f"SELECT {_COLS} FROM {_FROM} WHERE b.load_id = %s ORDER BY b.received_at", (load_id,)).fetchall()
    out = []
    for i, s in enumerate(ds, 1):
        mine = [b for b in rows if b["stop_id"] == s["id"] or (len(ds) == 1 and b["stop_id"] is None)
                or (b.get("all_stops") and b["stop_id"] is not None)]     # v4.6.15: one BOL for all stops
        ok = [b for b in mine if b["status"] == "accepted"]
        out.append({"stop": s, "label": stop_label(s, i, len(ds)), "n": i, "bols": mine, "ok": bool(ok),
                    "review": any(b["status"] in ("review", "asking") for b in mine)})
    loose = [b for b in rows if b["stop_id"] is None and len(ds) != 1]
    done = bool(ds) and all(x["ok"] for x in out)
    # v5.4.8: the BOLs the load page's top button opens - each one once, not rejected ones, not "received, no file"
    files, seen = [], set()
    for label, b in ([(f"D{x['n']} " * (len(ds) > 1) + x["label"].split(" · ")[-1], b) for x in out for b in x["bols"]]
                     + [("No stop picked", b) for b in loose]):
        if b["id"] in seen or b["status"] == "rejected" or b["source"] == "manual":
            continue
        seen.add(b["id"])
        files.append({"id": b["id"], "status": b["status"], "received_at": b["received_at"],
                      "label": "All stops" if b["all_stops"] else label})
    return {"drops": out, "loose": loose, "open_files": files, "complete": done, "total": len(ds),
            "accepted": sum(1 for x in out if x["ok"]), "any": bool(rows)}


def file_name(b: dict) -> str:
    """Same name as the rate con + ' BOL' (' BOL 2' for the 2nd drop): 'DENVER CO-OMAHA NE TRUCK 7 123 BOL.pdf'."""
    base = None
    if b.get("load_id"):
        with db.conn() as c:
            f = c.execute(f"""SELECT name FROM files f WHERE f.load_id = %s AND f.status = 'done'
                                AND NOT {loadstore.SUPERSEDED} ORDER BY f.uploaded_at DESC NULLS LAST LIMIT 1""",
                          (b["load_id"],)).fetchone()
        if f and f["name"]:
            base = f["name"][:-4] if f["name"].lower().endswith(".pdf") else f["name"]
        if not base:
            base = f"LOAD {b.get('bill_number') or b['load_id']}"
    else:
        base = f"BOL {b['id']}"
    n = 1 if b.get("all_stops") else (b.get("drop_no") or 1)
    return f"{base} BOL{(' ' + str(n)) if n and n > 1 else ''}.pdf".replace("/", "-")


def where_text(b: dict) -> str:
    """'all stops' for a SOLO BOL, else the stop's label (multi-drop only)."""
    if b.get("all_stops"):
        return "all stops (one BOL)"
    if b.get("stop_id") and (b.get("drop_count") or 0) > 1:
        return stop_label({"city": b.get("stop_city"), "state": b.get("stop_state"), "location_name": b.get("stop_name")},
                          b.get("drop_no"), b.get("drop_count"))
    return ""


def set_target(bol_id: int, load_id: int | None, stop_id: int | None, all_stops: bool = False) -> None:
    ds_all = drops(load_id) if (load_id and all_stops) else []
    if ds_all:                                   # v4.6.15: one BOL for every stop - on the 1st drop
        stop_id = ds_all[0]["id"]
    all_stops = len(ds_all) > 1
    with db.conn() as c:
        c.execute("UPDATE bols SET all_stops = %s WHERE id = %s", (all_stops, bol_id))
    if load_id and not stop_id:
        stop_id = only_drop(load_id)
    if stop_id and load_id:
        with db.conn() as c:
            ok = c.execute("SELECT 1 FROM stops WHERE id = %s AND load_id = %s AND kind = 'drop'",
                           (stop_id, load_id)).fetchone()
        if not ok:
            stop_id = None
    with db.conn() as c:
        c.execute("""UPDATE bols SET load_id = %s, stop_id = %s, updated_at = now(),
                            status = CASE WHEN status = 'asking' AND %s IS NOT NULL THEN 'review' ELSE status END
                      WHERE id = %s""", (load_id, stop_id, load_id, bol_id))


def accept(bol_id: int) -> dict:
    """-> {'delivered': True if this made the load Delivered, 'complete': all drops have a BOL, 'notes': [...]}."""
    b = get(bol_id)
    if not b:
        raise BolError("BOL not found")
    if not b["load_id"]:
        raise BolError("Pick the load first.")
    ds = drops(b["load_id"])
    if not b["stop_id"] and len(ds) > 1:
        raise BolError("Pick which stop this BOL is for.")
    with db.conn() as c:
        c.execute("""UPDATE bols SET status = 'accepted', decided_at = now(), reject_reason = NULL, decided_by = %s,
                            stop_id = COALESCE(stop_id, %s), updated_at = now() WHERE id = %s""",
                  (auth.current_id(), ds[0]["id"] if len(ds) == 1 else None, bol_id))
    info = for_load(b["load_id"])
    res = {"complete": info["complete"], "delivered": False, "notes": [], "accepted": info["accepted"],
           "total": info["total"]}
    if info["complete"]:
        with db.conn() as c:
            row = c.execute("SELECT delivered_at FROM loads WHERE id = %s", (b["load_id"],)).fetchone()
        if row and not row["delivered_at"]:
            res["notes"] = loadstore.set_status(b["load_id"], "delivered")
            res["delivered"] = True
    return res


def reject(bol_id: int, reason: str) -> dict:
    b = get(bol_id)
    if not b:
        raise BolError("BOL not found")
    with db.conn() as c:
        c.execute("""UPDATE bols SET status = 'rejected', decided_at = now(), reject_reason = %s, updated_at = now(),
                      decided_by = %s WHERE id = %s""", ((reason or "").strip()[:300] or "Please send it again",
                                                        auth.current_id(), bol_id))
    return get(bol_id)


def undo(bol_id: int) -> None:
    """Back to 'review' (a decision made by mistake). The load stays Delivered - set it back by hand if needed."""
    with db.conn() as c:
        c.execute("""UPDATE bols SET status = 'review', decided_at = NULL, reject_reason = NULL, updated_at = now()
                      WHERE id = %s""", (bol_id,))


def remove(bol_id: int) -> None:
    with db.conn() as c:
        c.execute("DELETE FROM bols WHERE id = %s", (bol_id,))
    shutil.rmtree(folder(bol_id), ignore_errors=True)


def review_count() -> int:
    with db.conn() as c:
        return c.execute("SELECT count(*) AS n FROM bols WHERE status IN ('review', 'asking')").fetchone()["n"]


def listing(status: str = "review", limit: int = 100) -> list[dict]:
    st = {"review": ("review", "asking"), "accepted": ("accepted",), "rejected": ("rejected",)}.get(status, ("review", "asking"))
    order = "b.received_at" if status == "review" else "b.decided_at DESC NULLS LAST"
    with db.conn() as c:
        return c.execute(f"SELECT {_COLS} FROM {_FROM} WHERE b.status = ANY(%s) ORDER BY {order} LIMIT %s",
                         (list(st), limit)).fetchall()


def candidates(driver_id: int, limit: int = 6) -> list[dict]:
    """Loads a driver may be sending a BOL for: on the road now or delivered lately, without all BOLs yet.
    Newest delivery first."""
    today = _today()
    with db.conn() as c:
        rows = c.execute(
            """SELECT l.id, l.bill_number, l.status, l.drop_date, l.pickup_date,
                      (SELECT s.city FROM stops s WHERE s.load_id = l.id AND s.kind = 'pickup' ORDER BY s.seq LIMIT 1) AS pu_city,
                      (SELECT s.city FROM stops s WHERE s.load_id = l.id AND s.kind = 'drop' ORDER BY s.seq DESC LIMIT 1) AS dr_city,
                      (SELECT s.state FROM stops s WHERE s.load_id = l.id AND s.kind = 'drop' ORDER BY s.seq DESC LIMIT 1) AS dr_state,
                      (SELECT count(*) FROM stops s WHERE s.load_id = l.id AND s.kind = 'drop') AS drops,
                      (SELECT CASE WHEN bool_or(b.all_stops) THEN (SELECT count(*) FROM stops x WHERE x.load_id = l.id AND x.kind = 'drop') ELSE count(DISTINCT b.stop_id) END FROM bols b WHERE b.load_id = l.id AND b.status = 'accepted') AS have
                 FROM loads_ext l
                WHERE l.driver_id = %(d)s AND l.status <> 'old'
                  AND l.pickup_date BETWEEN %(from)s AND %(to)s
                  AND (l.status = 'loaded'
                       OR (l.status = 'booked' AND l.pickup_date <= %(today)s)
                       OR (l.status = 'delivered' AND l.delivered_at > now() - interval '7 days'))
                ORDER BY (l.status = 'loaded') DESC, l.drop_date DESC NULLS LAST, l.id DESC""",
            {"d": driver_id, "from": today - timedelta(days=21), "to": today + timedelta(days=1), "today": today}).fetchall()
    out = [r for r in rows if not (r["drops"] and r["have"] >= r["drops"])]
    return out[:limit]


def load_title(r: dict) -> str:
    route = ""
    if r.get("pu_city") or r.get("dr_city"):
        route = f" · {(r.get('pu_city') or '?').title()} → {(r.get('dr_city') or '?').title()}"
    return f"{r.get('bill_number') or '#' + str(r['id'])}{route}"


def waiting(limit: int = 50, extra_ids: list[int] | None = None) -> list[dict]:
    """Loads past their last drop date that are still Loaded and have no accepted BOL for every drop.
    v4.8.7: + extra_ids - the loads Factoring counts as waiting for a BOL (marked delivered / paid up front, no BOL yet),
    so both pages show the same loads."""
    today = _today()
    with db.conn() as c:
        rows = c.execute(
            """SELECT l.id, l.bill_number, l.driver, l.driver_id, l.drop_date, l.status, l.pay_week, l.delivered_at,
                      (SELECT count(*) FROM stops s WHERE s.load_id = l.id AND s.kind = 'drop') AS drops,
                      (SELECT CASE WHEN bool_or(b.all_stops) THEN (SELECT count(*) FROM stops x WHERE x.load_id = l.id AND x.kind = 'drop') ELSE count(DISTINCT b.stop_id) END FROM bols b WHERE b.load_id = l.id AND b.status = 'accepted') AS have,
                      EXISTS (SELECT 1 FROM bols b WHERE b.load_id = l.id AND b.status IN ('review', 'asking')) AS in_review
                 FROM loads_ext l
                WHERE l.bol_skip_at IS NULL AND ((l.status = 'loaded' AND l.drop_date < %s) OR l.id = ANY(%s))
                ORDER BY l.drop_date, l.id LIMIT %s""", (today, list(extra_ids or []), limit)).fetchall()
    return [r for r in rows if not (r["drops"] and r["have"] >= r["drops"])]
