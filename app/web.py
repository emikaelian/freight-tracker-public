"""Web interface: Today, Loads, Fleet, Reports and Settings (v4)."""
import csv
import io
import json
import os
import logging
import re
import secrets
import time as _time
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote, quote_plus, urlencode, urlparse
from zoneinfo import ZoneInfo

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool
from starlette.middleware.sessions import SessionMiddleware

import httpx
import psycopg

from . import accounts, apptimes, auth, docmove, loaddocs, newload, bol_drive, driverapp, bol_watch, bols, board, chat, checks, config, db, dispatch, drive, driverdocs, eld, fuel, kpi, lateextra, live, owndocs, brokers, fmcsa, otr, otrsend, otrwatch, bgjobs, loadstore, mailer, money, paysheet, routing, shipper, sms, telegram, timezones, vault, yard

BASE = Path(__file__).parent
app = FastAPI(title="Freight Tracker", docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
templates = Jinja2Templates(directory=BASE / "templates")

TZ = ZoneInfo(config.APP_TIMEZONE)


def _today() -> date:
    return datetime.now(TZ).date()


# --------------------------------------------------------------------------- template helpers

def _money(v):
    if v is None:
        return "—"
    v = Decimal(v)
    return f"−${-v:,.2f}" if v < 0 else f"${v:,.2f}"


def _num(v):
    return "—" if v is None else f"{Decimal(v):,.0f}"


def _d(v, fmt="%m/%d/%Y"):
    if isinstance(v, datetime) and v.tzinfo:   # stored in UTC -> show in business timezone
        v = v.astimezone(TZ)
    return "—" if not v else v.strftime(fmt)


def _maps(addr):
    return "https://www.google.com/maps/search/?api=1&query=" + quote_plus(addr) if addr else None


def _ymd(v):
    """'2026-09-22' (dates inside JSON) or a date -> 09/22/2026"""
    if not v:
        return "—"
    if isinstance(v, str):
        try:
            v = date.fromisoformat(v[:10])
        except ValueError:
            return v
    return v.strftime("%m/%d/%Y")


def _miles(v):
    return "—" if v is None else f"{Decimal(str(v)):,.0f}"


def _rpm(v):
    return "—" if v is None else f"${Decimal(str(v)):,.2f}"


templates.env.tests["startingwith"] = lambda v, prefix: isinstance(v, str) and v.startswith(prefix)
def _dt(v, fmt="%m/%d %I:%M %p"):
    """A timestamp in office time, e.g. 10/12 4:05 PM."""
    if not v:
        return ""
    return v.astimezone(ZoneInfo(config.APP_TIMEZONE)).strftime(fmt).replace(" 0", " ")


# v5.3.17 (owner): ✉ Gmail - opens the company's Gmail (Settings → Company) searching a load's # (and its Ref #)
_GMAIL = {"at": 0.0, "acct": ""}
GMAIL_RX = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def gmail_account() -> str:
    if _time.monotonic() - _GMAIL["at"] > 30:
        with db.conn() as c:
            row = c.execute("SELECT value FROM settings WHERE key = 'gmail_account'").fetchone()
        _GMAIL.update(at=_time.monotonic(), acct=((row and row["value"]) or "").strip())
    return _GMAIL["acct"]


def gmail_url(bill, ref=None) -> str | None:
    """The Gmail search for a load: "9516063" OR "IN-31903", in the company's mailbox. None = not set up / no load #."""
    acct = gmail_account()
    bill = str(bill or "").strip()
    if not acct or not bill:
        return None
    terms = [bill] + ([str(ref).strip()] if ref and str(ref).strip() and str(ref).strip() != bill else [])
    q = " OR ".join('"' + t.replace('"', "") + '"' for t in terms)
    return f"https://mail.google.com/mail/?authuser={quote(acct, safe='')}#search/{quote(q, safe='')}"


templates.env.globals["gmail_url"] = gmail_url

templates.env.filters.update(money=_money, num=_num, d=_d, maps=_maps, ymd=_ymd, miles=_miles, rpm=_rpm, dt=_dt,
                             fulladdr=lambda s: loadstore.full_address(dict(s)))


def render(request: Request, name: str, **ctx):
    f = request.session.pop("flash", None)
    ctx["flashes"] = f if isinstance(f, list) else ([f] if f else [])
    path = request.url.path
    ctx["path"] = path
    ctx["live_on"] = config.LIVE_UPDATES
    ctx["here"] = path + (f"?{request.url.query}" if request.url.query else "")
    ctx["area"] = next((a for prefixes, a in AREAS if path.startswith(prefixes)), "today")
    counts = board.counts()
    ctx.setdefault("counts", counts)
    ctx["nav_unassigned"] = counts["unassigned"]
    ctx["nav_review"] = counts["review"] + counts["failed"] + counts["drive_errors"] + counts.get("twins", 0)
    ctx["nav_loads"] = counts["unassigned"] + ctx["nav_review"]
    ctx["nav_problems"] = len(board.problems())
    ctx["nav_settings"] = telegram.waiting_count()      # v4.5.3: drivers waiting for Telegram approval
    ctx["nav_bols"] = bols.review_count()
    ctx["nav_docs"] = loaddocs.new_count()                                       # v5.2: documents from the driver app, not opened yet
    ctx["nav_bols_all"] = ctx["nav_bols"] + _bols_waiting_count(fresh=True) + ctx["nav_docs"]       # v4.9.0: the menu shows all of the BOLs page
    try:                                   # v4.6: chat with drivers
        cu = chat.unread()
    except Exception:  # noqa: BLE001
        cu = {"n": 0, "unanswered": 0, "last": 0}
    ctx["nav_msgs"], ctx["chat_late"], ctx["chat_last"] = cu["n"], cu["unanswered"], cu["last"]
    ctx["chat_on"] = telegram.enabled()
    ctx["test_mode"] = config.TEST_MODE
    with db.conn() as c:
        row = c.execute("SELECT value FROM settings WHERE key = 'compact'").fetchone()
    ctx["compact"] = not row or row["value"] != "0"
    ctx["nav_key"] = _nav_key(request, ctx["area"])
    ctx["nav_pre"] = yard.waiting_count(_today())
    ctx["nav_factoring"] = money.open_count()          # delivered, not marked "Uploaded to factoring" (last 8 weeks)
    ctx.setdefault("search_q", "")
    ctx["unassigned_on"] = bool(config.UNASSIGNED_FOLDER_ID) or counts["unassigned"] > 0
    ctx["company_name"] = _company_name()
    me = current_user(request)                         # v5.0: who is signed in + what his role may do
    ctx["me"] = me
    ctx["can"] = lambda area, need="view": auth.allowed(me, area, need)
    ctx["is_super"] = bool(me and me["role_key"] == "super_admin")
    return templates.TemplateResponse(request, name, ctx)


_CO = {"at": 0.0, "name": ""}


def _company_name() -> str:
    """v4.8: under the app name in the menu (Settings → Company), read at most once a minute."""
    import time as _t
    if _t.time() - _CO["at"] > 60:
        try:
            _CO["name"], _CO["at"] = money.company().get("name") or "", _t.time()
        except Exception:  # noqa: BLE001
            _CO["at"] = _t.time()
    return _CO["name"]


def _nav_key(request: Request, area: str) -> str:
    """Which item of the left menu is lit."""
    p, q = request.url.path, request.query_params
    if p.startswith("/today") and q.get("view") == "preloads":
        return "preloads"
    if p.startswith("/shipper-list"):
        return "shipper"
    if p.startswith("/settlements/fuel"):
        return "fuel"
    if p.startswith("/loads") and q.get("tab") in ("unassigned", "review"):      # v4.8.3: their own menu items
        return q.get("tab")
    if p.startswith("/brokers"):                                              # v5.4.0: under Loads
        return "loads"
    if p.startswith("/files"):
        return "files"
    if p.startswith("/account"):
        return "account"
    if p.startswith("/messages"):
        return "messages"
    if p.startswith("/fleet/"):
        return {"map": "map", "drivers": "drivers", "trucks": "trucks", "trailers": "trailers"}.get(p.split("/")[2], "drivers")
    if p.startswith("/drivers"):
        return "drivers"
    if p.startswith("/trucks"):
        return "trucks"
    if p.startswith("/trailers"):
        return "trailers"
    return area


AREAS = [(("/loads", "/unassigned", "/review", "/brokers"), "loads"),
         (("/fleet", "/drivers", "/equipment", "/trucks", "/trailers"), "fleet"),
         (("/reports",), "reports"), (("/settings", "/files"), "settings"), (("/bols",), "bols"),
         (("/factoring",), "factoring"), (("/settlements",), "settlements"), (("/messages",), "messages")]


def is_htmx(request: Request) -> bool:
    return request.headers.get("HX-Request") == "true"


def done(request: Request, url: str, msg: str | None = None, kind: str = "ok", notes: list[str] | None = None):
    """After an action: for a button pressed on a live page answer 'refresh' + a toast, else redirect."""
    msgs = ([(msg, kind)] if msg else []) + [(n, "warn" if ("not given" in n or "changed by hand" in n or
                                                             "may have no trailer" in n) else "ok") for n in notes or []]
    if is_htmx(request):
        trig = {"refresh": True}
        if msgs:
            trig["toast"] = {"value": " ".join(m for m, _ in msgs), "kind": max((k for _, k in msgs), key=["ok", "warn", "error"].index)}
        return Response(status_code=204, headers={"HX-Trigger": json.dumps(trig)})
    for m, k in msgs:
        flash(request, m, k)
    return back(url)


def flash(request: Request, msg: str, kind: str = "ok"):
    prev = request.session.get("flash")
    prev = prev if isinstance(prev, list) else ([prev] if prev else [])
    request.session["flash"] = prev + [{"msg": msg, "kind": kind}]


def back(url: str):
    return RedirectResponse(url, status_code=303)


# --------------------------------------------------------------------------- auth

def current_user(request: Request) -> dict | None:
    """v5.0: the signed-in user (None = not signed in, or signed out / turned off / 48 h without using the app)."""
    if "user" in request.state._state:                               # noqa: SLF001 - once per request
        return request.state.user
    u = None
    uid = request.session.get("uid") if "session" in request.scope else None
    if uid:
        u = auth.get_user(uid)
        now = int(_time.time())
        # v5.1: drivers stay signed in N days without use (Settings -> Driver app) and lose access with their driver record
        driver = bool(u and u["role_key"] == "driver")
        idle = driverapp.session_seconds() if driver else auth.SESSION_IDLE
        if not u or not u["active"] or u["session_version"] != request.session.get("sv") \
                or (driver and (not u["driver_id"] or not u["driver_active"] or u["app_off_at"])) \
                or now - int(request.session.get("last") or 0) > idle:
            request.session.clear()
            if u and u["active"]:
                request.session["login_msg"] = "You were signed out - please sign in again."
            u = None
        elif now - int(request.session.get("last") or 0) > 60:
            request.session["last"] = now
            with db.conn() as c:
                c.execute("UPDATE users SET last_seen_at = now() WHERE id = %s", (uid,))
    request.state.user = u
    return u


def can(request: Request, area: str, need: str = "view") -> bool:
    return auth.allowed(current_user(request), area, need)


def _same_site(request: Request) -> bool:
    """v5.0: a form or button that changes something must come from this app's own pages."""
    host = request.headers.get("host", "")
    for h in ("origin", "referer"):
        v = request.headers.get(h)
        if v:
            return v != "null" and urlparse(v).netloc == host
    return True        # no Origin / Referer at all: not a browser sending a form from another site


@app.middleware("http")
async def require_login(request: Request, call_next):
    path = request.url.path
    area = auth.area_for(path)
    need = auth.need_for(request.method)
    if need == "edit" and not _same_site(request):
        return Response("This request came from another website and was blocked.", status_code=403)
    if not auth._READY["done"]:                                     # noqa: SLF001
        await run_in_threadpool(auth.ready)
    if area == "public":
        return await call_next(request)
    user = await run_in_threadpool(current_user, request)
    if not user:
        if is_htmx(request) or path == "/events" or request.headers.get("accept", "").startswith("application/json"):
            return Response(status_code=401, headers={"HX-Redirect": "/login"})
        # v5.1: a phone that last signed in as a driver goes to the driver sign-in (Face ID / email code)
        if area == "driver" or request.cookies.get(driverapp.DRIVER_COOKIE):
            return RedirectResponse("/d/login", status_code=303)
        nxt = path + (f"?{request.url.query}" if request.url.query else "")
        return RedirectResponse("/login" + (f"?next={quote(nxt)}" if request.method == "GET" and path not in ("/", "/today") else ""),
                                status_code=303)
    pk_ok = user["role_key"] == "driver" and path.startswith("/passkey/register/")   # ⚙ -> add Face ID on this phone
    if user["role_key"] == "driver" and area != "driver" and not pk_ok:
        # v5.1: a driver never sees an office page - back to his app (the home-screen icon opens /today)
        if request.method in ("GET", "HEAD") and not is_htmx(request):
            return RedirectResponse("/d/today", status_code=303)
        return Response("Not available in the driver app.", status_code=403)
    if not pk_ok and not auth.allowed(user, area, need):
        if is_htmx(request):
            return Response(status_code=403, headers={"HX-Trigger": json.dumps(
                {"toast": {"value": "You don't have access to do that.", "kind": "error"}})})
        return await run_in_threadpool(lambda: render(request, "no_access.html", need=need,
                                                      area_label=dict(auth.AREAS).get(area, "Users and roles")))
    token = auth.CURRENT.set(user)
    try:
        return await call_next(request)
    finally:
        auth.CURRENT.reset(token)


# added after require_login so it runs first and request.session is available there
# v5.0: the session cookie lives 48 hours and is renewed while the app is used (48 h without using it -> sign in again)
app.add_middleware(
    SessionMiddleware,
    secret_key=config.SECRET_KEY or "not-set",
    session_cookie="freight_session",
    max_age=auth.COOKIE_MAX,           # v5.1: up to 90 days; office 48 h / drivers 30 days are checked on the server
    same_site="lax",
    https_only=config.SECURE_COOKIES,
)
app.include_router(accounts.router)
app.include_router(driverapp.router)
app.include_router(newload.router)
app.include_router(loaddocs.router)          # v5.2: other documents of a load          # v5.1.1: /loads/new must come before /loads/{load_id}


@app.on_event("startup")
async def _startup():
    if not config.SECRET_KEY or len(config.SECRET_KEY) < 4:
        raise RuntimeError("Set SECRET_KEY in .env (a long random text) - it signs the login cookies")
    await run_in_threadpool(db.init_schema)
    await run_in_threadpool(auth.ready)
    await run_in_threadpool(bgjobs.stop_leftovers)       # v5.4.2: a send cut off by a restart -> "stopped"
    if config.LIVE_UPDATES:
        live.start()


@app.on_event("shutdown")
async def _shutdown():
    await live.stop()


@app.get("/nav", response_class=HTMLResponse)
def nav_menu(request: Request):
    """v5.3.12: the menu with fresh numbers (Unassigned, Needs review, BOLs…). A page without a live part asks for it when
    the data changed (live updates), so the numbers are right on every page. A message waiting for the next page stays."""
    waiting = request.session.get("flash")
    resp = render(request, "nav_only.html")
    if waiting:
        request.session["flash"] = waiting
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.get("/events")
async def events(request: Request):
    """Server-Sent Events: tells open pages that data changed."""
    if not config.LIVE_UPDATES:
        return Response(status_code=204)      # turned off: the browser stops trying
    return StreamingResponse(live.stream(request), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# --------------------------------------------------------------------------- v5.0 installable web app

MANIFEST = {
    "name": "Freight Tracker", "short_name": "Freight", "id": "/", "start_url": "/today", "scope": "/",
    "display": "standalone", "orientation": "any", "background_color": "#1e3a8a", "theme_color": "#1e3a8a",
    "description": "Loads, BOLs and drivers",
    "icons": [{"src": "/static/icons/icon-192.png", "sizes": "192x192", "type": "image/png"},
              {"src": "/static/icons/icon-512.png", "sizes": "512x512", "type": "image/png"},
              {"src": "/static/icons/maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"}],
}


@app.get("/manifest.webmanifest")
def manifest():
    return JSONResponse(MANIFEST, media_type="application/manifest+json", headers={"Cache-Control": "no-cache"})


@app.get("/sw.js")
def service_worker():
    # served from the root so it covers the whole app; never cached by the browser (updates arrive at once)
    return FileResponse(BASE / "static" / "sw.js", media_type="text/javascript",
                        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})


@app.get("/apple-touch-icon.png")
def apple_icon():
    return FileResponse(BASE / "static" / "icons" / "apple-touch-icon.png", media_type="image/png")


@app.get("/favicon.ico")
def favicon():
    return FileResponse(BASE / "static" / "icons" / "icon-192.png", media_type="image/png")


@app.get("/healthz")
def healthz():
    with db.conn() as c:
        c.execute("SELECT 1")
    return {"ok": True}


# --------------------------------------------------------------------------- dashboard

def _parse_day(s: str | None) -> date | None:
    try:
        return date.fromisoformat(s) if s else None
    except ValueError:
        return None


def _filters(request: Request) -> dict:
    q = request.query_params
    period = q.get("period", "all")          # v4.5.1: Loads shows every load by default (newest first)
    if period not in ("week", "month", "custom", "all"):
        period = "all"
    anchor = _parse_day(q.get("date")) or _today()
    date_from, date_to = _parse_day(q.get("from")), _parse_day(q.get("to"))
    prev_date = next_date = None

    if period == "custom":
        date_from = date_from or anchor.replace(day=1)
        date_to = date_to or _today()
        if date_to < date_from:
            date_from, date_to = date_to, date_from
        start, end = date_from, date_to + timedelta(days=1)
        label = f"{date_from:%m/%d/%Y} – {date_to:%m/%d/%Y}"
    else:
        start, end, label = checks.period_bounds(period, anchor)
        if period in ("week", "month"):
            prev_date = start - timedelta(days=1)   # any day in the previous period
            next_date = end                          # first day of the next period

    driver = q.get("driver", "")
    return {
        "period": period, "date": anchor, "start": start, "end": end, "label": label,
        "from": date_from or (start or anchor), "to": date_to or ((end - timedelta(days=1)) if end else anchor),
        "prev": prev_date, "next": next_date, "today": _today(),
        "driver": int(driver) if driver.isdigit() else ("none" if driver == "none" else None),
        "q": (q.get("q") or "").strip(),
        "review": q.get("review") == "1",
        "extras": q.get("extras") == "1",
        "status": q.get("status") if q.get("status") in ("booked", "loaded", "delivered", "old") else "",
    }


def _url_with(request: Request, **changes) -> str:
    """Current dashboard URL with some query parameters replaced."""
    params = dict(request.query_params)
    params.update({k: (v.isoformat() if isinstance(v, date) else v) for k, v in changes.items()})
    return request.url.path + "?" + urlencode({k: v for k, v in params.items() if v not in (None, "")})


SORTS = {
    "driver": "l.driver", "bill": "l.bill_number", "pickup": "l.pickup_date", "drop": "l.drop_date",
    "pickup_loc": "l.pickup_location", "drop_loc": "l.drop_location", "truck": "l.truck_number",
    "miles": "l.route_miles", "rate": "l.total_usd", "rpm": "l.rate_per_mile",
}

STOPS_JSON = """(SELECT json_agg(json_build_object('kind', s.kind, 'name', s.location_name,
                     'address', s.address, 'date', s.stop_date, 'leg', s.leg_miles, 'city', s.city, 'state', s.state) ORDER BY s.seq)
                   FROM stops s WHERE s.load_id = l.id) AS stops"""
CHARGES_JSON = """(SELECT json_agg(json_build_object('kind', ch.kind, 'amount', ch.amount, 'counts', ch.counts,
                     'source', ch.source) ORDER BY ch.id)
                   FROM load_charges ch WHERE ch.load_id = l.id) AS charges"""
FILES_JSON = """(SELECT json_agg(json_build_object('name', fl.name, 'link', fl.web_link,
                     'pickup_text', fl.pickup_date_text, 'drop_text', fl.drop_date_text) ORDER BY fl.uploaded_at)
                   FROM files fl WHERE fl.load_id = l.id AND NOT """ + loadstore.SUPERSEDED.replace(
    "f.load_id", "fl.load_id").replace("f.uploaded_at", "fl.uploaded_at").replace("f.raw_result", "fl.raw_result").replace(
    "f.hidden_at", "fl.hidden_at") + """
                ) AS files"""


def _sort(request: Request) -> tuple[str, str]:
    key = request.query_params.get("sort", "pickup")
    key = key if key in SORTS else "pickup"
    if "sort" not in request.query_params:
        return key, "desc"                    # newest pickups first
    direction = "desc" if request.query_params.get("dir") == "desc" else "asc"
    return key, direction


def _query_loads(f: dict, sort: tuple[str, str] = ("pickup", "asc")):
    where, args = [], []
    if f["driver"]:
        if f["driver"] == "none":
            where.append("l.driver_id IS NULL")
        else:
            where.append("l.driver_id = %s"); args.append(f["driver"])
    if f["start"]:
        where.append("l.pickup_date >= %s AND l.pickup_date < %s"); args += [f["start"], f["end"]]
    if f["q"]:
        where.append("""(l.bill_number ILIKE %s OR l.broker_name ILIKE %s OR l.truck_number ILIKE %s
                         OR l.customer_ref ILIKE %s OR l.trailer_number ILIKE %s OR l.driver ILIKE %s
                         OR EXISTS (SELECT 1 FROM stops s WHERE s.load_id = l.id
                                    AND (s.location_name ILIKE %s OR s.address ILIKE %s OR s.city ILIKE %s)))""")
        args += [f"%{f['q']}%"] * 9
    if f["review"]:
        where.append("l.review_reasons <> '{}'")
    if f.get("extras"):
        where.append("(l.extras_usd > 0 OR l.lumper_usd > 0)")
    if f.get("status"):
        where.append("l.status = %s"); args.append(f["status"])
    if f.get("ids") is not None:                       # v4.8 tabs: Waiting for BOL
        where.append("l.id = ANY(%s)"); args.append(list(f["ids"]))
    if f.get("on_day"):                                # v4.8 tabs: Today (a pickup or a drop that day)
        where.append("""(l.pickup_date = %s OR EXISTS (SELECT 1 FROM stops s WHERE s.load_id = l.id AND s.stop_date = %s))""")
        args += [f["on_day"], f["on_day"]]
    w = ("WHERE " + " AND ".join(where)) if where else ""
    col, direction = SORTS[sort[0]], sort[1].upper()

    with db.conn() as c:
        loads = c.execute(
            f"""SELECT l.*, {STOPS_JSON}, {FILES_JSON}, {CHARGES_JSON}
                  FROM loads_ext l {w}
                 ORDER BY {col} {direction} NULLS LAST, l.pickup_date, l.id""", args).fetchall()
        summary = c.execute(
            f"""SELECT l.driver_id, l.driver, count(*) AS loads, sum(l.weight_lbs) AS weight,
                       sum(l.total_usd) AS revenue, avg(l.total_usd) AS avg_rate,
                       sum(l.linehaul_usd) AS linehaul, sum(l.extras_usd) AS extras, sum(l.lumper_usd) AS lumpers,
                       sum(l.route_miles) AS miles, avg(l.route_miles) AS avg_miles,
                       sum(l.net_usd) FILTER (WHERE l.route_miles > 0) AS revenue_with_miles,
                       sum(l.route_miles) FILTER (WHERE l.total_usd IS NOT NULL) AS miles_with_rate,
                       sum(l.est_fuel) AS fuel,
                       count(*) FILTER (WHERE l.review_reasons <> '{{}}') AS flagged
                  FROM loads_ext l {w}
                 GROUP BY l.driver_id, l.driver ORDER BY l.driver""", args).fetchall()
    for s_ in summary:
        s_["rpm"] = (s_["revenue_with_miles"] / s_["miles_with_rate"]) if s_["miles_with_rate"] else None
    return loads, summary


def _status():
    with db.conn() as c:
        row = c.execute(
            """SELECT (SELECT value FROM settings WHERE key = 'collector_heartbeat') AS heartbeat,
                      (SELECT count(*) FROM files WHERE status IN ('pending', 'processing')) AS queued,
                      (SELECT count(*) FROM files WHERE status = 'failed' AND attempts < %s) AS retrying""",
            (config.MAX_ATTEMPTS,)).fetchone()
    hb = datetime.fromisoformat(row["heartbeat"]).astimezone(TZ) if row["heartbeat"] else None
    row["heartbeat"] = hb
    row["stale"] = hb is None or (datetime.now(hb.tzinfo) - hb).total_seconds() > config.POLL_SECONDS * 3 + 600
    return row


@app.get("/")
def home():
    return back("/today")


@app.get("/loads", response_class=HTMLResponse)
def loads_page(request: Request):
    tab = request.query_params.get("tab", "all")
    if tab == "unassigned":
        return render(request, "loads.html", tab=tab, **_unassigned_ctx(), **_pickers(), n_wait=len(money.fact_waiting()))
    if tab == "review":
        return render(request, "loads.html", tab=tab, **_review_ctx(), n_wait=len(money.fact_waiting()))
    tab = tab if tab in ("today", "road", "wait") else "all"
    f = _filters(request)
    if tab == "today":
        f.update(period="all", start=None, on_day=_today())
    elif tab == "road":
        f.update(period="all", start=None, status="loaded")
    elif tab == "wait":
        f.update(period="all", start=None, ids=[r["id"] for r in money.fact_waiting()])
    sort = _sort(request)
    loads, summary = _query_loads(f, sort)
    t = {k: sum((s_[k] or 0) for s_ in summary)
         for k in ("loads", "weight", "revenue", "miles", "fuel", "flagged", "revenue_with_miles", "miles_with_rate",
                   "linehaul", "extras", "lumpers")}
    t["avg_rate"] = (t["revenue"] / t["loads"]) if t["loads"] else None
    with_miles = sum(1 for l in loads if l["route_miles"])
    t["avg_miles"] = (t["miles"] / with_miles) if with_miles else None
    t["rpm"] = (t["revenue_with_miles"] / t["miles_with_rate"]) if t["miles_with_rate"] else None
    with db.conn() as c:
        drivers = c.execute("SELECT id, name FROM drivers ORDER BY name").fetchall()
    export_qs = urlencode({k: v for k, v in request.query_params.items()})

    def sort_url(key):
        d = "desc" if sort == (key, "asc") else "asc"
        return _url_with(request, sort=key, dir=d)

    try:
        n_show = max(100, min(int(request.query_params.get("n", 100)), 5000))
    except ValueError:
        n_show = 100
    more_url = _url_with(request, n=n_show + 200) if len(loads) > n_show else None
    n_all = len(loads)
    loads = loads[:n_show]
    bol = {}
    if loads:
        with db.conn() as c:
            for r in c.execute("""SELECT l.id, (SELECT count(*) FROM stops s WHERE s.load_id = l.id AND s.kind = 'drop') AS drops,
                                         (SELECT count(DISTINCT b.stop_id) FROM bols b WHERE b.load_id = l.id AND b.status = 'accepted') AS ok,
                                         EXISTS (SELECT 1 FROM bols b WHERE b.load_id = l.id AND b.status = 'accepted' AND b.all_stops) AS solo,
                                         EXISTS (SELECT 1 FROM bols b WHERE b.load_id = l.id AND b.status = 'review') AS rev
                                    FROM loads l WHERE l.id = ANY(%s)""", ([l["id"] for l in loads],)).fetchall():
                bol[r["id"]] = r
    return render(request, "loads.html", tab=tab, f=f, bol=bol, cards=kpi.loads_cards(), n_wait=len(money.fact_waiting()), loads=loads, summary=summary, totals=t, more_url=more_url, n_all=n_all,
                  drivers=drivers, status=_status(), export_qs=export_qs, sort=sort, sort_url=sort_url,
                  routing_on=bool(routing.provider()),
                  prev_url=_url_with(request, date=f["prev"]) if f["prev"] else None,
                  next_url=_url_with(request, date=f["next"]) if f["next"] else None,
                  this_url=_url_with(request, date=f["today"]))


@app.get("/export.csv")
def export_csv(request: Request):
    loads, _ = _query_loads(_filters(request), _sort(request))
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Driver", "Freight Bill #", "Broker", "Truck", "Trailer", "Stops",
                "First Pickup", "Pickup Address", "Pickup Date", "Last Drop", "Drop Address", "Drop Date",
                "Weight (lbs)", "Linehaul (USD)", "Extras (USD)", "Lumpers (USD)", "Total (USD)",
                "Charges", "Miles", "Rate/Mile (excl. lumpers)", "Est. Fuel", "Needs Review"])
    for l in loads:
        stops = " | ".join(f"{'P' if s['kind'] == 'pickup' else 'D'}: {s['name'] or ''} {s['address'] or ''}".strip()
                           for s in (l["stops"] or []))
        w.writerow([l["driver"], l["bill_number"], l["broker_name"], l["truck_number"], l["trailer_number"], stops,
                    l["pickup_location"], l["pickup_address"],
                    l["pickup_date"].isoformat() if l["pickup_date"] else "",
                    l["drop_location"], l["drop_address"],
                    l["drop_date"].isoformat() if l["drop_date"] else "",
                    l["weight_lbs"] or "", l["linehaul_usd"] if l["linehaul_usd"] is not None else "",
                    l["extras_usd"] or "", l["lumper_usd"] or "",
                    l["total_usd"] if l["total_usd"] is not None else "",
                    "; ".join(f"{loadstore.CHARGE_LABELS.get(c_['kind'], c_['kind'])} {float(c_['amount']):.2f}"
                              + ("" if c_["counts"] else " (not billed)") for c_ in (l["charges"] or [])),
                    l["route_miles"] or "",
                    l["rate_per_mile"] or "", l["est_fuel"] or "", "; ".join(l["review_reasons"])])
    name = f"loads-{_today():%Y-%m-%d}.csv"
    return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv",
                             headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.post("/sync")
def sync_now(request: Request):
    _request_sync()
    flash(request, "Sync requested — the collector will check Drive within a few seconds.")
    return back(request.headers.get("referer") or "/")


def _request_sync():
    with db.conn() as c:
        c.execute("""INSERT INTO settings (key, value) VALUES ('sync_requested', now()::text)
                     ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""")


# --------------------------------------------------------------------------- loads

def _safe_next(next_url: str | None, default: str = "/") -> str:
    return next_url if next_url and next_url.startswith("/") and not next_url.startswith("//") else default


def _hook_text(name: str, load: dict, day: date, prev: dict | None) -> str:
    t = load["preloaded_trailer_number"] or "the preloaded trailer"
    if not prev:
        return f"{name} has no earlier load in the app - {name} hooks {t} on {day:%m/%d/%Y} (today)."
    route = ""
    if prev["pu_city"] and prev["dr_city"]:
        route = f" ({prev['pu_city']} {prev['pu_state'] or ''} → {prev['dr_city']} {prev['dr_state'] or ''})"
    return (f"{name} hooks {t} on {day:%m/%d/%Y}, after dropping load "
            f"{prev['bill_number'] or '#' + str(prev['id'])}{route}.")


@app.get("/loads/{load_id}", response_class=HTMLResponse)
def load_detail(request: Request, load_id: int):
    with db.conn() as c:
        load = c.execute("SELECT * FROM loads_ext WHERE id = %s", (load_id,)).fetchone()
        if not load:
            flash(request, "Load not found", "error")
            return back("/")
        stops = c.execute("SELECT * FROM stops WHERE load_id = %s ORDER BY seq", (load_id,)).fetchall()
        all_files = c.execute(f"""SELECT f.*, (f.raw_result->>'total_rate_usd') AS pdf_total,
                                     {loadstore.SUPERSEDED} AS superseded
                                FROM files f WHERE f.load_id = %s ORDER BY f.uploaded_at""", (load_id,)).fetchall()
        files = [f_ for f_ in all_files if not f_["hidden_at"]]          # v4.6.4: removed in the app = not shown
        hidden_files = [f_ for f_ in all_files if f_["hidden_at"]]
        charges = c.execute("""SELECT * FROM load_charges WHERE load_id = %s
                               ORDER BY source DESC, array_position(%s::text[], kind), id""",
                            (load_id, list(loadstore.CHARGE_KINDS))).fetchall()
        twins = loadstore.twins(load_id)      # v4.6.11: same load # on another load of this driver
        same = None
        if load["maybe_same_as"]:
            same = c.execute("SELECT id, bill_number, pickup_date, drop_date, driver FROM loads_ext WHERE id = %s",
                             (load["maybe_same_as"],)).fetchone()
        month_start = (load["pickup_date"] or _today()).replace(day=1)
        month_end = (month_start + timedelta(days=32)).replace(day=1)
        avg = c.execute(
            """SELECT count(*) AS loads, avg(route_miles) AS miles, avg(est_fuel) AS fuel,
                      sum(net_usd) FILTER (WHERE route_miles > 0) / NULLIF(sum(route_miles) FILTER
                          (WHERE total_usd IS NOT NULL), 0) AS rpm
                 FROM loads_ext WHERE driver_id = %s AND pickup_date >= %s AND pickup_date < %s""",
            (load["driver_id"], month_start, month_end)).fetchone()
        settings = _settings(c)
        legs = board.expand(c.execute(board._LOADS + " WHERE l.id = %s", (load_id,)).fetchall())
        legs = [{**g, "route_text": f"{board._pl(g, 'pu')} → {board._pl(g, 'dr')}"} for g in legs if g["leg"]]
        drivers = c.execute("SELECT id, name FROM drivers WHERE active ORDER BY name").fetchall()
        trailers = c.execute("SELECT id, trailer_number FROM trailers WHERE active OR id = %s ORDER BY trailer_number",
                             (load["preloaded_trailer_id"],)).fetchall()
        hooks = {}
        swap = None
        if load["trailer_swap"]:
            sw = load["trailer_swap"]
            prev_ids = [e["id"] for e in sw.get("ended", [])]
            prev = c.execute("""SELECT t.trailer_number FROM trailer_assignments a JOIN trailers t ON t.id = a.trailer_id
                                 WHERE a.id = ANY(%s) AND a.driver_id = %s LIMIT 1""",
                             (prev_ids, sw["driver_id"])).fetchone() if prev_ids else None
            swap = {"start": date.fromisoformat(sw["start"]), "prev": prev["trailer_number"] if prev else None,
                    "place": sw.get("place")}
    points, count = [], {"pickup": 0, "drop": 0}
    for s_ in stops:
        count[s_["kind"]] += 1
        if s_["lat"] is not None:
            points.append({"lat": s_["lat"], "lng": s_["lng"],
                           "label": ("P" if s_["kind"] == "pickup" else "D") + str(count[s_["kind"]]),
                           "name": s_["location_name"] or s_["address"] or ""})
    board_start = _board_start()
    eld_on = bool(eld.connections())
    trip = eld.trip(load, stops) if eld_on else None
    if trip and trip.get("actual"):
        rm = float(load["route_miles"] or 0)
        trip["diff"] = round(trip["actual"] - rm) if rm else None
        trip["pct"] = round((trip["actual"] - rm) / rm * 100, 1) if rm else None
        trip["far"] = bool(rm and trip["actual"] - rm > rm * 0.05)
        trip["rpm"] = float(load["net_usd"]) / trip["actual"] if load["net_usd"] else None
    # v4.4.2: the truck now + ETA to each stop left (Leaflet map only - no Google embed)
    eta_opts = eld.eta_settings()
    live = eld.eta(load, stops, trip) if eld_on else None
    eld_warn = eld.hos_warnings(live.get("hos"), load["truck_number"], bool(live.get("moving"))) if live else []
    drive_text = eld.hours_text(float(load["route_miles"]) / eta_opts["mph"]) if load["route_miles"] else None
    return render(request, "load_detail.html", times=_times_box(load, stops, all_files),
                  otr_t=(otr_t_ := otrwatch.for_loads([load_id]).get(load_id)), otr_on=otr.enabled(),   # v5.4.3
                  otr_ok_text=otrwatch.ok_text(otr_t_["ok"]) if otr_t_ and otr_t_.get("ok") else "",     # v5.4.4
                  combine=docmove.combine_info(load) if can(request, 'loads', 'edit') else None,      # v5.3.15
                  late=lateextra.of_load(load_id), late_kinds=lateextra.KINDS,                       # v5.3.19
                  own_drops=owndocs.drops(load_id) if load["own_load"] else [],                      # v5.3.22
                  late_sug=lateextra.suggest(load_id) if can(request, 'settlements', 'edit') else None,
                  docs=loaddocs.for_load(load_id), doc_stops=loaddocs.stop_choices(load_id),
                  doc_kinds=loaddocs.KINDS, doc_amount=loaddocs.WITH_AMOUNT, trip=trip, **_pickers(), board_start=board_start, load=load, legs=legs, stops=stops, files=files,
                  hidden_files=hidden_files, avg=avg, drivers=drivers, office_tz=TZ,
                  trailers=trailers, hooks=hooks, swap=swap, charges=charges, same=same, twins=twins, pay=money.load_week(load_id),
                  labels=loadstore.CHARGE_LABELS,
                  charge_kinds=[(k, loadstore.CHARGE_LABELS[k]) for k in loadstore.CHARGE_KINDS],
                  month_start=month_start, points=points, live=live, drive_text=drive_text, eld_warn=eld_warn, settings=settings,
                  bol=_bol_drive_marks(bols.for_load(load_id)), bol_rows=[_bol_view(b) for b in _load_bols(load_id)],
                  send=_send_ctx(load), msgs=dispatch.history(load_id), today_iso=_today().isoformat(),
                  lchat=_load_chat(load),
                  routing_on=bool(routing.provider()), next=_safe_next(request.query_params.get("next")))


def _load_bols(load_id: int) -> list[dict]:
    with db.conn() as c:
        return c.execute(f"SELECT {bols._COLS} FROM {bols._FROM} WHERE b.load_id = %s ORDER BY b.received_at", (load_id,)).fetchall()


