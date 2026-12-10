"""
v5.1.1 A load typed in by hand: Loads -> + New load. Optional rate con PDF, kept on the server (RC_DIR), not in Drive.
"Fill in from the PDF" reads it with the same reader as the Drive rate cons (extract.py) and fills the form to check.

Files on disk:  RC_DIR/<load id>/ratecon.pdf          the rate con of a load (loads.ratecon_file)
                RC_DIR/pending/<token>.pdf (+ .name)   a PDF attached to a form that isn't saved yet (kept 1 day)
"""
import logging
import os
import re
import secrets
import time
from datetime import date
from pathlib import Path

import psycopg
from fastapi import APIRouter, File, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool
from urllib.parse import quote

from . import apptimes, auth, brokers, checks, config, db, dispatch, loadstore, routing

log = logging.getLogger("newload")
router = APIRouter()

MAX_STOPS = 20
_TOKEN = re.compile(r"^[a-f0-9]{32}$")


def _web():
    from . import web
    return web


# --------------------------------------------------------------------------- the PDF on the server

def _max_bytes() -> int:
    return config.MAX_UPLOAD_MB * 1024 * 1024


def is_pdf(data: bytes) -> bool:
    return data[:5] == b"%PDF-"


def _clean_name(name: str | None) -> str:
    n = os.path.basename((name or "").replace("\\", "/")).strip() or "ratecon.pdf"
    n = re.sub(r"[\x00-\x1f]", "", n)[:120]
    return n if n.lower().endswith(".pdf") else n + ".pdf"


def _pending_dir() -> Path:
    p = Path(config.RC_DIR) / "pending"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _clean_pending() -> None:
    """PDFs attached to a form nobody saved go away after a day (only this app's own pending folder)."""
    try:
        cut = time.time() - 86400
        for f in _pending_dir().iterdir():
            if f.is_file() and f.stat().st_mtime < cut:
                f.unlink()
    except OSError as e:
        log.warning("pending rate cons: %s", e)


def keep_pending(data: bytes, name: str | None) -> str:
    _clean_pending()
    token = secrets.token_hex(16)
    d = _pending_dir()
    (d / f"{token}.pdf").write_bytes(data)
    (d / f"{token}.name").write_text(_clean_name(name))
    return token


def pending(token: str | None) -> tuple[bytes, str] | None:
    if not token or not _TOKEN.match(token):
        return None
    d = _pending_dir()
    try:
        return (d / f"{token}.pdf").read_bytes(), (d / f"{token}.name").read_text()
    except OSError:
        return None


def _drop_pending(token: str | None) -> None:
    if token and _TOKEN.match(token):
        for ext in ("pdf", "name"):
            try:
                (_pending_dir() / f"{token}.{ext}").unlink()
            except OSError:
                pass


def save_ratecon(load_id: int, data: bytes, name: str | None) -> None:
    """The load's rate con (a new one replaces the one before - on the server only)."""
    d = Path(config.RC_DIR) / str(int(load_id))
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / "ratecon.pdf.part"
    tmp.write_bytes(data)
    os.replace(tmp, d / "ratecon.pdf")
    with db.conn() as c:
        c.execute("UPDATE loads SET ratecon_file = %s, ratecon_name = %s, updated_at = now() WHERE id = %s",
                  (str(d / "ratecon.pdf"), _clean_name(name), load_id))


def ratecon(load_id: int) -> tuple[bytes, str] | None:
    """(PDF, file name) of a rate con attached in the app, or None. v5.3.22: our own load (we are the broker) → the RC
    the app makes from the load (always the current one)."""
    with db.conn() as c:
        r = c.execute("SELECT ratecon_file, ratecon_name, own_load FROM loads WHERE id = %s", (load_id,)).fetchone()
    if r and r["own_load"]:
        from . import owndocs
        try:
            return owndocs.ratecon(load_id)
        except Exception as e:  # noqa: BLE001
            log.warning("own RC for load %s: %s", load_id, e)
            return None
    if not r or not r["ratecon_file"]:
        return None
    p = os.path.abspath(r["ratecon_file"])
    if not p.startswith(os.path.abspath(config.RC_DIR) + os.sep):
        return None
    try:
        return Path(p).read_bytes(), r["ratecon_name"] or "ratecon.pdf"
    except OSError:
        return None