def _load_chat(load: dict) -> dict | None:
    """v4.6: the chat box on the load page (his messages about this load, and the ones not tied to a load)."""
    if not load.get("driver_id") or not telegram.enabled():
        return None
    with db.conn() as c:
        d = c.execute("SELECT * FROM drivers WHERE id = %s", (load["driver_id"],)).fetchone()
    if not d:
        return None
    msgs = [_chat_view(m) for m in chat.messages(d["id"], limit=12, load_id=load["id"])]
    return {"driver": d, "msgs": msgs, "why": chat.can_chat(d), "last_id": max((m["id"] for m in msgs), default=0),
            "quick": chat.QUICK}


def _send_ctx(load: dict) -> dict | None:
    if not load["driver_id"]:
        return None
    with db.conn() as c:
        d = c.execute("SELECT * FROM drivers WHERE id = %s", (load["driver_id"],)).fetchone()
    return {"driver": d, **dispatch.channels(d), "sms_ready": sms.enabled(), "sms_when": sms.when(),
            "sms_phone": telegram.show_phone(telegram.norm_phone(d.get("phone"))) or d.get("phone")}


@app.post("/loads/{load_id}/route")
def load_route(request: Request, load_id: int):
    if not routing.provider():
        flash(request, "Route miles are off. Set MAPS_PROVIDER and its API key in .env (see README).", "error")
        return back(f"/loads/{load_id}")
    res = loadstore.route_load(load_id)
    if res == "ok":
        flash(request, "Route recalculated.")
    else:
        flash(request, "Route failed: " + res, "error")
    return back(f"/loads/{load_id}")


@app.get("/loads/{load_id}/peek", response_class=HTMLResponse)
def load_peek(request: Request, load_id: int):
    """v4.8: a row on Loads opens the load on the side (without leaving the list)."""
    with db.conn() as c:
        l = c.execute(f"SELECT l.*, {STOPS_JSON}, {FILES_JSON} FROM loads_ext l WHERE l.id = %s", (load_id,)).fetchone()
        bl = c.execute("""SELECT b.status, b.all_stops, b.received_at, s.seq FROM bols b LEFT JOIN stops s ON s.id = b.stop_id
                           WHERE b.load_id = %s ORDER BY b.received_at""", (load_id,)).fetchall() if l else []
    if not l:
        return HTMLResponse("<p class='muted'>That load isn't there any more.</p>")
    return templates.TemplateResponse(request, "_peek.html", {"l": l, "bols": bl, "pw": money.load_week(load_id)})


@app.get("/loads/{load_id}/edit", response_class=HTMLResponse)
def load_form(request: Request, load_id: int):
    with db.conn() as c:
        load = c.execute("SELECT * FROM loads_ext WHERE id = %s", (load_id,)).fetchone()
        if not load:
            flash(request, "Load not found", "error")
            return back("/")
        stops = c.execute("SELECT * FROM stops WHERE load_id = %s ORDER BY seq", (load_id,)).fetchall()
        files = c.execute("SELECT * FROM files WHERE load_id = %s ORDER BY uploaded_at", (load_id,)).fetchall()
        drivers = c.execute("SELECT id, name FROM drivers ORDER BY name").fetchall()
        trucks = c.execute("SELECT id, unit_number FROM trucks ORDER BY unit_number").fetchall()
        trailers = c.execute("SELECT id, trailer_number FROM trailers ORDER BY trailer_number").fetchall()
    blank = {"kind": "drop", "location_name": "", "address": "", "stop_date": None, "date_text": ""}
    rows = list(stops) + [dict(blank, kind="pickup"), dict(blank)]
    return render(request, "load_edit.html", load=load, stops=rows, files=files, drivers=drivers, **_pickers(),
                  trucks=trucks, trailers=trailers, next=_safe_next(request.query_params.get("next"),
                                                                    f"/loads/{load_id}"))


@app.post("/loads/{load_id}/edit")
async def load_save(request: Request, load_id: int):
    form = await request.form()
    return await run_in_threadpool(_load_save, request, load_id, form)


def _load_save(request: Request, load_id: int, form):
    g = lambda k: (form.get(k) or "").strip()  # noqa: E731
    next_url = _safe_next(g("next"), f"/loads/{load_id}")

    stops = []
    i = 0
    while f"stop_kind_{i}" in form:
        if not form.get(f"stop_remove_{i}"):
            st = {"kind": "drop" if g(f"stop_kind_{i}") == "drop" else "pickup",
                  "location_name": checks.clean_text(g(f"stop_name_{i}")),
                  "address": checks.clean_text(g(f"stop_address_{i}")),
                  "stop_date": checks.parse_date(g(f"stop_date_{i}")),
                  "date_text": checks.clean_text(g(f"stop_text_{i}")),
                  "po_ref": g(f"stop_po_{i}")[:80] or None, "phone": g(f"stop_phone_{i}")[:40] or None}       # v5.3.22
            if f"stop_time_{i}" in form:             # v5.3.3: times typed / checked by hand
                tm = lambda k: timezones.parse_time(g(k)) if g(k) else None  # noqa: E731
                st.update(manual=True, appt_time=tm(f"stop_time_{i}"), appt_end=tm(f"stop_end_{i}"),
                          appt_end_date=checks.parse_date(g(f"stop_end_date_{i}")),
                          appt_kind=g(f"stop_kind_t_{i}") or None)
                if st["appt_end_date"] == st["stop_date"]:
                    st["appt_end_date"] = None
                if st["appt_kind"] in ("appointment", "window") or not st["appt_kind"]:
                    st["appt_kind"] = None              # worked out again from the times
            if st["location_name"] or st["address"] or st["stop_date"]:
                stops.append(st)
        i += 1
    first_pu = next((x for x in stops if x["kind"] == "pickup"), stops[0] if stops else {})
    last_dr = next((x for x in reversed(stops) if x["kind"] == "drop"), stops[-1] if stops else {})

    new_driver = int(g("driver_id")) if g("driver_id").isdigit() else None
    v = {
        "bill_number": checks.clean_bill(g("bill_number")),
        "broker_name": checks.clean_text(g("broker_name")),
        "pickup_location": first_pu.get("location_name"),
        "pickup_address": first_pu.get("address"),
        "pickup_date": first_pu.get("stop_date"),
        "drop_location": last_dr.get("location_name"),
        "drop_address": last_dr.get("address"),
        "drop_date": last_dr.get("stop_date"),
        "weight_lbs": checks.to_number(g("weight_lbs")),
        "rate_usd": checks.to_number(g("rate_usd")),
        "truck_id": int(g("truck_id")) if g("truck_id").isdigit() else None,
        "trailer_id": int(g("trailer_id")) if g("trailer_id").isdigit() else None,
    }
    if g("own_form"):                               # v5.3.22: our own load's fields (the edit page has them)
        from .newload import OWN_KEYS
        v["own_load"] = form.get("own_load") == "1"
        v.update({k: (g(k)[:1000 if k in ("doc_note", "cust_addr") else 200] or None) for k in OWN_KEYS})
    try:
        with db.conn() as c:
            old_driver = c.execute("SELECT driver_id FROM loads WHERE id = %s", (load_id,)).fetchone()["driver_id"]
            c.execute(
                f"""UPDATE loads SET {", ".join(f"{k} = %({k})s" for k in v)},
                           edited = TRUE, review_reasons = '{{}}', updated_at = now()
                     WHERE id = %(id)s""", {**v, "id": load_id})
            loadstore.replace_stops(c, load_id, stops)
    except psycopg.errors.UniqueViolation:
        flash(request, "Another load already has this driver, bill #, pickup and drop date.", "error")
        return back(f"/loads/{load_id}/edit?next={quote_plus(next_url)}")
    if new_driver != old_driver:
        notes: list[str] = []
        new_id = loadstore.assign_load(load_id, new_driver, notes=notes)
        _request_sync()
        _flash_notes(request, notes)
        if new_id != load_id:
            flash(request, "That driver already had this load — the two were merged.")
            return back(f"/loads/{new_id}")
    if routing.provider():
        with db.conn() as c:
            needs = c.execute("SELECT route_status IS NULL AS n FROM loads WHERE id = %s", (load_id,)).fetchone()
        if needs and needs["n"]:
            loadstore.route_load(load_id)
    flash(request, "Load saved and marked as reviewed.")
    return back(next_url)


@app.post("/loads/{load_id}/delete")
def load_delete(request: Request, load_id: int, next: str = Form("/")):
    with db.conn() as c:
        row = c.execute("SELECT bill_number FROM loads WHERE id = %s", (load_id,)).fetchone()
        note = loadstore.undo_trailer_swap(c, load_id)   # the driver gets their previous trailer back
        # its PDFs stay known (so they are not read again) but are marked as ignored
        c.execute("UPDATE files SET status = 'ignored', load_id = NULL WHERE load_id = %s", (load_id,))
        c.execute("DELETE FROM loads WHERE id = %s", (load_id,))
    if not row:
        flash(request, "That load is gone already.")
        return back(_safe_next(next))
    flash(request, f"Load {row['bill_number'] or load_id} deleted. Its PDF stays in Drive and won't be read again "
                   "(Rate cons → retry reads it again).")
    if note:
        _flash_notes(request, [note])
    target = _safe_next(next)
    return back("/" if target.startswith(f"/loads/{load_id}") else target)


# --------------------------------------------------------------------------- unassigned

@app.get("/unassigned")
def unassigned_redirect():
    return back("/loads?tab=unassigned")


def _unassigned_ctx() -> dict:
    with db.conn() as c:
        loads = c.execute(f"""SELECT l.*, {STOPS_JSON}, {FILES_JSON} FROM loads_ext l
                               WHERE l.driver_id IS NULL
                               ORDER BY l.pickup_date NULLS LAST, l.id""").fetchall()
        waiting = c.execute("""SELECT count(*) AS n FROM files WHERE driver_id IS NULL
                                AND status IN ('pending', 'processing', 'failed')""").fetchone()["n"]
        drivers = c.execute("SELECT id, name FROM drivers WHERE active ORDER BY name").fetchall()
        trailers = c.execute("SELECT id, trailer_number FROM trailers WHERE active ORDER BY trailer_number").fetchall()
    # v5.3.13: "It's not a new load…" - the loads a PDF may belong to (one list for every row)
    att = [dict(r, label=docmove.label(r)) for r in docmove.candidates()] if loads else []
    return dict(loads=loads, drivers=drivers, waiting=waiting, trailers=trailers, folder=config.UNASSIGNED_FOLDER_ID,
                attach_loads=att, doc_kinds=loaddocs.KINDS,
                otr_tags=otrwatch.for_loads([l["id"] for l in loads]), otr_on=otr.enabled())      # v5.4.3


def _assign(request: Request, load_ids: list[int], driver_id: int | None, hook_date=None, quiet: bool = False):
    with db.conn() as c:
        name = c.execute("SELECT name FROM drivers WHERE id = %s", (driver_id,)).fetchone() if driver_id else None
    notes: list[str] = []
    merged = sum(1 for lid in load_ids if loadstore.assign_load(lid, driver_id, hook_date, notes) != lid)
    _request_sync()
    who = name["name"] if name else "Unassigned"
    msg = f"{len(load_ids)} load(s) assigned to {who}. "
    msg += "The PDFs move to the driver's folder and get their new name within a few seconds."
    if merged:
        msg += f" {merged} matched a load the driver already had and were merged."
    if quiet:
        return msg, notes
    flash(request, msg)
    _flash_notes(request, notes)
    return merged


def _flash_notes(request: Request, notes: list[str]) -> None:
    for n in notes:
        bad = "not given" in n or "changed by hand" in n or "may have no trailer" in n
        flash(request, n, "warn" if bad else "ok")


@app.get("/loads/{load_id}/own/{what}.pdf")
def own_doc(load_id: int, what: str, stop: int = 0):
    """v5.3.22: our own load's RC / BOL of one drop (?stop=) / invoice - made from the load each time it's opened."""
    if not owndocs.is_own(load_id):
        return Response("Not one of our own loads.", status_code=404)
    try:
        if what == "rc":
            data, name = owndocs.ratecon(load_id)
        elif what == "bol":
            data, name = owndocs.bol(load_id, stop)
        elif what == "invoice":
            data, name = owndocs.invoice(load_id)
        else:
            return Response("Not found", status_code=404)
    except owndocs.DocError as e:
        return Response(str(e), status_code=404)
    from .newload import pdf_response
    return pdf_response(data, name)


@app.post("/loads/{load_id}/trailer-anyway")
def load_trailer_anyway(request: Request, load_id: int):
    """v5.3.20 (owner): the preloaded trailer swap that was held back by later trailer changes - done anyway."""
    try:
        msg = loadstore.trailer_anyway(load_id)
    except ValueError as e:
        return done(request, f"/loads/{load_id}", str(e), "error")
    return done(request, f"/loads/{load_id}", msg)


@app.post("/loads/{load_id}/assign")
def load_assign(request: Request, load_id: int, driver_id: str = Form(""), next: str = Form(""),
                hook_date: str = Form("")):
    if not driver_id.isdigit():
        flash(request, "Pick a driver.", "error")
        return back(_safe_next(next, f"/loads/{load_id}"))
    if is_htmx(request):
        msg, notes = _assign(request, [load_id], int(driver_id), checks.parse_date(hook_date), quiet=True)
        return done(request, "", msg.split(". ")[0] + ".", notes=notes)
    _assign(request, [load_id], int(driver_id), checks.parse_date(hook_date))
    return back(_safe_next(next, "/loads?tab=unassigned"))


@app.post("/loads/{load_id}/charges")
def charge_add(request: Request, load_id: int, kind: str = Form("other"), amount: str = Form(""),
               description: str = Form(""), counts: str = Form("")):
    value = checks.to_number(amount)
    if value is None or kind not in loadstore.CHARGE_KINDS:
        flash(request, "Enter an amount.", "error")
        return back(f"/loads/{load_id}#charges")
    with db.conn() as c:
        c.execute("""INSERT INTO load_charges (load_id, kind, description, amount, source, counts)
                     VALUES (%s, %s, %s, %s, 'manual', %s)""",
                  (load_id, kind, checks.clean_text(description), value, counts == "on"))
    flash(request, f"{loadstore.CHARGE_LABELS[kind]} ${float(value):,.2f} added"
                   + ("." if counts == "on" else " as a note (not counted in the total)."))
    return back(f"/loads/{load_id}#charges")


@app.post("/charges/{charge_id}/delete")
def charge_delete(request: Request, charge_id: int, load_id: int = Form(...)):
    with db.conn() as c:
        c.execute("DELETE FROM load_charges WHERE id = %s AND load_id = %s AND source = 'manual'", (charge_id, load_id))
    flash(request, "Charge removed.")
    return back(f"/loads/{load_id}#charges")


@app.post("/loads/{load_id}/apply-ratecon")
def apply_ratecon(request: Request, load_id: int, next: str = Form("")):
    loadstore.rebuild_from_files(load_id, force=True)
    _route_if_needed(load_id)
    flash(request, "Took the total, charges and stops from the newest rate con.")
    return back(_safe_next(next, f"/loads/{load_id}"))


@app.post("/loads/{load_id}/merge")
def load_merge(request: Request, load_id: int, next: str = Form("")):
    with db.conn() as c:
        row = c.execute("SELECT maybe_same_as FROM loads WHERE id = %s", (load_id,)).fetchone()
    if not row or not row["maybe_same_as"]:
        return back(_safe_next(next, f"/loads/{load_id}"))
    dst = loadstore.merge_loads(load_id, row["maybe_same_as"])
    _route_if_needed(dst)
    _request_sync()
    flash(request, "Merged: the newest rate con now sets the total and dates of this load.")
    return back(f"/loads/{dst}")


@app.post("/loads/{load_id}/merge-twin")
def load_merge_twin(request: Request, load_id: int, other: int = Form(...), next: str = Form("")):
    """v4.6.11: two loads with the same load # (a revised rate con that became its own load) -> one load.
    The older load stays; the newest rate con sets the total and dates; BOLs, what was sent and statuses are kept."""
    if other not in [t_["id"] for t_ in loadstore.twins(load_id)]:
        flash(request, "Those two loads can't be merged here.", "error")
        return back(_safe_next(next, f"/loads/{load_id}"))
    dst, src = min(load_id, other), max(load_id, other)
    dst = loadstore.merge_loads(src, dst)
    _route_if_needed(dst)
    _request_sync()
    late = lateextra.of_load(dst)
    flash(request, "Merged into one load: the newest rate con sets the total and dates; BOLs and everything sent were kept."
          + (" Added after it was paid: " + ", ".join(f"{x['kind']} ${float(x['amount']):,.2f}" for x in late) + " - on its own line." if late else ""))
    return back(_safe_next(next, f"/loads/{dst}") if next else f"/loads/{dst}")


@app.post("/loads/{load_id}/attach")
def load_attach(request: Request, load_id: int, what: str = Form("doc"), target: str = Form(""), kind: str = Form("pu_bol"),
                next: str = Form(""), page: str = Form("")):
    """v5.3.13 (owner): an Unassigned row that is not a new load - a document of another load (BOL PU, lumper…) or the
    same load (a newer rate con -> the usual merge). v5.3.15 page=1: from a load's page (⋯ → 🔀 Combine), the load may
    have a driver; afterwards the other load's page opens."""
    from_page = page == "1"
    nxt = _safe_next(next, f"/loads/{load_id}" if from_page else "/loads?tab=unassigned")
    if not target.isdigit():
        flash(request, "Pick the load it belongs to.", "error")
        return back(nxt)
    dst = int(target)
    if what == "same":
        with db.conn() as c:
            ok = c.execute("SELECT 1 FROM loads WHERE id = %s", (dst,)).fetchone()
        if not ok or dst == load_id:
            flash(request, "Pick the load it belongs to.", "error")
            return back(nxt)
        why = docmove.blocked(load_id)
        if why:
            flash(request, why, "error")
            return back(nxt)
        dst = loadstore.merge_loads(load_id, dst)
        _route_if_needed(dst)
        _request_sync()
        with db.conn() as c:
            bill = c.execute("SELECT bill_number FROM loads WHERE id = %s", (dst,)).fetchone()
        flash(request, f"Merged into load {(bill and bill['bill_number']) or dst}: this rate con is now that load's newest "
                       "one (it sets the total and dates).")
        return back(f"/loads/{dst}" if from_page else nxt)
    try:
        res = docmove.attach_as_doc(load_id, dst, kind, from_page=from_page)
    except docmove.MoveError as e:
        flash(request, str(e), "error")
        return back(nxt)
    _request_sync()
    msg = f"Attached to load {res['bill']} as {loaddocs.KINDS[kind]} - it's in that load's Documents. The load didn't change."
    if res["files"]:
        msg += (f" In Drive it moves to the driver's folder as \"{res['names'][0]}\"." if res["moves"]
                else f" In Drive it's renamed \"{res['names'][0]}\".")
    if from_page:
        msg = msg.replace("Attached to load", "Combined into load", 1) + " Its BOLs, documents and chat moved along."
    flash(request, msg)
    return back(f"/loads/{dst}" if from_page else nxt)


@app.post("/loads/{load_id}/not-twin")
def load_not_twin(request: Request, load_id: int, other: int = Form(...), next: str = Form("")):
    loadstore.not_twins(load_id, other)
    flash(request, "Kept as 2 different loads.")
    return back(_safe_next(next, f"/loads/{load_id}"))


@app.post("/loads/{load_id}/not-same")
def load_not_same(request: Request, load_id: int, next: str = Form("")):
    with db.conn() as c:
        c.execute("UPDATE loads SET maybe_same_as = NULL WHERE id = %s", (load_id,))
        loadstore.refresh_reasons(c, load_id)
    flash(request, "Kept as a separate load.")
    return back(_safe_next(next, f"/loads/{load_id}"))


def _route_if_needed(load_id: int) -> None:
    if routing.provider() and not routing.paused():
        with db.conn() as c:
            row = c.execute("SELECT route_status IS NULL AS n FROM loads WHERE id = %s", (load_id,)).fetchone()
        if row and row["n"]:
            loadstore.route_load(load_id)


@app.post("/loads/{load_id}/preload")
def load_preload(request: Request, load_id: int, trailer_id: str = Form(""), next: str = Form(""),
                 keep: str = Form("")):
    tid = int(trailer_id) if trailer_id.isdigit() else None
    if keep:            # from the Preloads page: stays a preload even with no trailer
        with db.conn() as c:
            c.execute("UPDATE loads SET preload = TRUE WHERE id = %s", (load_id,))
    notes = loadstore.set_preloaded_trailer(load_id, tid)
    with db.conn() as c:
        t = c.execute("SELECT trailer_number FROM trailers WHERE id = %s", (tid,)).fetchone() if tid else None
    return done(request, _safe_next(next, f"/loads/{load_id}"),
                f"Marked as preloaded on trailer {t['trailer_number']}." if t else "No longer marked as preloaded.",
                notes=notes)


@app.post("/loads/{load_id}/hook-date")
def load_hook_date(request: Request, load_id: int, hook_date: str = Form("")):
    d = checks.parse_date(hook_date)
    if not d:
        flash(request, "Pick a date.", "error")
    else:
        _flash_notes(request, loadstore.set_hook_date(load_id, d))
    return back(f"/loads/{load_id}")


@app.post("/loads/{load_id}/preload/state")
def load_preload_state(request: Request, load_id: int, state: str = Form(""), next: str = Form("")):
    ok, notes = loadstore.set_preload_state(load_id, state)
    label = {"scheduled": "Scheduled", "yard": "Loaded · in the yard", "hooked": "Hooked (Loaded)"}.get(state, "")
    if not ok:
        return done(request, _safe_next(next, "/today?view=preloads"), " ".join(notes) or "Not changed.", "error")
    return done(request, _safe_next(next, "/today?view=preloads"), f"Preload set to {label}.", notes=notes)


@app.post("/loads/{load_id}/preload/mark")
def load_preload_mark(request: Request, load_id: int, on: str = Form("1"), next: str = Form("")):
    notes = loadstore.mark_preload(load_id, on == "1")
    return done(request, _safe_next(next, "/today?view=preloads"),
                "Added to Preloads." if on == "1" else "Taken off Preloads.", notes=notes)


@app.post("/trailers/{trailer_id}/location")
def trailer_location(request: Request, trailer_id: int, place: str = Form(""), other: str = Form(""),
                     state: str = Form(""), note: str = Form(""), clear: str = Form(""), next: str = Form("")):
    if clear:
        loadstore.set_trailer_location(trailer_id, None, None, None)
        msg = "Location is taken from the loads again."
    else:
        where = other.strip() if place == "other" else place
        if not where and not state:
            return done(request, _safe_next(next, "/today?view=preloads"), "Pick a place or a state.", "error")
        loadstore.set_trailer_location(trailer_id, where or None, state or None, note)
        msg = "Trailer location saved."
    return done(request, _safe_next(next, "/today?view=preloads"), msg)


@app.post("/yards")
def yard_add(request: Request, name: str = Form(""), city: str = Form(""), state: str = Form("")):
    name, city = checks.clean_text(name), checks.clean_text(city)
    if not name or not city:
        flash(request, "A shipper yard needs a name and a city.", "error")
        return back("/settings#yards")
    with db.conn() as c:
        c.execute("""INSERT INTO yards (name, city, state, kind, sort)
                     VALUES (%s, %s, %s, 'shipper', (SELECT COALESCE(max(sort), 0) + 1 FROM yards))""",
                  (name, city, (state or "").strip().upper()[:2] or None))
    flash(request, f"Yard {name} added.")
    return back("/settings#yards")


@app.post("/yards/{yard_id}")
def yard_save(request: Request, yard_id: int, name: str = Form(""), city: str = Form(""), state: str = Form(""),
              delete: str = Form(""), ship_emails: str | None = Form(None)):
    with db.conn() as c:
        y = c.execute("SELECT * FROM yards WHERE id = %s", (yard_id,)).fetchone()
        if not y:
            return back("/settings#yards")
        if delete and y["kind"] != "home":
            c.execute("DELETE FROM yards WHERE id = %s", (yard_id,))
            flash(request, f"Yard {y['name']} removed.")
            return back("/settings#yards")
        name = checks.clean_text(name) or y["name"]
        c.execute("UPDATE yards SET name = %s, city = %s, state = %s WHERE id = %s",
                  (name, checks.clean_text(city), (state or "").strip().upper()[:2] or None, yard_id))
        if ship_emails is not None and y["kind"] == "shipper":     # v4.6.6: who gets the shipper list
            c.execute("UPDATE yards SET ship_emails = %s WHERE id = %s", (", ".join(mailer.addresses(ship_emails)) or None, yard_id))
    flash(request, f"Yard {name} saved.")
    return back("/settings#yards")


# --------------------------------------------------------------------------- v4.4: ELDs, parked trucks

PARK_REASONS = ("In shop", "No driver", "Driver on home time", "Other")


@app.get("/settings/eld", response_class=HTMLResponse)
def settings_eld(request: Request):
    conns = eld.connections()
    with db.conn() as c:
        vehicles = c.execute("""SELECT v.*, cn.provider, t.unit_number AS truck FROM eld_vehicles v
                                  JOIN eld_connections cn ON cn.id = v.conn_id LEFT JOIN trucks t ON t.id = v.truck_id
                                 ORDER BY v.truck_id IS NOT NULL, v.ignored, cn.id, v.name""").fetchall()
        edrivers = c.execute("""SELECT d.*, cn.provider, dr.name AS app_name FROM eld_drivers d
                                  JOIN eld_connections cn ON cn.id = d.conn_id LEFT JOIN drivers dr ON dr.id = d.driver_id
                                 WHERE d.active OR d.driver_id IS NOT NULL
                                 ORDER BY d.driver_id IS NOT NULL AND d.match_how <> 'check', d.ignored, cn.id, d.name""").fetchall()
        trucks = c.execute("SELECT id, unit_number FROM trucks WHERE active ORDER BY unit_number").fetchall()
        drivers = c.execute("SELECT id, name FROM drivers WHERE active ORDER BY name").fetchall()
    cards = []
    for cn in conns:
        env = bool(eld.env_secret(cn["provider"]))
        cards.append({**cn, "label": eld.PROVIDERS[cn["provider"]], "env": env,
                      "has_secret": bool(cn["secret_enc"]) or env,
                      "state": ("Off" if not cn["enabled"] else ("Problem" if cn["last_error"] else
                                ("Connected" if cn["last_ok_at"] else "Waiting for the first check"))),
                      "company_shown": (cn["company_id"] or "")[:8] + "…" + (cn["company_id"] or "")[-4:] if cn["company_id"] else None})
    have = {cn["provider"] for cn in conns}
    return render(request, "settings_eld.html", cards=cards, providers=eld.PROVIDERS, missing=[p_ for p_ in eld.WORKING if p_ not in have],
                  vault_ok=vault.available(), interval=eld.interval_minutes(), per_hour=eld.requests_per_hour(), eta=eld.eta_settings(),
                  vehicles=vehicles, edrivers=edrivers, trucks=trucks, all_drivers=drivers,
                  test_msg=request.session.pop("eld_test", None))


def _eld_save(request: Request, cid: int | None, provider: str, token: str, company_id: str, account_id: str):
    """Test first; save (encrypted) only when the test passes. The old token keeps working until then."""
    token, company_id, account_id = token.strip(), company_id.strip(), account_id.strip()
    if provider not in eld.WORKING:
        flash(request, "That ELD isn't supported yet.", "error")
        return back("/settings/eld")
    if not vault.available():
        flash(request, "Add APP_ENCRYPTION_KEY to the server's .env first (see README) - keys are only stored encrypted.", "error")
        return back("/settings/eld")
    with db.conn() as c:
        old = c.execute("SELECT * FROM eld_connections WHERE id = %s", (cid,)).fetchone() if cid else None
    if old and not token:                       # only the company / account ID changed: test with the saved token
        token = eld.secret(old) or ""
    if not token:
        flash(request, "Paste the token.", "error")
        return back("/settings/eld")
    ok, msg = eld.test(provider, token, company_id or None, account_id or None)
    request.session["eld_test"] = {"ok": ok, "msg": msg, "id": cid or 0}
    if not ok:
        flash(request, "Not saved: " + msg, "error")
        return back("/settings/eld")
    with db.conn() as c:
        if old:
            c.execute("""UPDATE eld_connections SET secret_enc = %s, secret_last4 = %s, company_id = %s, account_id = %s,
                                last_error = NULL, lists_at = NULL, updated_at = now(), enabled = TRUE WHERE id = %s""",
                      (vault.encrypt(token), vault.last4(token), company_id or None, account_id or None, cid))
        else:
            c.execute("""INSERT INTO eld_connections (provider, name, secret_enc, secret_last4, company_id, account_id)
                         VALUES (%s, %s, %s, %s, %s, %s)""",
                      (provider, eld.PROVIDERS[provider], vault.encrypt(token), vault.last4(token),
                       company_id or None, account_id or None))
    flash(request, msg + " Saved - trucks appear within a few minutes.")
    return back("/settings/eld")


@app.post("/eld/connections")
def eld_add(request: Request, provider: str = Form(""), token: str = Form(""), company_id: str = Form(""),
            account_id: str = Form("")):
    return _eld_save(request, None, provider, token, company_id, account_id)


@app.post("/eld/connections/{cid}")
def eld_conn(request: Request, cid: int, action: str = Form(""), token: str = Form(""), company_id: str = Form(""),
             account_id: str = Form("")):
    with db.conn() as c:
        cn = c.execute("SELECT * FROM eld_connections WHERE id = %s", (cid,)).fetchone()
    if not cn:
        return back("/settings/eld")
    if action == "replace":
        return _eld_save(request, cid, cn["provider"], token, company_id or (cn["company_id"] or ""),
                         account_id if account_id else (cn["account_id"] or ""))
    if action == "test":
        tok = eld.secret(cn)
        ok, msg = eld.test(cn["provider"], tok or "", eld.company(cn), eld.account(cn)) if tok else (False, "No token saved.")
        request.session["eld_test"] = {"ok": ok, "msg": msg, "id": cid}
        return back("/settings/eld")
    if action == "toggle":
        with db.conn() as c:
            c.execute("UPDATE eld_connections SET enabled = NOT enabled WHERE id = %s", (cid,))
        flash(request, ("Stopped: " if cn["enabled"] else "Started: ") + cn["name"])
        return back("/settings/eld")
    if action == "remove":
        with db.conn() as c:
            # the saved positions stay (IFTA); only the connection and its key go
            c.execute("UPDATE eld_connections SET enabled = FALSE, secret_enc = NULL, secret_last4 = NULL WHERE id = %s", (cid,))
        flash(request, f"{cn['name']}: key removed and collecting stopped. Saved history stays."
              + (" (A token in .env still works - remove it there too.)" if eld.env_secret(cn["provider"]) else ""))
        return back("/settings/eld")
    if action == "check":
        eld.poll(force=True)
        flash(request, "Checked the ELDs now.")
        return back(request.headers.get("referer") or "/settings/eld")
    return back("/settings/eld")


@app.post("/settings/eld/interval")
def eld_interval(request: Request, minutes: str = Form("2")):
    m = int(minutes) if minutes.isdigit() else 2
    m = max(1, min(60, m))
    with db.conn() as c:
        c.execute("""INSERT INTO settings (key, value) VALUES ('eld_interval_min', %s)
                     ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""", (str(m),))
    flash(request, f"ELDs are checked every {m} minute{'s' if m > 1 else ''}.")
    return back("/settings/eld")


@app.post("/settings/eld/eta")
def eld_eta_settings(request: Request, mph: str = Form("55"), dwell_h: str = Form("1")):
    try:
        m, d = float(mph), float(dwell_h)
    except ValueError:
        flash(request, "Enter numbers, e.g. 55 and 1.", "error")
        return back("/settings/eld#eta")
    if not (20 <= m <= 80 and 0 <= d <= 12):
        flash(request, "Speed should be 20–80 mph and time at a stop 0–12 h.", "error")
        return back("/settings/eld#eta")
    with db.conn() as c:
        for k, v in (("eta_mph", m), ("eta_dwell_h", d)):
            c.execute("""INSERT INTO settings (key, value) VALUES (%s, %s)
                         ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""", (k, f"{v:g}"))
    flash(request, f"ETAs now use {m:g} mph and {d:g} h at each stop.")
    return back("/settings/eld#eta")


@app.post("/eld/vehicles/{vid}")
def eld_vehicle_link(request: Request, vid: int, truck_id: str = Form("")):
    if truck_id == "ignore":
        eld.link_vehicle(vid, None, ignore=True)
    else:
        eld.link_vehicle(vid, int(truck_id) if truck_id.isdigit() else None)
    return done(request, "/settings/eld#link", "Saved.")


@app.post("/eld/drivers/{did}")
def eld_driver_link(request: Request, did: int, driver_id: str = Form("")):
    if driver_id == "ignore":
        eld.link_driver(did, None, ignore=True)
    else:
        eld.link_driver(did, int(driver_id) if driver_id.isdigit() else None)
    return done(request, "/settings/eld#link", "Saved.")


@app.post("/trucks/{truck_id}/park")
def truck_park(request: Request, truck_id: int, action: str = Form("park"), reason: str = Form(""),
               other: str = Form(""), until: str = Form(""), next: str = Form("")):
    here = _safe_next(next, "/fleet/map")
    with db.conn() as c:
        t = c.execute("SELECT unit_number FROM trucks WHERE id = %s", (truck_id,)).fetchone()
        if not t:
            return back(here)
        if action == "park":
            why = (other.strip() if reason == "Other" else reason) or None
            back_on = checks.parse_date(until) if until else None
            c.execute("UPDATE trucks SET park_reason = %s, park_since = %s, park_until = %s, active = TRUE WHERE id = %s",
                      (why, _today(), back_on, truck_id))
            msg = f"Truck {t['unit_number']} parked" + (f" until {back_on:%m/%d}" if back_on else "") + "."
        elif action == "back":
            c.execute("UPDATE trucks SET park_reason = NULL, park_since = NULL, park_until = NULL, active = TRUE WHERE id = %s",
                      (truck_id,))
            msg = f"Truck {t['unit_number']} is back in use."
        elif action == "off":
            c.execute("UPDATE trucks SET active = FALSE, park_reason = NULL, park_since = NULL, park_until = NULL WHERE id = %s",
                      (truck_id,))
            msg = f"Truck {t['unit_number']} turned off - no more ELD data is saved for it; its history stays."
        else:
            return back(here)
    return done(request, here, msg)


@app.post("/loads/{load_id}/eld-status")
def load_eld_status(request: Request, load_id: int, status: str = Form(...), at: str = Form(""), next: str = Form("")):
    """A suggestion from the ELD (the truck left the pickup / delivery): set the status with that time."""
    try:
        when = datetime.fromisoformat(at)
    except ValueError:
        when = None
    with db.conn() as c:
        if loadstore.get_split(c, load_id):
            return done(request, f"/loads/{load_id}", "Split loads are set leg by leg.", "error")
    notes = loadstore.set_status(load_id, status, when.astimezone(TZ).date() if when else None)
    if when:
        col = "loaded_at" if status == "loaded" else "delivered_at"
        with db.conn() as c:
            c.execute(f"UPDATE loads SET {col} = %s WHERE id = %s", (when, load_id))
            if status == "delivered":
                c.execute("UPDATE loads SET loaded_at = LEAST(loaded_at, %s) WHERE id = %s", (when, load_id))
    return done(request, _safe_next(next, f"/loads/{load_id}"),
                f"Set to {status.title()}" + (f" at {when.astimezone(TZ):%I:%M %p}".replace(' 0', ' ') if when else "") + ".",
                notes=notes)


@app.get("/reports/ifta.csv")
def ifta_csv(request: Request, q: str = ""):
    key, start, end = eld.quarter_bounds(q, _today())
    data = eld.ifta(start, end)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Truck"] + data["states"] + ["Total miles"])
    for r in data["rows"]:
        w.writerow([r["unit"]] + [f"{v:.1f}" if v else "" for v in r["cells"]] + [f"{r['total']:.1f}"])
    w.writerow(["All trucks"] + [f"{v:.1f}" for v in data["totals"]] + [f"{data['total']:.1f}"])
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="ifta-miles-{key}.csv"'})


@app.post("/unassigned/assign")
async def unassigned_assign(request: Request):
    form = await request.form()
    driver = (form.get("driver_id") or "").strip()
    ids = [int(x) for x in form.getlist("load_id") if str(x).isdigit()]
    if not driver.isdigit() or not ids:
        flash(request, "Tick at least one load and pick a driver.", "error")
        return back("/loads?tab=unassigned")
    await run_in_threadpool(_assign, request, ids, int(driver))
    return back("/loads?tab=unassigned")


# --------------------------------------------------------------------------- review & files

@app.get("/review")
def review_redirect():
    return back("/loads?tab=review")


def _review_ctx() -> dict:
    with db.conn() as c:
        loads = c.execute(
            """SELECT l.*,
                      (SELECT json_agg(json_build_object('name', fl.name, 'link', fl.web_link,
                              'pickup_text', fl.pickup_date_text, 'drop_text', fl.drop_date_text)
                              ORDER BY fl.uploaded_at DESC)
                         FROM files fl WHERE fl.load_id = l.id) AS files
                 FROM loads_ext l
                WHERE l.review_reasons <> '{}'
                ORDER BY l.pickup_date NULLS FIRST, l.id""").fetchall()
        failed = c.execute(
            """SELECT f.*, COALESCE(d.name, 'Unassigned') AS driver FROM files f LEFT JOIN drivers d ON d.id = f.driver_id
                WHERE f.status = 'failed' ORDER BY f.attempts DESC, f.uploaded_at DESC""").fetchall()
        drive_errors = c.execute(
            """SELECT f.*, COALESCE(d.name, 'Unassigned') AS driver FROM files f LEFT JOIN drivers d ON d.id = f.driver_id
                WHERE f.drive_error IS NOT NULL ORDER BY f.uploaded_at DESC""").fetchall()
    return dict(loads=loads, failed=failed, drive_errors=drive_errors, max_attempts=config.MAX_ATTEMPTS,
                twins=loadstore.review_twins())          # v5.3.19


def _times_detail() -> str:
    """v5.3.3: how often the times didn't add up in the last 30 days, and what the second look did."""
    try:
        st = apptimes.stats(30)
    except Exception:  # noqa: BLE001
        return ""
    if not st["n"]:
        return ""
    return (f" · times didn't add up on {st['n']} in 30 days" + (f", second look on {st['looked']}: fixed {st['fixed']}"
            + (f", better {st['used'] - st['fixed']}" if st['used'] > st['fixed'] else "") if st["looked"] else ""))


def _times_box(load: dict, stops: list, files: list) -> dict | None:
    """v5.3.3 "Check times": what doesn't add up, and per stop what was printed next to what was saved."""
    found = [r[len(apptimes.PREFIX):] for r in (load["review_reasons"] or []) if r.startswith(apptimes.PREFIX)]
    if not found:
        return None
    rows, n = [], {"pickup": 0, "drop": 0}
    for s_ in stops:
        n[s_["kind"]] += 1
        city = (s_["city"] or s_["location_name"] or "")
        rows.append({"label": ("P" if s_["kind"] == "pickup" else "D") + str(n[s_["kind"]]),
                     "place": ", ".join(x for x in ((city.title() if city.isupper() else city), s_["state"]) if x),
                     "printed": s_["date_text"] or "—", "saved": apptimes.fmt_window(s_),
                     "kind": apptimes.KIND_LABEL.get(s_["appt_kind"] or "", "")})
    look = None
    done = [f_ for f_ in files if f_["status"] == "done" and f_["raw_result"]]
    if done:
        info = (done[-1]["raw_result"] or {}).get("_times") or {}
        if info.get("model"):
            look = {"model": info["model"], "used": info.get("used"), "error": info.get("error")}
    return {"issues": found, "rows": rows, "look": look}


@app.post("/loads/{load_id}/times-ok")
def load_times_ok(request: Request, load_id: int):
    with db.conn() as c:
        apptimes.times_ok(c, load_id, auth.current_id())
    flash(request, "Times marked as right. The warning comes back only if the times change.")
    return back(f"/loads/{load_id}")


@app.post("/loads/{load_id}/approve")
def load_approve(request: Request, load_id: int):
    with db.conn() as c:
        newest = c.execute("""SELECT drive_file_id FROM files WHERE load_id = %s AND status = 'done'
                                 AND raw_result->>'total_rate_usd' IS NOT NULL
                               ORDER BY uploaded_at DESC NULLS LAST LIMIT 1""", (load_id,)).fetchone()
        c.execute("""UPDATE loads SET review_reasons = '{}', edited = TRUE, maybe_same_as = NULL,
                            ack_file = COALESCE(%s, ack_file), updated_at = now() WHERE id = %s""",
                  (newest["drive_file_id"] if newest else None, load_id))
    flash(request, "Marked as reviewed.")
    return back("/loads?tab=review")


@app.get("/files", response_class=HTMLResponse)
def files_page(request: Request):
    q = request.query_params
    where, args = [], []
    if q.get("driver", "").isdigit():
        where.append("f.driver_id = %s"); args.append(int(q["driver"]))
    elif q.get("driver") == "none":
        where.append("f.driver_id IS NULL")
    if q.get("status"):
        where.append("f.status = %s"); args.append(q["status"])
    w = ("WHERE " + " AND ".join(where)) if where else ""
    with db.conn() as c:
        files = c.execute(
            f"""SELECT f.*, COALESCE(d.name, 'Unassigned') AS driver, d.folder_id AS driver_folder
                  FROM files f LEFT JOIN drivers d ON d.id = f.driver_id
                {w} ORDER BY f.uploaded_at DESC NULLS LAST LIMIT 500""", args).fetchall()
        drivers = c.execute("SELECT id, name FROM drivers ORDER BY name").fetchall()
        counts = {r["status"]: r["n"] for r in c.execute(
            "SELECT status, count(*) AS n FROM files GROUP BY status").fetchall()}
    return render(request, "files.html", files=files, drivers=drivers, counts=counts,
                  unassigned_folder=config.UNASSIGNED_FOLDER_ID,
                  sel_driver=q.get("driver", ""), sel_status=q.get("status", ""))


@app.post("/files/{file_id}/retry")
def file_retry(request: Request, file_id: str):
    with db.conn() as c:
        c.execute("""UPDATE files SET status = 'pending', attempts = 0, last_error = NULL
                     WHERE drive_file_id = %s""", (file_id,))
        c.execute("""INSERT INTO settings (key, value) VALUES ('sync_requested', now()::text)
                     ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""")
    flash(request, "Queued — it will be read again in a few seconds.")
    return back(request.headers.get("referer") or "/review")


@app.post("/files/reread")
def files_reread(request: Request, driver: str = Form("")):
    """Re-reads every PDF that already produced a load (e.g. to pick up all stops)."""
    with db.conn() as c:
        args, w = [], ""
        if driver.isdigit():
            w, args = " AND driver_id = %s", [int(driver)]
        n = c.execute(f"""UPDATE files SET status = 'pending', attempts = 0, last_error = NULL
                           WHERE status = 'done' AND load_id IS NOT NULL{w}""", args).rowcount
    _request_sync()
    flash(request, f"{n} PDF(s) queued to be read again. Loads you edited by hand are not changed.")
    return back("/files")


@app.post("/files/{file_id}/ignore")
def file_ignore(request: Request, file_id: str):
    with db.conn() as c:
        c.execute("UPDATE files SET status = 'ignored' WHERE drive_file_id = %s", (file_id,))
    flash(request, "File ignored — it won't be read again.")
    return back(request.headers.get("referer") or "/review")


# --------------------------------------------------------------------------- drivers

@app.get("/drivers")
def drivers_redirect():
    return back("/fleet/drivers")


@app.get("/equipment")
def equipment_redirect():
    return back("/fleet/trucks")


@app.get("/fleet")
def fleet_home():
    return back("/fleet/drivers")


@app.get("/fleet/{tab}", response_class=HTMLResponse)
def fleet_page(request: Request, tab: str):
    if tab not in ("map", "drivers", "trucks", "trailers"):
        return back("/fleet/drivers")
    ctx = {**_drivers_ctx(), **_equipment_ctx()}
    ctx.update(n_drivers=sum(1 for d in ctx["drivers"] if d["active"]),
               n_trucks=sum(1 for t in ctx["trucks"] if t["active"]),
               n_trailers=sum(1 for t in ctx["trailers"] if t["active"]))
    if tab == "trailers":
        ctx.update(_trailer_days(request))
    if tab in ("trucks", "trailers"):              # v5.3.23: filter, use, history
        if tab == "trucks":
            parked = lambda r: bool(r["park_reason"])  # noqa: E731
        else:
            on = ctx["ton_day"] if ctx["tday_is_today"] else {}
            parked = lambda r: bool(r["parked_at"]) and not r["driver"] and r["id"] not in on  # noqa: E731
        ctx.update(_fleet_units_ctx(request, tab, ctx[tab], parked))
    if tab == "map":
        ctx["fleet"] = eld.live(_today())
        ctx["eld_conns"] = eld.connections()
        ctx["park_reasons"] = PARK_REASONS
    return render(request, "fleet.html", tab=tab, **ctx)


def _trailer_days(request: Request) -> dict:
    """Trailers page: who had each trailer on a chosen day, and every trailer's history (who, from - to)."""
    day = _parse_day(request.query_params.get("day")) or _today()
    with db.conn() as c:
        rows = c.execute("""SELECT a.*, d.name AS driver FROM trailer_assignments a JOIN drivers d ON d.id = a.driver_id
                             ORDER BY a.trailer_id, a.start_date DESC""").fetchall()
        loads = c.execute("""SELECT eff_trailer_id AS tid, count(*) AS n, max(pickup_date) AS last FROM loads_ext
                              WHERE eff_trailer_id IS NOT NULL GROUP BY eff_trailer_id""").fetchall()
        drivers = c.execute("SELECT id, name FROM drivers WHERE active ORDER BY name").fetchall()
    hist, on_day = {}, {}
    for r in rows:
        end = r["end_date"]
        r = dict(r, days=((end or _today()) - r["start_date"]).days + 1, now=end is None)
        hist.setdefault(r["trailer_id"], []).append(r)
        if r["start_date"] <= day and (end is None or end >= day) and r["trailer_id"] not in on_day:
            on_day[r["trailer_id"]] = r
    return {"tday": day, "tday_is_today": day == _today(), "thist": hist, "ton_day": on_day,
            "tloads": {r["tid"]: r for r in loads}, "tdrivers": drivers, "today_iso": _today().isoformat()}


def _drivers_ctx() -> dict:
    with db.conn() as c:
        drivers = c.execute(
            """SELECT d.*,
                      (SELECT count(*) FROM loads l WHERE l.driver_id = d.id) AS loads,
                      (SELECT count(*) FROM files f WHERE f.driver_id = d.id) AS files,
                      (SELECT count(*) FROM files f WHERE f.driver_id = d.id
                          AND f.status IN ('pending', 'processing')) AS queued,
                      (SELECT t.unit_number FROM truck_assignments a JOIN trucks t ON t.id = a.truck_id
                        WHERE a.driver_id = d.id AND a.start_date <= %(today)s
                          AND (a.end_date IS NULL OR a.end_date >= %(today)s)
                        ORDER BY a.start_date DESC LIMIT 1) AS truck,
                      (SELECT t.trailer_number FROM trailer_assignments a JOIN trailers t ON t.id = a.trailer_id
                        WHERE a.driver_id = d.id AND a.start_date <= %(today)s
                          AND (a.end_date IS NULL OR a.end_date >= %(today)s)
                        ORDER BY a.start_date DESC LIMIT 1) AS trailer
                 FROM drivers d ORDER BY d.active DESC, d.name""", {"today": _today()}).fetchall()
    return dict(drivers=drivers, sa_email=drive.service_account_email(),
                need={n["driver_id"]: n for n in board.needs()})


def _check_folder(request: Request, folder_id: str):
    try:
        name = drive.check_folder(folder_id)
        return f'Folder "{name}" is accessible.'
    except Exception as e:  # noqa: BLE001
        flash(request, "Saved, but the folder can't be opened yet: " + str(e)[:200] +
              " — share it with the service account email shown on this page.", "error")
        return None


def _unique_msg(e: Exception, what: str = "A driver with that name or folder") -> str:
    return f"{what} already exists." if "unique" in str(e).lower() or "duplicate" in str(e).lower() else str(e)[:200]


@app.post("/drivers")
def driver_add(request: Request, name: str = Form(...), folder: str = Form(...)):
    name, folder_id = name.strip(), checks.folder_id_from_input(folder)
    if not name or not folder_id:
        flash(request, "Name and folder are both required.", "error")
        return back("/fleet/drivers")
    try:
        with db.conn() as c:
            c.execute("INSERT INTO drivers (name, folder_id) VALUES (%s, %s)", (name, folder_id))
    except Exception as e:  # noqa: BLE001
        flash(request, _unique_msg(e), "error")
        return back("/fleet/drivers")
    ok = _check_folder(request, folder_id)
    if ok:
        flash(request, f"Added {name}. {ok}")
    return back("/fleet/drivers")


@app.post("/drivers/{driver_id}")
def driver_update(request: Request, driver_id: int, name: str = Form(...), folder: str = Form(...),
                  active: str = Form(""), phone: str | None = Form(None), email: str | None = Form(None),
                  notes: str | None = Form(None), bol_folder: str | None = Form(None), next: str = Form("/drivers")):
    folder_id = checks.folder_id_from_input(folder)
    bol_folder_id = (checks.folder_id_from_input(bol_folder) or None) if (bol_folder or "").strip() else None
    old_bf = None
    try:
        with db.conn() as c:
            was = c.execute("SELECT active, tg_chat_id FROM drivers WHERE id = %s", (driver_id,)).fetchone()
            c.execute("UPDATE drivers SET name = %s, folder_id = %s, active = %s, last_error = NULL WHERE id = %s",
                      (name.strip(), folder_id, active == "on", driver_id))
            if phone is not None:  # sent by the profile page
                c.execute("UPDATE drivers SET phone = %s, email = %s, notes = %s WHERE id = %s",
                          (checks.clean_text(phone), checks.clean_text(email), (notes or "").strip() or None,
                           driver_id))
            if bol_folder is not None:   # v4.6.7: his BOL folder in Drive, watched for new BOLs
                old_bf = c.execute("SELECT bol_watch_folder FROM drivers WHERE id = %s", (driver_id,)).fetchone()["bol_watch_folder"]
                c.execute("UPDATE drivers SET bol_watch_folder = %s WHERE id = %s", (bol_folder_id, driver_id))
    except Exception as e:  # noqa: BLE001
        flash(request, _unique_msg(e), "error")
        return back(_safe_next(next, "/fleet/drivers"))
    if was and was["active"] and active != "on" and was["tg_chat_id"]:
        telegram.unlink_inactive(driver_id)       # v4.5.2: an inactive driver can't use the bot
        flash(request, "He's inactive now, so his Telegram was unlinked (he was told once).")
    ok = _check_folder(request, folder_id)
    if ok:
        flash(request, f"Saved {name.strip()}. {ok}")
    if bol_folder is not None and bol_folder_id and bol_folder_id != old_bf:
        okb = _check_folder(request, bol_folder_id)
        if okb:
            flash(request, "BOL folder: " + okb + " The app looks there every 5 minutes (back 30 days the first time).")
    elif bol_folder is not None and (bol_folder or "").strip() and not bol_folder_id:
        flash(request, "That BOL folder link doesn't look right - paste the folder's address from Drive.", "error")
    return back(_safe_next(next, "/fleet/drivers"))


def _drv_cards(driver_id: int, esc: dict) -> list[dict]:
    """v4.8.1: the driver page's cards - loads, gross, last check, escrow saved (miles moved under the week list)."""
    cs = kpi.driver_cards(driver_id)
    cs[2] = kpi.card("Escrow saved", f"${esc['saved']:,.2f}",
                     (f"${esc['weekly']:,.2f} a week from his checks" if esc["weekly"] else "nothing taken each week")
                     + (f" · {'+' if esc['pending'] > 0 else '−'}${abs(esc['pending']):,.2f} on a check not paid yet" if esc["pending"] else ""),
                     None, "#escrow", delta=("", "mu"))
    return [cs[0], cs[1], cs[3], cs[2]]


def _driver_attention(d: dict, ws_pay: date) -> list[dict]:
    """v4.8: "Needs attention" on the driver page - only his things: BOLs due for the check, loads not sent,
    documents expiring, last week's check not sent."""
    out = []
    did = d["id"]
    info = money.week_info(ws_pay)
    for w in money.fact_waiting():
        if w["driver_id"] == did:
            out.append({"ic": "⏰", "text": f"{w['bill_number'] or '#' + str(w['id'])} · BOL {w.get('bols_ok', 0)}/{w.get('drops', 1)} — "
                                           + ("due Tue 2:00 PM for the check" if datetime.now(TZ) < info["deadline"] else "the BOL isn't in"),
                        "url": f"/loads/{w['id']}#bol", "btn": "Ask for BOL", "post": f"/loads/{w['id']}/ask-bol"})
    t = _today()
    with db.conn() as c:
        soon = c.execute("""SELECT l.id, l.bill_number, l.pickup_date FROM loads l WHERE l.driver_id = %s AND l.loaded_at IS NULL
                             AND l.pickup_date BETWEEN %s AND %s ORDER BY l.pickup_date""", (did, t, t + timedelta(days=1))).fetchall()
    sent = dispatch.sent_state([r["id"] for r in soon])
    for r in soon:
        st = sent.get(r["id"])
        if not st or st.get("changed"):
            out.append({"ic": "📨", "text": f"{r['bill_number'] or '#' + str(r['id'])} ({r['pickup_date']:%a}) · "
                                           + ("not sent yet" if not st else f"sent, then {st['changed']}"),
                        "url": f"/loads/{r['id']}#send", "btn": "Send"})
    for x in driverdocs.expiring(t, did):
        out.append({"ic": "📄", "text": f"{x['kind']} " + (f"expired {x['expires_on']:%m/%d/%Y}" if x["state"] == "expired"
                                                         else f"expires {x['expires_on']:%m/%d/%Y} (in {x['days']} day{'s' if x['days'] != 1 else ''})"),
                    "url": f"/drivers/{did}#docs", "btn": "Update", "bad": x["state"] == "expired"})
    s_ = money.get_settlement(did, ws_pay)
    if s_ and s_["paid_at"] and not s_["sent_at"]:
        out.append({"ic": "▦", "text": f"Week {info['no']} check is paid but not sent to him",
                    "url": f"/settlements?week={ws_pay.isoformat()}&driver={did}", "btn": "Open"})
    return out


@app.post("/drivers/{driver_id}/docs")
async def driver_doc_add(request: Request, driver_id: int, kind: str = Form("Other"), expires: str = Form(""), note: str = Form(""),
                         file: UploadFile | None = File(None)):
    """v4.8: + Add a document (CDL, medical card...) with its expiry date."""
    data = await file.read() if file is not None else b""
    if len(data) > config.MAX_UPLOAD_MB * 1024 * 1024:
        return done(request, f"/drivers/{driver_id}#docs", f"The file is over {config.MAX_UPLOAD_MB} MB.", "error")
    try:
        exp = checks.parse_date(expires) if expires else None
        driverdocs.add(driver_id, kind, exp, note, data or None, file.filename if file is not None else None)
    except ValueError as e:
        return done(request, f"/drivers/{driver_id}#docs", str(e), "error")
    return done(request, f"/drivers/{driver_id}#docs", f"{kind} saved.")


@app.post("/driver-docs/{doc_id}/edit")
def driver_doc_edit(request: Request, doc_id: int, expires: str = Form(""), note: str = Form("")):
    r = driverdocs.get(doc_id)
    if not r:
        return back("/fleet/drivers")
    driverdocs.update(doc_id, checks.parse_date(expires) if expires else None, note)
    return done(request, f"/drivers/{r['driver_id']}#docs", "Saved.")


@app.post("/driver-docs/{doc_id}/delete")
def driver_doc_delete(request: Request, doc_id: int):
    did = driverdocs.remove(doc_id)
    return done(request, f"/drivers/{did}#docs" if did else "/fleet/drivers", "Document taken off.")


@app.get("/driver-docs/{doc_id}/file")
def driver_doc_file(doc_id: int):
    r = driverdocs.get(doc_id)
    if not r or not r["file_path"] or not os.path.exists(r["file_path"]):
        return Response("That file isn't on the server.", status_code=404)
    media = "application/pdf" if r["file_path"].lower().endswith(".pdf") else None
    return FileResponse(r["file_path"], media_type=media, filename=r["file_name"] or "document", content_disposition_type="inline")


EQUIP = {  # kind -> (assignment table, equipment table, id column, number column)
    "truck": ("truck_assignments", "trucks", "truck_id", "unit_number"),
    "trailer": ("trailer_assignments", "trailers", "trailer_id", "trailer_number"),
}


@app.get("/drivers/{driver_id}", response_class=HTMLResponse)
def driver_profile(request: Request, driver_id: int):
    today = _today()
    month_start = today.replace(day=1)
    month_end = (month_start + timedelta(days=32)).replace(day=1)
    with db.conn() as c:
        d = c.execute("SELECT * FROM drivers WHERE id = %s", (driver_id,)).fetchone()
        if not d:
            flash(request, "Driver not found", "error")
            return back("/fleet/drivers")
        hist = {}
        for kind, (atab, etab, idcol, numcol) in EQUIP.items():
            hist[kind] = c.execute(
                f"""SELECT a.*, e.{numcol} AS number, e.*, a.id AS assignment_id,
                           (SELECT count(*) FROM loads l WHERE l.driver_id = a.driver_id
                               AND l.pickup_date >= a.start_date
                               AND (a.end_date IS NULL OR l.pickup_date <= a.end_date)) AS loads,
                           (a.start_date <= %(today)s AND (a.end_date IS NULL OR a.end_date >= %(today)s)) AS current
                      FROM {atab} a JOIN {etab} e ON e.id = a.{idcol}
                     WHERE a.driver_id = %(d)s ORDER BY a.start_date DESC""",
                {"d": driver_id, "today": today}).fetchall()
        stats = c.execute(
            """SELECT count(*) AS loads, sum(total_usd) AS revenue, sum(extras_usd) AS extras,
                      sum(lumper_usd) AS lumpers, sum(route_miles) AS miles,
                      sum(est_fuel) AS fuel,
                      sum(net_usd) FILTER (WHERE route_miles > 0) / NULLIF(sum(route_miles) FILTER
                          (WHERE total_usd IS NOT NULL), 0) AS rpm
                 FROM loads_ext WHERE driver_id = %s AND pickup_date >= %s AND pickup_date < %s""",
            (driver_id, month_start, month_end)).fetchone()
        trucks = c.execute("SELECT id, unit_number FROM trucks WHERE active ORDER BY unit_number").fetchall()
        trailers = c.execute("SELECT id, trailer_number FROM trailers WHERE active ORDER BY trailer_number").fetchall()
    current = {k: next((h for h in v if h["current"]), None) for k, v in hist.items()}
    # this driver's loads for one week (Mon–Sun, by pickup date), with ← → to switch weeks
    picked = _parse_day(request.query_params.get("week")) or today
    monday = picked - timedelta(days=picked.weekday())
    week = board.driver_week(driver_id, monday)
    wk = {"start": monday, "end": monday + timedelta(days=6), "loads": len(week),
          "revenue": sum((l["total_usd"] or 0) for l in week), "miles": sum((l["route_miles"] or 0) for l in week),
          "prev": f"/drivers/{driver_id}?week={(monday - timedelta(days=7)).isoformat()}#loads",
          "next": f"/drivers/{driver_id}?week={(monday + timedelta(days=7)).isoformat()}#loads",
          "this": f"/drivers/{driver_id}#loads", "is_this": monday <= today < monday + timedelta(days=7)}
    # "All loads" tab: every load of the driver, search + status buttons, by month, 10 more at a time
    q = request.query_params
    tab = "all" if q.get("loads") == "all" else "week"
    al = None
    if tab == "all":
        rows = board.driver_loads(driver_id)
        st = q.get("st") if q.get("st") in ("booked", "loaded", "delivered") else "all"
        text = (q.get("q") or "").strip()
        counts = {k: sum(1 for r in rows if k == "all" or r["status"] == k) for k in ("all", "booked", "loaded", "delivered")}
        def hit(r):
            hay = " ".join(str(x or "") for x in (r["bill_number"], r["route"], r["truck_number"], r["trailer_number"])).lower()
            return all(w in hay for w in text.lower().split())
        found = [r for r in rows if (st == "all" or r["status"] == st) and (not text or hit(r))]
        try:
            n = max(10, min(int(q.get("n", 10)), 1000))
        except ValueError:
            n = 10
        months, seen = [], {}
        for r in found[:n]:
            key = (r["pickup_date"] or date.min).replace(day=1) if r["pickup_date"] else None
            if key not in seen:
                inm = [x for x in found if ((x["pickup_date"] or date.min).replace(day=1) if x["pickup_date"] else None) == key]
                seen[key] = {"label": key.strftime("%B %Y") if key else "No pickup date", "rows": [],
                             "count": len(inm), "revenue": sum(x["total_usd"] or 0 for x in inm),
                             "miles": sum(x["route_miles"] or 0 for x in inm)}
                months.append(seen[key])
            seen[key]["rows"].append(r)
        def url(**ch):
            p = {"loads": "all", "q": text, "st": st, **ch}
            return f"/drivers/{driver_id}?" + urlencode({k: v for k, v in p.items() if v and v != "all" or k == "loads"}) + "#loads"
        al = {"months": months, "total": len(rows), "found": len(found), "q": text, "st": st,
              "revenue": sum(x["total_usd"] or 0 for x in found), "left": max(0, len(found) - n),
              "more_url": url(n=n + 10),
              "chips": [{"key": k, "label": lab, "n": counts[k], "on": st == k, "url": url(st=k)}
                        for k, lab in (("all", "All"), ("booked", "Booked"), ("loaded", "Loaded"), ("delivered", "Delivered"))]}
    else:
        with db.conn() as c:
            al = {"total": c.execute("""SELECT (SELECT count(*) FROM loads WHERE driver_id = %(d)s)
                                             + (SELECT count(*) FROM load_splits WHERE leg2_driver_id = %(d)s) AS n""",
                                     {"d": driver_id}).fetchone()["n"]}
    ws_pay = money.default_week()
    with db.conn() as c:
        checks_ = c.execute("""SELECT week_start, paid_at, sent_at, paid_totals FROM settlements WHERE driver_id = %s
                                ORDER BY week_start DESC LIMIT 12""", (driver_id,)).fetchall()
    for x in checks_:
        t_ = (x["paid_totals"] or {}).get("t", {}) if x["paid_at"] else {}
        x["check"] = Decimal(t_["check"]) if t_.get("check") else None
        x["gross"] = Decimal(t_["gross"]) if t_.get("gross") else None
        x["n"] = len((x["paid_totals"] or {}).get("rev", [])) if x["paid_at"] else None
    return render(request, "driver.html", d=d, hist=hist, current=current, stats=stats, trucks=trucks,
                  app=driverapp.app_state(driver_id),          # v5.1: the driver app card
                  cards=_drv_cards(driver_id, esc_ := money.escrow_book(driver_id)), esc=esc_,
                  esc_weeks=_week_opts(ws_pay, back=1, ahead=2), addr=paysheet._addr(d.get("address")), attention=_driver_attention(d, ws_pay), docs=driverdocs.of_driver(driver_id, today),
                  doc_kinds=driverdocs.KINDS, checks_list=checks_, ws_pay=ws_pay, ws_info=money.week_info(ws_pay),
                  bd_on=bol_drive.connected(), bd_folder=bol_drive.folder_link(d.get("bol_drive_folder")), bd_name=bol_drive.folder_name(d["name"]),
                  trailers=trailers, week=week, wk=wk, month_start=month_start, today=today, tab=tab, al=al,
                  away=board.driver_away(driver_id), hos=(hz_ := eld.hos_by_driver([driver_id]).get(driver_id)),
                  tg=_tg_ctx(d), chan=dispatch.channels(d),
                  hos_warn=eld.hos_warnings(hz_, _current_unit(driver_id)), **_pickers())


def _tg_invite(d: dict) -> str | None:
    """sms: link with the bot's address, for a driver who isn't linked yet."""
    bot = telegram.link_url(cached=True) if telegram.enabled() else None
    if not bot or not d.get("phone"):
        return None
    body = f"Connect to dispatch on Telegram: {bot} - press Start and share your phone."
    return f"sms:{d['phone']}?&body={quote(body)}"


def _tg_phone_state(d: dict) -> str:
    if d.get("tg_how") == "approved":
        return "approved by you"
    if d.get("tg_phone") and d.get("tg_phone") == telegram.norm_phone(d.get("phone")):
        return "phone ✓ matches"
    if d.get("tg_how") == "phone":
        return "phone ✓ matches (remembered number)"
    if d.get("tg_how") == "link":
        return "by personal link"
    return "by link (before the phone check)"


def _tg_ctx(d: dict) -> dict:
    link = None
    if d.get("tg_link_code") and d.get("tg_link_expires") and d["tg_link_expires"] > datetime.now(TZ):
        link = telegram.link_url(d["tg_link_code"], cached=True) if telegram.enabled() else None
    on = telegram.enabled()
    return {"on": on, "bot": telegram.cached_username() if on else None, "link": link,
            "expires": d.get("tg_link_expires"), "linked": bool(d.get("tg_chat_id")), "ok_here": telegram.may_message(d),
            "test": config.TEST_MODE, "invite": _tg_invite(d) if on else None, "open_join": telegram.open_join() if on else False,
            "phone_check": telegram.phone_check() if on else False, "phone_state": _tg_phone_state(d),
            "phone_text": telegram.show_phone(telegram.norm_phone(d.get("phone"))) or d.get("phone")}


def _current_unit(driver_id: int) -> str | None:
    with db.conn() as c:
        r = c.execute("""SELECT t.unit_number FROM truck_assignments a JOIN trucks t ON t.id = a.truck_id
                          WHERE a.driver_id = %s AND a.end_date IS NULL ORDER BY a.start_date DESC LIMIT 1""", (driver_id,)).fetchone()
    return r["unit_number"] if r else None


@app.post("/drivers/{driver_id}/away")
def driver_away_save(request: Request, driver_id: int, start_date: str = Form(""), back_on: str = Form(""),
                     not_sure: str = Form(""), reason: str = Form(""), next: str = Form("")):
    """Sets the driver away (vacation, home time...): from start_date, back on back_on (empty / not sure = unknown)."""
    url = _safe_next(next, f"/drivers/{driver_id}")
    start = checks.parse_date(start_date) or _today()
    back = None if not_sure else checks.parse_date(back_on)
    if back and back <= start:
        return done(request, url, "'Back on' has to be after the first day away.", "error")
    reason = reason if reason in board.AWAY_REASONS else None
    with db.conn() as c:
        d = c.execute("SELECT name FROM drivers WHERE id = %s", (driver_id,)).fetchone()
        if not d:
            return done(request, url, "Driver not found.", "error")
        # one away period at a time: this replaces the current / next one
        c.execute("DELETE FROM driver_away WHERE driver_id = %s AND (back_on IS NULL OR back_on > %s)", (driver_id, _today()))
        c.execute("INSERT INTO driver_away (driver_id, start_date, back_on, reason) VALUES (%s, %s, %s, %s)",
                  (driver_id, start, back, reason))
    when = f"back {back:%a %m/%d}" if back else "back: not sure yet"
    return done(request, url, f"{d['name']} is away from {start:%a %m/%d} ({reason or 'away'}, {when}).")


@app.post("/drivers/{driver_id}/away/end")
def driver_away_end(request: Request, driver_id: int, next: str = Form("")):
    """Back now: the away period ends today (one that hasn't started yet is removed)."""
    t = _today()
    with db.conn() as c:
        d = c.execute("SELECT name FROM drivers WHERE id = %s", (driver_id,)).fetchone()
        c.execute("DELETE FROM driver_away WHERE driver_id = %s AND start_date >= %s", (driver_id, t))
        c.execute("UPDATE driver_away SET back_on = %s WHERE driver_id = %s AND start_date < %s AND (back_on IS NULL OR back_on > %s)",
                  (t, driver_id, t, t))
    return done(request, _safe_next(next, f"/drivers/{driver_id}"), f"{d['name'] if d else 'Driver'} is back.")


def _assign_equipment(kind: str, driver_id: int, equipment_id: int, start: date) -> tuple[bool, str]:
    """Gives a truck / trailer to a driver from `start` (can be a past day: drivers forget to tell).
    Ends the driver's previous one and the equipment's previous holder the day before."""
    atab, etab, idcol, numcol = EQUIP[kind]
    with db.conn() as c:
        num = c.execute(f"SELECT {numcol} AS n FROM {etab} WHERE id = %s", (equipment_id,)).fetchone()
        dname = c.execute("SELECT name FROM drivers WHERE id = %s", (driver_id,)).fetchone()
        if not num or not dname:
            return False, "Not found."
        later = c.execute(f"""SELECT a.start_date, e.{numcol} AS n FROM {atab} a JOIN {etab} e ON e.id = a.{idcol}
                               WHERE a.driver_id = %s AND a.start_date >= %s ORDER BY a.start_date LIMIT 1""",
                          (driver_id, start)).fetchone()
        if later:
            return False, (f"{dname['name']} already has {kind} {later['n']} from {later['start_date']:%m/%d/%Y}. "
                           f"Delete that one on his driver page first, or pick a later date.")
        other = c.execute(f"""SELECT a.start_date, d.name FROM {atab} a JOIN drivers d ON d.id = a.driver_id
                               WHERE a.{idcol} = %s AND a.driver_id <> %s AND a.start_date >= %s
                               ORDER BY a.start_date LIMIT 1""", (equipment_id, driver_id, start)).fetchone()
        if other:
            return False, (f"{kind.capitalize()} {num['n']} is with {other['name']} from {other['start_date']:%m/%d/%Y}. "
                           "Change that one first, or pick a later date.")
        # close this driver's current one, and the same equipment's current holder (it moved to this driver)
        c.execute(f"""UPDATE {atab} SET end_date = %(prev)s
                       WHERE (driver_id = %(d)s OR {idcol} = %(e)s)
                         AND start_date < %(start)s AND (end_date IS NULL OR end_date >= %(start)s)""",
                  {"prev": start - timedelta(days=1), "d": driver_id, "e": equipment_id, "start": start})
        c.execute(f"INSERT INTO {atab} (driver_id, {idcol}, start_date) VALUES (%s, %s, %s)",
                  (driver_id, equipment_id, start))
    return True, (f"{kind.capitalize()} {num['n']} given to {dname['name']} from {start:%m/%d/%Y}. "
                  "Loads picked up from that date use it.")


@app.post("/drivers/{driver_id}/assign")
def driver_assign(request: Request, driver_id: int, kind: str = Form(...), equipment_id: int = Form(...),
                  start_date: str = Form(...)):
    if kind not in EQUIP:
        return back(f"/drivers/{driver_id}")
    start = checks.parse_date(start_date)
    if not start:
        flash(request, "Pick a start date.", "error")
        return back(f"/drivers/{driver_id}")
    ok, msg = _assign_equipment(kind, driver_id, equipment_id, start)
    flash(request, msg, "ok" if ok else "error")
    return back(f"/drivers/{driver_id}")


@app.post("/trailers/{trailer_id}/assign")
def trailer_assign(request: Request, trailer_id: int, driver_id: str = Form(""), start_date: str = Form(""),
                   next: str = Form("")):
    nxt = _safe_next(next, "/fleet/trailers") + f"#tl-{trailer_id}"
    start = checks.parse_date(start_date)
    if not start:
        flash(request, "Pick the date.", "error")
        return back(nxt)
    if driver_id == "none":          # dropped: nobody has it from that day
        with db.conn() as c:
            n = c.execute("""UPDATE trailer_assignments SET end_date = %s
                              WHERE trailer_id = %s AND start_date < %s AND (end_date IS NULL OR end_date >= %s)""",
                          (start - timedelta(days=1), trailer_id, start, start)).rowcount
        flash(request, f"Trailer dropped: nobody has it from {start:%m/%d/%Y}." if n else "Nobody had it on that day.")
        return back(nxt)
    if not driver_id.isdigit():
        flash(request, "Pick the driver.", "error")
        return back(nxt)
    ok, msg = _assign_equipment("trailer", int(driver_id), trailer_id, start)
    flash(request, msg, "ok" if ok else "error")
    return back(nxt)


@app.post("/assignments/{kind}/{assignment_id}/delete")
def assignment_delete(request: Request, kind: str, assignment_id: int, driver_id: int = Form(...)):
    if kind in EQUIP:
        with db.conn() as c:
            c.execute(f"DELETE FROM {EQUIP[kind][0]} WHERE id = %s AND driver_id = %s", (assignment_id, driver_id))
        flash(request, "Assignment removed.")
    return back(f"/drivers/{driver_id}")


# --------------------------------------------------------------------------- equipment & settings

def _settings(c) -> dict:
    return {r["key"]: r["value"] for r in c.execute(
        "SELECT key, value FROM settings WHERE key IN ('default_mpg', 'diesel_price', 'diesel_source', 'board_start')").fetchall()}


def _equipment_ctx() -> dict:
    today = _today()
    with db.conn() as c:
        out = {}
        for kind, (atab, etab, idcol, numcol) in EQUIP.items():
            out[kind] = c.execute(
                f"""SELECT e.*, e.{numcol} AS number,
                           (SELECT d.name FROM {atab} a JOIN drivers d ON d.id = a.driver_id
                             WHERE a.{idcol} = e.id AND a.start_date <= %(t)s
                               AND (a.end_date IS NULL OR a.end_date >= %(t)s)
                             ORDER BY a.start_date DESC LIMIT 1) AS driver,
                           (SELECT a.driver_id FROM {atab} a
                             WHERE a.{idcol} = e.id AND a.start_date <= %(t)s
                               AND (a.end_date IS NULL OR a.end_date >= %(t)s)
                             ORDER BY a.start_date DESC LIMIT 1) AS driver_id,
                           {"(SELECT json_build_object('id', l.id, 'bill', l.bill_number) FROM loads l"
                            " WHERE l.preloaded_trailer_id = e.id AND l.loaded_at IS NULL"
                            " ORDER BY l.id LIMIT 1)" if kind == "trailer" else "NULL"} AS preloaded
                      FROM {etab} e ORDER BY e.active DESC, e.{numcol}""", {"t": today}).fetchall()
        settings = _settings(c)
    return dict(trucks=out["truck"], trailers=out["trailer"], settings=settings,
                eia=bool(config.EIA_API_KEY), routing_provider=routing.provider())


def _decode_vin(vin: str | None) -> dict:
    """Make / model / year from the free NHTSA vPIC VIN decoder ({} if unavailable)."""
    vin = (vin or "").strip().upper()
    if len(vin) != 17:
        return {}
    try:
        r = httpx.get(f"https://vpic.nhtsa.dot.gov/api/vehicles/DecodeVinValues/{vin}", params={"format": "json"},
                      timeout=15)
        res = (r.json().get("Results") or [{}])[0]
        year = res.get("ModelYear") or ""
        return {"make": res.get("Make") or None, "model": res.get("Model") or None,
                "year": int(year) if year.isdigit() else None}
    except Exception:  # noqa: BLE001
        return {}


def _num_or_none(s: str):
    n = checks.to_number(s)
    return n if n is not None and n > 0 else None