def pdf_response(data: bytes, name: str) -> Response:
    return Response(data, media_type="application/pdf",
                    headers={"Content-Disposition": f"inline; filename=\"{quote(name)}\"", "Cache-Control": "private, no-store"})


# --------------------------------------------------------------------------- the form

def _blank_stop(kind: str) -> dict:
    return {"kind": kind, "name": "", "addr": "", "date": "", "t_from": "", "t_to": "", "city": "", "state": "", "po": "", "phone": ""}


OWN_KEYS = ("cust_name", "cust_addr", "cust_phone", "commodity", "pieces", "equipment", "temp_req", "doc_note")   # v5.3.22


def blank() -> dict:
    return {"driver_id": "", "truck_id": "", "trailer_id": "", "bill": "", "ref": "", "broker": "", "broker_mc": "", "rate": "",
            "weight": "", "note": "", "stops": [_blank_stop("pickup"), _blank_stop("drop")], "pdf_token": "", "pdf_name": "",
            "own_load": False, **{k: "" for k in OWN_KEYS}}


def _hm(v: str) -> str:
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})(?::\d{2})?\s*", v or "")
    return f"{int(m.group(1)):02d}:{m.group(2)}" if m and int(m.group(1)) < 24 and int(m.group(2)) < 60 else ""


def from_post(form) -> dict:
    g = lambda k: (form.get(k) or "").strip()  # noqa: E731
    f = {k: g(k) for k in ("driver_id", "truck_id", "trailer_id", "bill", "ref", "broker", "rate", "weight", "pdf_token")}
    f["broker_mc"] = g("broker_mc")[:20]                                           # v5.4.3: OTR broker check
    f["note"] = (form.get("note") or "").strip()[:1000]
    f["pdf_name"] = g("pdf_name")[:120]
    f["own_load"] = form.get("own_load") == "1"                                    # v5.3.22: we are the broker
    for k in OWN_KEYS:
        f[k] = (form.get(k) or "").strip()[:1000 if k in ("doc_note", "cust_addr") else 200]
    idx = sorted({int(m.group(1)) for k in form.keys() if (m := re.fullmatch(r"stop_kind_(\d{1,3})", k))})
    f["stops"] = []
    for i in idx[:MAX_STOPS]:
        f["stops"].append({"kind": "drop" if g(f"stop_kind_{i}") == "drop" else "pickup", "name": g(f"stop_name_{i}"),
                           "addr": g(f"stop_addr_{i}"), "date": g(f"stop_date_{i}"), "t_from": _hm(g(f"stop_from_{i}")),
                           "t_to": _hm(g(f"stop_to_{i}")), "city": g(f"stop_city_{i}"), "state": g(f"stop_state_{i}")[:2],
                           "po": g(f"stop_po_{i}")[:80], "phone": g(f"stop_phone_{i}")[:40]})
    if not f["stops"]:
        f["stops"] = blank()["stops"]
    return f


def _money_txt(v) -> str:
    return "" if v is None else f"{float(v):.2f}"