@app.post("/trucks")
@app.post("/trucks/{truck_id}")
def truck_save(request: Request, truck_id: int | None = None, unit_number: str = Form(...),
               vin: str = Form(""), plate: str = Form(""), mpg: str = Form(""), notes: str = Form(""),
               active: str | None = Form(None), year: str | None = Form(None), make: str | None = Form(None),
               model: str | None = Form(None), show: str = Form("")):
    here = _fleet_url("trucks", show)
    v = {"unit_number": (unit_number or "").strip().upper().replace(" ", ""),
         "vin": checks.clean_text(vin.upper()) if vin else None, "plate": checks.clean_text(plate),
         "mpg": _num_or_none(mpg), "notes": checks.clean_text(notes)}
    if active is not None or not truck_id:          # v5.3.23: the Edit box has no Active box - Retire / Bring back do that
        v["active"] = active == "on" or (active is None and not truck_id)
    typed = make is not None                        # v5.3.23: year / make / model typed on the Edit box
    if typed:
        yr = (year or "").strip()
        v.update(make=checks.clean_text(make), model=checks.clean_text(model or ""),
                 year=int(yr) if yr.isdigit() and 1950 <= int(yr) <= 2100 else None)
    if not v["unit_number"]:
        flash(request, "Unit number is required.", "error")
        return back(here)
    try:
        with db.conn() as c:
            if truck_id:
                old = c.execute("SELECT vin, make, model, year FROM trucks WHERE id = %s", (truck_id,)).fetchone()
                if not old:
                    flash(request, "That truck is not in the app any more.", "error")
                    return back(here)
                c.execute(f"""UPDATE trucks SET {", ".join(f"{k} = %({k})s" for k in v)} WHERE id = %(id)s""",
                          {**v, "id": truck_id})
            else:
                old = None
                truck_id = c.execute(f"""INSERT INTO trucks ({", ".join(v)})
                                         VALUES ({", ".join("%(" + k + ")s" for k in v)}) RETURNING id""",
                                     v).fetchone()["id"]
    except Exception as e:  # noqa: BLE001
        flash(request, _unique_msg(e, "A truck with that unit number"), "error")
        return back(here)
    msg = f"Truck {v['unit_number']} saved."
    vin_new = bool(v["vin"]) and (not old or old["vin"] != v["vin"])
    same_typed = not typed or (old and (v["make"], v["model"], v["year"]) == (old["make"], old["model"], old["year"]))
    if v["vin"] and (vin_new or not (v.get("make") if typed else (old or {}).get("make"))):
        info = _decode_vin(v["vin"])
        if info:
            with db.conn() as c:
                if vin_new and same_typed:          # a new VIN: what it decodes to (unless typed just now)
                    c.execute("UPDATE trucks SET make = %s, model = %s, year = %s WHERE id = %s",
                              (info["make"], info["model"], info["year"], truck_id))
                else:                               # only the empty ones
                    c.execute("""UPDATE trucks SET make = COALESCE(make, %s), model = COALESCE(model, %s),
                                                   year = COALESCE(year, %s) WHERE id = %s""",
                              (info["make"], info["model"], info["year"], truck_id))
            msg += f" VIN decoded: {info['year'] or ''} {info['make'] or ''} {info['model'] or ''}".rstrip()
    flash(request, msg)
    return back(here)


@app.post("/trailers")
@app.post("/trailers/{trailer_id}")
def trailer_save(request: Request, trailer_id: int | None = None, trailer_number: str = Form(...),
                 vin: str = Form(""), plate: str = Form(""), kind: str = Form(""), notes: str = Form(""),
                 active: str | None = Form(None), show: str = Form("")):
    here = _fleet_url("trailers", show)
    v = {"trailer_number": (trailer_number or "").strip().upper().replace(" ", ""),
         "vin": checks.clean_text(vin.upper()) if vin else None, "plate": checks.clean_text(plate),
         "kind": checks.clean_text(kind), "notes": checks.clean_text(notes)}
    if active is not None or not trailer_id:        # v5.3.23: the Edit box has no Active box
        v["active"] = active == "on" or (active is None and not trailer_id)
    if not v["trailer_number"]:
        flash(request, "Trailer number is required.", "error")
        return back(here)
    try:
        with db.conn() as c:
            if trailer_id:
                c.execute(f"""UPDATE trailers SET {", ".join(f"{k} = %({k})s" for k in v)} WHERE id = %(id)s""",
                          {**v, "id": trailer_id})
            else:
                c.execute(f"""INSERT INTO trailers ({", ".join(v)})
                              VALUES ({", ".join("%(" + k + ")s" for k in v)})""", v)
    except Exception as e:  # noqa: BLE001
        flash(request, _unique_msg(e, "A trailer with that number"), "error")
        return back(here)
    flash(request, f"Trailer {v['trailer_number']} saved.")
    return back(here)


# --------------------------------------------------------------------------- v5.3.23 (owner 11/18): trucks / trailers -
# filter (Active · Parked · Retired · All), History, Retire / Bring back, Delete (never used) / Delete anyway (super admin)
log = logging.getLogger("web")
FLEET_SHOW = ("active", "parked", "retired", "all")
UNIT = {"trucks": ("truck", "trucks", "unit_number", "Truck"), "trailers": ("trailer", "trailers", "trailer_number", "Trailer")}


def _fleet_url(tab: str, show: str = "") -> str:
    show = show if show in FLEET_SHOW else "active"
    return f"/fleet/{tab}" + ("" if show == "active" else f"?show={show}")


def unit_use(c, tab: str) -> dict:
    """id -> how much a truck / trailer was used: loads (count, last pickup), drivers, assignments, other links.
    A unit with nothing here was never used - it can be deleted; one that was is retired (its history stays)."""
    if tab == "trucks":
        rows = c.execute("""
            SELECT t.id,
                   (SELECT count(*) FROM truck_assignments a WHERE a.truck_id = t.id) AS n_assign,
                   (SELECT count(DISTINCT a.driver_id) FROM truck_assignments a WHERE a.truck_id = t.id) AS n_drivers,
                   EXISTS (SELECT 1 FROM loads l WHERE l.truck_id = t.id) AS on_loads,
                   EXISTS (SELECT 1 FROM truck_positions p WHERE p.truck_id = t.id) AS eld
              FROM trucks t""").fetchall()
        loads = c.execute("""SELECT eff_truck_id AS id, count(*) AS n, max(pickup_date) AS last FROM loads_ext
                              WHERE eff_truck_id IS NOT NULL GROUP BY eff_truck_id""").fetchall()
    else:
        rows = c.execute("""
            SELECT t.id,
                   (SELECT count(*) FROM trailer_assignments a WHERE a.trailer_id = t.id) AS n_assign,
                   (SELECT count(DISTINCT a.driver_id) FROM trailer_assignments a WHERE a.trailer_id = t.id) AS n_drivers,
                   EXISTS (SELECT 1 FROM loads l WHERE l.trailer_id = t.id OR l.preloaded_trailer_id = t.id) AS on_loads,
                   (t.parked_load_id IS NOT NULL
                    OR EXISTS (SELECT 1 FROM load_splits s WHERE s.empty_trailer_id = t.id OR s.loaded_trailer_id = t.id)) AS eld
              FROM trailers t""").fetchall()
        loads = c.execute("""SELECT eff_trailer_id AS id, count(*) AS n, max(pickup_date) AS last FROM loads_ext
                              WHERE eff_trailer_id IS NOT NULL GROUP BY eff_trailer_id""").fetchall()
    ln = {r["id"]: r for r in loads}
    out = {}
    for r in rows:
        n = ln.get(r["id"], {})
        n_loads = n.get("n", 0) if n else 0
        parts = []
        if n_loads:
            parts.append(f"{n_loads} load{'s' if n_loads != 1 else ''}")
        elif r["on_loads"]:
            parts.append("set on a load")
        if r["n_drivers"]:
            parts.append(f"{r['n_drivers']} driver{'s' if r['n_drivers'] != 1 else ''}")
        if r["eld"]:
            parts.append("ELD data" if tab == "trucks" else "a split load")
        out[r["id"]] = {"n_loads": n_loads, "last": n.get("last") if n else None, "n_drivers": r["n_drivers"],
                        "used": bool(n_loads or r["n_assign"] or r["on_loads"] or r["eld"]), "used_text": " · ".join(parts)}
    return out


def _fleet_units_ctx(request: Request, tab: str, rows: list, parked) -> dict:
    """The Trucks / Trailers list: use per unit, the filter and its counts, truck history."""
    show = request.query_params.get("show") or "active"
    show = show if show in FLEET_SHOW else "active"
    with db.conn() as c:
        use = unit_use(c, tab)
        hist = {}
        if tab == "trucks":
            for a in c.execute("""SELECT a.*, d.name AS driver FROM truck_assignments a JOIN drivers d ON d.id = a.driver_id
                                   ORDER BY a.truck_id, a.start_date DESC""").fetchall():
                end = a["end_date"]
                hist.setdefault(a["truck_id"], []).append(
                    dict(a, days=((end or _today()) - a["start_date"]).days + 1, now=end is None))
    rows = [dict(r, use=use.get(r["id"], {"used": False, "n_loads": 0, "used_text": ""}), parked=r["active"] and parked(r))
            for r in rows]
    counts = {"active": sum(1 for r in rows if r["active"]), "parked": sum(1 for r in rows if r["parked"]),
              "retired": sum(1 for r in rows if not r["active"]), "all": len(rows)}
    pick = {"active": lambda r: r["active"], "parked": lambda r: r["parked"],
            "retired": lambda r: not r["active"], "all": lambda r: True}[show]
    return {"units": [r for r in rows if pick(r)], "show": show, "show_counts": counts, "uhist": hist}


def _unit_get(c, tab: str, uid: int):
    kind, table, numcol, word = UNIT[tab]
    return c.execute(f"SELECT id, {numcol} AS number, active FROM {table} WHERE id = %s", (uid,)).fetchone()


def _unit_retire(request: Request, tab: str, uid: int, action: str, show: str):
    kind, table, numcol, word = UNIT[tab]
    here = _fleet_url(tab, show)
    with db.conn() as c:
        u = _unit_get(c, tab, uid)
        if not u:
            return back(here)
        if action == "back":
            c.execute(f"UPDATE {table} SET active = TRUE WHERE id = %s", (uid,))
            msg = f"{word} {u['number']} is back in the list."
        else:
            extra = ", park_reason = NULL, park_since = NULL, park_until = NULL" if tab == "trucks" else ""
            c.execute(f"UPDATE {table} SET active = FALSE{extra} WHERE id = %s", (uid,))
            msg = (f"{word} {u['number']} retired - it's off the list and the dropdowns; its history stays. "
                   f"Bring it back from Retired.")
    flash(request, msg)
    return back(here)


def _unit_delete(request: Request, tab: str, uid: int, anyway: str, show: str):
    kind, table, numcol, word = UNIT[tab]
    here = _fleet_url(tab, show)
    me = current_user(request)
    with db.conn() as c:
        u = _unit_get(c, tab, uid)
        if not u:
            return back(here)
        use = unit_use(c, tab).get(uid, {})
        if use.get("used"):
            if anyway != "1":
                flash(request, f"{word} {u['number']} was used ({use['used_text']}) - retire it instead, so its history stays.", "error")
                return back(here)
            if not (me and me["role_key"] == "super_admin"):
                flash(request, f"Only the super admin can delete a {kind} that was used. Retire it instead.", "error")
                return back(here)
        c.execute(f"DELETE FROM {table} WHERE id = %s", (uid,))
    log.info("%s %s (id %s) deleted by %s%s", word, u["number"], uid, auth.current_name(),
             f" - it had {use['used_text']}" if use.get("used") else "")
    flash(request, f"{word} {u['number']} deleted." + (" Its driver history went with it." if use.get("used") else ""))
    return back(here)


@app.post("/trucks/{truck_id}/retire")
def truck_retire(request: Request, truck_id: int, action: str = Form("retire"), show: str = Form("")):
    return _unit_retire(request, "trucks", truck_id, action, show)


@app.post("/trailers/{trailer_id}/retire")
def trailer_retire(request: Request, trailer_id: int, action: str = Form("retire"), show: str = Form("")):
    return _unit_retire(request, "trailers", trailer_id, action, show)


@app.post("/trucks/{truck_id}/delete")
def truck_delete(request: Request, truck_id: int, anyway: str = Form(""), show: str = Form("")):
    return _unit_delete(request, "trucks", truck_id, anyway, show)


@app.post("/trailers/{trailer_id}/delete")
def trailer_delete(request: Request, trailer_id: int, anyway: str = Form(""), show: str = Form("")):
    return _unit_delete(request, "trailers", trailer_id, anyway, show)


# --------------------------------------------------------------------------- v5.4.0 (owner, 11/24): Send to OTR + brokers

def _fragment(request: Request, name: str, **ctx):
    return templates.TemplateResponse(request, name, {"request": request, **ctx})


@app.get("/factoring/otr/{load_id}/box", response_class=HTMLResponse)
def factoring_otr_box(request: Request, load_id: int, mode: str = "send"):
    bx = otrsend.box(load_id, "docs" if mode == "docs" else "send")
    if not bx:
        return HTMLResponse("<p class='small bad'>Load not found.</p>")
    return _fragment(request, "_otr_box.html", bx=bx, next=_safe_next(request.query_params.get("next"), "/factoring"),
                     fmcsa_on=fmcsa.enabled())


@app.post("/factoring/otr/{load_id}/send")
async def factoring_otr_send(request: Request, load_id: int):
    form = await request.form()
    nxt = _safe_next(form.get("next"), "/factoring")
    fields = {k: form.get(k) or "" for k in ("InvoiceNo", "PoNumber", "BrokerMC", "InvoiceAmount", "InvoiceDate", "ShipDate",
                                              "DeliveryDate", "FromCity", "FromState", "FromZip", "ToCity", "ToState", "ToZip")}
    keys = [str(k) for k in form.getlist("file")]
    if not keys:
        flash(request, "Tick at least one file to send.", "error")
        return back(nxt)
    msg, kind = await run_in_threadpool(otrsend.send, load_id, fields, keys)
    flash(request, msg, kind)
    return back(nxt)


@app.get("/factoring/otr/{load_id}/find-mc", response_class=HTMLResponse)
def factoring_otr_find(request: Request, load_id: int, q: str = ""):
    try:
        rows, err = fmcsa.search(q), None
    except fmcsa.FmcsaError as e:
        rows, err = [], str(e)
    with db.conn() as c:
        b = brokers.for_load(c, load_id)
    return _fragment(request, "_fmcsa_results.html", rows=rows, err=err, q=q, broker=b, load_id=load_id)


@app.post("/factoring/otr/{load_id}/use-mc")
def factoring_otr_use(request: Request, load_id: int, mc: str = Form(""), dot: str = Form(""), legal_name: str = Form(""),
                      address: str = Form(""), phone: str = Form("")):
    with db.conn() as c:
        b = brokers.for_load(c, load_id)
        if b and brokers.clean_mc(mc):
            brokers.set_mc(c, b["id"], mc, legal_name, dot, address, phone)
    return Response(status_code=204)


@app.get("/brokers", response_class=HTMLResponse)
def brokers_page(request: Request):
    with db.conn() as c:
        c.execute("""INSERT INTO brokers (name, name_key)
                     SELECT DISTINCT ON (broker_key(broker_name)) btrim(broker_name), broker_key(broker_name)
                       FROM loads WHERE broker_key(broker_name) IS NOT NULL ORDER BY broker_key(broker_name), id DESC
                     ON CONFLICT (name_key) DO NOTHING""")
        rows = brokers.all_with_stats(c)
    return render(request, "brokers.html", rows=rows, words=brokers.OTR_WORDS,
                  n_mc=sum(1 for b in rows if b["mc"]), n_used=sum(1 for b in rows if b["n"]))


@app.get("/brokers/open")
def broker_open(request: Request, name: str = ""):
    """A broker name on a load → its broker page."""
    with db.conn() as c:
        b = brokers.ensure(c, name)
    return back(f"/brokers/{b['id']}" if b else "/brokers")


@app.post("/loads/{load_id}/otr-ok")
def load_otr_ok(request: Request, load_id: int, note: str = Form(""), next: str = Form("")):
    """v5.4.4 (owner 11/30): OTR said Call Office - we called, OK to send. v5.4.5: for every load of its broker."""
    err = otrwatch.mark_ok(load_id, note, auth.current_id())
    flash(request, err or "Marked: called OTR - OK. This broker's loads can be sent to OTR (until OTR's answer changes).",
          "error" if err else "ok")
    return back(_safe_next(next, f"/loads/{load_id}"))


@app.post("/loads/{load_id}/otr-ok/undo")
def load_otr_ok_undo(request: Request, load_id: int, next: str = Form("")):
    otrwatch.unmark_ok(load_id)
    flash(request, "Undone: OTR's Call Office counts again for this broker's loads.")
    return back(_safe_next(next, f"/loads/{load_id}"))


@app.post("/brokers/{broker_id}/otr-ok")
def broker_otr_ok(request: Request, broker_id: int, note: str = Form("")):
    """v5.4.5 (owner 11/30): "✓ Called OTR — OK" once for the broker (its broker page)."""
    err = otrwatch.mark_broker_ok(broker_id, note, auth.current_id())
    flash(request, err or "Marked: called OTR - OK. This broker's loads can be sent to OTR (until OTR's answer changes).",
          "error" if err else "ok")
    return back(f"/brokers/{broker_id}")


@app.post("/brokers/{broker_id}/otr-ok/undo")
def broker_otr_ok_undo(request: Request, broker_id: int):
    otrwatch.unmark_broker_ok(broker_id)
    flash(request, "Undone: OTR's Call Office counts again for this broker's loads.")
    return back(f"/brokers/{broker_id}")


@app.get("/brokers/otr-mc")
def brokers_otr_mc(mc: str = ""):
    """v5.4.3 (registered before /brokers/{id}): New load form - OTR's answer for the typed broker MC # (JSON for the line under the field)."""
    res = otrwatch.check_mc(mc)
    st = res.get("status")
    return JSONResponse({"status": st, "word": otrwatch.WORDS.get(st, "") if st not in (None, "error") else "",
                         "message": res.get("message") or "", "broker": res.get("broker") or ""})


@app.get("/brokers/{broker_id}", response_class=HTMLResponse)
def broker_page(request: Request, broker_id: int, q: str | None = None):
    with db.conn() as c:
        b = brokers.get(c, broker_id)
        if not b:
            flash(request, "Broker not found.", "error")
            return back("/brokers")
        loads = brokers.loads_of(c, b)
        st = brokers.stats_of(c, b)
        ok = otrwatch.broker_ok(c, broker_id)                                # v5.4.5
    found, err = [], None
    if q is not None:
        try:
            found = fmcsa.search(q or b["name"])
        except fmcsa.FmcsaError as e:
            err = str(e)
    return render(request, "broker.html", b=b, loads=loads, st=st, found=found, find_err=err, q=q if q is not None else b["name"],
                  searched=q is not None, words=brokers.OTR_WORDS, fmcsa_on=fmcsa.enabled(), otr_on=otr.enabled(), otr_env=otr.env(),
                  call_ok=ok, call_ok_text=otrwatch.ok_text(ok) if ok else "")


@app.post("/brokers/check-mc")
def brokers_check_mc(request: Request, mc: str = Form("")):
    """v5.4.2: quick OTR broker check by MC # (a broker you haven't hauled for yet) - top of the Brokers page."""
    m = brokers.clean_mc(mc)
    if not m:
        flash(request, "Type the broker's MC #.", "error")
        return back("/brokers")
    if not otr.enabled():
        flash(request, "OTR isn't set up yet (Settings → Connections → OTR).", "error")
        return back("/brokers")
    try:
        res = otr.broker_check(mc=m, by=auth.current_id())
    except otr.OtrError as e:
        flash(request, f"MC {m}: {e}", "error")
        return back("/brokers")
    with db.conn() as c:
        known = c.execute("SELECT id, name FROM brokers WHERE mc = %s ORDER BY id LIMIT 1", (m,)).fetchone()
        if known:
            brokers.set_otr(c, known["id"], res)
    word = brokers.OTR_WORDS.get(res["status"], res["status"])
    flash(request, f"MC {m}" + (f" ({known['name']})" if known else "") + f" - OTR broker check: {word}. {res.get('message') or ''}".rstrip(),
          "ok" if res["status"] == "approved" else "warn")
    return back("/brokers")


@app.post("/brokers/{broker_id}")
async def broker_save(request: Request, broker_id: int):
    form = await request.form()
    with db.conn() as c:
        if not brokers.get(c, broker_id):
            return back("/brokers")
        brokers.save(c, broker_id, dict(form))
    flash(request, "Broker saved.")
    return back(f"/brokers/{broker_id}")


@app.post("/brokers/{broker_id}/use")
def broker_use(request: Request, broker_id: int, mc: str = Form(""), dot: str = Form(""), legal_name: str = Form(""),
               address: str = Form(""), phone: str = Form("")):
    with db.conn() as c:
        if brokers.get(c, broker_id) and brokers.clean_mc(mc):
            brokers.set_mc(c, broker_id, mc, legal_name, dot, address, phone)
            flash(request, f"MC {brokers.clean_mc(mc)} saved for this broker" + (f" ({legal_name})" if legal_name else "") + ".")
        else:
            flash(request, "That entry has no MC #.", "error")
    return back(f"/brokers/{broker_id}")


@app.post("/brokers/{broker_id}/check")
def broker_check_route(request: Request, broker_id: int):
    with db.conn() as c:
        b = brokers.get(c, broker_id)
        if not b:
            return back("/brokers")
        if not b["mc"]:
            flash(request, "Add the broker's MC # first.", "error")
            return back(f"/brokers/{broker_id}")
        res = otrsend.broker_state(c, b, b["mc"], fresh=True)
    if res.get("status") in ("error", None):
        flash(request, res.get("message") or "OTR isn't set up yet.", "error")
    else:
        flash(request, f"OTR broker check: {brokers.OTR_WORDS.get(res['status'], res['status'])}. {res.get('message') or ''}".strip(),
              "ok" if res["status"] == "approved" else "warn")
    return back(f"/brokers/{broker_id}")


def _board_start():
    with db.conn() as c:
        r = c.execute("SELECT value FROM settings WHERE key = 'board_start'").fetchone()
    try:
        return date.fromisoformat(r["value"]) if r else None
    except ValueError:
        return None


@app.post("/settings/board")
def settings_board(request: Request, board_start: str = Form("")):
    try:
        d = date.fromisoformat(board_start)
    except ValueError:
        flash(request, "Pick a date.", "error")
        return back("/settings")
    with db.conn() as c:
        c.execute("""INSERT INTO settings (key, value) VALUES ('board_start', %s)
                     ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""", (d.isoformat(),))
    flash(request, f"The board now tracks loads picked up from {d:%m/%d/%Y}.")
    return back("/settings")


@app.post("/settings")
def settings_save(request: Request, diesel_price: str = Form(""), default_mpg: str = Form("")):
    price, mpg = _num_or_none(diesel_price), _num_or_none(default_mpg)
    if price is None or not (1 <= price <= 15) or mpg is None or not (2 <= mpg <= 20):
        flash(request, "Diesel price must be between $1 and $15, MPG between 2 and 20.", "error")
        return back("/settings")
    with db.conn() as c:
        for k, v in (("diesel_price", f"{price}"), ("default_mpg", f"{mpg}"),
                     ("diesel_source", "set by hand")):
            c.execute("""INSERT INTO settings (key, value) VALUES (%s, %s)
                         ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""", (k, v))
    flash(request, "Fuel settings saved.")
    return back("/settings")


# --------------------------------------------------------------------------- v4: Today

SHOW_COOKIE = "ft_show"
VIEW_COOKIE = "ft_view"       # v4.6.9: the last Today view picked in the switch
DAYS_COOKIE = "ft_days"       # v4.6.9: Today + Tomorrow / this week / + next week


def _picked(request: Request) -> tuple[list[str], str | None]:
    """Which status buttons are on: from ?show=… (and remember it), else from the cookie. [] = All."""
    keys = [k for k, _ in board.FILTERS]
    raw = request.query_params.get("show")
    remember = raw is not None
    if raw is None:
        raw = request.cookies.get(SHOW_COOKIE, "")
    picked = [k for k in keys if k in raw.split(",")]
    if len(picked) == len(keys):
        picked = []
    return picked, (",".join(picked) or "all") if remember else None


def _chips(picked: list[str], rows: list[dict], here_base: str) -> list[dict]:
    """The status buttons: each link turns its button on or off; All clears them."""
    def url(sel):
        sep = "&" if "?" in here_base else "?"
        return f"{here_base}{sep}show={','.join(sel) or 'all'}"
    chips = [{"key": "all", "label": "All", "count": len(rows), "on": not picked, "url": url([])}]
    for k, label in board.FILTERS:
        on = k in picked
        sel = [x for x in picked if x != k] if on else picked + [k]
        chips.append({"key": k, "label": label, "count": sum(1 for r in rows if board.matches(r, k)),
                      "on": on, "url": url(sel)})
    return chips


# --------------------------------------------------------------------------- v4.3.5: shipper list (North Platte)

@app.get("/shipper-list", response_class=HTMLResponse)
def shipper_list(request: Request):
    q = request.query_params
    t = board.today()
    day = _parse_day(q.get("day")) or t + timedelta(days=1)
    yid = int(q["yard"]) if (q.get("yard") or "").isdigit() else None
    sl = shipper.rows(yid, day)
    btns = [(t, "Today"), (t + timedelta(days=1), "Tomorrow")]
    ship = None
    if sl["yard"]:          # v4.6.6: email it to the shipper
        y = sl["yard"]
        last = shipper.last_send(y["id"], sl["day"])
        ch = shipper.changes(last, sl["rows"])
        ship = {"to": y.get("ship_emails") or "", "cc": y.get("ship_cc") or "", "bcc": y.get("ship_bcc") or "",
                "last": last, "changes": ch,
                "message": y.get("ship_message") or shipper.DEFAULT_MESSAGE.format(
                    day="tomorrow" if sl["day"] == t + timedelta(days=1) else ("today" if sl["day"] == t else sl["day"].strftime("%a %m/%d"))),
                "subject": shipper.subject(y, sl["day"], len(sl["rows"]), bool(last)),
                "mail_ready": mailer.enabled(), "copy_to": config.MAIL_COPY_TO or "",
                "sent_text": _sent_text(last["sent_at"]) if last else None}
    return render(request, "shipper_list.html", sl=sl, day_btns=btns, ship=ship)


@app.post("/shipper-list/email")
def shipper_list_email(request: Request, yard_id: int = Form(...), day: str = Form(""), to: str = Form(""),
                       subject: str = Form(""), message: str = Form(""), rows: str = Form("[]"),
                       xlsx: str = Form(""), save_to: str = Form(""), cc: str = Form(""), bcc: str = Form("")):
    d = _parse_day(day) or board.today() + timedelta(days=1)
    url = f"/shipper-list?yard={yard_id}&day={d.isoformat()}"
    with db.conn() as c:
        y = c.execute("SELECT * FROM yards WHERE id = %s AND kind = 'shipper'", (yard_id,)).fetchone()
    if not y:
        flash(request, "Yard not found.", "error")
        return back("/shipper-list")
    to = ", ".join(mailer.addresses(to or ""))
    message = (message or "").strip()[:2000]
    with db.conn() as c:       # the addresses are kept for the yard when it had none (or you asked); the message always
        keep_to = to if (to and (save_to == "on" or not (y.get("ship_emails") or "").strip())) else y.get("ship_emails")
        cc, bcc = ", ".join(mailer.addresses(cc)), ", ".join(mailer.addresses(bcc))     # v4.6.8: remembered per yard
        c.execute("UPDATE yards SET ship_emails = %s, ship_message = %s, ship_cc = %s, ship_bcc = %s WHERE id = %s",
                  (keep_to or None, message or None, cc or None, bcc or None, yard_id))
    try:
        page_rows = shipper.clean_rows(json.loads(rows))
    except ValueError:
        page_rows = []
    sl = shipper.rows(yard_id, d)
    subj = (checks.clean_text(subject) or "")[:200] or shipper.subject(y, d, len(page_rows), bool(shipper.last_send(yard_id, d)))
    ok, m = shipper.send_email(y, d, to, subj, message, page_rows, sl["rows"], xlsx == "on", cc, bcc)
    flash(request, m, "ok" if ok else "error")
    return back(url + ("#sl" if ok else "#sl-mail"))


@app.post("/loads/{load_id}/customer-ref")
def load_customer_ref(request: Request, load_id: int, ref: str = Form("")):
    ref = (checks.clean_text(ref) or "")[:60] or None
    with db.conn() as c:
        c.execute("UPDATE loads SET customer_ref = %s WHERE id = %s", (ref, load_id))
    return Response(status_code=204)