def from_pdf(result: dict, keep: dict) -> dict:
    """The form filled from what the reader found on the rate con; driver / truck / trailer / note stay as chosen."""
    fields, stops, extras = loadstore.normalize(result)
    f = dict(keep)
    f.update(bill=fields.get("bill_number") or keep.get("bill", ""), ref=extras.get("customer_ref") or keep.get("ref", ""),
             broker=extras.get("broker_name") or keep.get("broker", ""),
             broker_mc=(brokers.clean_mc(result.get("broker_mc")) or keep.get("broker_mc", "")) if isinstance(result, dict) else keep.get("broker_mc", ""),
             rate=_money_txt(fields.get("rate_usd")) or keep.get("rate", ""),
             weight=f"{float(fields['weight_lbs']):.0f}" if fields.get("weight_lbs") is not None else keep.get("weight", ""))
    out = []
    for s in stops[:MAX_STOPS]:
        w = apptimes.window(s)                      # v5.3.3
        a, b = w["start_time"], w["end_time"]
        addr = s.get("address") or ""
        city, state = s.get("city") or "", s.get("state") or ""
        if addr and city and state and checks.city_state(addr) == (None, None):
            addr = f"{addr}, {city}, {state}"
        elif not addr and city:
            addr = ", ".join(x for x in (city, state) if x)
        out.append({"kind": s["kind"], "name": s.get("location_name") or "", "addr": addr,
                    "date": s["stop_date"].isoformat() if s.get("stop_date") else "",
                    "t_from": a.strftime("%H:%M") if a else "", "t_to": b.strftime("%H:%M") if b else "",
                    "city": city, "state": state, "po": "", "phone": ""})
    if out:
        f["stops"] = out
    return f


def _int_or_none(v: str) -> int | None:
    return int(v) if v and v.isdigit() else None


def check(f: dict) -> tuple[list[str], dict, list[dict]]:
    """-> (problems, load fields, stops) of a filled-in form."""
    errs = []
    stops = []
    for n, s in enumerate(f["stops"], start=1):
        if not (s["name"] or s["addr"] or s["date"]):
            continue                                            # an empty row is skipped
        d = checks.parse_date(s["date"]) if s["date"] else None
        if not d:
            errs.append(f"Stop {n}: the date is missing.")
        if not (s["name"] or s["addr"]):
            errs.append(f"Stop {n}: type the company or the address.")
        tt = s["t_from"] + (f"-{s['t_to']}" if s["t_from"] and s["t_to"] else "")
        stops.append({"kind": s["kind"], "location_name": checks.clean_text(s["name"]), "address": checks.clean_text(s["addr"]),
                      "stop_date": d, "date_text": None, "time_text": tt or None,
                      "city": None if checks.city_state(s["addr"]) != (None, None) else (s["city"] or None),
                      "state": None if checks.city_state(s["addr"]) != (None, None) else ((s["state"] or "").upper() or None),
                      "po_ref": s.get("po") or None, "phone": s.get("phone") or None})
    pu = [s for s in stops if s["kind"] == "pickup"]
    dr = [s for s in stops if s["kind"] == "drop"]
    if not pu:
        errs.append("Add a pickup.")
    if not dr:
        errs.append("Add a drop.")
    if pu and dr and pu[0]["stop_date"] and dr[-1]["stop_date"] and dr[-1]["stop_date"] < pu[0]["stop_date"]:
        errs.append("The last drop is before the first pickup - check the dates.")
    bill = checks.clean_bill(f["bill"])
    if not bill:
        errs.append("Type the freight bill # / load #.")
    rate = checks.to_number(f["rate"])
    if rate is None:
        errs.append("Type the rate.")
    elif rate < 0:
        errs.append("The rate can't be below zero.")
    weight = checks.to_number(f["weight"]) if f["weight"] else None
    if f["weight"] and weight is None:
        errs.append("The weight isn't a number.")
    if f.get("own_load") and not f.get("cust_name"):
        errs.append("Our own load: type the customer (who we bill) - it goes on the invoice.")
    v = {"driver_id": _int_or_none(f["driver_id"]), "bill_number": bill, "customer_ref": checks.clean_text(f["ref"]),
         "broker_name": checks.clean_text(f["broker"]), "rate_usd": rate, "weight_lbs": weight,
         "truck_id": _int_or_none(f["truck_id"]), "trailer_id": _int_or_none(f["trailer_id"]),
         "driver_note": f["note"] or None,
         "pickup_location": pu[0]["location_name"] if pu else None, "pickup_address": pu[0]["address"] if pu else None,
         "pickup_date": pu[0]["stop_date"] if pu else None,
         "drop_location": dr[-1]["location_name"] if dr else None, "drop_address": dr[-1]["address"] if dr else None,
         "drop_date": dr[-1]["stop_date"] if dr else None}
    if f.get("own_load"):                           # v5.3.22: we are the broker - the app makes the RC, BOLs, invoice
        v["own_load"] = True
        v.update({k: (f.get(k) or None) for k in OWN_KEYS})
        if not v["broker_name"]:
            from . import money
            v["broker_name"] = money.company().get("name") or None
    return errs, v, stops


def same_load(v: dict) -> dict | None:
    """A load that is already in the app: same driver (or both unassigned) + bill # + pickup date."""
    if not (v["bill_number"] and v["pickup_date"]):
        return None
    with db.conn() as c:
        return c.execute("""SELECT id, bill_number FROM loads WHERE driver_id IS NOT DISTINCT FROM %s AND bill_number = %s
                              AND pickup_date = %s ORDER BY id LIMIT 1""",
                         (v["driver_id"], v["bill_number"], v["pickup_date"])).fetchone()


def create(v: dict, stops: list[dict], by: int | None) -> int:
    """Saves the load (edited by hand: a rate con read later never changes it). Raises psycopg UniqueViolation on a copy."""
    cols = {**v, "edited": True, "created_by": by, "assigned_by": by if v["driver_id"] else None}
    with db.conn() as c:
        if cols["driver_id"]:
            ok = c.execute("SELECT 1 FROM drivers WHERE id = %s", (cols["driver_id"],)).fetchone()
            if not ok:
                cols["driver_id"] = None
        lid = c.execute(f"""INSERT INTO loads ({", ".join(cols)}) VALUES ({", ".join("%(" + k + ")s" for k in cols)})
                            RETURNING id""", cols).fetchone()["id"]
        loadstore.replace_stops(c, lid, stops)
    return lid


# --------------------------------------------------------------------------- pages

def _page(request: Request, f: dict, errors: list[str] | None = None, dup: dict | None = None, info: str | None = None,
          status: int = 200):
    w = _web()
    with db.conn() as c:
        drv = c.execute("SELECT id, name, email, tg_chat_id FROM drivers WHERE id = %s",
                        (_int_or_none(f["driver_id"]) or 0,)).fetchone()
    r = w.render(request, "load_new.html", f=f, errors=errors or [], dup=dup, info=info, **w._pickers(),   # noqa: SLF001
                 reader_on=bool(config.GEMINI_API_KEY), max_mb=config.MAX_UPLOAD_MB,
                 next=w._safe_next(request.query_params.get("next"), "/loads"))                         # noqa: SLF001
    r.status_code = status
    return r


@router.get("/loads/new", response_class=HTMLResponse)
def new_load_form(request: Request, driver: str = ""):
    f = blank()
    if driver.isdigit():
        f["driver_id"] = driver
    return _page(request, f)


@router.post("/loads/new", response_class=HTMLResponse)
async def new_load_save(request: Request):
    form = await request.form()
    up = form.get("pdf")
    data = await up.read(_max_bytes() + 1) if up is not None and hasattr(up, "read") else b""
    name = getattr(up, "filename", None) if data else None
    return await run_in_threadpool(_save, request, form, data, name)