@app.post("/shipper-list.xlsx")
def shipper_list_xlsx(rows: str = Form("[]"), title: str = Form("Shipper list")):
    try:
        data = shipper.clean_rows(json.loads(rows))
    except ValueError:
        data = []
    name = "".join(ch if ch.isalnum() or ch in " -_" else "_" for ch in title).strip().replace(" ", "_") or "shipper_list"
    return Response(shipper.xlsx_bytes(data), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{name}.xlsx"'})


@app.get("/today/sheet.xlsx")
def week_sheet_xlsx(request: Request):
    """v5.3.7: the week sheet lives in Reports → Week sheet now."""
    d = request.query_params.get("date")
    return RedirectResponse("/reports/weeksheet.xlsx" + (f"?date={quote_plus(d)}" if d else ""), status_code=303)


@app.get("/reports/weeksheet", response_class=HTMLResponse)
def weeksheet_page(request: Request):
    """v5.3.7 Reports → Week sheet: the week sheet (a card per driver, Mon-Sun by pickup day), only the loads that were
    sent to the driver or are already Loaded / Delivered."""
    t = board.today()
    ws = board.week_start(_parse_day(request.query_params.get("date")) or t)
    return render(request, "weeksheet.html", sheet=board.sent_week_sheet(ws))


@app.get("/reports/weeksheet.xlsx")
def weeksheet_xlsx(request: Request):
    """v4.6.9 / v5.3.7: the week sheet as Excel, laid out like the office's sheet: 5 drivers across, PU | AMOUNT | DEL, total."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    ws_ = board.week_start(_parse_day(request.query_params.get("date")) or board.today())
    sh = board.sent_week_sheet(ws_)
    wb = Workbook()
    ws = wb.active
    ws.title = f"{sh['start']:%m-%d} to {sh['end']:%m-%d}"
    thick, thin = Side(style="medium"), Side(style="thin", color="BBBBBB")
    bold, center = Font(bold=True), Alignment(horizontal="center", vertical="center")
    fills = {"loaded": PatternFill("solid", fgColor="DBEAFE"), "delivered": PatternFill("solid", fgColor="DCFCE7")}
    ws.cell(row=1, column=1, value=f"Week {sh['start']:%a %m/%d} – {sh['end']:%a %m/%d/%Y} · {sh['n']} loads · ${sh['total']:,.0f}").font = Font(bold=True, size=13)
    per_row, row0 = 5, 3
    for b0 in range(0, len(sh["cards"]), per_row):
        block = sh["cards"][b0:b0 + per_row]
        lines = max([8] + [len(x["loads"]) for x in block])
        tr = row0 + 5 + lines                       # the total row
        for i, cd in enumerate(block):
            col = 1 + i * 3
            for r_, val in ((row0, b0 + i + 1), (row0 + 1, cd["name"].upper()),
                            (row0 + 2, f"{cd['truck'] or '—'}-{cd['trailer'] or '—'}" + (f"  · {cd['note']}" if cd["note"] else ""))):
                ws.merge_cells(start_row=r_, start_column=col, end_row=r_, end_column=col + 2)
                ws.cell(row=r_, column=col, value=val)
            for k, h in enumerate(("PU", "AMOUNT", "DEL")):
                ws.cell(row=row0 + 4, column=col + k, value=h)
            for r_ in range(row0, row0 + 5):
                for k in range(3):
                    c = ws.cell(row=r_, column=col + k)
                    c.font, c.alignment = bold, center
            for j, x in enumerate(cd["loads"]):
                r_ = row0 + 5 + j
                ws.cell(row=r_, column=col, value=f"{x['pu_day']:%a} {x['pu']}")
                a = ws.cell(row=r_, column=col + 1, value=float(x["amount"]) if x["amount"] is not None else None)
                a.number_format = '"$"#,##0'
                ws.cell(row=r_, column=col + 2, value=(f"{x['dr_day']:%a} " if x["dr_day"] else "") + x["dr"])
                if x["status"] in fills:
                    for k in range(3):
                        ws.cell(row=r_, column=col + k).fill = fills[x["status"]]
            t_ = ws.cell(row=tr, column=col + 1, value=float(cd["total"]))
            t_.number_format, t_.font, t_.alignment = '"$"#,##0', bold, center
            for r_ in range(row0, tr + 1):          # the card's frame, like the sheet
                for k in range(3):
                    ws.cell(row=r_, column=col + k).border = Border(
                        left=thick if k == 0 else thin, right=thick if k == 2 else thin,
                        top=thick if r_ in (row0, row0 + 4, row0 + 5, tr) else thin,
                        bottom=thick if r_ in (row0 + 2, row0 + 4, tr - 1, tr) else thin)
        row0 = tr + 2
    for k in range(per_row):
        for off, w in ((0, 17), (1, 10), (2, 17)):
            ws.column_dimensions[ws.cell(row=1, column=1 + k * 3 + off).column_letter].width = w
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    buf = io.BytesIO()
    wb.save(buf)
    return Response(buf.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="Week sheet {sh["start"]:%m-%d-%Y}.xlsx"'})


@app.get("/today", response_class=HTMLResponse)
def today_page(request: Request):
    q = request.query_params
    if q.get("view") == "sheet":   # v5.3.7: the week sheet moved to Reports → Week sheet
        return RedirectResponse("/reports/weeksheet" + (f"?date={quote_plus(q['date'])}" if q.get("date") else ""), status_code=303)
    views = ("today", "week", "drivers", "calendar", "preloads")
    # v4.6.9: the view switch remembers the last view (links from the switch carry rv=1); /today opens it
    view = q.get("view") or ("today" if q.get("days") else
                             (request.cookies.get(VIEW_COOKIE) if request.cookies.get(VIEW_COOKIE) in views else "today"))
    view = view if view in views else "today"
    keep_view = q.get("rv") == "1" and q.get("view") in views
    # v4.6.9: how many days the Today view lists: Today + Tomorrow / the rest of this week (Mon-Sun) / + next week
    days_pick = q.get("days") if q.get("days") in ("two", "week", "next") else (
        request.cookies.get(DAYS_COOKIE) if request.cookies.get(DAYS_COOKIE) in ("two", "week", "next") else "two")
    t = board.today()
    anchor = _parse_day(q.get("date")) or t
    days = board.week_days(anchor)
    now_local = datetime.now(TZ)
    picked, remember = _picked(request)
    base = "/today" + (f"?view={view}" if view != "today" else "") + (
        ("&" if view != "today" else "?") + f"date={anchor.isoformat()}" if q.get("date") else "")
    keep = lambda rows: [r for r in rows if not picked or any(board.matches(r, k) for k in picked)]  # noqa: E731
    ctx = dict(view=view, day=t, tomorrow=t + timedelta(days=1), days=days, anchor=anchor.isoformat(),
               cards=kpi.today_cards(t) if view == "today" else None,
               anchor_set=bool(q.get("date")), prev_week=(days[0] - timedelta(days=7)).isoformat(),
               next_week=(days[0] + timedelta(days=7)).isoformat(), picked=picked,
               shown_text=("Showing all loads" if not picked else
                           "Showing " + " + ".join(dict(board.FILTERS)[k] for k in picked)),
               now_text=f"{now_local:%I:%M %p}".lstrip("0") + f" in the office ({config.APP_TIMEZONE.split('/')[-1].replace('_', ' ')})")
    needs = board.needs()
    with db.conn() as c:
        drivers = c.execute("SELECT id, name FROM drivers WHERE active ORDER BY name").fetchall()
    # driver picker for loads without a driver: drivers who need a load first, with where they get empty
    by_id = {d["id"]: d for d in drivers}
    ctx["pick_drivers"] = _driver_opts(needs, by_id)
    ctx["trailer_opts"] = _trailer_opts()
    ctx["days_pick"] = days_pick
    if view == "today":
        ws_now = board.week_start(t)
        far = {"two": t + timedelta(days=2), "week": max(t + timedelta(days=2), ws_now + timedelta(days=7)),
               "next": max(t + timedelta(days=2), ws_now + timedelta(days=14))}[days_pick]
        evs = board.events(t - timedelta(days=14), far)
        probs = [e for e in evs if e["problem"]]
        earlier_all = [e for e in evs if e["day"] < t and e["status"] != "delivered"]
        # v4.6.5: loaded on an earlier day and not due yet = on the road (its own list, by delivery time) - not "still open"
        on_road = sorted([e for e in earlier_all if e["kind"] == "drop" and e["status"] == "loaded" and not e["problem"]
                          and e.get("drop_day") and e["drop_day"] >= t],
                         key=lambda e: (e["drop_day"], e["appt"] or datetime.max.replace(tzinfo=TZ)))
        earlier = [e for e in earlier_all if e not in on_road]
        today_ev = [e for e in evs if e["day"] == t]
        tomorrow_ev = [e for e in evs if e["day"] == t + timedelta(days=1)]
        # v4.3.2: ETA from the ELD on each row; "running late by ETA" before the appointment passes
        etas = eld.etas_for_events(earlier + on_road + today_ev + tomorrow_ev)
        hos_all = {k: v for k, v in eld.hos_by_driver().items() if v["fresh"]} if eld.connections() else {}
        for e in earlier + on_road + today_ev + tomorrow_ev:
            e["eta"] = etas.get((e["id"], e["kind"]))
            e["hos"] = hos_all.get(e["driver_id"]) if e.get("driver_id") and e["status"] in ("booked", "loaded") else None
            e["hos_warn"] = eld.hos_warnings(e["hos"], e.get("truck_number"))
        # v4.6.9: the rest of this week (to Sunday) and next week, a list per day like Today / Tomorrow
        extra = []
        d_ = t + timedelta(days=2)
        while d_ < far:
            evd = [e for e in evs if e["day"] == d_]
            nxt = d_ >= ws_now + timedelta(days=7)
            extra.append({"day": d_, "events": keep(evd), "all": evd, "next": nxt, "id": f"day-{d_.isoformat()}",
                          "title": f"{d_:%a %m/%d}" + (" · next week" if nxt else (" · end of week" if d_.weekday() == 6 else ""))})
            d_ += timedelta(days=1)
        ctx["extra_days"] = extra
        ctx["rest_from"], ctx["week_end"] = t + timedelta(days=2), ws_now + timedelta(days=6)
        ctx["next_from"], ctx["next_end"] = ws_now + timedelta(days=7), ws_now + timedelta(days=13)
        _send_marks(today_ev + tomorrow_ev + [e for x in extra for e in x["all"]])     # v4.6.6: send many loads in one click
        ctx["tomorrow_unsent"] = sum(1 for e in tomorrow_ev if (e.get("send") or {}).get("todo"))
        ctx["twin_groups"] = loadstore.twin_groups()        # v4.6.11: same load # on 2 loads of a driver
        late_all = [e for e in on_road + today_ev + tomorrow_ev if e.get("eta") and e["eta"]["cls"] == "late" and not e["problem"]]
        # v4.3.3: can't make it on his hours (Sharp) - its own card; the rest of the late ones stay "running late by ETA"
        ooh = sorted([e for e in late_all if e["eta"].get("out_of_hours")], key=lambda e: -e["eta"]["late_min"])
        ctx["ooh"] = ooh
        ctx["ooh_text"] = " · ".join(f"{e['driver']} → {e['place']} +{eld.hours_text(e['eta']['late_min'] / 60)}" for e in ooh[:3])
        away_ids = set(board.away_on(t))
        low = sorted([(did, h) for did, h in hos_all.items() if h["low_cycle"] and did not in away_ids], key=lambda x: x[1]["cycle_h"])
        names = {d["id"]: d["name"] for d in drivers}
        ctx["low_cycle"] = [{"id": did, "name": names.get(did, "?"), "left": eld._hm(h["cycle_h"])} for did, h in low if did in names]
        late_eta = sorted([e for e in late_all if not e["eta"].get("out_of_hours")], key=lambda e: -e["eta"]["late_min"])
        ctx["late_eta"] = late_eta
        ctx["late_eta_text"] = " · ".join(f"{e['place']} +{eld.hours_text(e['eta']['late_min'] / 60)}" for e in late_eta[:3])
        ctx.update(chips=_chips(picked, earlier + on_road + today_ev + tomorrow_ev, base),
                   today_events=keep(today_ev), tomorrow_events=keep(tomorrow_ev), earlier=keep(earlier), on_road=keep(on_road),
                   late_pickups=sum(1 for e in probs if e["kind"] == "pickup"),
                   late_drops=sum(1 for e in probs if e["kind"] == "drop"),
                   drivers=drivers)
    elif view == "week":
        wk = board.events(days[0], days[-1] + timedelta(days=1))
        ctx.update(chips=_chips(picked, wk, base), week_events=keep(wk))
    elif view == "calendar":
        month = _parse_day((q.get("month") or "") + "-01") if q.get("month") else None
        month = month or t.replace(day=1)
        cdrv = int(q["drv"]) if (q.get("drv") or "").isdigit() else None
        cmode = q.get("show_cal") if q.get("show_cal") in ("one", "pickup", "drop") else "one"
        cal = board.calendar(month, cdrv, cmode)
        base_cal = lambda **ch: "/today?" + urlencode({k: v for k, v in {"view": "calendar", "month": f"{month:%Y-%m}",  # noqa: E731
                                                                         "drv": cdrv, "show_cal": cmode, **ch}.items() if v})
        sel = _parse_day(q.get("day")) or (t if month.year == t.year and month.month == t.month else month)
        ctx.update(cal=cal, cal_drv=cdrv, cal_mode=cmode, cal_sel=sel.isoformat(),
                   cal_prev=base_cal(month=f"{cal['prev']:%Y-%m}"), cal_next=base_cal(month=f"{cal['next']:%Y-%m}"),
                   cal_today=base_cal(month=None),
                   cal_drivers=[{"id": None, "name": "All drivers", "color": "#1e3a8a", "url": base_cal(drv=None), "on": cdrv is None}] +
                               [{**d_, "url": base_cal(drv=d_["id"]), "on": cdrv == d_["id"]} for d_ in cal["drivers"]],
                   cal_modes=[{"label": lab, "url": base_cal(show_cal=k), "on": cmode == k}
                              for k, lab in (("one", "One place per load"), ("pickup", "All pickups"), ("drop", "All drops"))])
    elif view == "preloads":
        pre = yard.preloads(q.get("at", ""), t)
        places = yard.trailer_places(t, q.get("tf", "all"))
        base_pre = lambda **ch: "/today?" + urlencode({k: v for k, v in {"view": "preloads", "at": pre["at"],  # noqa: E731
                                                                         "tf": places["show"], **ch}.items() if v and v != "all" or k == "at"})
        ctx.update(pre=pre, places=places, pre_sel=q.get("pre", ""),
                   pre_places=[{**p_, "url": base_pre(at=p_["key"]), "on": p_["key"] == pre["at"]} for p_ in pre["places"]],
                   tp_filters=[{"key": k, "label": lab, "url": base_pre(tf=k), "on": places["show"] == k}
                               for k, lab in (("all", "All"), ("empty", "Empty only"), ("loaded", "Loaded only"),
                                              ("old", "Not seen 10+ days"))],
                   pre_trailer_opts=_preload_trailer_opts(places["rows"]),
                   yards=yard.yards(), loc_states=loadstore.LOC_STATES)
    else:
        ctx["lanes"] = board.lanes(days)
        wk_send = [e for e in board.events(days[0], days[-1] + timedelta(days=1)) if e["kind"] == "pickup"]
        _send_marks(wk_send)                # v4.6.9: Send loads… on Week by driver
        ctx["week_send"] = wk_send
    if view == "preloads":                  # v4.6.9: Send loads… on Preloads (the loads on its cards)
        pids = {k["id"] for col in ctx["pre"]["cols"] for k in col["cards"]} | {k["id"] for k in ctx["pre"].get("later") or []}
        pre_send = [e for e in board.events(t - timedelta(days=7), t + timedelta(days=21)) if e["kind"] == "pickup" and e["id"] in pids]
        _send_marks(pre_send)
        ctx["pre_send"] = pre_send
    ctx["pre_count"] = yard.waiting_count(t)
    ctx["bol_waiting"] = bols.waiting()
    resp = render(request, "today.html", **ctx)
    if remember:
        resp.set_cookie(SHOW_COOKIE, remember, max_age=3600 * 24 * 365, httponly=True, samesite="lax")
    if keep_view:
        resp.set_cookie(VIEW_COOKIE, view, max_age=3600 * 24 * 365, httponly=True, samesite="lax")
    if q.get("days") in ("two", "week", "next"):
        resp.set_cookie(DAYS_COOKIE, q["days"], max_age=3600 * 24 * 365, httponly=True, samesite="lax")
    return resp


def _preload_trailer_opts(rows: list[dict]) -> list[dict]:
    """Trailers for a preload: empty ones in a shipper yard first, then empty ones in our yard, then the rest (greyed)."""
    out = []
    for r in rows:
        y = r.get("yard")
        where = r["place"] or "place not known"
        if r.get("pre_bill"):
            o = (4, f"Preloaded for {r['pre_bill']} · {where}", "Preloaded", "gray")
        elif r["state"] == "Empty" and y and y["kind"] == "shipper":
            o = (1, f"Empty · {where}" + (f" · {r['age']}" if r["age"] else ""), "Empty here", "ok")
        elif r["state"] == "Empty" and y:
            o = (2, f"Empty · {where}" + (f" · {r['age']}" if r["age"] else ""), "Empty", "ok")
        elif r["state"] == "Empty" and r["group"] != "road":
            o = (3, f"Empty · {where}", "Empty", "ok")
        else:
            o = (4, f"{r['state'] or '?'} · {where}", r["state"] or "", "gray")
        out.append({"id": r["id"], "main": r["number"], "sub": o[1], "tag": o[2], "tone": o[3], "order": o[0]})
    out.sort(key=lambda x: (x["order"], x["main"]))
    return out


def _driver_opts(needs: list[dict], by_id: dict) -> list[dict]:
    """Drivers for the search pickers: who needs a load first, with when and where they get empty."""
    tone = {"red": "amber", "amber": "amber", "ok": "ok"}
    out = [{"id": n["driver_id"], "main": n["name"], "sub": n["text"], "tag": n["tag"], "tone": tone.get(n["level"], "gray"),
            "label": f"{n['name']} · {n['text']}"} for n in needs if n["driver_id"] in by_id]
    # drivers who are away: at the bottom, greyed, so they can still be picked
    seen = {o["id"] for o in out}
    away = board.away_on(_today())
    for did, a in away.items():
        if did in by_id and did not in seen:
            out.append({"id": did, "main": a["name"], "sub": a["text"], "tag": "Away", "tone": "gray",
                        "label": f"{a['name']} · away"})
    return out


def _truck_opts() -> list[dict]:
    """Trucks for the search pickers: free ones first, then trucks with a driver (greyed)."""
    with db.conn() as c:
        rows = c.execute("""
            SELECT t.id, t.unit_number, concat_ws(' ', t.year, t.make, t.model) AS what, t.park_since, t.park_until, t.park_reason,
                   (SELECT d.name FROM truck_assignments a JOIN drivers d ON d.id = a.driver_id
                     WHERE a.truck_id = t.id AND a.end_date IS NULL ORDER BY a.start_date DESC LIMIT 1) AS driver
              FROM trucks t WHERE t.active ORDER BY t.unit_number""").fetchall()
    today = _today()
    out = []
    for r in rows:
        if eld.is_parked(r, today):
            out.append({"id": r["id"], "main": r["unit_number"], "sub": "Parked" + (f" · {r['park_reason']}" if r["park_reason"] else ""),
                        "tag": "Parked", "tone": "gray", "order": 4})
        else:
            out.append({"id": r["id"], "main": r["unit_number"], "sub": r["driver"] or (r["what"] or "No driver"),
                        "tag": "In use" if r["driver"] else "Free", "tone": "gray" if r["driver"] else "ok", "order": 3 if r["driver"] else 1})
    out.sort(key=lambda x: (x["order"], x["main"]))
    return out


def _pickers() -> dict:
    """The lists behind every search picker (drivers, trailers, trucks)."""
    needs = board.needs()
    with db.conn() as c:
        drivers = c.execute("SELECT id, name FROM drivers WHERE active ORDER BY name").fetchall()
    return {"pick_drivers": _driver_opts(needs, {d["id"]: d for d in drivers}),
            "trailer_opts": _trailer_opts(), "truck_opts": _truck_opts()}


def _trailer_opts() -> list[dict]:
    """Trailers for the split form's search picker: free ones at the YARD first, then other free ones,
    then ones left loaded for a leg 2 or with a driver (shown greyed)."""
    with db.conn() as c:
        rows = c.execute("""
            SELECT t.id, t.trailer_number, t.parked_at, t.parked_since, t.parked_load_id, pl.bill_number AS parked_bill,
                   (SELECT d.name FROM trailer_assignments a JOIN drivers d ON d.id = a.driver_id
                     WHERE a.trailer_id = t.id AND a.end_date IS NULL ORDER BY a.start_date DESC LIMIT 1) AS driver,
                   EXISTS (SELECT 1 FROM loads l WHERE l.preloaded_trailer_id = t.id AND l.loaded_at IS NULL) AS preloaded
              FROM trailers t LEFT JOIN loads pl ON pl.id = t.parked_load_id
             WHERE t.active ORDER BY t.trailer_number""").fetchall()
    out = []
    for r in rows:
        since = f" since {r['parked_since']:%m/%d}" if r["parked_since"] else ""
        if r["driver"]:
            o = (3, r["driver"], "In use", "gray")
        elif r["parked_load_id"]:
            o = (3, f"Loaded at {r['parked_at']}{since} · leg 2 of {r['parked_bill'] or '#' + str(r['parked_load_id'])}", "Loaded", "gray")
        elif r["preloaded"]:
            o = (3, "Preloaded for a load", "Preloaded", "gray")
        elif r["parked_at"]:
            yard = r["parked_at"].strip().upper().startswith("YARD")
            o = (1 if yard else 2, f"Empty · at {r['parked_at']}{since}", "Free", "ok")
        else:
            o = (2, "No driver", "Free", "ok")
        out.append({"id": r["id"], "main": r["trailer_number"], "sub": o[1], "tag": o[2], "tone": o[3], "order": o[0]})
    out.sort(key=lambda x: (x["order"], x["main"]))
    return out


@app.post("/loads/{load_id}/split")
def load_split(request: Request, load_id: int, handoff: str = Form("YARD"), handoff_date: str = Form(""),
               empty_trailer_id: str = Form(""), leg2_driver_id: str = Form(""), next: str = Form("")):
    day = checks.parse_date(handoff_date)
    if not day:
        return done(request, _safe_next(next, f"/loads/{load_id}"), "Pick the day the trailer is dropped at the handoff.", "error")
    ok, msg = loadstore.split_load(load_id, handoff, day, int(empty_trailer_id) if empty_trailer_id.isdigit() else None,
                                   int(leg2_driver_id) if leg2_driver_id.isdigit() else None,
                                   empty_later=empty_trailer_id == "later")
    return done(request, _safe_next(next, f"/loads/{load_id}"), msg, "ok" if ok else "error")


@app.post("/loads/{load_id}/split/empty")
def load_split_empty(request: Request, load_id: int, empty_trailer_id: str = Form(""), next: str = Form("")):
    ok, msg = loadstore.set_split_empty(load_id, empty_trailer_id or "none")
    return done(request, _safe_next(next, f"/loads/{load_id}"), msg, "ok" if ok else "error")


@app.post("/loads/{load_id}/unsplit")
def load_unsplit(request: Request, load_id: int, next: str = Form("")):
    ok, notes = loadstore.unsplit_load(load_id)
    if not ok:
        return done(request, _safe_next(next, f"/loads/{load_id}"), notes[0], "error")
    return done(request, _safe_next(next, f"/loads/{load_id}"), notes[0], notes=notes[1:])


@app.post("/loads/{load_id}/leg/{leg}/status")
def leg_status(request: Request, load_id: int, leg: int, status: str = Form(...), next: str = Form(""),
               picked_up: str = Form(""), empty_trailer_id: str = Form("")):
    notes = loadstore.set_leg_status(load_id, leg, status, checks.parse_date(picked_up) if picked_up else None,
                                     empty=empty_trailer_id or None)
    with db.conn() as c:
        row = c.execute("SELECT bill_number FROM loads WHERE id = %s", (load_id,)).fetchone()
    label = {"loaded": "Loaded", "delivered": "Delivered" if leg == 2 else "Dropped at the handoff", "booked": "Booked"}.get(status, "")
    bad = notes and notes[0].startswith(("Leg 2 is already", "Give leg 2", "This load is not", "Pick the empty"))
    if bad:
        return done(request, _safe_next(next, f"/loads/{load_id}"), notes[0], "error")
    msg = f"Leg {leg} of load {row['bill_number'] or load_id}: {label}." if row and label else None
    return done(request, _safe_next(next, f"/loads/{load_id}"), msg, notes=notes)


@app.post("/loads/{load_id}/leg/2/assign")
def leg2_assign(request: Request, load_id: int, driver_id: str = Form(""), next: str = Form("")):
    ok, msg = loadstore.assign_leg2(load_id, int(driver_id) if driver_id.isdigit() else None)
    return done(request, _safe_next(next, f"/loads/{load_id}"), msg, "ok" if ok else "error")


@app.post("/loads/{load_id}/status")
def load_status(request: Request, load_id: int, status: str = Form(...), next: str = Form(""),
                picked_up: str = Form("")):
    with db.conn() as c:
        if loadstore.get_split(c, load_id):
            return done(request, _safe_next(next, f"/loads/{load_id}"),
                        "This load is split into 2 legs - set the status of each leg instead.", "error")
    notes = loadstore.set_status(load_id, status, checks.parse_date(picked_up) if picked_up else None)
    with db.conn() as c:
        row = c.execute("SELECT bill_number FROM loads WHERE id = %s", (load_id,)).fetchone()
    label = {"loaded": "set to Loaded", "delivered": "set to Delivered", "booked": "set to Booked"}.get(status, "")
    msg = f"Load {row['bill_number'] or load_id} {label}." if row and label else None
    return done(request, _safe_next(next, f"/loads/{load_id}"), msg, notes=notes)


# --------------------------------------------------------------------------- v4: Reports

RANGES = [("4w", "Last 4 weeks"), ("week", "This week"), ("last_week", "Last week"), ("month", "This month"),
          ("last_month", "Last month"), ("90d", "Last 90 days"), ("ytd", "This year"), ("custom", "Custom")]


def _range_subs() -> dict:
    """v4.9.2: the dates of each report period, shown under it in the dropdown."""
    out = {}
    for k, _ in RANGES:
        if k == "custom":
            out[k] = "pick From and To"
            continue
        try:
            r = _range({"range": k})
            out[k] = f"{r['start']:%m/%d} – {r['last']:%m/%d}" + (f"/{r['last']:%y}" if r["start"].year != r["last"].year else "")
        except Exception:  # noqa: BLE001
            pass
    return out


def _range(q) -> dict:
    t = _today()
    key = q.get("range", "week")              # v4.5.1: the current week by default
    key = key if key in dict(RANGES) else "week"
    monday = t - timedelta(days=t.weekday())
    nav = None
    if key == "week":
        anchor = _parse_day(q.get("date")) or t
        start = anchor - timedelta(days=anchor.weekday())
        last = start + timedelta(days=6)
        nav = {"prev": (start - timedelta(days=7)).isoformat(), "next": (start + timedelta(days=7)).isoformat(),
               "this": start == monday}
    elif key == "last_week":
        start, last = monday - timedelta(days=7), monday - timedelta(days=1)
    elif key == "month":
        start = t.replace(day=1); last = (start + timedelta(days=32)).replace(day=1) - timedelta(days=1)
    elif key == "last_month":
        last = t.replace(day=1) - timedelta(days=1); start = last.replace(day=1)
    elif key == "90d":
        start, last = t - timedelta(days=89), t
    elif key == "ytd":
        start, last = t.replace(month=1, day=1), t
    elif key == "custom":
        start = _parse_day(q.get("from")) or t - timedelta(days=27)
        last = _parse_day(q.get("to")) or t
        if last < start:
            start, last = last, start
    else:
        start, last = monday - timedelta(days=21), monday + timedelta(days=6)
    label = dict(RANGES)[key] if key not in ("custom",) else ""
    if key == "week" and nav and not nav["this"]:
        label = "Week"
    return {"key": key, "start": start, "last": last, "end": last + timedelta(days=1), "nav": nav,
            "label": f"{label + ' · ' if label else ''}{start:%m/%d/%Y} – {last:%m/%d/%Y}"}


@app.get("/reports", response_class=HTMLResponse)
def reports_page(request: Request):
    q = request.query_params
    r = _range(q)
    driver = int(q["driver"]) if q.get("driver", "").isdigit() else None
    f = {"driver": driver, "start": r["start"], "end": r["end"], "q": "", "review": False, "extras": False, "status": ""}
    loads, summary = _query_loads(f)
    t = {k: sum((s_[k] or 0) for s_ in summary)
         for k in ("loads", "revenue", "miles", "fuel", "revenue_with_miles", "miles_with_rate", "linehaul", "extras", "lumpers")}
    t["avg_rate"] = (t["revenue"] / t["loads"]) if t["loads"] else None
    with_miles = sum(1 for l in loads if l["route_miles"])
    t["avg_miles"] = (t["miles"] / with_miles) if with_miles else None
    t["rpm"] = (t["revenue_with_miles"] / t["miles_with_rate"]) if t["miles_with_rate"] else None
    monday = _today() - timedelta(days=_today().weekday())
    dw, args = "", {"s": monday - timedelta(weeks=7), "e": monday + timedelta(days=7)}
    if driver:
        dw, args["d"] = " AND driver_id = %(d)s", driver
    with db.conn() as c:
        rows = {r_["week"]: r_ for r_ in c.execute(
            f"""SELECT date_trunc('week', pickup_date)::date AS week, sum(total_usd) AS revenue, count(*) AS loads
                  FROM loads_ext WHERE pickup_date >= %(s)s AND pickup_date < %(e)s{dw} GROUP BY 1""", args).fetchall()}
        weeks = [rows.get(monday - timedelta(weeks=i)) or {"week": monday - timedelta(weeks=i), "revenue": 0, "loads": 0}
                 for i in range(7, -1, -1)]
        for w in weeks:
            w["revenue"] = float(w["revenue"] or 0)
        lane_rows = c.execute(
            f"""SELECT pu.city || ', ' || pu.state || ' → ' || dr.city || ', ' || dr.state AS lane,
                       count(*) AS loads, avg(l.route_miles) AS miles,
                       sum(l.net_usd) / NULLIF(sum(l.route_miles), 0) AS rpm
                  FROM loads_ext l
                  JOIN LATERAL (SELECT city, state FROM stops s WHERE s.load_id = l.id
                                 ORDER BY (s.kind <> 'pickup'), s.seq LIMIT 1) pu ON TRUE
                  JOIN LATERAL (SELECT city, state FROM stops s WHERE s.load_id = l.id
                                 ORDER BY (s.kind <> 'drop'), s.seq DESC LIMIT 1) dr ON TRUE
                 WHERE l.pickup_date >= %(s)s AND l.pickup_date < %(e)s AND l.route_miles > 0
                   AND l.net_usd IS NOT NULL AND pu.city IS NOT NULL AND dr.city IS NOT NULL
                   {"AND l.driver_id = %(d)s" if driver else ""}
                 GROUP BY 1 ORDER BY rpm DESC""", {"s": r["start"], "e": r["end"], "d": driver}).fetchall()
        trucks = c.execute(
            f"""SELECT truck_number AS truck, count(*) AS loads, sum(total_usd) AS revenue, sum(route_miles) AS miles,
                       sum(net_usd) FILTER (WHERE route_miles > 0) / NULLIF(sum(route_miles) FILTER
                           (WHERE total_usd IS NOT NULL), 0) AS rpm,
                       max(mpg) AS mpg, sum(est_fuel) AS fuel
                  FROM loads_ext WHERE pickup_date >= %(s)s AND pickup_date < %(e)s
                   {"AND driver_id = %(d)s" if driver else ""}
                 GROUP BY 1 ORDER BY revenue DESC NULLS LAST""", {"s": r["start"], "e": r["end"], "d": driver}).fetchall()
        drivers = c.execute("SELECT id, name FROM drivers ORDER BY name").fetchall()
    for s_ in summary:
        s_["rpm"] = (s_["revenue_with_miles"] / s_["miles_with_rate"]) if s_["miles_with_rate"] else None
    if len(lane_rows) > 10:
        lane_rows = lane_rows[:5] + lane_rows[-5:]
    for i, ln in enumerate(lane_rows):
        ln["cls"] = "good" if i < min(2, len(lane_rows) // 2) else ("poor" if i >= len(lane_rows) - min(2, len(lane_rows) // 2) else "")
    params = {"period": "custom", "from": r["start"].isoformat(), "to": r["last"].isoformat()}
    if driver:
        params["driver"] = driver
    ikey, istart, iend = eld.quarter_bounds(q.get("q"), _today())
    quarters = []
    y, qq = int(ikey[:4]), int(ikey[-1])
    for i in range(-3, 2):
        n = (y * 4 + qq - 1) + i
        quarters.append(f"{n // 4}Q{n % 4 + 1}")
    ifta = eld.ifta(istart, iend) if eld.connections() else None
    return render(request, "reports.html", ifta=ifta, ifta_key=ikey, ifta_start=istart, ifta_end=iend - timedelta(days=1),
                  range_subs=_range_subs(), quarters=quarters, eld_on=bool(eld.connections()), request_qs=(lambda x: x + "&" if x else "")(urlencode({k: v for k, v in q.items() if k != "q"})), r=r, ranges=RANGES, driver=driver, drivers=drivers, t=t, summary=summary,
                  weeks=weeks, max_week=max((float(w["revenue"] or 0) for w in weeks), default=0),
                  lanes=lane_rows, trucks=trucks, export_qs=urlencode(params))


# --------------------------------------------------------------------------- v4: Settings

@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request):
    with db.conn() as c:
        settings = _settings(c)
        settings.update({"company_" + k: v for k, v in money.company().items()})     # v4.6.13
        settings["gmail_account"] = gmail_account()                                    # v5.3.17
        n_folders = c.execute("SELECT count(*) AS n FROM drivers WHERE active").fetchone()["n"]
        file_counts = {r_["status"]: r_["n"] for r_ in c.execute(
            "SELECT status, count(*) AS n FROM files GROUP BY status").fetchall()}
        month = c.execute("""SELECT count(*) AS n FROM files WHERE status = 'done'
                              AND processed_at >= date_trunc('month', now())""").fetchone()["n"]
        routes_today = c.execute("""SELECT count(*) AS n FROM loads WHERE route_at >= date_trunc('day', now())""").fetchone()["n"]
    st = _status()
    prov = routing.provider()
    sa = drive.service_account_email()
    connections = [
        {"name": "Google Drive", "ok": bool(sa) and not st["stale"], "state": "Connected" if sa else "Not set up",
         "detail": f"{n_folders} driver folders" + (" + Unassigned" if config.UNASSIGNED_FOLDER_ID else "")
                   + (f" · last check {st['heartbeat']:%I:%M %p}" if st["heartbeat"] else ""),
         "link": "/files", "link_text": "Files"},
        {"name": "Gemini (reads PDFs)", "ok": bool(config.GEMINI_API_KEY), "state": "Connected" if config.GEMINI_API_KEY else "No key",
         "detail": f"{month} PDFs read this month · model {config.GEMINI_MODEL}" + _times_detail()},
        {"name": "Route miles", "ok": bool(prov), "state": {"google": "Google", "ors": "OpenRouteService"}.get(prov, "Off"),
         "detail": f"{routes_today} routes calculated today" if prov else "pick a provider and add its key"},
        {"name": "Diesel price (EIA)", "ok": bool(config.EIA_API_KEY), "state": "Weekly" if config.EIA_API_KEY else "Manual",
         "detail": f"${settings.get('diesel_price', '?')}/gal"},
    ]
    for cn in eld.connections():
        connections.append({"name": eld.PROVIDERS[cn["provider"]], "ok": bool(cn["enabled"] and cn["last_ok_at"] and not cn["last_error"]),
                            "state": "Off" if not cn["enabled"] else ("Problem" if cn["last_error"] else ("Connected" if cn["last_ok_at"] else "Starting")),
                            "detail": cn["last_error"] or cn["info"] or "", "link": "/settings/eld", "link_text": "ELD settings"})
    if not eld.connections():
        connections.append({"name": "ELDs (GTG, Sharp)", "ok": False, "state": "Not connected", "detail": "add the API keys once",
                            "link": "/settings/eld", "link_text": "Set up"})
    connections += _messaging_rows()
    connections.append({"name": "OTR (factoring)", "ok": otr.enabled(), "form": "otr",
                        "state": ("Stage (test)" if otr.env() == "stage" else "Live") if otr.enabled() else "Not set up",
                        "detail": (f"{config.OTR_USERNAME} · check the files first: {'on' if otr.check_files() else 'off'}"
                                   f" · OTR email: {'on' if otr.send_email() else 'off'}") if otr.enabled()
                                  else "username, password and subscription key from OTR"})
    connections.append({"name": "FMCSA (find a broker's MC #)", "ok": fmcsa.enabled(), "form": "fmcsa",
                        "state": "Connected" if fmcsa.enabled() else "No key", "detail": "Find MC on the brokers / Send to OTR"
                        if fmcsa.enabled() else "add the free webKey when you have it - until then type MCs by hand",
                        "link": "/brokers", "link_text": "Brokers"})
    bd = bol_drive.status()
    connections.append({"name": "BOL copies in Drive", "ok": bd["connected"] and not bd["error"],
                        "state": ("Problem" if bd["error"] else "Connected") if bd["connected"] else ("Not connected" if bd["ready"] else "Not set up"),
                        "detail": (f"{bd['account']} · {bd['copied']} copied" + (f" · {bd['waiting']} waiting" if bd["waiting"] else "")
                                   + (f" · {bd['error']}" if bd["error"] else "")) if bd["connected"]
                                  else "copies of accepted BOLs in the drivers' Drive folders (adds only)",
                        "link": "#bol-drive", "link_text": "Connect" if not bd["connected"] else "Details"})
    st_sms = _status_row("sms_status")
    connections.append({"name": "Text messages (SMS)", "ok": sms.enabled() and st_sms.get("ok", True),
                        "state": ("Problem" if st_sms and not st_sms.get("ok") else "Connected") if sms.enabled() else "Not set up",
                        "detail": ({"every": "texts \"RC sent\" every time", "nogotit": "texts if no Got it in 15 min",
                                    "off": "off"}[sms.when()] + (f" · {st_sms['info']}" if st_sms and not st_sms.get("ok") else ""))
                                  if sms.enabled() else "office Android phone with SMS Gateway for Android"})
    connections += [
        {"name": "Fuel card (NASTC)", "ok": False, "state": "Not connected", "detail": "weekly statement import · coming soon"},
    ]
    forms = _conn_forms()
    for cn in connections:
        cn["form"] = next((g for g, (title, _f) in CONN_GROUPS.items() if title == cn["name"]), None)
        if cn["name"].startswith("Google Drive"):
            cn["form"] = "drive"
    return render(request, "settings.html", settings=settings, status=st, connections=connections, sa_email=sa, conn_forms=forms,
                  rc_terms_default=owndocs.RC_TERMS_DEFAULT, bol_text_default=owndocs.BOL_TEXT_DEFAULT,      # v5.3.22
                  tgd=_tg_admin(), bdrive=bd, bdrive_redirect=bol_drive.REDIRECT,
                  chat_set={"name": chat.sender_name(), "unanswered": chat.unanswered_minutes(),
                            "words": ", ".join(chat.urgent_words())} if telegram.enabled() else None,
                  enc_ok=vault.available(),
                  unassigned_folder=config.UNASSIGNED_FOLDER_ID, n_folders=n_folders, file_counts=file_counts,
                  files_per_folder=config.FILES_PER_FOLDER, eia=bool(config.EIA_API_KEY),
                  office_tz=config.APP_TIMEZONE, admin_user=config.ADMIN_USER, yards=yard.yards())


# --------------------------------------------------------------------------- v4.5.2: Telegram drivers

def _tg_admin() -> dict | None:
    if not telegram.enabled():
        return None
    with db.conn() as c:
        ds = c.execute("""SELECT id, name, phone, active, tg_chat_id, tg_username, tg_linked_at, tg_mode, tg_how, tg_phone,
                                 tg_last_at, tg_note FROM drivers ORDER BY name""").fetchall()
    linked = []
    for d in ds:
        if d["tg_chat_id"]:
            d["phone_state"] = _tg_phone_state(d)
            d["ok_here"] = telegram.may_message(d)
            linked.append(d)
    not_linked = [dict(d, invite=_tg_invite(d), phone_text=telegram.show_phone(telegram.norm_phone(d["phone"])) or d["phone"])
                  for d in ds if d["active"] and not d["tg_chat_id"]]
    return {"bot": telegram.cached_username(), "phone_check": telegram.phone_check(), "open_join": telegram.open_join(),
            "linked": linked, "not_linked": not_linked, "waiting": telegram.people(("waiting",), 50),
            "strangers": telegram.people(("asked", "stranger", "ignored"), 20),
            "drivers": [d for d in ds if d["active"]]}


@app.post("/settings/telegram")
def settings_telegram(request: Request, phone_check: str = Form(""), open_join: str = Form("")):
    with db.conn() as c:
        for key, on in (("tg_phone_check", phone_check), ("tg_open_join", open_join)):
            c.execute("""INSERT INTO settings (key, value) VALUES (%s, %s)
                         ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""", (key, "1" if on else "0"))
    flash(request, "Saved.")
    return back("/settings#tg-drivers")


@app.post("/telegram/people/{pid}/approve")
def telegram_approve(request: Request, pid: int, driver_id: int = Form(0)):
    if not driver_id:
        flash(request, "Pick the driver first.", "error")
        return back("/settings#tg-drivers")
    try:
        name = telegram.approve(pid, driver_id)
        flash(request, f"Approved: {name} is connected to the bot. His number is remembered for next time.")
    except telegram.TgError as e:
        flash(request, str(e), "error")
    return back("/settings#tg-drivers")


@app.post("/telegram/people/{pid}/ignore")
def telegram_ignore(request: Request, pid: int):
    telegram.ignore(pid)
    flash(request, "Ignored. He stays in Recent strangers; the bot doesn't connect him.")
    return back("/settings#tg-drivers")


# --------------------------------------------------------------------------- v4.4.0: BOLs, loads to drivers

def _status_row(key: str) -> dict:
    with db.conn() as c:
        row = c.execute("SELECT value FROM settings WHERE key = %s", (key,)).fetchone()
    if not row or not row["value"]:
        return {}
    st, _, rest = row["value"].partition("|")
    at, _, info = rest.partition("|")
    try:
        when = datetime.fromisoformat(at)
    except ValueError:
        when = None
    return {"ok": st == "ok", "at": when, "info": info}


def _messaging_rows() -> list[dict]:
    rows = []
    with db.conn() as c:
        hb = c.execute("SELECT value FROM settings WHERE key = 'messenger_heartbeat'").fetchone()
        linked = c.execute("SELECT count(*) AS n FROM drivers WHERE tg_chat_id IS NOT NULL AND active").fetchone()["n"]
    alive = False
    if hb and hb["value"]:
        try:
            alive = datetime.fromisoformat(hb["value"]) > datetime.now().astimezone() - timedelta(minutes=3)
        except ValueError:
            pass
    tg = _status_row("tg_status")
    if telegram.enabled():
        rows.append({"name": "Telegram bot", "ok": bool(tg.get("ok")) and alive,
                     "state": ("Connected" if tg.get("ok") else "Problem") if alive else "Messenger not running",
                     "detail": (tg.get("info") or "") + f" · {linked} driver{'s' if linked != 1 else ''} linked"
                               + ("" if alive else " · start the messenger container"), "link": "/bols", "link_text": "BOLs"})
    else:
        rows.append({"name": "Telegram bot", "ok": False, "state": "Not set up", "detail": "add the bot token from @BotFather"})
    ms = _status_row("mail_status")
    if mailer.enabled():
        rows.append({"name": "Email (BOLs, loads)", "ok": bool(ms.get("ok")) and alive,
                     "state": ("Connected" if ms.get("ok") else ("Problem" if ms else "Starting")) if alive else "Messenger not running",
                     "detail": config.MAIL_FROM + (f" · {ms['info']}" if ms and not ms.get("ok") else "")
                               + (f" · checked {ms['at'].astimezone(TZ):%I:%M %p}" if ms.get("at") and ms.get("ok") else "")})
    else:
        rows.append({"name": "Email (BOLs, loads)", "ok": False, "state": "Not set up", "detail": "add the mailbox and its app password"})
    return rows


def _bol_view(b: dict) -> dict:
    """A BOL row for the page: its target, what can still be picked, and labels."""
    b = dict(b)
    b["file_name"] = bols.file_name(b)
    b["stop_text"] = ("All stops · SOLO BOL" if b.get("all_stops") else
                      bols.stop_label({"city": b["stop_city"], "state": b["stop_state"], "location_name": b["stop_name"]},
                                      b["drop_no"], b["drop_count"]) if b["stop_id"] else None)
    ds = bols.drops(b["load_id"]) if b["load_id"] else []
    b["drops"] = [{"id": s["id"], "label": bols.stop_label(s, i, len(ds))} for i, s in enumerate(ds, 1)]
    b["need_stop"] = bool(b["load_id"]) and not b["stop_id"] and len(b["drops"]) > 1
    b["loads"] = []
    if not b["load_id"] and b["driver_id"]:
        with db.conn() as c:
            b["loads"] = c.execute(
                """SELECT l.id, l.bill_number, l.pickup_date, l.status,
                          (SELECT s.city FROM stops s WHERE s.load_id = l.id AND s.kind = 'pickup' ORDER BY s.seq LIMIT 1) AS pu_city,
                          (SELECT s.city FROM stops s WHERE s.load_id = l.id AND s.kind = 'drop' ORDER BY s.seq DESC LIMIT 1) AS dr_city
                     FROM loads_ext l WHERE l.driver_id = %s AND l.pickup_date > CURRENT_DATE - 45
                    ORDER BY l.pickup_date DESC, l.id DESC LIMIT 25""", (b["driver_id"],)).fetchall()
        b["loads"] = [{"id": r["id"], "label": bols.load_title(r) + f" · {r['pickup_date']:%m/%d}" if r["pickup_date"] else bols.load_title(r)}
                      for r in b["loads"]]
    b["src_text"] = {"telegram": "Telegram", "email": "Email", "upload": "Uploaded", "manual": "Received, no file",
                     "drive": "Drive folder", "app": "Driver app"}.get(b["source"], b["source"])
    b["drive"] = _drive_state(b)
    return b


def _bol_drive_marks(info: dict) -> dict:
    for x in info["drops"]:
        for b in x["bols"]:
            b["drive"] = _drive_state(b)
    return info


def _drive_state(b: dict) -> dict | None:
    """v4.5.2: where this BOL's copy in the BOL Drive account is (None = copies are off / not for this one)."""
    if b.get("drive_file_id"):
        return {"state": "copied" if b["status"] == "accepted" else "still", "link": bol_drive.file_link(b["drive_file_id"])}
    if b["status"] != "accepted" or b.get("source") == "manual" or not bol_drive.connected():
        return None
    since = bol_drive.since()
    if since and b.get("decided_at") and b["decided_at"] < since:
        return None
    if b.get("drive_error"):
        return {"state": "failing", "error": b["drive_error"], "gave_up": (b.get("drive_tries") or 0) >= bol_drive.MAX_TRIES}
    return {"state": "waiting"}


@app.get("/bols", response_class=HTMLResponse)
def bols_page(request: Request):
    tab = request.query_params.get("tab") if request.query_params.get("tab") in ("review", "accepted", "rejected", "waiting", "unmatched") else "review"
    rows = [_bol_view(b) for b in bols.listing(tab)] if tab in ("review", "accepted", "rejected") else []
    with db.conn() as c:
        counts = {r["status"]: r["n"] for r in c.execute(
            "SELECT CASE WHEN status = 'asking' THEN 'review' ELSE status END AS status, count(*) AS n FROM bols GROUP BY 1").fetchall()}
    return render(request, "bols.html", doc_kinds=loaddocs.KINDS, rows=rows, tab=tab, counts=counts, reasons=bols.REJECT_REASONS,
                  waiting=_waiting_view(bols.waiting(extra_ids=[r["id"] for r in money.fact_waiting()])),
                  tg_on=telegram.enabled(), mail_on=mailer.enabled(),
                  watch=bol_watch.status(), unmatched=bol_watch.unmatched(), new_docs=_new_docs())


def _new_docs() -> list[dict]:
    """v5.2: documents drivers sent from the app that nobody opened yet (BOLs page, above the tabs)."""
    with db.conn() as c:
        rows = c.execute("""SELECT x.id, x.load_id, x.kind, x.title, x.amount, x.stop_text, x.created_at, x.pages,
                                   l.bill_number, d.name AS driver_name
                              FROM load_docs x JOIN loads l ON l.id = x.load_id LEFT JOIN drivers d ON d.id = x.driver_id
                             WHERE x.seen_at IS NULL AND x.source = 'app' ORDER BY x.created_at DESC LIMIT 30""").fetchall()
    for r in rows:
        r["name"] = loaddocs.name_of(r)
    return rows


_BW: dict = {"at": 0.0, "n": 0}


def _bols_waiting_count(fresh: bool = False) -> int:
    """v4.9.0: loads on BOLs → Waiting for BOL (the same list as the page). A page counts fresh; the 20-second menu check
    reuses it for 30 seconds."""
    import time
    if fresh or time.monotonic() - _BW["at"] > 30:
        _BW["n"] = len(bols.waiting(limit=1000, extra_ids=[r["id"] for r in money.fact_waiting()]))
        _BW["at"] = time.monotonic()
    return _BW["n"]


@app.get("/pickers.json")
def pickers_json():
    """v4.9.2: the grey line and tag for every driver / truck dropdown (by id) - who's loaded, home, free; truck #."""
    drv = {}
    try:
        needs = board.needs()
        trucks = {n["driver_id"]: n.get("truck") for n in needs}
        with db.conn() as c:
            by_id = {d["id"]: d for d in c.execute("SELECT id, name FROM drivers WHERE active").fetchall()}
            cur = {r["driver_id"]: r["unit_number"] for r in c.execute(
                """SELECT DISTINCT ON (a.driver_id) a.driver_id, t.unit_number FROM truck_assignments a JOIN trucks t ON t.id = a.truck_id
                   WHERE a.end_date IS NULL ORDER BY a.driver_id, a.start_date DESC""").fetchall()}
        for o in _driver_opts(needs, by_id):
            t = trucks.get(o["id"]) or cur.get(o["id"])
            drv[str(o["id"])] = {"sub": (f"truck {t} · " if t else "") + (o["sub"] or ""), "tag": o["tag"], "tone": o["tone"]}
        for did, t in cur.items():
            drv.setdefault(str(did), {"sub": f"truck {t}", "tag": "", "tone": "gray"})
        trk = {str(o["id"]): {"sub": o["sub"], "tag": o["tag"], "tone": o["tone"]} for o in _truck_opts()}
    except Exception as e:  # noqa: BLE001 - the lists still work without the grey lines
        print(f"pickers.json: {e}", flush=True)
        trk = {}
    return JSONResponse({"drivers": drv, "trucks": trk}, headers={"Cache-Control": "private, max-age=60"})


@app.get("/bols/count")
def bols_count():
    with db.conn() as c:
        last = c.execute("""SELECT b.id, b.source, l.bill_number, d.name AS driver FROM bols b
                              LEFT JOIN loads l ON l.id = b.load_id LEFT JOIN drivers d ON d.id = b.driver_id
                             WHERE b.status IN ('review', 'asking') ORDER BY b.id DESC LIMIT 1""").fetchone()
    n = bols.review_count()
    tg = telegram.waiting_count()
    total = n + _bols_waiting_count() + loaddocs.new_count()
    text = None
    if last:
        text = " · ".join(x for x in (f"Load {last['bill_number']}" if last["bill_number"] else None, last["driver"],
                                      {"telegram": "Telegram", "email": "Email"}.get(last["source"])) if x)
    return JSONResponse({"n": n, "all": total, "last": last["id"] if last else 0, "text": text, "tg": tg, "tg_text": telegram.waiting_text()},
                        headers={"Cache-Control": "no-store"})


@app.get("/bols/{bol_id}/file")
def bol_file(bol_id: int, download: str = "", preview: str = ""):
    b = bols.get(bol_id)
    if b and b["source"] == "drive" and not b["drive_file_id"]:     # v4.6.15: taken before 4.6.12 - find its Drive file
        with db.conn() as c:
            f = c.execute("SELECT drive_file_id FROM drive_bol_files WHERE bol_id = %s LIMIT 1", (bol_id,)).fetchone()
            if f:
                c.execute("UPDATE bols SET drive_file_id = %s WHERE id = %s AND drive_file_id IS NULL", (f["drive_file_id"], bol_id))
        b = bols.get(bol_id)
    if b and bols.drive_url(b):                 # v4.6.14: from the Drive BOL folder - it opens in Drive
        if preview:                             # v4.8: the preview next to the list (Drive lets /preview sit in a frame)
            return RedirectResponse(f"https://drive.google.com/file/d/{b['drive_file_id']}/preview", status_code=302)
        return RedirectResponse(bols.drive_url(b, bool(download)), status_code=302)
    path = bols.pdf_path(bol_id)
    if not b or not path.exists():
        return Response("This BOL's file isn't on the server" + (" and its Drive file isn't known - open it from the Drive folder,"
                        " or delete it here and press 'Look again' on the BOLs page" if b and b["source"] == "drive" else "")
                        + ".", status_code=404)
    return FileResponse(path, media_type="application/pdf", filename=bols.file_name(b),
                        content_disposition_type="attachment" if download else "inline")


def _bol_back(request: Request, b: dict | None, default: str = "/bols") -> str:
    nxt = request.query_params.get("next") or default
    return _safe_next(nxt, default)


@app.post("/bols/drive-files/hide")
async def bols_drive_hide(request: Request):
    """v4.6.15: take files off "In the Drive BOL folders, not matched" (one, or all of them). Drive isn't touched."""
    form = await request.form()
    ids = [x for x in form.getlist("file_id") if x]
    n = bol_watch.hide(None if form.get("all") == "1" else ids)
    return done(request, "/bols#drive-unmatched", f"{n} file{'s' if n != 1 else ''} taken off the list (still in Drive).")


@app.post("/bols/drive-rescan")
async def bols_drive_rescan(request: Request):
    """v4.6.14: look through every Drive BOL folder again (last 120 days), retry files that matched no load before."""
    if not bol_watch.enabled():
        flash(request, "No Drive BOL folder is set up (Settings → Connections → Google Drive, or a driver's BOL folder).", "error")
        return back("/bols")
    try:
        r = await run_in_threadpool(bol_watch.scan, True, True)
    except Exception as e:  # noqa: BLE001
        flash(request, f"Drive: {e.__class__.__name__}: {str(e)[:150]}", "error")
        return back("/bols")
    flash(request, f"Looked again: {r['new']} file{'s' if r['new'] != 1 else ''} checked · {r['accepted']} BOL{'s' if r['accepted'] != 1 else ''} added"
          + (f" · {r['review']} to review" if r["review"] else "") + (f" · {r['no_load']} with no known load #" if r["no_load"] else "")
          + ".")
    return back("/bols")


@app.post("/bols/{bol_id}/target")
def bol_target(request: Request, bol_id: int, load_id: str = Form(""), stop_id: str = Form(""), next: str = Form("")):
    b = bols.get(bol_id)
    if not b:
        return done(request, "/bols", "BOL not found", "error")
    lid = int(load_id) if load_id.isdigit() else b["load_id"]
    sid = int(stop_id) if stop_id.isdigit() else (b["stop_id"] if lid == b["load_id"] else None)
    bols.set_target(bol_id, lid, sid, all_stops=stop_id == "all")      # v4.6.15: SOLO BOL
    with db.conn() as c:
        c.execute("UPDATE bols SET status = 'review' WHERE id = %s AND status = 'asking'", (bol_id,))
    notes = []
    if b["status"] == "accepted" and lid:          # an accepted BOL moved to "all stops": the load may be complete now
        info = bols.for_load(lid)
        with db.conn() as c:
            row = c.execute("SELECT delivered_at FROM loads WHERE id = %s", (lid,)).fetchone()
        if info["complete"] and row and not row["delivered_at"]:
            notes = loadstore.set_status(lid, "delivered") or []
            notes = ["The load is now Delivered."] + notes
    return done(request, _safe_next(next, "/bols"), "Saved." + (" One BOL for all stops." if stop_id == "all" else ""), notes=notes)


@app.post("/bols/{bol_id}/accept")
def bol_accept(request: Request, bol_id: int, next: str = Form("")):
    try:
        res = bols.accept(bol_id)
    except bols.BolError as e:
        return done(request, _safe_next(next, "/bols"), str(e), "error")
    note = dispatch.tell_driver(bol_id, True, res["delivered"])
    b = bols.get(bol_id)
    what = f"Load {b['bill_number'] or b['load_id']}"
    if res["delivered"]:
        msg = f"BOL accepted · {what} is now Delivered."
    elif res["complete"]:
        msg = f"BOL accepted · {what} has all its BOLs."
    else:
        msg = f"BOL accepted · {what}: {res['accepted']} of {res['total']} stops have a BOL."
    return done(request, _safe_next(next, "/bols"), msg + (f" {note}" if note else ""), "warn" if note else "ok",
                notes=res["notes"])


@app.post("/bols/{bol_id}/reject")
def bol_reject(request: Request, bol_id: int, reason: str = Form(""), other: str = Form(""), next: str = Form("")):
    why = (other or "").strip() or (reason or "").strip()
    if not why:
        return done(request, _safe_next(next, "/bols"), "Pick or type a reason - the driver gets it.", "error")
    try:
        bols.reject(bol_id, why)
    except bols.BolError as e:
        return done(request, _safe_next(next, "/bols"), str(e), "error")
    note = dispatch.tell_driver(bol_id, False)
    return done(request, _safe_next(next, "/bols"), "BOL rejected" + (f". {note}" if note else " · the driver was asked to send it again."),
                "warn" if note else "ok")


def _still_in_drive(b: dict | None) -> str:
    if b and b.get("source") == "drive":
        return " The file itself stays in the driver's BOL folder in Drive."
    if b and b.get("drive_file_id"):
        return (" Its copy is still in Drive (the app never deletes there) - open it to delete it yourself if you want: "
                + bol_drive.file_link(b["drive_file_id"]))
    return ""


@app.post("/bols/{bol_id}/to-docs")
def bol_to_docs(request: Request, bol_id: int, kind: str = Form("pu_bol"), next: str = Form("")):
    """v5.3.13 (owner): not the delivery BOL (a BOL PU, sent before unloading…) -> the load's Documents. The driver isn't told."""
    b = bols.get(bol_id)
    try:
        res = docmove.bol_to_doc(bol_id, kind)
    except docmove.MoveError as e:
        return done(request, _safe_next(next, "/bols"), str(e), "error")
    msg = (f"Moved to load {res['bill']}'s Documents as {loaddocs.KINDS[kind]}. The stop waits for its BOL after unloading."
           + (" The load is back to Loaded." if res["reopened"] else "") + _still_in_drive(b))
    return done(request, _safe_next(next, "/bols"), msg)


@app.post("/bols/{bol_id}/undo")
def bol_undo(request: Request, bol_id: int, next: str = Form("")):
    b = bols.get(bol_id)
    bols.undo(bol_id)
    return done(request, _safe_next(next, "/bols"), "Back in To review. The load's status didn't change." + _still_in_drive(b))


@app.post("/bols/{bol_id}/delete")
def bol_delete(request: Request, bol_id: int, next: str = Form("")):
    b = bols.get(bol_id)
    if b and b["status"] == "accepted" and b["source"] != "manual":   # an accepted file: Undo first (keeps the load right)
        flash(request, "Press Undo first - it's an accepted BOL.", "error")
        return back(_safe_next(next, "/bols"))
    bols.remove(bol_id)
    return done(request, _safe_next(next, "/bols"), "BOL deleted from the app." + _still_in_drive(b))


@app.post("/bols/{bol_id}/drive-retry")
def bol_drive_retry(request: Request, bol_id: int, next: str = Form("")):
    bol_drive.retry(bol_id)
    try:
        bol_drive.copy_bol(bol_id)
        msg, kind = "Copied to Drive.", "ok"
    except Exception as e:  # noqa: BLE001
        with db.conn() as c:
            c.execute("UPDATE bols SET drive_error = %s, drive_tries = 1, drive_tried_at = now() WHERE id = %s", (str(e)[:300], bol_id))
        msg, kind = f"Not copied yet: {e}", "error"
    return done(request, _safe_next(next, "/bols?tab=accepted"), msg, kind)


@app.post("/settings/bol-drive/connect")
def bol_drive_connect(request: Request):
    try:
        return RedirectResponse(bol_drive.start_url(), status_code=303)
    except bol_drive.DriveCopyError as e:
        flash(request, str(e), "error")
        return back("/settings#bol-drive")


@app.post("/settings/bol-drive/finish")
def bol_drive_finish(request: Request, pasted: str = Form("")):
    try:
        email = bol_drive.finish(pasted)
        flash(request, f"Connected to {email}. Accepted BOLs are copied to its Drive from now on (adds files only).")
    except bol_drive.DriveCopyError as e:
        flash(request, str(e), "error")
    return back("/settings#bol-drive")


@app.post("/settings/bol-drive/disconnect")
def bol_drive_disconnect(request: Request):
    bol_drive.disconnect()
    flash(request, "Disconnected. Nothing in that Drive was touched; BOLs stay on the server as before.")
    return back("/settings#bol-drive")


@app.post("/loads/{load_id}/bol-skip")
def load_bol_skip(request: Request, load_id: int, action: str = Form("set"), note: str = Form(""), next: str = Form("")):
    """v4.6.7: stop waiting for a BOL on this load (off Waiting for BOL, no yellow tag on Factoring). Undo clears it."""
    url = _safe_next(next, f"/loads/{load_id}#bol")
    with db.conn() as c:
        l = c.execute("SELECT id, bill_number, status FROM loads_ext WHERE id = %s", (load_id,)).fetchone()
        if not l:
            flash(request, "Load not found.", "error")
            return back(url)
        if action == "undo":
            c.execute("UPDATE loads SET bol_skip_at = NULL, bol_skip_note = NULL WHERE id = %s", (load_id,))
        else:
            c.execute("UPDATE loads SET bol_skip_at = now(), bol_skip_note = %s WHERE id = %s",
                      ((note or "").strip()[:200] or None, load_id))
    name = l["bill_number"] or f"#{load_id}"
    if action == "undo":
        return done(request, url, f"Load {name}: waiting for its BOL again.")
    notes = []
    if l["status"] == "loaded":
        notes = loadstore.set_status(load_id, "delivered") or []
    return done(request, url, f"Load {name}: no BOL needed" + (" · marked Delivered." if l["status"] == "loaded" else "."), notes=notes)


@app.post("/loads/{load_id}/bols/received")
def load_bol_received(request: Request, load_id: int, stop_id: str = Form(""), note: str = Form(""), next: str = Form("")):
    """v4.5.3: BOL received without a file (paper / outside the app) -> the stop counts as having its BOL."""
    try:
        _bid, res = bols.mark_received(load_id, int(stop_id) if stop_id.isdigit() else None, note, config.ADMIN_USER)
    except bols.BolError as e:
        flash(request, str(e), "error")
        return back(_safe_next(next, f"/loads/{load_id}#bol"))
    return done(request, _safe_next(next, f"/loads/{load_id}#bol"),
                "BOL marked received (no file)." + (" The load is now Delivered." if res["delivered"] else
                                                     f" {res['accepted']} of {res['total']} stops have a BOL."), notes=res["notes"])


@app.post("/loads/{load_id}/bols")
async def load_bol_upload(request: Request, load_id: int, stop_id: str = Form(""), files: list[UploadFile] = File(...),
                          next: str = Form("")):
    data = []
    for f in files:
        content = await f.read()
        if content:
            data.append((content, f.filename or "page", f.content_type or ""))
    def _save():
        try:
            bid = bols.create(load_id=load_id, stop_id=int(stop_id) if stop_id.isdigit() else None, driver_id=None,
                              source="upload", status="review", sender=config.ADMIN_USER, files=data,
                              all_stops=stop_id == "all")
        except bols.BolError as e:
            return None, str(e)
        b = bols.get(bid)
        if b["load_id"] and not b["stop_id"] and (b["drop_count"] or 0) > 1:
            return bid, "Saved - pick which stop it's for in BOLs to review."
        try:
            res = bols.accept(bid)
        except bols.BolError as e:
            return bid, str(e)
        return bid, ("Saved · the load is now Delivered." if res["delivered"] else
                     f"Saved · {res['accepted']} of {res['total']} stops have a BOL.")
    bid, msg = await run_in_threadpool(_save)
    if bid is None:
        flash(request, msg, "error")
    else:
        flash(request, f"BOL {msg}")
    return back(_safe_next(next, f"/loads/{load_id}#bol"))


@app.post("/files/{fid}/hide")
def file_hide(request: Request, fid: str, load_id: int = Form(...), undo: str = Form("")):
    """v4.6.4: removes a PDF from its load in the app only (Drive isn't touched). Undo puts it back."""
    with db.conn() as c:
        f = c.execute("SELECT name FROM files WHERE drive_file_id = %s AND load_id = %s", (fid, load_id)).fetchone()
        if not f:
            flash(request, "PDF not found on this load.", "error")
            return back(f"/loads/{load_id}")
        c.execute("UPDATE files SET hidden_at = " + ("NULL" if undo else "now()") + " WHERE drive_file_id = %s", (fid,))
    flash(request, (f"Put back: {f['name']}." if undo else
                    f"Removed from this load in the app: {f['name']}. It's still in Google Drive. (Removed PDFs → Put back)"))
    return back(f"/loads/{load_id}#pdfs")


@app.post("/loads/{load_id}/ask-bol")
def load_ask_bol(request: Request, load_id: int, next: str = Form("")):
    """v4.6.3: "Ask for the BOL" (BOLs → Waiting for BOL)."""
    for ok, m in dispatch.ask_bol(load_id):
        flash(request, m, "ok" if ok else "error")
    return back(_safe_next(next, "/bols?tab=waiting"))


def _waiting_view(rows: list[dict]) -> list[dict]:
    """v4.6.3: Waiting for BOL rows with everything to act right there: stops, BOLs so far, rate con, how to reach him."""
    out = []
    today = _today()
    for w in rows:
        w = dict(w)
        info = _bol_drive_marks(bols.for_load(w["id"]))
        w["stops"] = info["drops"]
        w["multi"] = info["total"] > 1
        w["missing"] = [x for x in info["drops"] if not x["ok"]]
        with db.conn() as c:
            l = c.execute("""SELECT l.truck_number, l.trailer_number, l.broker_name,
                                    (SELECT initcap(s.city) || ', ' || COALESCE(s.state, '') FROM stops s WHERE s.load_id = l.id AND s.kind = 'pickup' ORDER BY s.seq LIMIT 1) AS pu,
                                    (SELECT initcap(s.city) || ', ' || COALESCE(s.state, '') FROM stops s WHERE s.load_id = l.id AND s.kind = 'drop' ORDER BY s.seq DESC LIMIT 1) AS dr
                               FROM loads_ext l WHERE l.id = %s""", (w["id"],)).fetchone()
            rc = c.execute(f"""SELECT drive_file_id, name FROM files f WHERE f.load_id = %s AND f.status = 'done'
                                  AND NOT {loadstore.SUPERSEDED} ORDER BY f.uploaded_at DESC NULLS LAST LIMIT 1""", (w["id"],)).fetchone()
            d = c.execute("SELECT * FROM drivers WHERE id = %s", (w["driver_id"],)).fetchone() if w["driver_id"] else None
            ask = c.execute("""SELECT max(sent_at) AS at FROM driver_messages WHERE load_id = %s AND kind = 'ask' AND ok""",
                            (w["id"],)).fetchone()["at"]
        w.update(l or {})
        w["route"] = " → ".join(x for x in ((l or {}).get("pu"), (l or {}).get("dr")) if x)
        w["rc_link"] = f"https://drive.google.com/file/d/{rc['drive_file_id']}/view" if rc else None
        w["late_days"] = (today - w["drop_date"]).days if w.get("drop_date") else None
        w["asked_at"] = ask
        ch = dispatch.channels(d) if d else {}
        w["can_ask"] = bool(ch.get("telegram") or ch.get("email"))
        w["ask_how"] = " + ".join(x for x, k in (("Telegram", "telegram"), ("email", "email")) if ch.get(k)) if d else ""
        out.append(w)
    return out


@app.post("/loads/{load_id}/send")
def load_send(request: Request, load_id: int, via: list[str] = Form([]), attach_rc: str = Form(""), text_driver: str = Form(""),
              note: str = Form(""), next: str = Form(""), attach_bol: str = Form("")):
    with db.conn() as c:     # v4.6.2: the note goes with the load (Telegram + email) and stays for a resend
        c.execute("UPDATE loads SET driver_note = %s WHERE id = %s", ((note or "").strip()[:1000] or None, load_id))
    res = dispatch.send_load(load_id, [v for v in via if v in ("telegram", "email")], attach_rc == "on", text_driver == "on",
                             attach_bol=attach_bol == "on")                  # v5.3.22: our own load's BOLs to print
    for ok, m in res:
        flash(request, m, "ok" if ok else "error")
    return back(_safe_next(next, f"/loads/{load_id}") + "#send")


# --------------------------------------------------------------------------- v4.6.6: send many loads in one click

def _sent_text(at: datetime) -> str:
    t = at.astimezone(TZ)
    hm = f"{t:%I:%M %p}".lstrip("0")
    d = (_today() - t.date()).days
    return hm if d == 0 else ("yesterday " + hm if d == 1 else f"{t:%a %m/%d} {hm}")


def _send_marks(evs: list[dict]) -> None:
    """Puts e["send"] on pickup rows: can it be sent in one click, and when it was sent."""
    picks = [e for e in evs if e["kind"] == "pickup"]
    state = dispatch.sent_state([e["id"] for e in picks])
    dids = {e["driver_id"] for e in picks if e.get("driver_id")}
    with db.conn() as c:
        drv = {d["id"]: d for d in c.execute("SELECT * FROM drivers WHERE id = ANY(%s)", (list(dids),)).fetchall()} if dids else {}
    busy = dispatch.busy_ids()
    for e in picks:
        st = state.get(e["id"])
        why = None
        if e["status"] != "booked":
            why = "already loaded"
        elif not e.get("driver_id"):
            why = "assign a driver first"
        elif not dispatch.default_via(drv.get(e["driver_id"]) or {}):
            why = "no Telegram or email"
        good = bool(st and st.get("at"))
        failed = (st or {}).get("failed")
        e["send"] = {"can": why is None, "why": why, "sent": good, "failed": failed, "sending": e["id"] in busy,
                     "at": _sent_text(st["at"]) if good else None, "changed": st["changed"] if good else None,
                     "todo": why is None and e["id"] not in busy and (not good or bool(st["changed"]) or bool(failed))}


@app.post("/loads/send-many")
def loads_send_many(request: Request, load_id: list[int] = Form([]), next: str = Form("")):
    ids = list(dict.fromkeys(load_id))[:60]
    url = _safe_next(next, "/today")
    if not ids:
        flash(request, "Tick at least one load.", "error")
        return back(url)
    text_driver = sms.enabled() and sms.when() != "off"
    if request.headers.get("x-background") == "1":      # v4.6.9: the page doesn't wait - it follows the job
        return JSONResponse(dispatch.start_send_many(ids, text_driver))
    res = dispatch.send_many(ids, text_driver)
    n, probs = res["sent"], res["problems"]
    flash(request, f"Sent {n} load{'s' if n != 1 else ''}" + (f" · {len(probs)} problem{'s' if len(probs) != 1 else ''}" if probs else " · 0 problems")
          + ".", "ok" if not probs else "error")
    for _, m in probs[:8]:
        flash(request, m, "error")
    return back(url)


@app.get("/loads/send-many/{job_id}")
def loads_send_many_job(job_id: str):
    j = dispatch.job_view(job_id)
    return JSONResponse(j) if j else JSONResponse({"error": "not found"}, status_code=404)


@app.post("/drivers/{driver_id}/telegram")
def driver_telegram(request: Request, driver_id: int, action: str = Form("link"), next: str = Form("")):
    url = _safe_next(next, f"/drivers/{driver_id}#telegram")
    if action == "unlink":
        telegram.unlink(driver_id)
        flash(request, "Telegram unlinked. The bot ignores his account now.")
        return back(url)
    elif not telegram.enabled():
        flash(request, "Set up the Telegram bot first: Settings → Connections → Telegram bot.", "error")
    else:
        code, url = telegram.new_link(driver_id)
        if not url:
            flash(request, "Couldn't reach Telegram to get the bot's name - check the token and try again.", "error")
        else:
            flash(request, "New link made - send it to the driver. It works once, for 24 hours.")
    return back(f"/drivers/{driver_id}#telegram")


@app.post("/drivers/{driver_id}/send-via")
def driver_send_via(request: Request, driver_id: int, send_via: str = Form("")):
    with db.conn() as c:
        c.execute("UPDATE drivers SET send_via = %s WHERE id = %s",
                  (send_via if send_via in ("telegram", "email", "both") else None, driver_id))
    flash(request, "Saved.")
    return back(f"/drivers/{driver_id}#telegram")


# --------------------------------------------------------------------------- v4.5.0: factoring, settlements

def _week_arg(request: Request) -> date:
    return money.parse_week(request.query_params.get("week")) or money.default_week()


def _week_opts(ws: date, back: int = 6, ahead: int = 4) -> list[dict]:
    out = []
    for i in range(-back, ahead + 1):
        w = ws + timedelta(days=7 * i)
        inf = money.week_info(w)
        out.append({"value": w.isoformat(), "label": inf["label"], "sub": inf["pay_label"], "on": i == 0})   # v4.9.2: paid date = grey line
    return out


# --------------------------------------------------------------------------- v5.3.0 Settings -> Backup (super admin)

@app.get("/settings/backup", response_class=HTMLResponse)
def backup_page(request: Request):
    from . import backup
    st = backup.status()
    files, files_err = [], None
    if not st["problems"]:
        try:
            files = backup.list_backups()[:20]
        except Exception as e:  # noqa: BLE001
            files_err = f"Can't list the folder: {e.__class__.__name__}"
    return render(request, "settings_backup.html", st=st, files=files, files_err=files_err, keep_days=backup.KEEP_DAYS,
                  keep_newest=backup.KEEP_NEWEST, hour=backup.HOUR)


@app.post("/settings/backup")
def backup_save(request: Request, folder: str = Form(""), delete_old: str = Form("")):
    from . import backup
    backup.save_settings(folder, delete_old == "1")
    auth.log_event("settings_backup", by=auth.current_id(), detail=f"delete old {'on' if delete_old == '1' else 'off'}")
    flash(request, "Saved.")
    return RedirectResponse("/settings/backup", status_code=303)


@app.post("/settings/backup/check")
async def backup_check(request: Request):
    from . import backup
    try:
        flash(request, await run_in_threadpool(backup.check_folder) + " - the backup account can add files there.")
    except backup.BackupError as e:
        flash(request, str(e), "error")
    return RedirectResponse("/settings/backup", status_code=303)


@app.post("/settings/backup/now")
async def backup_now(request: Request):
    from . import backup
    st = await run_in_threadpool(backup.run, f"by {auth.current_name() or 'hand'}")
    if st["ok"]:
        flash(request, f"Backup saved: {st['name']} ({st['size'] / 1e6:.1f} MB).")
    else:
        flash(request, f"Backup failed: {st.get('error')}", "error")
    return RedirectResponse("/settings/backup", status_code=303)


@app.get("/factoring", response_class=HTMLResponse)
def factoring_page(request: Request):
    """v4.6.12: factoring every day - a load is ready to upload as soon as its BOL is in."""
    q = request.query_params
    view = q.get("view") if q.get("view") in ("ready", "wait", "up") else "ready"
    ws = _week_arg(request) if q.get("week") else money.week_start(_today())
    all_rows = money._fact_all()
    ready, waiting = money.fact_ready(all_rows), money.fact_waiting(all_rows)
    uploaded = money.fact_uploaded(ws) if view == "up" else []
    rows = {"ready": ready, "wait": waiting, "up": uploaded}[view]
    drv = int(q["driver"]) if (q.get("driver") or "").isdigit() else None
    text = (q.get("q") or "").strip().lower()
    shown = [r for r in rows if (not drv or r["driver_id"] == drv)
             and (not text or text in " ".join(str(x or "") for x in (r["bill_number"], r["broker_name"], r["driver"], r["customer_ref"])).lower())]
    sort = money.fact_sort_get(view)                                   # v5.2.5 the tab's order (v5.3.2: column + way)
    sort_key, sort_desc = money.fact_sort_parse(sort)
    shown = money.fact_sorted(view, shown, sort)
    # groups: by the day the BOL came in (ready), by the day uploaded (uploaded), or "delivered" / "paid up front" (waiting)
    groups: list = []
    def key(r):
        if view == "ready":
            return r["bol_at"].astimezone(TZ).date()
        if view == "up":
            return r["factored_at"].astimezone(TZ).date()
        return "up" if (r["up_front"] and not r["delivered_at"]) else "del"
    for r in shown:
        k = key(r) if sort_key == "day" else "all"                     # other orders: one list, no day groups
        if not groups or groups[-1]["key"] != k:
            groups.append({"key": k, "rows": []})
        groups[-1]["rows"].append(r)
    t = _today()
    for g in groups:
        k = g["key"]
        if k == "all":
            way = {"load": ("A → Z", "Z → A"), "driver": ("A → Z", "Z → A"), "broker": ("A → Z", "Z → A"),
                   "amount": ("smallest first", "biggest first"), "check": ("earliest week first", "latest week first")}
            g["title"] = "My order" if sort_key == "mine" else \
                f"By {money.FACT_SORTS[sort_key].lower().replace('load #', 'load #')} · {way[sort_key][1 if sort_desc else 0]}"
        elif view == "wait":
            g["title"] = "Paid up front, still on the road" if k == "up" else "Delivered, no BOL yet"
        else:
            g["title"] = ("Today · " if k == t else ("Yesterday · " if k == t - timedelta(days=1) else "")) + k.strftime("%a %m/%d")
        g["total"] = sum((r["amount"] for r in g["rows"]), Decimal(0))
    now = datetime.now(TZ)
    up_week = money.fact_uploaded(money.week_start(t))
    base = {"view": view if view != "ready" else "", "week": ws.isoformat() if view == "up" and q.get("week") else "",
            "driver": drv or "", "q": q.get("q") or ""}
    def url(**ch):
        p_ = {**base, **ch}
        return "/factoring?" + urlencode({k: v for k, v in p_.items() if v})
    info = money.week_info(ws)
    with db.conn() as c:
        drivers = c.execute("SELECT id, name FROM drivers WHERE active ORDER BY name").fetchall()
    ready_ids = [r["id"] for r in money.fact_sorted("ready", ready, money.fact_sort_get("ready"))]
    # v5.3.19: detention… added after its load was uploaded - sent by itself
    fx = lateextra.to_factor() if view == "ready" else (lateextra.factored_in(ws) if view == "up" else [])
    fx = [x for x in fx if (not drv or x["driver_id"] == drv) and (not text or text in " ".join(
        str(v or "") for v in (x["bill_number"], x["broker_name"], x["driver"], x.get("customer_ref"))).lower())] if fx else []
    n_fx = len(lateextra.to_factor())
    otr_state = otrsend.state([r["id"] for r in shown])                  # v5.4.0
    return render(request, "factoring.html", view=view, groups=groups, n_shown=len(shown), week=info, drv=drv, fx=fx,
                  otr_state=otr_state, otr_on=otr.enabled(), otr_check=otr.check_files(), otr_env=otr.env(),
                  otr_tags=otrwatch.for_loads([r["id"] for r in shown]),                                  # v5.4.3
                  sort=sort, sorts=money.FACT_SORTS, sort_key=sort_key, sort_desc=sort_desc,
                  text=q.get("q") or "", drivers=drivers, here_url=url(),
                  n_ready=len(ready), tot_ready=sum((r["amount"] for r in ready), Decimal(0)),
                  n_wait=len(waiting), tot_wait=sum((r["amount"] for r in waiting), Decimal(0)),
                  n_wait_up=sum(1 for r in waiting if r["up_front"]),
                  up_today=sum((r["amount"] for r in up_week if r["factored_at"].astimezone(TZ).date() == t), Decimal(0)),
                  n_up_today=sum(1 for r in up_week if r["factored_at"].astimezone(TZ).date() == t),
                  up_week=sum((r["amount"] for r in up_week), Decimal(0)), n_up_week=len(up_week),
                  view_urls=[{"key": k, "label": lab, "url": url(view=k if k != "ready" else "", week=""), "n": n}
                             for k, lab, n in (("ready", "Ready to upload", len(ready) + n_fx), ("wait", "Waiting for BOL", len(waiting)),
                                               ("up", "Uploaded", None))],
                  prev_url=url(week=info["prev"].isoformat()), next_url=url(week=info["next"].isoformat()),
                  this_url=url(week=""), now=now, ready_ids=ready_ids, week_opts=_week_opts(money.default_week()),
                  cards=kpi.factoring_cards(len(ready), sum((r["amount"] for r in ready), Decimal(0)),
                                            sum(1 for r in up_week if r["factored_at"].astimezone(TZ).date() == t),
                                            sum((r["amount"] for r in up_week if r["factored_at"].astimezone(TZ).date() == t), Decimal(0)),
                                            len(up_week), sum((r["amount"] for r in up_week), Decimal(0)),
                                            len(waiting), sum((r["amount"] for r in waiting), Decimal(0)), sum(1 for r in waiting if r["up_front"])))


def _ids(form) -> list[int]:
    return [int(x) for x in form.getlist("ids") if str(x).isdigit()]


@app.post("/factoring/action")
async def factoring_action(request: Request):
    form = await request.form()
    ids, action, nxt = _ids(form), form.get("action", ""), _safe_next(form.get("next"), "/factoring")
    if not ids:
        flash(request, "Tick the loads first.", "error")
        return back(nxt)
    if action in ("uploaded", "not_uploaded"):
        n = money.set_factored(ids, action == "uploaded")
        flash(request, f"{n} load{'s' if n != 1 else ''} marked {'uploaded to factoring' if action == 'uploaded' else 'not uploaded'}.")
    elif action == "move":
        to = money.parse_week(form.get("to_week")) if form.get("to_week") not in ("", "back") else None
        if form.get("to_week") == "":
            flash(request, "Pick the week.", "error")
            return back(nxt)
        n, stuck = await run_in_threadpool(money.move, ids, to, form.get("note"))
        if stuck:
            flash(request, f"Not moved: {', '.join(stuck)} {'is' if len(stuck) == 1 else 'are'} on a check already marked paid. "
                           "Undo 'paid' on that settlement first.", "error")
        else:
            flash(request, f"{n} load{'s' if n != 1 else ''} moved to " +
                  (f"{money.week_info(to)['label']} ({money.week_info(to)['pay_label']})." if to else "the week of their delivery."))
    elif action == "otr":                                            # v5.4.0: bulk - only with "check files first" off
        if otr.check_files():
            flash(request, "Open each load's files first: send them one at a time from ⋮ → Send to OTR "
                           "(or switch off \"Check the files before sending\" in Settings → Connections → OTR).", "error")
            return back(nxt)
        sent_ok, skipped = await run_in_threadpool(otrsend.send_many, ids)
        if sent_ok:
            flash(request, f"Sent to OTR: {', '.join(sent_ok)}.")
        if skipped:
            flash(request, "Not sent: " + " · ".join(skipped), "error")
    elif action == "zip":
        data, problems = await run_in_threadpool(money.bol_zip, ids)
        return Response(data, media_type="application/zip",
                        headers={"Content-Disposition": f'attachment; filename="BOLs {_today():%m-%d-%Y}.zip"'})
    return back(nxt)


@app.post("/factoring/extras/{extra_id}")
def factoring_extra(request: Request, extra_id: int, action: str = Form("sent"), next: str = Form("")):
    """v5.3.19: an extra added after its load was uploaded (detention…) - sent to factoring by itself / undo."""
    nxt = _safe_next(next, "/factoring")
    lid = lateextra.set_factored(extra_id, action == "sent")
    if not lid:
        return done(request, nxt, "Not found.", "error")
    return done(request, nxt, "Marked sent to factoring." if action == "sent" else "Back on Ready to upload.")


@app.get("/factoring/extras/{extra_id}.zip")
async def factoring_extra_zip(extra_id: int):
    """The papers for it: the newest (revised) rate con + the load's BOLs."""
    x = lateextra.get(extra_id)
    if not x:
        return Response("Not found", status_code=404)
    data, _ = await run_in_threadpool(money.bol_zip, [x["load_id"]])
    with db.conn() as c:
        b = c.execute("SELECT bill_number FROM loads WHERE id = %s", (x["load_id"],)).fetchone()
    name = f"{(b and b['bill_number']) or x['load_id']} {x['kind']}".replace('"', "").replace("/", "-")
    return Response(data, media_type="application/zip", headers={"Content-Disposition": f'attachment; filename="{name}.zip"'})


@app.post("/settlements/extras/{extra_id}/share")
def settlement_extra_share(request: Request, extra_id: int, mode: str = Form("all"), amount: str = Form(""), next: str = Form("")):
    """v5.3.19 ⋮ → what the driver gets of a detention / layover…: all of it · minus dispatch % · a typed amount."""
    nxt = _safe_next(next, "/settlements")
    try:
        lateextra.set_share(extra_id, mode if mode in ("all", "pct", "typed") else "all", amount.replace("$", "").replace(",", "").strip())
    except ValueError as e:
        return done(request, nxt, str(e), "error")
    return done(request, nxt, "Saved.")


@app.post("/settlements/extras/{extra_id}/move")
def settlement_extra_move(request: Request, extra_id: int, to: str = Form(""), next: str = Form("")):
    nxt = _safe_next(next, "/settlements")
    w = money.parse_week(to)
    if not w:
        return done(request, nxt, "Pick the week.", "error")
    try:
        lateextra.move_week(extra_id, w)
    except ValueError as e:
        return done(request, nxt, str(e), "error")
    return done(request, nxt, f"Moved to {money.week_info(w)['label']}.")


@app.post("/loads/{load_id}/after-paid")
def load_after_paid(request: Request, load_id: int, kind: str = Form("Detention"), amount: str = Form(""), note: str = Form(""),
                    factor: str = Form(""), next: str = Form("")):
    """v5.3.19 load page ⋯ → ＋ Extra after paid…: detention… for a load whose check is paid / that was sent to factoring.
    On the driver's next open check (all of it to him) and, when the load was uploaded, on Factoring by itself."""
    nxt = _safe_next(next, f"/loads/{load_id}")
    try:
        a = _amt(amount)
        lateextra.add_after_paid(load_id, kind, a, note, factor == "1")
    except ValueError as e:
        return done(request, nxt, str(e), "error")
    return done(request, nxt, f"{kind or 'Detention'} added - on the driver's next open check" + (" and on Factoring." if factor == "1" else "."))


@app.post("/factoring/sort")
def factoring_sort(request: Request, tab: str = Form(""), sort: str = Form(""), col: str = Form(""), next: str = Form("")):
    """v5.2.5 which order a tab shows (kept for the whole office). v5.3.2: col = a column name clicked (again = the other
    way); sort = an exact choice (the phone's Sort list, "mine")."""
    if col:
        money.fact_sort_click(tab, col)
    else:
        money.fact_sort_set(tab, sort)
    return back(_safe_next(next, "/factoring"))


@app.post("/factoring/order")
async def factoring_order(request: Request):
    """v5.2.5 rows dragged (or ▲▼ on the phone) in My order: was = the ids on the screen before, ids = after."""
    form = await request.form()
    tab = form.get("tab", "")
    was = [int(x) for x in (form.get("was") or "").split(",") if x.strip().isdigit()]
    now = [int(x) for x in (form.get("ids") or "").split(",") if x.strip().isdigit()]
    n = money.fact_reorder(tab, was, now)
    if n and form.get("mine"):                         # v5.3.2: dragged while sorted by a column -> My order from now on
        money.fact_sort_set(tab, "mine")
    if form.get("ajax"):
        return JSONResponse({"ok": bool(n), "n": n})
    return back(_safe_next(form.get("next"), "/factoring"))


@app.get("/factoring.xlsx")
def factoring_xlsx(request: Request):
    """The list being looked at (Ready to upload / Waiting for BOL / Uploaded in a week)."""
    q = request.query_params
    view = q.get("view") if q.get("view") in ("ready", "wait", "up") else "ready"
    if view == "up":
        ws = _week_arg(request) if q.get("week") else money.week_start(_today())
        rows, title = money.fact_uploaded(ws), f"Uploaded week {ws:%m-%d}"
    else:
        rows = money.fact_ready() if view == "ready" else money.fact_waiting()
        title = "Ready to upload" if view == "ready" else "Waiting for BOL"
    rows = money.fact_sorted(view, rows, money.fact_sort_get(view))     # v5.2.5 the same order as on the screen
    data = money.factoring_excel(title, rows)
    return Response(data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="Factoring - {title} {_today():%m-%d-%Y}.xlsx"'})


@app.post("/loads/{load_id}/factored")
def load_factored(request: Request, load_id: int, on: str = Form("1"), next: str = Form("")):
    money.set_factored([load_id], on == "1")
    return done(request, _safe_next(next, f"/loads/{load_id}"), "Marked uploaded to factoring." if on == "1" else "Marked not uploaded.")


@app.get("/settlements", response_class=HTMLResponse)
def settlements_page(request: Request):
    ws = _week_arg(request)
    lst = money.week_drivers(ws)
    q = request.query_params
    drv = int(q["driver"]) if (q.get("driver") or "").isdigit() else None
    if not drv and lst:
        drv = next((x["driver"]["id"] for x in lst if x["status"] != "empty"), lst[0]["driver"]["id"])
    sh = money.sheet(drv, ws) if drv else None
    info = money.week_info(ws)
    def url(**ch):
        p_ = {"week": ws.isoformat(), "driver": drv or "", **ch}
        return "/settlements?" + urlencode({k: v for k, v in p_.items() if v})
    return render(request, "settlement.html", lst=lst, sh=sh, week=info, drv=drv, url=url,
                  sending=bgjobs.busy_drivers(ws), last_send=bgjobs.last("settlements", ws),          # v5.4.2
                  total=sum((x["check"] for x in lst if x["status"] != "empty"), Decimal(0)),
                  n_paid=sum(1 for x in lst if x["status"] == "paid"), n_all=sum(1 for x in lst if x["status"] != "empty"),
                  prev_url=url(week=info["prev"].isoformat()), next_url=url(week=info["next"].isoformat()),
                  this_url=url(week=money.default_week().isoformat()), deductions=money.DEDUCTIONS, ded_last=money.last_deductions(drv) if drv else {},
                  extra_kinds=money.EXTRA_KINDS, week_opts=_week_opts(ws), today=_today(),
                  fuel_rep=fuel.week_report(ws), cards=kpi.settle_cards(ws, lst))


def _totals_args(request: Request):
    q = request.query_params
    drv = int(q["driver"]) if (q.get("driver") or "").isdigit() else None
    to = money.parse_week(q.get("to")) or money.default_week()
    fr = money.parse_week(q.get("from")) or (to - timedelta(days=21))
    return drv, fr, to


@app.get("/settlements/totals", response_class=HTMLResponse)
def settlements_totals(request: Request):
    """v4.9.0 Settlements → Totals: paid checks of a driver (a line per week) or of all drivers (a line per driver), From → To week."""
    drv, fr, to = _totals_args(request)
    tt = money.totals(drv, fr, to)
    with db.conn() as c:
        drivers = c.execute("SELECT id, name FROM drivers WHERE active OR id = %s ORDER BY name", (drv,)).fetchall()
        first = c.execute("SELECT min(week_start) AS w FROM settlements WHERE paid_at IS NOT NULL").fetchone()["w"]
    last = money.default_week() + timedelta(days=7)
    start = min(first or last, tt["from"], last - timedelta(days=7 * 26))
    st = {}
    if drv:
        with db.conn() as c:
            st = {r["week_start"]: r for r in c.execute("SELECT week_start, paid_at, sent_at FROM settlements WHERE driver_id = %s",
                                                         (drv,)).fetchall()}
    weeks = []
    w = last
    while w >= start:
        inf = money.week_info(w)
        o = {"value": w.isoformat(), "label": f"Week {inf['no']} · Mon {w:%m/%d/%y}", "sub": inf["pay_label"]}
        if drv and w <= money.default_week():          # v4.9.2: Paid / Sent / Not paid for this driver
            r = st.get(w)
            o["tag"], o["tone"] = (("Paid", "ok") if r and r["paid_at"] else ("Sent", "blue") if r and r["sent_at"] else ("Not paid", "gray"))
        weeks.append(o)
        w -= timedelta(days=7)
    name = next((d["name"] for d in drivers if d["id"] == drv), None)
    def url(**ch):
        p_ = {"driver": drv or "", "from": tt["from"].isoformat(), "to": tt["to"].isoformat(), **ch}
        return "/settlements/totals?" + urlencode({k: v for k, v in p_.items() if v})
    n = tt["tot"]["checks"]
    cards = [kpi.card("Checks paid", kpi.short_money(tt["tot"]["check"]), f"{n} check{'s' if n != 1 else ''}"
                      + (f" · avg {kpi.short_money(tt['tot']['check'] / n)}" if n else ""), [r["check"] for r in reversed(tt["rows"])] if drv else None, delta=("", "mu")),
             kpi.card("Gross", kpi.short_money(tt["tot"]["gross"]), f"{tt['tot']['loads']} loads", [r["gross"] for r in reversed(tt["rows"])] if drv else None, delta=("", "mu")),
             kpi.card("Fuel + DEF + fees", kpi.short_money(tt["tot"]["fuel_def"]),
                      f"{tt['tot']['fuel_def'] / tt['tot']['gross'] * 100:.0f}% of gross" if tt["tot"]["gross"] else "", None)]
    return render(request, "settlement_totals.html", tt=tt, drv=drv, drv_name=name, drivers=drivers, weeks=weeks, url=url, cards=cards,
                  wk_from=money.week_info(tt["from"]), wk_to=money.week_info(tt["to"]))


@app.get("/settlements/totals.xlsx")
def settlements_totals_xlsx(request: Request):
    drv, fr, to = _totals_args(request)
    tt = money.totals(drv, fr, to)
    with db.conn() as c:
        d = c.execute("SELECT name FROM drivers WHERE id = %s", (drv,)).fetchone() if drv else None
    title = (d["name"] if d else "All drivers") + " — settlements"
    name = f"{d['name'] if d else 'All drivers'} settlements {tt['from']:%m.%d.%y}-{tt['to'] + timedelta(days=6):%m.%d.%y}.xlsx".replace("/", "-")
    return Response(money.totals_excel(tt, title), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


def _money_back(request, driver_id, ws, anchor=""):
    return back(f"/settlements?week={ws.isoformat()}&driver={driver_id}{anchor}")


@app.post("/settlements/{driver_id}/{week}/line")
def settlement_line(request: Request, driver_id: int, week: str, kind: str = Form(...), day: str = Form(""),
                    label: str = Form(""), reason: str = Form(""), amount: str = Form(""), pct: str = Form(""),
                    def_amt: str = Form(""), cash_adv: str = Form(""), dead_head: str = Form(""), take_pct: str = Form(""),
                    next: str = Form(""), fee: str = Form("")):
    ws = money.parse_week(week)
    if not ws or kind not in ("revenue", "fuel", "deduction"):
        return back("/settlements")
    def num(s):
        s = (s or "").replace("$", "").replace(",", "").strip()
        try:
            return Decimal(s) if s else None
        except Exception:  # noqa: BLE001
            raise ValueError(f'"{s}" is not a number') from None
    try:
        vals = {k: num(v) for k, v in (("amount", amount), ("def_amt", def_amt), ("cash_adv", cash_adv), ("dead_head", dead_head),
                                       ("fee", fee))}
        p_ = num(pct)
        if kind == "revenue" and p_ is None and not take_pct:      # v4.8 ＋ Bonus: no dispatch % unless the box is ticked
            p_ = Decimal(0)
        if not any(vals.values()):
            raise ValueError("Type an amount.")
        money.add_line(driver_id, ws, kind, day=checks.parse_date(day) if day else None, label=label.strip() or None,
                       reason=reason.strip() or None, pct=p_, **vals)
    except ValueError as e:
        flash(request, str(e), "error")
    if next:
        return back(_safe_next(next, "/settlements"))
    return _money_back(request, driver_id, ws, "#" + ("adjust" if kind != "fuel" else kind))


@app.post("/settlements/{driver_id}/{week}/manual-load")
def settlement_manual_load(request: Request, driver_id: int, week: str, bill: str = Form(""), broker: str = Form(""),
                           pu_day: str = Form(""), pu_place: str = Form(""), dr_day: str = Form(""), dr_place: str = Form(""),
                           amount: str = Form(""), pct: str = Form(""), driver_pay: str = Form(""), note: str = Form(""),
                           next: str = Form("")):
    """v4.8.1 ＋ Revenues → A load not in the app: on this check only (not in Loads, Today, Factoring)."""
    ws = money.parse_week(week) or money.default_week()
    nxt = _safe_next(next, f"/settlements?week={ws.isoformat()}&driver={driver_id}#revenue")
    try:
        a = _amt(amount)
        if not a or a <= 0:
            raise ValueError("Type the load's amount.")
        if not bill.strip():
            raise ValueError("Type the load #.")
        p_ = _amt(pct)
        if p_ is not None and not 0 <= p_ <= 100:
            raise ValueError("Dispatch % is 0–100.")
        money.add_line(driver_id, ws, "revenue", manual_load=True, label=bill.strip()[:40], broker=broker.strip()[:60] or None,
                       day=checks.parse_date(pu_day) if pu_day else None, day2=checks.parse_date(dr_day) if dr_day else None,
                       pu_place=pu_place.strip()[:60] or None, dr_place=dr_place.strip()[:60] or None, amount=a, pct=p_,
                       driver_amt=_amt(driver_pay), reason=note.strip()[:200] or None)
    except ValueError as e:
        return done(request, nxt, str(e), "error")
    return done(request, nxt, f"Load {bill.strip()} added to this check.")


@app.post("/settlement-lines/{line_id}/load-edit")
def settlement_manual_load_edit(request: Request, line_id: int, bill: str = Form(""), broker: str = Form(""),
                                pu_day: str = Form(""), pu_place: str = Form(""), dr_day: str = Form(""), dr_place: str = Form(""),
                                amount: str = Form(""), pct: str = Form(""), driver_pay: str = Form(""), note: str = Form(""),
                                next: str = Form("")):
    nxt = _safe_next(next, "/settlements")
    try:
        fuel._line_locked(line_id)
        a = _amt(amount)
        if not a or a <= 0:
            raise ValueError("Type the load's amount.")
        with db.conn() as c:
            c.execute("""UPDATE settlement_lines SET label = %s, broker = %s, day = %s, day2 = %s, pu_place = %s, dr_place = %s,
                                amount = %s, pct = %s, driver_amt = %s, reason = %s WHERE id = %s AND manual_load""",
                      (bill.strip()[:40] or "Load", broker.strip()[:60] or None, checks.parse_date(pu_day) if pu_day else None,
                       checks.parse_date(dr_day) if dr_day else None, pu_place.strip()[:60] or None, dr_place.strip()[:60] or None,
                       a, _amt(pct), _amt(driver_pay), note.strip()[:200] or None, line_id))
    except ValueError as e:
        return done(request, nxt, str(e), "error")
    return done(request, nxt, "Saved.")


@app.post("/settlements/{driver_id}/{week}/escrow-line")
def settlement_escrow_line(request: Request, driver_id: int, week: str, direction: str = Form("in"), amount: str = Form(""),
                           note: str = Form(""), next: str = Form("")):
    """v4.8.1 ＋ Escrow on a check: put into escrow (− from the check) / take from escrow (+ on the check)."""
    ws = money.parse_week(week) or money.default_week()
    nxt = _safe_next(next, f"/settlements?week={ws.isoformat()}&driver={driver_id}#escrow")
    try:
        if direction == "out":
            have = money.escrow_book(driver_id)["after"]
            if (_amt(amount) or 0) > have:
                raise ValueError(f"He has ${have:,.2f} in escrow.")
        money.escrow_line(driver_id, ws, direction, _amt(amount) or 0, note)
    except ValueError as e:
        return done(request, nxt, str(e), "error")
    return done(request, nxt, "Escrow: " + ("put in from the check." if direction != "out" else "taken out, paid on the check."))


@app.post("/drivers/{driver_id}/escrow/send")
def driver_escrow_send(request: Request, driver_id: int, amount: str = Form(""), day: str = Form(""), how: str = Form(""),
                       note: str = Form("")):
    """v4.8.1: money sent to him from his escrow any day (Zelle, ACH...) - shows on his next check as 'already paid'."""
    try:
        a = _amt(amount) or Decimal(0)
        have = money.escrow_book(driver_id)["after"]
        if a > have:
            raise ValueError(f"He has ${have:,.2f} in escrow.")
        money.escrow_send(driver_id, checks.parse_date(day) if day else _today(), a, how, note)
    except ValueError as e:
        return done(request, f"/drivers/{driver_id}#escrow", str(e), "error")
    return done(request, f"/drivers/{driver_id}#escrow", "Saved: sent from escrow. It shows on his next check.")


@app.post("/drivers/{driver_id}/escrow/add")
def driver_escrow_add(request: Request, driver_id: int, kind: str = Form("in"), amount: str = Form(""), week: str = Form(""),
                      day: str = Form(""), how: str = Form(""), note: str = Form("")):
    """v4.8.1 driver page ＋: save more on a check / pay out on a check / sent to him (outside a check)."""
    if kind == "sent":
        return driver_escrow_send(request, driver_id, amount, day, how, note)
    ws = money.parse_week(week) or money.default_week()
    try:
        if kind == "out" and (_amt(amount) or 0) > money.escrow_book(driver_id)["after"]:
            raise ValueError(f"He has ${money.escrow_book(driver_id)['after']:,.2f} in escrow.")
        money.escrow_line(driver_id, ws, "out" if kind == "out" else "in", _amt(amount) or 0, note)
    except ValueError as e:
        return done(request, f"/drivers/{driver_id}#escrow", str(e), "error")
    return done(request, f"/drivers/{driver_id}#escrow", f"On the week {ws.isocalendar()[1]} check.")


@app.post("/escrow-moves/{move_id}/delete")
def escrow_move_delete(request: Request, move_id: int):
    did = money.escrow_send_delete(move_id)
    return done(request, f"/drivers/{did}#escrow" if did else "/fleet/drivers", "Taken off.")


@app.post("/settlement-lines/{line_id}/delete")
def settlement_line_delete(request: Request, line_id: int, driver_id: int = Form(...), week: str = Form(...), next: str = Form("")):
    try:
        money.delete_line(line_id)
    except ValueError as e:
        flash(request, str(e), "error")
    if next:
        return back(_safe_next(next, "/settlements"))
    return _money_back(request, driver_id, money.parse_week(week) or money.default_week())


@app.post("/settlements/{driver_id}/{week}/escrow")
def settlement_escrow(request: Request, driver_id: int, week: str, escrow: str = Form("")):
    ws = money.parse_week(week) or money.default_week()
    try:
        money.set_escrow(driver_id, ws, escrow.replace("$", "").replace(",", "").strip() or None)
    except Exception as e:  # noqa: BLE001
        flash(request, str(e) if isinstance(e, ValueError) else "Not a number.", "error")
    return _money_back(request, driver_id, ws, "#totals")


@app.post("/settlements/{driver_id}/{week}/paid")
def settlement_paid(request: Request, driver_id: int, week: str, on: str = Form("1")):
    ws = money.parse_week(week) or money.default_week()
    if on == "1":
        t = money.mark_paid(driver_id, ws)
        flash(request, f"Check marked paid: {_money(t['check'])}. The week is locked - Undo to change it.")
    else:
        s_ = money.get_settlement(driver_id, ws)
        money.unmark_paid(driver_id, ws)
        flash(request, "Unlocked - the settlement follows the loads and lines again." +
              (" He already got it: when you send it again it goes as CORRECTED." if s_ and s_.get("sent_at") else ""))
    return _money_back(request, driver_id, ws)


@app.post("/settlements/{driver_id}/{week}/move")
def settlement_move(request: Request, driver_id: int, week: str, load_id: int = Form(...), to: str = Form("next"),
                    note: str = Form("")):
    """v4.6.12: Pay up front / + Add a load (to = this) and Move… (prev / next / back) on the driver's check."""
    ws = money.parse_week(week) or money.default_week()
    with db.conn() as c:
        ok = c.execute("SELECT 1 FROM loads WHERE id = %s AND driver_id = %s", (load_id, driver_id)).fetchone()
    if not ok:
        flash(request, "That load isn't this driver's.", "error")
        return _money_back(request, driver_id, ws)
    target = {"this": ws, "prev": ws - timedelta(days=7), "next": ws + timedelta(days=7), "back": None}.get(to, ws + timedelta(days=7))
    n, stuck = money.move([load_id], target, note)
    if stuck:
        flash(request, f"Not moved: it's on a check already marked paid ({', '.join(stuck)}). Undo 'paid' there first.", "error")
    elif to == "back":
        lw = money.load_week(load_id)
        flash(request, "Back to its own week" + (f" (week of {lw['week']:%m/%d})." if lw and lw["week"] else " — on a check once its BOL is in."))
    else:
        flash(request, ("On this check now" + (" (paid up front)." if target and money.load_week(load_id)["up_front"] else ".")) if to == "this"
              else f"Moved to {money.week_info(target)['label']}.")
    return _money_back(request, driver_id, ws, "#revenue")


# --------------------------------------------------------------------------- v5.3.4: several loads at once, order

def _his(driver_id: int, ids: list[int]) -> list[int]:
    with db.conn() as c:
        return [r["id"] for r in c.execute("SELECT id FROM loads WHERE id = ANY(%s) AND driver_id = %s",
                                           (ids, driver_id)).fetchall()]


@app.post("/settlements/{driver_id}/{week}/bulk")
async def settlement_bulk(request: Request, driver_id: int, week: str):
    """The bar under the ticked loads: move (to = prev / next / back / a week), pay (on this check), outside (paid
    outside the app: day, method, note), remove (from settlements)."""
    form = await request.form()
    ws = money.parse_week(week) or money.default_week()
    ids = _his(driver_id, [int(x) for x in form.getlist("ids") if str(x).isdigit()])
    action = form.get("action") or ""
    if not ids:
        flash(request, "Tick at least one load first.", "error")
        return _money_back(request, driver_id, ws, "#revenue")
    n_txt = lambda n: f"{n} load{'s' if n != 1 else ''}"  # noqa: E731
    note = (form.get("note") or "").strip()
    if action in ("move", "pay"):
        to = "this" if action == "pay" else (form.get("to") or "next")
        target = {"this": ws, "prev": ws - timedelta(days=7), "next": ws + timedelta(days=7), "back": None}.get(to, "week")
        if target == "week":
            target = money.parse_week(form.get("week_to") or "")
            if not target:
                flash(request, "Pick the week to move them to.", "error")
                return _money_back(request, driver_id, ws, "#revenue")
        n, stuck = money.move(ids, target, note)
        if stuck:
            flash(request, f"Nothing moved: on a check already marked paid ({', '.join(stuck)}). Undo paid there first.", "error")
        elif action == "pay":
            flash(request, f"{n_txt(n)} on this check now.")
        else:
            flash(request, f"{n_txt(n)} moved " + ("back to their own week." if target is None else f"to {money.week_info(target)['label']}."))
    elif action in ("outside", "remove"):
        day = checks.parse_date(form.get("day") or "") if action == "outside" else None
        n, stuck = money.set_off(ids, action, day, form.get("method"), note, auth.current_id())
        if stuck:
            flash(request, f"Nothing changed: on a check already marked paid ({', '.join(stuck)}). Undo paid there first.", "error")
        else:
            flash(request, f"{n_txt(n)} " + ("marked paid outside the app" if action == "outside" else "removed from settlements")
                  + " - on no check now. Put back from the check or the load's page.")
    else:
        flash(request, "Unknown action.", "error")
    return _money_back(request, driver_id, ws, "#revenue")


@app.post("/settlements/checks/bulk")
async def settlements_checks_bulk(request: Request):
    """v5.3.5: the ticked drivers' checks of a week - 📨 Send & pay (each his own sheet; not sent = not paid) or ✓ Mark paid."""
    form = await request.form()
    ws = money.parse_week(form.get("week") or "") or money.default_week()
    ids = [int(x) for x in form.getlist("drivers") if str(x).isdigit()]
    action = form.get("action") or ""
    back_url = f"/settlements?week={ws.isoformat()}" + (f"&driver={ids[0]}" if ids else "")
    if not ids or action not in ("send", "paid"):
        flash(request, "Tick at least one driver's check first.", "error")
        return back(back_url)

    if action == "send":                                 # v5.4.2 (owner 11/28): in the background - the page doesn't wait
        return _send_checks_bg(request, ws, ids, back_url, skip_paid=True)

    def run():
        done_, skipped, out = 0, [], []
        for d in ids:
            dr = money._driver(d)            # noqa: SLF001
            if not dr:
                continue
            if money.is_paid(d, ws):
                skipped.append(dr["name"])
                continue
            if action == "paid":
                sh = money.sheet(d, ws)
                if not sh["rev"] and not sh["fuel"] and not sh["ded"]:
                    out.append((False, f"{dr['name']}: nothing on this check."))
                    continue
                t = money.mark_paid(d, ws)
                done_ += 1
                out.append((True, f"{dr['name']}: marked paid {_money(t['check'])}."))
            else:
                res = paysheet.send_and_pay(d, ws)
                ok = money.is_paid(d, ws)
                done_ += ok
                msgs = " ".join(m for _o, m in res)
                out.append((ok, f"{dr['name']}: {msgs}"))
        return done_, skipped, out
    n, skipped, out = await run_in_threadpool(run)
    head = (f"{n} of {len(ids)} check{'s' if len(ids) != 1 else ''} " + ("sent and marked paid." if action == "send" else "marked paid."))
    flash(request, head, "ok" if n == len(ids) - len(skipped) else "error")
    for ok, msg in out:
        flash(request, ("✓ " if ok else "✗ ") + msg, "ok" if ok else "error")
    if skipped:
        flash(request, "Already paid, left as they were: " + ", ".join(skipped) + ".")
    return back(back_url)


@app.post("/settlements/{driver_id}/{week}/put-back")
def settlement_put_back(request: Request, driver_id: int, week: str, load_id: int = Form(...)):
    ws = money.parse_week(week) or money.default_week()
    n = money.put_back(_his(driver_id, [load_id]))
    flash(request, "Put back - it's on its own check again." if n else "Nothing to put back.")
    return _money_back(request, driver_id, ws, "#revenue")


@app.post("/loads/{load_id}/pay-back")
def load_pay_back(request: Request, load_id: int):
    n = money.put_back([load_id])
    return done(request, f"/loads/{load_id}", "Put back - it's on its own check again." if n else "Nothing to put back.")


@app.post("/settlements/{driver_id}/{week}/sort")
def settlement_sort(request: Request, driver_id: int, week: str, col: str = Form("")):
    ws = money.parse_week(week) or money.default_week()
    if money.is_paid(driver_id, ws):
        flash(request, "This check is paid - its order stays as it was paid.", "error")
    else:
        money.rev_sort_click(driver_id, ws, col)
    return _money_back(request, driver_id, ws, "#revenue")


@app.post("/settlements/{driver_id}/{week}/order")
def settlement_order(request: Request, driver_id: int, week: str, items: str = Form(""), ajax: str = Form("")):
    ws = money.parse_week(week) or money.default_week()
    ok = money.rev_reorder(driver_id, ws, [x for x in items.split(",") if x])
    if ajax:
        return JSONResponse({"ok": ok})
    if not ok:
        flash(request, "The order didn't change.", "error")
    return _money_back(request, driver_id, ws, "#revenue")


# --------------------------------------------------------------------------- v4.7.0: the NASTC fuel report

@app.get("/settlements/fuel", response_class=HTMLResponse)
def fuel_page(request: Request):
    """v4.8 board BH: the week's fuel on the checks - drivers on the report, each one's fuel days (edit, move, remove),
    other charges, deductions & bonuses; ⬆ Upload fuel report; the reports so far."""
    ws = _week_arg(request)
    wv = fuel.week_view(ws)
    q = request.query_params
    drv = int(q["driver"]) if (q.get("driver") or "").isdigit() else (wv["drivers"][0]["id"] if wv["drivers"] else None)
    info = money.week_info(ws)
    def url(**ch):
        p_ = {"week": ws.isoformat(), "driver": drv or "", **ch}
        return "/settlements/fuel?" + urlencode({k: v for k, v in p_.items() if v})
    ser = fuel.week_series(end=ws)
    t = wv["totals"]
    cards = [kpi.card("Fuel on the checks", kpi.short_money(t["fuel"]), f"{len(wv['drivers'])} driver{'s' if len(wv['drivers']) != 1 else ''}", ser["fuel"], good_down=True),
             kpi.card("Discount back", kpi.short_money(t["dead_head"]), "as dead head on the checks", ser["dead_head"]),
             kpi.card("DEF", kpi.short_money(t["def"]), "", ser["def"], good_down=True),
             kpi.card("Cash advances", kpi.short_money(t["cash"]), "incl. fees", ser["cash"], good_down=True)]
    with db.conn() as c:
        drivers = c.execute("SELECT id, name FROM drivers WHERE active ORDER BY name").fetchall()
    return render(request, "fuel.html", ck=None, wv=wv, week=info, drv=drv, url=url, cards=cards, drivers=drivers,
                  sh=money.sheet(drv, ws) if drv else None, reports=fuel.recent(), deductions=money.DEDUCTIONS, ded_last=money.last_deductions(drv) if drv else {}, today=_today(),
                  prev_url=url(week=info["prev"].isoformat(), driver=""), next_url=url(week=info["next"].isoformat(), driver=""),
                  this_url=url(week=money.default_week().isoformat(), driver=""))


@app.post("/settlements/fuel")
async def fuel_upload(request: Request, file: UploadFile = File(...)):
    data = await file.read()
    if not data:
        flash(request, "Pick the report file first.", "error")
        return back("/settlements/fuel")
    if len(data) > config.MAX_UPLOAD_MB * 1024 * 1024:
        flash(request, f"The file is over {config.MAX_UPLOAD_MB} MB.", "error")
        return back("/settlements/fuel")
    try:
        rid = await run_in_threadpool(fuel.upload, data, file.filename or "")
    except fuel.FuelError as e:
        flash(request, str(e), "error")
        return back(f"/settlements/fuel/{e.report_id}" if e.report_id else "/settlements/fuel")
    return back(f"/settlements/fuel/{rid}")


@app.get("/settlements/fuel/{report_id}", response_class=HTMLResponse)
def fuel_report_page(request: Request, report_id: int):
    if not fuel.get(report_id):
        flash(request, "That report isn't there.", "error")
        return back("/settlements/fuel")
    ck = fuel.check(report_id)
    ws = ck["weeks"][0] if ck["weeks"] else (money.week_start(ck["report"]["period_start"]) if ck["report"]["period_start"] else money.default_week())
    return render(request, "fuel.html", ck=ck, reports=fuel.recent(), week=money.week_info(ws), cards=kpi.fuel_cards(ck))


@app.post("/settlements/fuel/{report_id}/driver")
async def fuel_set_driver(request: Request, report_id: int):
    """Needs you: whose line it is."""
    form = await request.form()
    ids = [int(x) for x in form.getlist("line_id") if str(x).isdigit()]
    did = next((x for x in reversed(form.getlist("driver_id")) if x), "")   # the button pressed, or the dropdown
    n = fuel.set_driver(report_id, ids, int(did) if did.isdigit() else None)
    return done(request, f"/settlements/fuel/{report_id}", "Saved." if n else "Nothing changed.")


@app.post("/settlements/fuel/{report_id}/apply")
async def fuel_apply(request: Request, report_id: int):
    form = await request.form()
    modes = {k[5:]: v for k, v in form.items() if k.startswith("mode_")}
    try:
        r = await run_in_threadpool(fuel.apply, report_id, modes)
    except fuel.FuelError as e:
        flash(request, str(e), "error")
        return back(f"/settlements/fuel/{report_id}")
    flash(request, f"On the settlements: {r['drivers']} driver{'s' if r['drivers'] != 1 else ''}, {r['lines']} fuel line{'s' if r['lines'] != 1 else ''}"
          + (f" · {r['waits']} line{'s' if r['waits'] != 1 else ''} wait (check already marked paid)" if r["waits"] else "") + ".")
    return back(f"/settlements/fuel/{report_id}")


@app.post("/settlements/fuel/{report_id}/undo")
def fuel_undo(request: Request, report_id: int):
    try:
        r = fuel.undo(report_id)
    except fuel.FuelError as e:
        flash(request, str(e), "error")
        return back(f"/settlements/fuel/{report_id}")
    flash(request, f"Report undone: {r['removed']} line{'s' if r['removed'] != 1 else ''} taken off the checks"
          + (f", {r['back']} typed by hand put back" if r["back"] else "") + ".")
    return back("/settlements/fuel")


@app.post("/settlement-lines/{line_id}/edit")
def settlement_line_edit(request: Request, line_id: int, amount: str = Form(""), def_amt: str = Form(""), cash_adv: str = Form(""),
                         dead_head: str = Form(""), note: str = Form(""), reset: str = Form(""), next: str = Form(""),
                         reason: str = Form(None), day: str = Form(None), fee: str = Form("")):
    """v4.7.0 ⋮ → Edit on a fuel line / the fuel discount line (empty = unchanged). v4.8: also a deduction / bonus (reason, date)."""
    nxt = _safe_next(next, "/settlements")
    try:
        if reset:
            fuel.reset_line(line_id)
            return done(request, nxt, "Back to the report numbers.")
        fuel.edit_line(line_id, _amt(amount), _amt(def_amt), _amt(cash_adv), _amt(dead_head), note, fee=_amt(fee))
        if reason is not None or day is not None:
            money.set_line_info(line_id, reason, checks.parse_date(day) if day else None)
    except ValueError as e:
        return done(request, nxt, str(e), "error")
    return done(request, nxt, "Saved.")


@app.post("/settlement-lines/{line_id}/move-driver")
def settlement_line_move_driver(request: Request, line_id: int, driver_id: str = Form(""), next: str = Form("")):
    """v4.8 Fuel reports ⋮ → Move to another driver (his check of the same week)."""
    nxt = _safe_next(next, "/settlements/fuel")
    try:
        name = fuel.move_line(line_id, int(driver_id) if driver_id.isdigit() else 0)
    except ValueError as e:
        return done(request, nxt, str(e), "error")
    return done(request, nxt, f"Moved to {name}'s check.")


@app.get("/settlements/{driver_id}/{week}.xlsx")
def settlement_xlsx(driver_id: int, week: str):
    ws = money.parse_week(week) or money.default_week()
    sh = money.sheet(driver_id, ws)
    return Response(money.excel(sh), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{paysheet.file_name(sh, "xlsx")}"'})


@app.get("/settlements/{driver_id}/{week}.pdf")
def settlement_pdf(driver_id: int, week: str):
    """v4.6.13: the printed sheet (Print / PDF) - opens in the browser, print or save from there."""
    ws = money.parse_week(week) or money.default_week()
    sh = money.sheet(driver_id, ws)
    return Response(money.pdf(sh), media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="{paysheet.file_name(sh, "pdf")}"'})


@app.post("/settlements/{driver_id}/{week}/send")
async def settlement_send(request: Request, driver_id: int, week: str):
    """v4.6.13: 📨 Send to driver - the PDF, the way he gets his loads. v5.3.1: an open check is marked paid with it."""
    ws = money.parse_week(week) or money.default_week()
    return _send_checks_bg(request, ws, [driver_id], None, driver_id=driver_id)       # v5.4.2: in the background


# --------------------------------------------------------------------------- v5.4.2 (owner 11/28): settlements sent in the background

def _send_one_check(driver_id: int, ws) -> tuple[bool, str]:
    """One driver's check: 📨 Send & pay on an open check, Send (again) on a paid one. -> (ok, text)."""
    res = paysheet.send_and_pay(driver_id, ws)
    ok = money.is_paid(driver_id, ws) and any(o for o, _m in res)
    return ok, " ".join(m for _o, m in res)


def _send_checks_bg(request: Request, ws, ids: list[int], back_url: str | None, driver_id: int | None = None,
                    skip_paid: bool = False):
    busy = bgjobs.busy_drivers(ws)
    items, already, paid = [], [], []
    for d in dict.fromkeys(ids):
        dr = money._driver(d)                           # noqa: SLF001
        if not dr:
            continue
        if d in busy:
            already.append(dr["name"])
            continue
        if skip_paid and money.is_paid(d, ws):
            paid.append(dr["name"])
            continue
        items.append((d, dr["name"]))
    nxt = back_url or f"/settlements?week={ws.isoformat()}&driver={driver_id}"
    if already:
        flash(request, "Already being sent, left alone: " + ", ".join(already) + ".", "warn")
    if paid:
        flash(request, "Already paid, left as they were: " + ", ".join(paid) + ".")
    if not items:
        return back(nxt)
    title = (f"Sending {len(items)} checks" if len(items) > 1 else f"Sending {items[0][1]}'s check") + f" · week of {ws:%m/%d}"
    bgjobs.start("settlements", auth.current_id(), title, ws, items, lambda d: _send_one_check(d, ws))
    flash(request, f"📨 {title} in the background - keep working; you'll get a notice when it's done.")
    return back(nxt)


@app.get("/jobs/mine")
def jobs_mine(request: Request):
    return JSONResponse(bgjobs.mine(auth.current_id()), headers={"Cache-Control": "no-store"})


@app.post("/jobs/{job_id}/seen")
def jobs_seen(request: Request, job_id: str):
    bgjobs.seen(job_id, auth.current_id())
    return Response(status_code=204)


def _amt(v: str):
    v = (v or "").replace("$", "").replace(",", "").replace("%", "").strip()
    if not v:
        return None
    try:
        return Decimal(v)
    except Exception:  # noqa: BLE001
        raise ValueError(f'"{v}" is not a number') from None


@app.post("/loads/{load_id}/pay-edit")
def load_pay_edit(request: Request, load_id: int, amount: str = Form(""), pct: str = Form(""), tpct: str = Form(""),
                  driver_pay: str = Form(""), note: str = Form(""), reset: str = Form(""), next: str = Form("")):
    """v4.6.13 ⋮ → Edit numbers: what's paid for this load on its check (empty = the usual). The rate con doesn't change."""
    nxt = _safe_next(next, "/settlements")
    try:
        if reset:
            money.set_pay(load_id)
            return done(request, nxt, "Back to the rate con numbers.")
        money.set_pay(load_id, _amt(amount), _amt(pct), _amt(tpct), _amt(driver_pay), note)
    except ValueError as e:
        return done(request, nxt, str(e), "error")
    return done(request, nxt, "Saved - only for this check.")


@app.post("/loads/{load_id}/extras")
def load_extra_add(request: Request, load_id: int, kind: str = Form("Layover"), day: str = Form(""), amount: str = Form(""),
                   take_pct: str = Form(""), note: str = Form(""), next: str = Form("")):
    """v4.6.13 ⋮ → Add layover / detention: stays with the load, shows under it on the check."""
    nxt = _safe_next(next, "/settlements")
    try:
        a = _amt(amount)
        if a is None:
            raise ValueError("Type the amount.")
        money.add_extra(load_id, kind, a, checks.parse_date(day) if day else None, take_pct == "1", note)
    except ValueError as e:
        return done(request, nxt, str(e), "error")
    return done(request, nxt, f"{kind or 'Layover'} added to the load.")


@app.post("/load-extras/{extra_id}/delete")
def load_extra_delete(request: Request, extra_id: int, next: str = Form("")):
    try:
        money.delete_extra(extra_id)
    except ValueError as e:
        return done(request, _safe_next(next, "/settlements"), str(e), "error")
    return done(request, _safe_next(next, "/settlements"), "Removed.")


@app.post("/settings/company")
async def settings_company(request: Request):
    """v4.6.13: printed at the top of every settlement. v5.3.17: + the Gmail the ✉ Gmail buttons open.
    v5.3.22: + MC / USDOT, payment terms, remit to, RC terms and BOL wording (our own loads' documents)."""
    form = await request.form()
    gmail_account = (form.get("gmail_account") or "").strip()
    if gmail_account and not GMAIL_RX.match(gmail_account):
        flash(request, "The Gmail address doesn't look right (like name@gmail.com) - nothing was saved.", "error")
        return back("/settings#company")
    long = {"company_rc_terms": 6000, "company_bol_text": 1500, "company_factor_notice": 600, "company_remit": 400,
            "company_factor_remit": 400}
    vals = {k: (form.get(k) or "") for k in money.COMPANY_KEYS if k in form}
    vals["gmail_account"] = gmail_account
    with db.conn() as c:
        for k, v in vals.items():
            c.execute("""INSERT INTO settings (key, value) VALUES (%s, %s)
                         ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""", (k, v.strip()[:long.get(k, 300)]))
    _GMAIL["at"] = 0.0                              # the ✉ Gmail buttons use the new address at once
    flash(request, "Company saved - it's printed on every settlement.")
    return back("/settings#company")


@app.post("/loads/{load_id}/pay")
def load_pay(request: Request, load_id: int, pay_amount: str = Form(""), next: str = Form("")):
    s = pay_amount.replace("$", "").replace(",", "").strip()
    try:
        val = Decimal(s) if s else None
    except Exception:  # noqa: BLE001
        return done(request, _safe_next(next, "/settlements"), "Not a number.", "error")
    if money.paid_weeks_of([load_id]):
        return done(request, _safe_next(next, "/settlements"), "That check is marked paid - undo it first.", "error")
    with db.conn() as c:
        c.execute("UPDATE loads SET pay_amount = %s WHERE id = %s", (val, load_id))
    return done(request, _safe_next(next, "/settlements"), "Amount saved." if val is not None else "Back to the load total.")


@app.post("/drivers/{driver_id}/pay")
def driver_pay(request: Request, driver_id: int, dispatch_pct: str = Form("10"), trailer_pct: str = Form("0"),
               escrow_week: str = Form("0"), address: str = Form(""), short_code: str = Form(""), next: str = Form(""),
               escrow_start: str = Form(None), street: str = Form(None), city_line: str = Form(None)):
    if street is not None or city_line is not None:      # v4.8.1: the address in 2 lines, as it prints on the sheet
        address = "\n".join(x.strip() for x in ((street or ""), (city_line or "")) if x.strip())
    try:
        dp, tp, ew = (Decimal((x or "0").replace("%", "").replace("$", "").replace(",", "").strip() or "0")
                      for x in (dispatch_pct, trailer_pct, escrow_week))
        es = Decimal((escrow_start or "0").replace("$", "").replace(",", "").strip() or "0") if escrow_start is not None else None
        if not (0 <= dp <= 100 and 0 <= tp <= 100 and ew >= 0) or (es is not None and es < 0):
            raise ValueError
    except Exception:  # noqa: BLE001
        flash(request, "Percents are 0–100, escrow a positive amount.", "error")
        return back(_safe_next(next, f"/drivers/{driver_id}") + "#pay")
    with db.conn() as c:
        c.execute("""UPDATE drivers SET dispatch_pct = %s, trailer_pct = %s, escrow_week = %s, address = %s, short_code = %s
                      WHERE id = %s""", (dp, tp, ew, address.strip() or None, short_code.strip()[:20] or None, driver_id))
        if es is not None:
            c.execute("UPDATE drivers SET escrow_start = %s WHERE id = %s", (es, driver_id))
    flash(request, "Pay settings saved. Checks already marked paid don't change.")
    return back(_safe_next(next, f"/drivers/{driver_id}") + "#pay")


# --------------------------------------------------------------------------- v4.5.0: search from the top bar

@app.get("/search", response_class=HTMLResponse)
def search_page(request: Request):
    qs = (request.query_params.get("q") or "").strip()
    res = {"loads": [], "drivers": [], "trucks": [], "trailers": []}
    if qs:
        like = f"%{qs}%"
        with db.conn() as c:
            res["loads"] = c.execute(
                """SELECT l.id, l.bill_number, l.customer_ref, l.driver, l.driver_id, l.status, l.pickup_date, l.broker_name,
                          (SELECT s.city || ', ' || COALESCE(s.state, '') FROM stops s WHERE s.load_id = l.id AND s.kind = 'pickup' ORDER BY s.seq LIMIT 1) AS pu,
                          (SELECT s.city || ', ' || COALESCE(s.state, '') FROM stops s WHERE s.load_id = l.id AND s.kind = 'drop' ORDER BY s.seq DESC LIMIT 1) AS dr
                     FROM loads_ext l
                    WHERE l.bill_number ILIKE %(q)s OR l.customer_ref ILIKE %(q)s OR l.broker_name ILIKE %(q)s
                       OR l.truck_number ILIKE %(q)s OR l.trailer_number ILIKE %(q)s
                    ORDER BY l.pickup_date DESC NULLS LAST LIMIT 30""", {"q": like}).fetchall()
            res["drivers"] = c.execute("SELECT id, name, phone, active FROM drivers WHERE name ILIKE %s OR phone ILIKE %s ORDER BY active DESC, name LIMIT 10",
                                       (like, like)).fetchall()
            res["trucks"] = c.execute("SELECT id, unit_number, make, model, active FROM trucks WHERE unit_number ILIKE %s OR vin ILIKE %s ORDER BY unit_number LIMIT 10",
                                      (like, like)).fetchall()
            res["trailers"] = c.execute("SELECT id, trailer_number, kind, active FROM trailers WHERE trailer_number ILIKE %s OR vin ILIKE %s ORDER BY trailer_number LIMIT 10",
                                        (like, like)).fetchall()
        hits = [("load", r["id"]) for r in res["loads"]] + [("driver", r["id"]) for r in res["drivers"]]
        exact = [r for r in res["loads"] if (r["bill_number"] or "").lower() == qs.lower() or (r["customer_ref"] or "").lower() == qs.lower()]
        if len(exact) == 1 and not res["drivers"]:
            return back(f"/loads/{exact[0]['id']}")
        if len(hits) == 1 and not res["trucks"] and not res["trailers"]:
            kind, i = hits[0]
            return back(f"/loads/{i}" if kind == "load" else f"/drivers/{i}")
    return render(request, "search.html", q=qs, res=res, search_q=qs,
                  n=sum(len(v) for v in res.values()))


# --------------------------------------------------------------------------- v4.6.0: chat with drivers (Telegram)

def _chat_view(m: dict) -> dict:
    m = dict(m)
    m["file_url"] = f"/messages/file/{m['id']}" if m.get("file_name") else None
    m["maps"] = chat.maps_link(m.get("lat"), m.get("lon"))
    m["is_audio"] = (m.get("mime") or "").startswith(("audio/", "video/")) or m["kind"] == "voice"
    m["is_image"] = (m.get("mime") or "").startswith("image/")
    return m


def _chat_side(d: dict) -> dict:
    with db.conn() as c:
        ld = c.execute("""SELECT l.id, l.bill_number, l.status, l.truck_number, l.trailer_number,
                                 (SELECT initcap(s.city) || ' ' || COALESCE(s.state, '') FROM stops s WHERE s.load_id = l.id AND s.kind = 'pickup' ORDER BY s.seq LIMIT 1) AS pu,
                                 (SELECT initcap(s.city) || ' ' || COALESCE(s.state, '') FROM stops s WHERE s.load_id = l.id AND s.kind = 'drop' ORDER BY s.seq DESC LIMIT 1) AS dr
                            FROM loads_ext l WHERE l.driver_id = %s AND l.delivered_at IS NULL
                           ORDER BY (l.loaded_at IS NULL), l.pickup_date LIMIT 2""", (d["id"],)).fetchall()
        files = c.execute("""SELECT * FROM chat_messages WHERE driver_id = %s AND (file_name IS NOT NULL OR kind = 'bol')
                              ORDER BY id DESC LIMIT 8""", (d["id"],)).fetchall()
    return {"loads": ld, "files": [_chat_view(f) for f in files], "maps": chat.maps_link(d.get("tg_lat"), d.get("tg_lon")),
            "loc": chat.location_age(d), "why": chat.can_chat(d)}


@app.get("/messages", response_class=HTMLResponse)
def messages_page(request: Request, d: int = 0, q: str = ""):
    convs = chat.conversations(q)
    sel = d or (convs[0]["id"] if convs else 0)
    drv = None
    msgs, side = [], None
    if sel:
        with db.conn() as c:
            drv = c.execute("SELECT * FROM drivers WHERE id = %s", (sel,)).fetchone()
    if drv:
        msgs = [_chat_view(m) for m in chat.messages(drv["id"])]
        chat.mark_read(drv["id"])
        side = _chat_side(drv)
        for cv in convs:
            if cv["id"] == drv["id"]:
                cv["unread"] = 0
    with db.conn() as c:
        all_drivers = c.execute("SELECT id, name, tg_chat_id FROM drivers WHERE active ORDER BY name").fetchall()
    return render(request, "messages.html", convs=convs, drv=drv, msgs=msgs, cside=side, q=q, quick=chat.QUICK,
                  all_drivers=all_drivers, last_id=max((m["id"] for m in msgs), default=0), sender=chat.sender_name())


@app.get("/messages/count")
def messages_count():
    return JSONResponse(chat.unread(), headers={"Cache-Control": "no-store"})


@app.get("/messages/{driver_id}/feed", response_class=HTMLResponse)
def messages_feed(request: Request, driver_id: int, after: int = 0, load: int = 0, read: int = 1):
    """New messages after `after` (HTML for the open chat). read=1 marks his messages seen."""
    msgs = [_chat_view(m) for m in chat.messages(driver_id, after, load_id=load or None)]
    if read and msgs:
        chat.mark_read(driver_id)
    return templates.TemplateResponse(request, "_chat_msgs.html", {"msgs": msgs, "compact": bool(load)},
                                      headers={"Cache-Control": "no-store", "X-Last-Id": str(max((m["id"] for m in msgs), default=after))})


@app.post("/messages/{driver_id}/send")
async def messages_send(request: Request, driver_id: int):
    form = await request.form()
    text = (form.get("text") or "").strip()
    quick = form.get("quick") or None
    load_id = int(form.get("load_id")) if (form.get("load_id") or "").isdigit() else None
    up = form.get("file")
    file = None
    if up is not None and getattr(up, "filename", ""):
        data = await up.read()
        if len(data) > 20 * 1024 * 1024:
            return _chat_reply(request, driver_id, False, "Files up to 20 MB.", form.get("next"))
        if data:
            file = (data, up.filename, up.content_type or "application/octet-stream")
    try:
        await run_in_threadpool(chat.send, driver_id, text, load_id=load_id, quick=quick, file=file)
        chat.mark_read(driver_id)
        return _chat_reply(request, driver_id, True, None, form.get("next"))
    except chat.ChatError as e:
        return _chat_reply(request, driver_id, False, str(e), form.get("next"))


def _chat_reply(request: Request, driver_id: int, ok: bool, err: str | None, nxt: str | None):
    if request.headers.get("X-FT-Fetch") == "1":
        return JSONResponse({"ok": ok, "error": err}, status_code=200 if ok else 400)
    if err:
        flash(request, err, "error")
    return back(_safe_next(nxt, f"/messages?d={driver_id}"))


@app.post("/messages/broadcast")
def messages_broadcast(request: Request, driver_ids: list[int] = Form([]), text: str = Form("")):
    if not text.strip() or not driver_ids:
        flash(request, "Pick the drivers and type the message.", "error")
        return back("/messages")
    n, problems = chat.broadcast(driver_ids, text)
    flash(request, f"Sent to {n} driver{'s' if n != 1 else ''}.", "ok" if n else "error")
    for p_ in problems[:8]:
        flash(request, p_, "warn")
    return back("/messages")


@app.get("/messages/file/{msg_id}")
def messages_file(msg_id: int, download: str = ""):
    with db.conn() as c:
        m = c.execute("SELECT * FROM chat_messages WHERE id = %s", (msg_id,)).fetchone()
    path = chat.file_path(m) if m else None
    if not path:
        return Response("File not found", status_code=404)
    return FileResponse(path, media_type=m["mime"] or None, filename=m["file_name"],
                        content_disposition_type="attachment" if download else "inline")


@app.post("/settings/messages")
def settings_messages(request: Request, chat_name: str = Form("Dispatch"), unanswered: str = Form("10"),
                      urgent_words: str = Form("")):
    vals = {"chat_name": (chat_name or "Dispatch").strip()[:40] or "Dispatch",
            "chat_unanswered_min": str(max(1, min(240, int(unanswered)))) if unanswered.strip().isdigit() else "10",
            "chat_urgent_words": ", ".join(w.strip() for w in urgent_words.split(",") if w.strip()) or chat.URGENT_DEFAULT}
    with db.conn() as c:
        for k, v in vals.items():
            c.execute("""INSERT INTO settings (key, value) VALUES (%s, %s)
                         ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""", (k, v))
    flash(request, "Saved.")
    return back("/settings#messages")


SEARCH_PAGES = [  # v4.5.3: pages the search box suggests by name
    ("Today", "/today", "today board"), ("Week by driver", "/today?view=week", "week board"),
    ("Calendar", "/today?view=calendar", "month"), ("Preloads", "/today?view=preloads", "yard preloads"),
    ("Loads", "/loads", "all loads"), ("Unassigned loads", "/loads?tab=unassigned", "loads without a driver"),
    ("Loads to review", "/loads?tab=review", "dates charges revised"), ("BOLs", "/bols", "bills of lading review"),
    ("Shipper list", "/shipper-list", "north platte"), ("Fleet map", "/fleet/map", "map trucks where"),
    ("Drivers", "/fleet/drivers", "drivers"), ("Trucks", "/fleet/trucks", "trucks units"),
    ("Trailers", "/fleet/trailers", "trailers who had"), ("Factoring", "/factoring", "factoring uploaded week"),
    ("Settlements", "/settlements", "driver pay check"), ("Reports", "/reports", "money miles fuel ifta"),
    ("Settings", "/settings", "connections keys"), ("Telegram drivers", "/settings#tg-drivers", "telegram bot approve"),
    ("Files", "/files", "rate cons pdf drive"),
]


SEARCH_ACTIONS = [  # v4.8: (words that start it, label, sub, url)
    (("fuel", "nastc", "efs"), "Fuel report for this pay week", "upload the NASTC statement, edit fuel lines", "/settlements/fuel"),
    (("send", "dispatch"), "Send tomorrow's loads to the drivers", "Today → Tomorrow → Send all", "/today?days=two#tomorrow"),
    (("bol",), "BOLs to look at", "accept / reject the BOLs drivers sent", "/bols"),
    (("factor", "zip"), "Upload BOLs to factoring", "ready loads · All ready BOLs (zip)", "/factoring"),
    (("shipper", "north platte"), "Shipper list", "email the list to the shipper", "/shipper-list"),
    (("add load", "new load", "rate con"), "Add a load", "upload its rate con", "/files#upload"),
    (("unassigned", "assign"), "Unassigned loads", "pick a driver for each", "/loads?tab=unassigned"),
    (("preload",), "Preloads", "trailers loaded in the yard", "/today?view=preloads"),
    (("pay", "check"), "Settlements of this pay week", "driver checks", "/settlements"),
]


def _search_actions(qs: str) -> list[dict]:
    """v4.8: "fuel", "send", "bol", "eugene check"... -> things to do (Enter does the first one)."""
    low = qs.lower().strip()
    if not low:
        return []
    out = []
    # "<driver> check" / "check <driver>" / "<driver> pay" -> his settlement this pay week
    words = [w for w in low.replace("'s", "").split() if w not in ("check", "pay", "settlement", "fuel")]
    if words and low != " ".join(words):
        name = " ".join(words)
        with db.conn() as c:
            ds = c.execute("""SELECT id, name FROM drivers WHERE active AND (name ILIKE %s OR name ILIKE %s) ORDER BY name LIMIT 3""",
                           (f"{name}%", f"% {name}%")).fetchall()
        ws = money.default_week()
        for d in ds:
            if "fuel" in low.split():
                out.append({"kind": "do", "label": f"{d['name']}'s fuel · week {ws.isocalendar()[1]}", "sub": "fuel days, other charges",
                            "url": f"/settlements/fuel?week={ws.isoformat()}&driver={d['id']}"})
            else:
                out.append({"kind": "do", "label": f"{d['name']}'s check · week {ws.isocalendar()[1]}", "sub": money.week_info(ws)["pay_label"],
                            "url": f"/settlements?week={ws.isoformat()}&driver={d['id']}"})
    if out:
        return out
    for keys, label, sub, url in SEARCH_ACTIONS:
        if any(k.startswith(low) or low.startswith(k) for k in keys) and len(low) >= 3:
            out.append({"kind": "do", "label": label, "sub": sub, "url": url})
    return out[:3]


@app.get("/search/suggest")
def search_suggest(q: str = ""):
    """v4.5.3: suggestions under the search box while typing (loads, drivers, trucks, trailers, pages)."""
    qs = q.strip()[:60]
    out: list[dict] = []
    if not qs:
        return JSONResponse({"q": qs, "items": out}, headers={"Cache-Control": "no-store"})
    low = qs.lower()
    for label, url, words in SEARCH_PAGES:
        if label.lower().startswith(low) or (len(low) >= 3 and (low in label.lower() or low in words)):
            out.append({"kind": "page", "label": label, "sub": "page", "url": url})
    out = out[:3]
    out[0:0] = _search_actions(qs)          # v4.8: the search also does things
    if len(qs) >= 2:
        like, pre = f"%{qs}%", f"{qs}%"
        with db.conn() as c:
            loads = c.execute(
                """SELECT l.id, l.bill_number, l.customer_ref, l.driver, l.status, l.pickup_date, l.broker_name, l.truck_number,
                          l.trailer_number,
                          (SELECT initcap(s.city) || ' ' || COALESCE(s.state, '') FROM stops s WHERE s.load_id = l.id AND s.kind = 'pickup' ORDER BY s.seq LIMIT 1) AS pu,
                          (SELECT initcap(s.city) || ' ' || COALESCE(s.state, '') FROM stops s WHERE s.load_id = l.id AND s.kind = 'drop' ORDER BY s.seq DESC LIMIT 1) AS dr,
                          (l.bill_number ILIKE %(pre)s OR l.customer_ref ILIKE %(pre)s) AS starts
                     FROM loads_ext l
                    WHERE l.bill_number ILIKE %(q)s OR l.customer_ref ILIKE %(q)s OR l.broker_name ILIKE %(q)s
                       OR l.truck_number ILIKE %(q)s OR l.trailer_number ILIKE %(q)s OR l.driver ILIKE %(q)s
                       OR EXISTS (SELECT 1 FROM stops s WHERE s.load_id = l.id AND s.city ILIKE %(pre)s)
                    ORDER BY starts DESC, l.pickup_date DESC NULLS LAST LIMIT 6""", {"q": like, "pre": pre}).fetchall()
            drivers = c.execute("""SELECT id, name, phone, active FROM drivers WHERE name ILIKE %s OR phone ILIKE %s
                                    ORDER BY active DESC, (name ILIKE %s) DESC, name LIMIT 4""", (like, like, pre)).fetchall()
            trucks = c.execute("""SELECT id, unit_number, make, model, active FROM trucks WHERE unit_number ILIKE %s OR vin ILIKE %s
                                   ORDER BY active DESC, (unit_number ILIKE %s) DESC, unit_number LIMIT 3""", (like, like, pre)).fetchall()
            trailers = c.execute("""SELECT id, trailer_number, kind, active FROM trailers WHERE trailer_number ILIKE %s OR vin ILIKE %s
                                     ORDER BY active DESC, (trailer_number ILIKE %s) DESC, trailer_number LIMIT 3""", (like, like, pre)).fetchall()
        # v4.6.3: typing a driver's name -> his page first (Enter opens it); a number -> the loads first
        drv_items = [{"kind": "driver", "label": r["name"], "sub": ("driver" + ("" if r["active"] else " · inactive")
                                                                     + (f" · {r['phone']}" if r["phone"] else "")), "url": f"/drivers/{r['id']}"}
                     for r in drivers]
        name_hit = any(any(w.startswith(low) for w in r["name"].lower().replace("/", " ").split()) or r["name"].lower().startswith(low)
                       for r in drivers)
        if name_hit:
            out[0:0] = drv_items           # before the pages too
        for r in loads:
            route = " → ".join(x for x in (r["pu"], r["dr"]) if x)
            bits = [route, r["driver"], r["pickup_date"].strftime("%m/%d") if r["pickup_date"] else None]
            label = f"Load {r['bill_number'] or '#' + str(r['id'])}"
            if r["customer_ref"] and low in (r["customer_ref"] or "").lower():
                label += f" · Ref {r['customer_ref']}"
            out.append({"kind": "load", "label": label, "sub": " · ".join(b for b in bits if b),
                        "status": r["status"], "url": f"/loads/{r['id']}"})
        if not name_hit:
            out.extend(drv_items)
        for r in trucks:
            out.append({"kind": "truck", "label": f"Truck {r['unit_number']}",
                        "sub": " ".join(x for x in (r["make"], r["model"]) if x) + ("" if r["active"] else " · inactive"),
                        "url": f"/fleet/trucks#truck-{r['id']}"})
        for r in trailers:
            out.append({"kind": "trailer", "label": f"Trailer {r['trailer_number']}",
                        "sub": (r["kind"] or "trailer") + ("" if r["active"] else " · inactive"), "url": f"/fleet/trailers#tl-{r['id']}"})
    out.append({"kind": "all", "label": f"Search everything for “{qs}”", "sub": "Enter", "url": "/search?" + urlencode({"q": qs})})
    return JSONResponse({"q": qs, "items": out}, headers={"Cache-Control": "no-store"})


@app.post("/settings/compact")
def settings_compact(request: Request, on: str = Form("")):
    with db.conn() as c:
        c.execute("""INSERT INTO settings (key, value) VALUES ('compact', %s)
                     ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""", ("1" if on else "0",))
    flash(request, "Compact look " + ("on." if on else "off - helper texts are back."))
    return back("/settings#look")


# --------------------------------------------------------------------------- v4.5.1: change connections in the app

CONN_GROUPS = {
    "drive": ("Google Drive", [
        ("UNASSIGNED_FOLDER_ID", "Unassigned folder (link or ID)", "text", None,
         "Rate cons dropped here are read and you assign them to a driver. Share it with the service account as Editor."),
        ("BOL_WATCH_FOLDER_ID", "BOL folder to watch (link or ID)", "text", None,
         "Optional: the main BOL folder (a folder per driver inside). New BOLs there with a load # in the name are picked up (see below). "
         "Or set each driver's BOL folder on his page instead. Share the folder(s) with the service account (Viewer is enough)."),
        ("BOL_WATCH_AUTO", "BOLs found in the BOL folders are", "select",
         [("1", "Accepted right away (the load is Delivered when every drop has one)"), ("0", "Put in BOLs to review first")],
         "A multi-drop load whose file doesn't say which drop (BOL1 / BOL2) always goes to review."),
        ("GOOGLE_SA_JSON", "Service account key (.json file)", "file", None,
         "The key file from Google Cloud. Only needed if secrets/service-account.json isn't on the server."),
    ]),
    "gemini": ("Gemini (reads PDFs)", [
        ("GEMINI_API_KEY", "API key", "password", None, "From Google AI Studio."),
        ("GEMINI_MODEL", "Model", "text", None, ""),
        ("GEMINI_CHECK_MODEL", "Model for a second look at dates & times", "text", None,
         "Only used when the times on a rate con don't add up (pickup after the delivery, not enough time for the miles…). "
         "A stronger model costs more, but it reads only those few. Empty = no second look."),
    ]),
    "routes": ("Route miles", [
        ("MAPS_PROVIDER", "Provider", "select", [("", "Off"), ("google", "Google (Routes API)"), ("ors", "OpenRouteService (truck routing)")], ""),
        ("GOOGLE_MAPS_API_KEY", "Google key (Routes API only)", "password", None, ""),
        ("ORS_API_KEY", "OpenRouteService key", "password", None, ""),
    ]),
    "eia": ("Diesel price (EIA)", [
        ("EIA_API_KEY", "EIA API key", "password", None, "Free key from eia.gov/opendata. Empty = set the price by hand."),
        ("EIA_AREA", "Area", "select", [("NUS", "U.S. average"), ("R40", "Rocky Mountain"), ("R50", "West Coast"), ("R20", "Midwest"),
                                        ("R30", "Gulf Coast"), ("R10", "East Coast")], ""),
    ]),
    "telegram": ("Telegram bot", [
        ("TELEGRAM_BOT_TOKEN", "Bot token (from @BotFather)", "password", None,
         "Whoever has the token controls the bot. On the test copy use the test bot."),
    ]),
    "boldrive": ("BOL copies in Drive", [
        ("BOL_OAUTH_CLIENT_ID", "OAuth Client ID (Desktop app)", "text", None,
         "Google Cloud → APIs & Services → Credentials → Create OAuth client ID → Desktop app. Consent screen: External, In production."),
        ("BOL_OAUTH_CLIENT_SECRET", "Client secret", "password", None, ""),
    ]),
    "sms": ("Text messages (SMS)", [
        ("SMS_URL", "Phone address", "text", None, "Shown in SMS Gateway for Android → Local Server, e.g. http://192.168.1.50:8080"),
        ("SMS_USER", "User", "text", None, ""),
        ("SMS_PASSWORD", "Password", "password", None, ""),
        ("SMS_WHEN", "Text the driver after sending a load", "select",
         [("every", "Every time, right after the RC goes out"), ("nogotit", "Only if he hasn't pressed Got it in 15 min"), ("off", "Off")], ""),
        ("SMS_TEXT", "Text", "text", None, "{load} = load #, {where} = Telegram / email, {driver} = his first name."),
        ("SMS_TEST_TO", "Test copy: every text goes to", "text", None, "Your own number. Only used with TEST_MODE=1 in .env."),
    ]),
    "otr": ("OTR (factoring)", [
        ("OTR_USERNAME", "Username", "text", None, "Your OTR login for the API (stage credentials while testing)."),
        ("OTR_PASSWORD", "Password", "password", None, ""),
        ("OTR_SUBSCRIPTION_KEY", "Subscription key", "password", None, "From OTR (sent on every call)."),
        ("OTR_ENV", "Send to", "select", [("stage", "Stage - OTR's test system (nothing real, nobody pays)"), ("live", "Live - real invoices")],
         "The test copy of the app always uses stage."),
        ("OTR_LIVE_URL", "Live address", "text", None, "OTR gives it when you go live. Stage is built in."),
        ("OTR_CHECK_FILES", "Check the files before sending", "select",
         [("1", "On - open every file first, one load at a time"), ("0", "Off - also send several loads at once")], ""),
        ("OTR_SEND_EMAIL", "OTR email after each upload", "select", [("1", "On"), ("0", "Off")],
         "OTR's own \"SendEmail\" option on each file."),
    ]),
    "fmcsa": ("FMCSA (find a broker's MC #)", [
        ("FMCSA_WEBKEY", "webKey", "password", None,
         "Free: mobile.fmcsa.dot.gov/QCDevsite → sign in with Login.gov → My WebKeys → Get a new WebKey."),
    ]),
    "email": ("Email (BOLs, loads)", [
        ("MAIL_USER", "Mailbox", "email", None, "The account you sign in with, e.g. you@example.com"),
        ("MAIL_PASSWORD", "App password", "password", None, "Google Account → Security → 2-Step Verification → App passwords. Not your real password."),
        ("MAIL_FROM", "Send from / read only mail to (alias)", "email", None, "Optional, e.g. bol@example.com. Empty = the mailbox."),
        ("MAIL_FROM_NAME", "Name drivers see", "text", None, ""),
        ("SMTP_HOST", "SMTP server", "text", None, ""),
        ("SMTP_PORT", "SMTP port", "text", None, ""),
        ("IMAP_HOST", "IMAP server", "text", None, ""),
        ("MAIL_COPY_TO", "Also send a copy to", "text", None, "Optional: another address (or several, with commas) that gets a copy of every email the app sends."),
        ("MAIL_COPY_MODE", "The copy is", "select", [("bcc", "Bcc — drivers don't see it"), ("cc", "Cc — drivers see it")], ""),
        ("TEST_EMAIL_TO", "Test copy: every email goes to", "email", None, "Only used with TEST_MODE=1 in .env."),
    ]),
}


def _conn_forms() -> dict:
    vals = config.saved_values(force=True)
    out = {}
    for g, (title, fields) in CONN_GROUPS.items():
        fl = []
        for name, label, kind, opts, help_ in fields:
            secret = kind in ("password", "file")
            src = "env" if config.env_value(name) else ("app" if vals.get(name) else "default")
            if name == "GOOGLE_SA_JSON":
                src = "file" if drive.credentials_source() == "file" else ("app" if vals.get(name) else "default")
            cur = "" if secret else (config.env_value(name) or vals.get(name) or (config.APP_SETTINGS.get(name, ("",))[0]))
            last4 = vault.last4(config.env_value(name) or vals.get(name) or "") if secret and src in ("env", "app") and name != "GOOGLE_SA_JSON" else ""
            fl.append({"name": name, "label": label, "kind": kind, "opts": opts or [], "help": help_, "src": src,
                       "value": cur, "last4": last4, "secret": secret})
        out[g] = {"title": title, "fields": fl}
    return out


def _save_cfg(c, name: str, value: str | None, secret: bool) -> None:
    if value in (None, ""):
        c.execute("DELETE FROM settings WHERE key = %s", ("cfg:" + name,))
        return
    if secret:
        value = "enc:" + vault.encrypt(value)
    c.execute("""INSERT INTO settings (key, value) VALUES (%s, %s)
                 ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""", ("cfg:" + name, value))


@app.post("/settings/connection/{group}")
async def settings_connection(request: Request, group: str):
    if group not in CONN_GROUPS:
        return back("/settings")
    form = await request.form()
    title, fields = CONN_GROUPS[group]
    changed, errors = [], []
    before = {n: getattr(config, n) for n, *_ in fields if n in config.APP_SETTINGS}
    for name, label, kind, opts, _h in fields:
        if config.env_value(name):
            continue                                   # set in .env: that one wins, nothing to save here
        secret = kind in ("password", "file")
        if secret and not vault.available():
            if form.get(name) or (kind == "file" and getattr(form.get(name), "filename", "")):
                errors.append("Set APP_ENCRYPTION_KEY in .env first - keys are saved encrypted.")
            continue
        if form.get(name + "__clear"):
            with db.conn() as c:
                _save_cfg(c, name, None, secret)
            changed.append(f"{label} removed")
            continue
        if kind == "file":
            up = form.get(name)
            data = (await up.read()) if up is not None and getattr(up, "filename", "") else b""
            if not data:
                continue
            try:
                info = json.loads(data.decode("utf-8"))
                if not (info.get("client_email") and info.get("private_key")):
                    raise ValueError
            except Exception:  # noqa: BLE001
                errors.append("That isn't a service account key file (.json with client_email and private_key).")
                continue
            with db.conn() as c:
                _save_cfg(c, name, json.dumps(info), True)
            changed.append(f"service account {info['client_email']}")
            continue
        val = (form.get(name) or "").strip()
        if secret and not val:
            continue                                   # empty = keep the saved key
        if name in ("UNASSIGNED_FOLDER_ID", "BOL_WATCH_FOLDER_ID") and val:
            val = checks.folder_id_from_input(val) or ""
        if name == "SMTP_PORT" and val and not val.isdigit():
            errors.append("SMTP port is a number (587).")
            continue
        if name == "MAIL_COPY_TO" and val and not all("@" in a for a in val.replace(";", ",").split(",") if a.strip()):
            errors.append("Also send a copy to: that's not an email address (several: separate with commas).")
            continue
        if kind == "email" and val and "@" not in val:
            errors.append(f"{label}: that's not an email address.")
            continue
        if val == (config.APP_SETTINGS.get(name, ("",))[0] or "") and not secret:
            val = ""                                   # same as the default: don't store it
        with db.conn() as c:
            _save_cfg(c, name, val, secret)
        changed.append(label)
    config.forget_cache()
    after = {n: getattr(config, n) for n in before}
    with db.conn() as c:
        if before.get("TELEGRAM_BOT_TOKEN") != after.get("TELEGRAM_BOT_TOKEN"):
            c.execute("DELETE FROM settings WHERE key IN ('tg_bot_username', 'tg_offset', 'tg_status')")
        if any(before.get(k) != after.get(k) for k in ("MAIL_USER", "IMAP_HOST")):
            c.execute("DELETE FROM settings WHERE key IN ('mail_state', 'mail_status')")
    for e in errors:
        flash(request, e, "error")
    if group == "drive" and config.BOL_WATCH_FOLDER_ID and "BOL folder to watch (link or ID)" in changed:
        ok = _check_folder(request, config.BOL_WATCH_FOLDER_ID)
        if ok:
            flash(request, "BOL folder: " + ok + " The app looks there every 5 minutes (back 30 days the first time).")
    if group == "drive" and config.UNASSIGNED_FOLDER_ID and "Unassigned folder (link or ID)" in changed:
        ok = _check_folder(request, config.UNASSIGNED_FOLDER_ID)
        if ok:
            flash(request, ok)
        _request_sync()
    if changed:
        flash(request, f"{title}: saved. The other parts of the app pick it up within a minute.")
    elif not errors:
        flash(request, "Nothing changed.")
    return back(f"/settings#conn-{group}")


@app.post("/settings/connection/{group}/test")
def settings_connection_test(request: Request, group: str):
    config.forget_cache()
    try:
        if group == "telegram":
            me = telegram.call("getMe", http_timeout=10)
            msg, kind = f"Telegram works: the bot is @{me.get('username')}.", "ok"
        elif group == "email":
            import imaplib
            import smtplib
            import ssl
            if not mailer.enabled():
                raise mailer.MailError("Fill in the mailbox and the app password first.")
            with smtplib.SMTP(config.SMTP_HOST, config.SMTP_PORT, timeout=20) as s:
                s.starttls(context=ssl.create_default_context())
                s.login(config.MAIL_USER, config.MAIL_PASSWORD)
            im = imaplib.IMAP4_SSL(config.IMAP_HOST, timeout=20)
            im.login(config.MAIL_USER, config.MAIL_PASSWORD)
            im.logout()
            # v4.6.1: and a real test email, so you can see it arrive (and find it in Sent)
            to = config.TEST_EMAIL_TO or config.MAIL_FROM
            mailer.send(to, "Freight Tracker test email",
                        "This is a test email from Freight Tracker.\n\nIf you can read this, sending works. "
                        "Drivers' replies to load emails (with the BOL attached) come back to this mailbox.\n\n"
                        + config.MAIL_FROM_NAME)
            msg, kind = (f"Email works: signed in to {config.MAIL_USER} for sending and reading, and a test email was sent to {to} "
                         f"(also in Sent of {config.MAIL_USER}). Not in the inbox in a minute? Check Spam."), "ok"
        elif group == "drive":
            email = drive.service_account_email()
            if not email:
                raise RuntimeError("No service account key yet.")
            msg, kind = f"Service account found: {email}.", "ok"
            if config.UNASSIGNED_FOLDER_ID:
                msg += f' Unassigned folder "{drive.check_folder(config.UNASSIGNED_FOLDER_ID)}" can be opened.'
        elif group == "otr":                           # v5.4.0
            msg, kind = otr.test(by=auth.current_id()), "ok"
        elif group == "fmcsa":
            if not fmcsa.enabled():
                raise RuntimeError("Save the webKey first.")
            fmcsa.search("TOTAL QUALITY LOGISTICS", limit=1)
            msg, kind = "FMCSA works: the key was accepted.", "ok"
        elif group == "boldrive":
            if not bol_drive.connected():
                raise RuntimeError("Not connected yet - save the Client ID and secret, then Connect BOL account below.")
            msg, kind = bol_drive.test(), "ok"
        elif group == "sms":
            if not sms.enabled():
                raise RuntimeError("Fill in the phone address, user and password first.")
            to = config.SMS_TEST_TO
            if not to:
                raise RuntimeError("Put your own number in 'Test copy: every text goes to' - the test text goes there.")
            mid, _n = sms.send(to, "Freight Tracker: test text. Texts work.")
            msg, kind = f"Test text sent to {to} through the phone.", "ok"
        elif group == "gemini":
            if not config.GEMINI_API_KEY:
                raise RuntimeError("No API key yet.")
            r = httpx.get(f"https://generativelanguage.googleapis.com/v1beta/models/{config.GEMINI_MODEL}",
                          headers={"x-goog-api-key": config.GEMINI_API_KEY}, timeout=15)
            if r.status_code != 200:
                raise RuntimeError(f"Google answered HTTP {r.status_code} - check the key and the model name.")
            msg, kind = f"Gemini works: model {config.GEMINI_MODEL} is available.", "ok"
        else:
            msg, kind = "Nothing to test here.", "ok"
    except smtplib_error() as e:
        msg, kind = f"The mail server refused the login - check the mailbox and the app password ({e.__class__.__name__}).", "error"
    except Exception as e:  # noqa: BLE001
        text = str(e)[:200].replace(config.TELEGRAM_BOT_TOKEN or "\0", "***")
        msg, kind = f"Didn't work: {text or e.__class__.__name__}", "error"
    flash(request, msg, kind)
    return back(f"/settings#conn-{group}")


def smtplib_error():
    import imaplib
    import smtplib
    return (smtplib.SMTPAuthenticationError, imaplib.IMAP4.error)


def main():  # `python -m app.web` for local development
    import uvicorn
    uvicorn.run("app.web:app", host="0.0.0.0", port=8000, reload=False)


if __name__ == "__main__":
    main()