def _save(request: Request, form, data: bytes, name: str | None):
    w = _web()
    f = from_post(form)
    action = (form.get("action") or "create").strip()

    # the PDF: a new file wins over the one attached before (kept in pending until the load is saved)
    if data:
        if len(data) > _max_bytes():
            return _page(request, f, [f"The PDF is too big (more than {config.MAX_UPLOAD_MB} MB)."], status=400)
        if not is_pdf(data):
            return _page(request, f, ["That file isn't a PDF."], status=400)
        _drop_pending(f["pdf_token"])
        f["pdf_token"], f["pdf_name"] = keep_pending(data, name), _clean_name(name)
    if action == "remove_pdf":
        _drop_pending(f["pdf_token"])
        f["pdf_token"] = f["pdf_name"] = ""
        return _page(request, f)
    held = pending(f["pdf_token"]) if f["pdf_token"] else None
    if f["pdf_token"] and not held:
        f["pdf_token"] = f["pdf_name"] = ""
        return _page(request, f, ["The attached PDF expired - attach it again."], status=400)

    if action == "fill":
        if not held:
            return _page(request, f, ["Attach the rate con PDF first."], status=400)
        if not config.GEMINI_API_KEY:
            return _page(request, f, ["The PDF reader isn't set up (Settings → Connections → Gemini) - type the load in."], status=400)
        from . import extract
        try:
            result = extract.extract_checked(held[0], date.today())
        except Exception as e:  # noqa: BLE001
            log.warning("new load: reading the PDF failed: %s", e)
            return _page(request, f, [f"The PDF couldn't be read ({str(e)[:120]}) - type the load in."], status=400)
        filled = from_pdf(result, f)
        return _page(request, filled, info="Filled in from the PDF - check every field before you create the load.")

    errs, v, stops = check(f)
    if errs:
        return _page(request, f, errs, status=400)
    dup = same_load(v)
    if dup:
        return _page(request, f, ["This load is already in the app."], dup=dup, status=400)
    try:
        lid = create(v, stops, auth.current_id())
    except psycopg.errors.UniqueViolation:
        return _page(request, f, ["This load is already in the app."], dup=same_load(v), status=400)
    if v["broker_name"] and brokers.clean_mc(f.get("broker_mc")) and not v.get("own_load"):    # v5.4.3: remembered for OTR
        with db.conn() as c:
            brokers.ensure(c, v["broker_name"], {"mc": f["broker_mc"]})
    if held:
        save_ratecon(lid, held[0], held[1])
        _drop_pending(f["pdf_token"])
    if routing.provider():
        try:
            loadstore.route_load(lid)
        except Exception as e:  # noqa: BLE001
            log.warning("route for new load %s: %s", lid, e)
    w.flash(request, f"Load {v['bill_number']} created.")
    if action == "send":
        if not v["driver_id"]:
            w.flash(request, "Not sent - pick a driver first.", "error")
        elif not auth.allowed(w.current_user(request), "dispatch", "edit"):
            w.flash(request, "Not sent - your role can't send loads.", "error")
        else:
            with db.conn() as c:
                d = c.execute("SELECT * FROM drivers WHERE id = %s", (v["driver_id"],)).fetchone()
            via = dispatch.default_via(d) if d else []
            if not via:
                w.flash(request, "Not sent - the driver has no Telegram or email.", "error")
            for ok, m in (dispatch.send_load(lid, via, True, attach_bol=bool(v.get("own_load"))) if via else []):
                w.flash(request, m, "ok" if ok else "error")
    return w.back(f"/loads/{lid}")


# --------------------------------------------------------------------------- the rate con of any load (office)

@router.get("/loads/{load_id}/ratecon")
def load_ratecon(load_id: int):
    rc = ratecon(load_id)
    if not rc:
        return Response("No rate con attached in the app.", status_code=404)
    return pdf_response(*rc)


@router.post("/loads/{load_id}/ratecon")
async def load_ratecon_attach(request: Request, load_id: int, pdf: UploadFile = File(...)):
    w = _web()
    data = await pdf.read(_max_bytes() + 1)
    if not data or len(data) > _max_bytes() or not is_pdf(data):
        w.flash(request, "That file isn't a PDF (or it's too big).", "error")
    else:
        with db.conn() as c:
            there = c.execute("SELECT 1 FROM loads WHERE id = %s", (load_id,)).fetchone()
        if there:
            await run_in_threadpool(save_ratecon, load_id, data, pdf.filename)
            w.flash(request, "Rate con attached (kept in the app).")
    nxt = w._safe_next(request.query_params.get("next"), f"/loads/{load_id}/edit")                        # noqa: SLF001
    return w.back(nxt)
