"""
v5.1 Driver app (step 1): driver accounts + Today / Loads / load page / ⚙.

- A driver's account is a user with the built-in, locked "driver" role, linked to one driver (users.driver_id).
  No password, no authenticator: the office sends an invite email (Settings -> Driver app has the text), the link
  (works once, 48 h) sets up Face ID (a passkey), and Face ID is his sign-in from then on. Backup: a 6-digit code
  by email (10 minutes, once, 5 tries).
- Everything a driver sees is filtered on his driver_id here, on the server: another driver's load, stop or rate con
  answers "not found". No money is ever put in a driver page (only whitelisted fields leave this module).
- Which loads he sees: Settings -> Driver app -> "When a driver sees a load": when it's sent to him (default) or as soon
  as it's assigned to him.
- The super admin can open the driver pages read-only for any driver: /d/today?driver=ID ("View as driver").
"""
import hashlib
import secrets
import time
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote
from zoneinfo import ZoneInfo

import re

from fastapi import APIRouter, Form, Request, UploadFile
from starlette.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from . import accounts, auth, config, db, loadstore, mailer, money

router = APIRouter()
TZ = ZoneInfo(config.APP_TIMEZONE)
VERSION = "5.4.8"
DRIVER_COOKIE = "ft_drv"          # this phone signed in as a driver -> the home-screen icon opens the driver sign-in
INVITE_HOURS = 48
CODE_MINUTES, CODE_TRIES, CODES_PER_HOUR = 10, 5, 3


def _web():
    from . import web          # web imports this module: look it up when a request comes in
    return web


def _h(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def _now() -> datetime:
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------- settings (Settings -> Driver app)

DEFAULT_SUBJECT = "{company} — your driver app"
DEFAULT_BODY = ("Hi {driver_name},\n\n"
                "Tap this link on your iPhone to open the {company} driver app and set up Face ID:\n"
                "{invite_link}\n\n"
                "The link works once, until {expires}. After that, open {app_address} and sign in with Face ID.\n\n"
                "Questions? Call dispatch.")
FILLINS = [("{driver_name}", "his name"), ("{invite_link}", "his personal sign-in link (must be in the message)"),
           ("{expires}", "when the link stops working (48 h)"), ("{company}", "your company name (Settings → Company)"),
           ("{app_address}", "the app's address")]
SEES = (("sent", "When we send it to him"), ("assigned", "When it's assigned to him"))


def _get(key: str) -> str | None:
    with db.conn() as c:
        r = c.execute("SELECT value FROM settings WHERE key = %s", (key,)).fetchone()
    return r["value"] if r else None


def _put(key: str, value: str | None) -> None:
    with db.conn() as c:
        if value is None:
            c.execute("DELETE FROM settings WHERE key = %s", (key,))
        else:
            c.execute("""INSERT INTO settings (key, value) VALUES (%s, %s)
                         ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""", (key, value))


_CACHE: dict = {"at": 0.0, "days": 30}


def session_days() -> int:
    if time.time() - _CACHE["at"] > 15:
        try:
            v = int(_get("driver_session_days") or 30)
        except ValueError:
            v = 30
        _CACHE.update(at=time.time(), days=max(7, min(90, v)))
    return _CACHE["days"]


def session_seconds() -> int:
    return session_days() * 86400


def sees_loads() -> str:
    v = _get("driver_sees_loads") or "sent"
    return v if v in dict(SEES) else "sent"


def sees_gross() -> bool:
    return (_get("driver_sees_gross") or "") == "1"


def invite_text() -> tuple[str, str]:
    return (_get("driver_invite_subject") or DEFAULT_SUBJECT, _get("driver_invite_body") or DEFAULT_BODY)


def fill(text: str, vals: dict) -> str:
    for k, v in vals.items():
        text = text.replace("{" + k + "}", v)
    return text


def app_address(request: Request | None = None) -> str:
    if config.PASSKEY_DOMAIN:
        return f"https://{config.PASSKEY_DOMAIN}"
    return str(request.base_url).rstrip("/") if request else ""


def _company() -> str:
    try:
        return _web()._company_name() or "Dispatch"           # noqa: SLF001
    except Exception:  # noqa: BLE001
        return "Dispatch"


def _fmt_dt(t: datetime) -> str:
    t = t.astimezone(TZ)
    return t.strftime("%a %m/%d %I:%M %p").replace(" 0", " ")


def sample_vals(request: Request) -> dict:
    return {"driver_name": "Alex Sample", "invite_link": app_address(request) + "/invite/…",
            "expires": _fmt_dt(_now() + timedelta(hours=INVITE_HOURS)), "company": _company(),
            "app_address": app_address(request)}


# --------------------------------------------------------------------------- the driver's app account

def driver_user(driver_id: int) -> dict | None:
    with db.conn() as c:
        return c.execute(auth.USER_SQL + " WHERE u.driver_id = %s", (driver_id,)).fetchone()


def ensure_user(driver_id: int) -> int:
    u = driver_user(driver_id)
    if u:
        return u["id"]
    with db.conn() as c:
        d = c.execute("SELECT name FROM drivers WHERE id = %s", (driver_id,)).fetchone()
        rid = c.execute("SELECT id FROM roles WHERE key = 'driver'").fetchone()["id"]
        # no usable password: drivers sign in with Face ID or an email code only
        return c.execute("""INSERT INTO users (full_name, role_id, password_hash, driver_id)
                            VALUES (%s, %s, %s, %s) RETURNING id""",
                         (d["name"], rid, auth.hash_password(secrets.token_urlsafe(32)), driver_id)).fetchone()["id"]


def passkeys(user_id: int) -> list[dict]:
    with db.conn() as c:
        return c.execute("""SELECT id, device, created_at, last_used_at FROM user_passkeys WHERE user_id = %s
                            ORDER BY created_at DESC""", (user_id,)).fetchall()


def app_state(driver_id: int) -> dict:
    """What the App access card on the driver page shows."""
    with db.conn() as c:
        d = c.execute("SELECT id, name, email, active FROM drivers WHERE id = %s", (driver_id,)).fetchone()
        inv = c.execute("""SELECT * FROM driver_invites WHERE driver_id = %s ORDER BY created_at DESC LIMIT 1""",
                        (driver_id,)).fetchone()
        off_by = None
    u = driver_user(driver_id)
    if u and u["app_off_by"]:
        off_by = auth.get_user(u["app_off_by"])
    emails = mailer.addresses(d["email"]) if d else []
    pks = passkeys(u["id"]) if u else []
    inv_open = bool(inv and not inv["used_at"] and not inv["voided_at"] and inv["expires_at"] > _now())
    if not d:
        state = "missing"
    elif u and u["app_off_at"]:
        state = "off"
    elif u and u["driver_ready_at"] and pks:
        state = "active"
    elif inv_open:
        state = "invited"
    elif not emails:
        state = "no_email"
    else:
        state = "none"
    return {"state": state, "user": u, "invite": inv, "invite_open": inv_open, "passkeys": pks, "emails": emails,
            "off_by": (off_by["full_name"] or off_by["email"]) if off_by else None, "mail_ready": mailer.enabled(),
            "driver_active": bool(d and d["active"])}


def send_invite(driver_id: int, request: Request, by: int | None) -> tuple[bool, str]:
    with db.conn() as c:
        d = c.execute("SELECT id, name, email, active FROM drivers WHERE id = %s", (driver_id,)).fetchone()
    if not d:
        return False, "Driver not found."
    if not d["active"]:
        return False, "He's inactive - make him active first."
    to = mailer.addresses(d["email"])
    if not to:
        return False, "Add his email in Driver details first - the invite goes by email."
    if not mailer.enabled():
        return False, "Email isn't set up yet (Settings → Connections → Email)."
    uid = ensure_user(driver_id)
    token = secrets.token_urlsafe(32)
    expires = _now() + timedelta(hours=INVITE_HOURS)
    with db.conn() as c:
        # a new invite: the old link stops working, he's signed out, and app access is on again
        c.execute("UPDATE driver_invites SET voided_at = now() WHERE driver_id = %s AND used_at IS NULL AND voided_at IS NULL",
                  (driver_id,))
        iid = c.execute("""INSERT INTO driver_invites (driver_id, token_hash, sent_to, sent_by, expires_at)
                           VALUES (%s, %s, %s, %s, %s) RETURNING id""",
                        (driver_id, _h(token), ", ".join(to), by, expires)).fetchone()["id"]
        c.execute("""UPDATE users SET active = TRUE, app_off_at = NULL, app_off_by = NULL,
                     session_version = session_version + 1 WHERE id = %s""", (uid,))
    subj, body = invite_text()
    vals = {"driver_name": d["name"], "invite_link": f"{app_address(request)}/invite/{token}",
            "expires": _fmt_dt(expires), "company": _company(), "app_address": app_address(request)}
    try:
        _mid, note = mailer.send(", ".join(to), fill(subj, vals), fill(body, vals))
    except mailer.MailError as e:
        with db.conn() as c:
            c.execute("UPDATE driver_invites SET voided_at = now() WHERE id = %s", (iid,))
        return False, f"The invite couldn't be sent: {e}"
    auth.log_event("invite_sent", user_id=uid, email=to[0], by=by, detail=note or None)
    return True, f"Invite sent to {', '.join(to)}. The link works once, until {_fmt_dt(expires)}." + (f" ({note})" if note else "")


def set_access(driver_id: int, on: bool, by: int | None) -> None:
    u = driver_user(driver_id)
    if not u:
        return
    with db.conn() as c:
        if on:
            c.execute("UPDATE users SET active = TRUE, app_off_at = NULL, app_off_by = NULL WHERE id = %s", (u["id"],))
        else:
            c.execute("""UPDATE users SET app_off_at = now(), app_off_by = %s, session_version = session_version + 1
                         WHERE id = %s""", (by, u["id"]))
            c.execute("UPDATE driver_invites SET voided_at = now() WHERE driver_id = %s AND used_at IS NULL AND voided_at IS NULL",
                      (driver_id,))
    auth.log_event("app_on" if on else "app_off", user_id=u["id"], by=by)


def invite_row(token: str) -> dict | None:
    """The invite behind a link, if it still works (newest of his, unused, not voided, not expired, driver active)."""
    if not token or len(token) > 100:
        return None
    with db.conn() as c:
        r = c.execute("""SELECT i.*, d.name AS driver_name, d.active AS driver_active,
                                (SELECT max(id) FROM driver_invites x WHERE x.driver_id = i.driver_id) AS newest
                           FROM driver_invites i JOIN drivers d ON d.id = i.driver_id WHERE i.token_hash = %s""",
                      (_h(token),)).fetchone()
    if not r or r["used_at"] or r["voided_at"] or r["expires_at"] <= _now() or not r["driver_active"] or r["newest"] != r["id"]:
        return None
    return r


def mark_driver_phone(resp: Response) -> None:
    resp.set_cookie(DRIVER_COOKIE, "1", max_age=365 * 86400, httponly=True, samesite="lax", secure=config.SECURE_COOKIES,
                    path="/")


# --------------------------------------------------------------------------- backup: a code by email

def _driver_by_email(email: str) -> dict | None:
    em = (email or "").strip().lower()
    if "@" not in em:
        return None
    with db.conn() as c:
        rows = c.execute("SELECT id, email FROM drivers WHERE active AND email IS NOT NULL AND email ILIKE %s",
                         (f"%{em}%",)).fetchall()
    for r in rows:
        if em in [a.lower() for a in mailer.addresses(r["email"])]:
            u = driver_user(r["id"])
            if u and u["active"] and not u["app_off_at"] and u["driver_ready_at"]:
                return u
    return None


def request_code(email: str, ip: str) -> None:
    """Sends a code if this email belongs to a driver with the app. Says nothing either way (no testing of emails)."""
    u = _driver_by_email(email)
    if not u:
        auth.ip_failed(ip)
        auth.log_event("code_refused", email=email, ip=ip)
        return
    with db.conn() as c:
        n = c.execute("SELECT count(*) AS n FROM login_codes WHERE user_id = %s AND created_at > now() - interval '1 hour'",
                      (u["id"],)).fetchone()["n"]
        if n >= CODES_PER_HOUR:
            auth.log_event("code_refused", user_id=u["id"], email=email, ip=ip, detail="too many codes this hour")
            return
        code = f"{secrets.randbelow(10 ** 6):06d}"
        c.execute("UPDATE login_codes SET used_at = now() WHERE user_id = %s AND used_at IS NULL", (u["id"],))
        c.execute("""INSERT INTO login_codes (user_id, code_hash, expires_at) VALUES (%s, %s, now() + make_interval(mins => %s))""",
                  (u["id"], _h(f"{u['id']}:{code}"), CODE_MINUTES))
    try:
        mailer.send(email.strip(), f"Your {_company()} sign-in code: {code}",
                    f"Your {_company()} driver app sign-in code is {code}.\n\nIt works for {CODE_MINUTES} minutes, once. "
                    "If you didn't ask for it, you can ignore this email.")
        auth.log_event("code_sent", user_id=u["id"], email=email, ip=ip)
    except mailer.MailError as e:
        auth.log_event("code_refused", user_id=u["id"], email=email, ip=ip, detail=f"email failed: {e}"[:200])


def check_code(email: str, code: str, ip: str) -> dict | None:
    u = _driver_by_email(email)
    code = "".join(ch for ch in (code or "") if ch.isdigit())
    if not u:
        auth.ip_failed(ip)
        return None
    with db.conn() as c:
        r = c.execute("""SELECT * FROM login_codes WHERE user_id = %s AND used_at IS NULL AND expires_at > now()
                          ORDER BY created_at DESC LIMIT 1""", (u["id"],)).fetchone()
        if not r or r["tries"] >= CODE_TRIES:
            auth.ip_failed(ip)
            return None
        if len(code) == 6 and secrets.compare_digest(r["code_hash"], _h(f"{u['id']}:{code}")):
            c.execute("UPDATE login_codes SET used_at = now() WHERE id = %s", (r["id"],))
            return u
        c.execute("UPDATE login_codes SET tries = tries + 1 WHERE id = %s", (r["id"],))
    auth.ip_failed(ip)
    auth.log_event("wrong_code", user_id=u["id"], email=email, ip=ip, detail="email code")
    return None


# --------------------------------------------------------------------------- the driver's own loads (no money)

_MINE = """(l.driver_id = %(d)s OR EXISTS (SELECT 1 FROM load_splits sp WHERE sp.load_id = l.id AND sp.leg2_driver_id = %(d)s))"""
_SENT = """ AND EXISTS (SELECT 1 FROM driver_messages m WHERE m.load_id = l.id AND m.driver_id = %(d)s
                        AND m.kind IN ('load', 'resend') AND m.ok)"""
SAFE = ("id", "bill_number", "customer_ref", "status", "pu_day", "deliv", "pu_place", "dr_place", "drops", "bol_ok",
        "natural_week")                      # the only load fields that ever reach a driver page


def _where() -> str:
    return _MINE + (_SENT if sees_loads() == "sent" else "") + " AND l.status <> 'old'"


def _safe(r: dict) -> dict:
    return {k: r.get(k) for k in SAFE}


def my_loads(driver_id: int, a: date, b: date) -> list[dict]:
    rows = money._candidates(_where() + f" AND {money.PU} >= %(a)s AND {money.PU} < %(b)s",   # noqa: SLF001
                             {"d": driver_id, "a": a, "b": b})
    return [_safe(r) for r in rows]


def my_load(driver_id: int, load_id: int) -> dict | None:
    rows = money._candidates(_where() + " AND l.id = %(id)s", {"d": driver_id, "id": load_id})   # noqa: SLF001
    return _safe(rows[0]) if rows else None


def _when(s: dict) -> str:
    if s.get("date_text"):
        return s["date_text"]
    return s["stop_date"].strftime("%a %m/%d") if s.get("stop_date") else ""


def details(driver_id: int, load_id: int) -> dict | None:
    """Stops (with Navigate links and each drop's BOL), the BOLs sent, a leg note, whether a rate con is there."""
    ld = my_load(driver_id, load_id)
    if not ld:
        return None
    with db.conn() as c:
        stops = c.execute("SELECT * FROM stops WHERE load_id = %s ORDER BY seq", (load_id,)).fetchall()
        bl = c.execute("""SELECT id, stop_id, status, reject_reason, received_at, all_stops, pages FROM bols
                           WHERE load_id = %s AND status <> 'asking' ORDER BY received_at""", (load_id,)).fetchall()
        sp = c.execute("""SELECT sp.handoff, sp.handoff_date, sp.leg2_driver_id, l.driver_id FROM load_splits sp
                           JOIN loads l ON l.id = sp.load_id WHERE sp.load_id = %s""", (load_id,)).fetchone()
        rc = c.execute(f"""SELECT 1 FROM files f WHERE f.load_id = %s AND f.status = 'done' AND f.drive_file_id IS NOT NULL
                            AND NOT {loadstore.SUPERSEDED}
                           UNION ALL SELECT 1 FROM loads WHERE id = %s AND ratecon_file IS NOT NULL LIMIT 1""",
                       (load_id, load_id)).fetchone()
    solo = any(b["status"] == "accepted" and b["all_stops"] for b in bl)
    solo_rv = any(b["status"] == "review" and b["all_stops"] for b in bl)
    out, npu, ndr = [], 0, 0
    for s in stops:
        addr = loadstore.full_address(dict(s))
        if s["kind"] == "pickup":
            npu += 1
            label = "Pickup"
        else:
            ndr += 1
            label = "Drop"
        mine = [b for b in bl if b["stop_id"] == s["id"]]
        bol, why = None, None
        if s["kind"] == "drop":
            if solo or any(b["status"] == "accepted" for b in mine):
                bol = "ok"
            elif solo_rv or any(b["status"] == "review" for b in mine):
                bol = "review"
            elif mine and mine[-1]["status"] == "rejected":
                bol, why = "rejected", mine[-1]["reject_reason"]
            else:
                bol = "missing"
        out.append({"id": s["id"], "kind": s["kind"], "label": label, "name": s["location_name"] or "", "addr": addr,
                    "when": _when(s), "bol": bol, "why": why,
                    "apple": f"https://maps.apple.com/?daddr={quote(addr)}" if addr else None,
                    "google": f"https://www.google.com/maps/dir/?api=1&destination={quote(addr)}" if addr else None})
    if npu > 1 or ndr > 1:
        cp = cd = 0
        for s in out:
            if s["kind"] == "pickup":
                cp += 1
                s["label"] = f"Pickup {cp}" if npu > 1 else "Pickup"
            else:
                cd += 1
                s["label"] = f"Drop {cd}" if ndr > 1 else "Drop"
    leg = None
    if sp:
        if sp["leg2_driver_id"] == driver_id and sp["driver_id"] != driver_id:
            leg = f"Your part: from {sp['handoff']} ({sp['handoff_date']:%a %m/%d}) to the delivery."
        elif sp["driver_id"] == driver_id:
            leg = f"Your part: to the handoff at {sp['handoff']} ({sp['handoff_date']:%a %m/%d})."
    # next stop: booked -> the first pickup; loaded -> the first drop without an accepted BOL
    nxt = None
    if out:
        if ld["status"] == "booked":
            nxt = next((i for i, s in enumerate(out) if s["kind"] == "pickup"), 0)
        elif ld["status"] == "loaded":
            nxt = next((i for i, s in enumerate(out) if s["kind"] == "drop" and s["bol"] != "ok"), len(out) - 1)
    for b in bl:
        b["state"] = {"accepted": "Accepted", "review": "Dispatch is checking it", "rejected": "Rejected"}.get(b["status"], b["status"])
    from . import loaddocs
    docs = [d for d in loaddocs.for_load(load_id) if d["source"] == "app" and d["driver_id"] == driver_id]
    ndrops = sum(1 for s in out if s["kind"] == "drop")
    return {"load": ld, "stops": out, "bols": bl, "leg": leg, "rc": bool(rc), "next": nxt, "docs": docs,
            "solo_ok": ndrops > 1 and any(s["bol"] not in ("ok", "review") for s in out if s["kind"] == "drop")}


STATUS_WORDS = {"booked": "Assigned", "loaded": "In transit", "delivered": "Delivered"}


def bol_reminders(loads: list[dict]) -> list[dict]:
    """Delivered, BOL not in yet: the next Tuesday 2 PM that still counts."""
    out, now = [], datetime.now(TZ)
    for r in loads:
        if r["status"] != "delivered" or r["bol_ok"] or not r["natural_week"]:
            continue
        w = r["natural_week"]
        while money.deadline(w) < now:
            w += timedelta(days=7)
        if (w - r["natural_week"]).days > 21:
            continue
        dl = money.deadline(w)
        out.append({"id": r["id"], "bill": r["bill_number"] or f"#{r['id']}",
                    "by": dl.strftime("%a %m/%d").replace(" 0", " ") + ", 2 PM", "late": w != r["natural_week"]})
    return out


def equipment(driver_id: int) -> dict:
    today = money.today()
    with db.conn() as c:
        tr = c.execute("""SELECT t.unit_number FROM truck_assignments a JOIN trucks t ON t.id = a.truck_id
                           WHERE a.driver_id = %s AND a.start_date <= %s AND (a.end_date IS NULL OR a.end_date >= %s)
                           ORDER BY a.start_date DESC LIMIT 1""", (driver_id, today, today)).fetchone()
        tl = c.execute("""SELECT t.trailer_number FROM trailer_assignments a JOIN trailers t ON t.id = a.trailer_id
                           WHERE a.driver_id = %s AND a.start_date <= %s AND (a.end_date IS NULL OR a.end_date >= %s)
                           ORDER BY a.start_date DESC LIMIT 1""", (driver_id, today, today)).fetchone()
    return {"truck": tr["unit_number"] if tr else None, "trailer": tl["trailer_number"] if tl else None}


# --------------------------------------------------------------------------- pages: helpers

def _who(request: Request):
    """-> (user, driver row, viewing_as) for a driver page, or None. Super admin: ?driver=ID, read-only."""
    u = _web().current_user(request)
    if not u:
        return None
    if u["role_key"] == "driver":
        did, view = u["driver_id"], False
    elif u["role_key"] == "super_admin":
        try:
            did = int(request.query_params.get("driver") or 0)
        except ValueError:
            did = 0
        view = True
    else:
        return None
    if not did:
        return None
    with db.conn() as c:
        d = c.execute("SELECT id, name, phone, email, active FROM drivers WHERE id = %s", (did,)).fetchone()
    return (u, d, view) if d else None


def _page(request: Request, name: str, who, **ctx):
    u, d, view = who
    q = f"?driver={d['id']}" if view else ""
    ctx.update(me=u, drv=d, view_as=view, q=q, eq=equipment(d["id"]), version=VERSION,
               first=(d["name"] or "").split(" ")[0])
    return _web().templates.TemplateResponse(request, "driver/" + name, ctx)


def _no_driver(request: Request):
    u = _web().current_user(request)
    if u and u["role_key"] == "super_admin":
        return RedirectResponse("/fleet/drivers", status_code=303)     # View as driver starts from a driver page
    return RedirectResponse("/d/login", status_code=303)


def _plain(request: Request, name: str, status: int = 200, **ctx):
    ctx.setdefault("version", VERSION)
    return _web().templates.TemplateResponse(request, "driver/" + name, ctx, status_code=status)


# --------------------------------------------------------------------------- pages: invite -> Face ID

@router.get("/invite/{token}", response_class=HTMLResponse)
def invite_page(request: Request, token: str):
    r = invite_row(token)
    return _plain(request, "invite.html", 200 if r else 410, inv=r, token=token)


@router.post("/invite/{token}/options")
def invite_options(request: Request, token: str):
    from webauthn import generate_registration_options, options_to_json
    from webauthn.helpers.structs import AuthenticatorSelectionCriteria, ResidentKeyRequirement, UserVerificationRequirement
    r = invite_row(token)
    if not r:
        return JSONResponse({"error": "This link has expired or was already used. Ask dispatch for a new invite."}, status_code=410)
    uid = ensure_user(r["driver_id"])
    rp_id, _ = accounts._rp(request)                                    # noqa: SLF001
    opts = generate_registration_options(
        rp_id=rp_id, rp_name="Freight Tracker", user_id=str(uid).encode(), user_name=r["driver_name"],
        user_display_name=r["driver_name"],
        authenticator_selection=AuthenticatorSelectionCriteria(resident_key=ResidentKeyRequirement.REQUIRED,
                                                               user_verification=UserVerificationRequirement.REQUIRED))
    request.session["pk_inv"] = {"ch": accounts._b64u(opts.challenge), "t": int(time.time()), "inv": r["id"]}   # noqa: SLF001
    return Response(options_to_json(opts), media_type="application/json")


@router.post("/invite/{token}/finish")
async def invite_finish(request: Request, token: str):
    from webauthn import verify_registration_response
    from webauthn.helpers import base64url_to_bytes
    r = invite_row(token)
    st = request.session.pop("pk_inv", None)
    if not r or not st or st.get("inv") != r["id"] or time.time() - st["t"] > 300:
        return JSONResponse({"error": "That took too long or the link isn't valid any more - open the link again."}, status_code=400)
    body = await request.json()
    rp_id, origin = accounts._rp(request)                               # noqa: SLF001
    try:
        v = verify_registration_response(credential=body, expected_challenge=base64url_to_bytes(st["ch"]),
                                         expected_rp_id=rp_id, expected_origin=origin, require_user_verification=True)
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": f"Face ID couldn't be set up ({str(e)[:120]})."}, status_code=400)
    uid = ensure_user(r["driver_id"])
    with db.conn() as c:
        c.execute("""INSERT INTO user_passkeys (user_id, credential_id, public_key, sign_count, device)
                     VALUES (%s, %s, %s, %s, %s) ON CONFLICT (credential_id) DO NOTHING""",
                  (uid, accounts._b64u(v.credential_id), v.credential_public_key, v.sign_count,   # noqa: SLF001
                   auth.device_name(request.headers.get("user-agent", ""))))
        used = c.execute("UPDATE driver_invites SET used_at = now() WHERE id = %s AND used_at IS NULL RETURNING id",
                         (r["id"],)).fetchone()
        if not used:
            return JSONResponse({"error": "This link was already used."}, status_code=410)
        c.execute("""UPDATE users SET driver_ready_at = COALESCE(driver_ready_at, now()), active = TRUE, app_off_at = NULL
                     WHERE id = %s""", (uid,))
    auth.log_event("invite_used", user_id=uid, ip=accounts._ip(request), agent=request.headers.get("user-agent"))   # noqa: SLF001
    u = auth.get_user(uid)
    resp = accounts.finish(request, u, "Face ID set up from the invite", to="/d/welcome")
    out = JSONResponse({"ok": True, "next": resp.headers["location"]})
    for k, val in resp.raw_headers:
        if k.lower() == b"set-cookie":
            out.raw_headers.append((k, val))
    return out


# --------------------------------------------------------------------------- pages: driver sign-in (Face ID / email code)

@router.get("/d/login", response_class=HTMLResponse)
def driver_login(request: Request):
    u = _web().current_user(request)
    if u and u["role_key"] == "driver":
        return RedirectResponse("/d/today", status_code=303)
    return _plain(request, "login.html", msg=request.session.pop("login_msg", None), step="start")


@router.post("/d/login/email")
def driver_login_email(request: Request, email: str = Form("")):
    ip = accounts._ip(request)                                         # noqa: SLF001
    if auth.ip_blocked(ip):
        return _plain(request, "login.html", 429, step="email", email=email,
                      error="Too many tries from this network. Wait 15 minutes and try again.")
    request_code(email, ip)
    request.session["code_for"] = {"email": email.strip(), "t": int(time.time())}
    return RedirectResponse("/d/login/code", status_code=303)


@router.get("/d/login/code", response_class=HTMLResponse)
def driver_code_form(request: Request):
    cf = request.session.get("code_for")
    if not cf or time.time() - cf["t"] > CODE_MINUTES * 60:
        return RedirectResponse("/d/login", status_code=303)
    return _plain(request, "login.html", step="code", email=cf["email"])


@router.post("/d/login/code")
def driver_code_check(request: Request, code: str = Form("")):
    cf = request.session.get("code_for")
    ip = accounts._ip(request)                                         # noqa: SLF001
    if not cf or time.time() - cf["t"] > CODE_MINUTES * 60:
        return RedirectResponse("/d/login", status_code=303)
    if auth.ip_blocked(ip):
        return _plain(request, "login.html", 429, step="code", email=cf["email"],
                      error="Too many tries from this network. Wait 15 minutes and try again.")
    u = check_code(cf["email"], code, ip)
    if not u:
        return _plain(request, "login.html", 400, step="code", email=cf["email"],
                      error="That code didn't work. Check the newest email, or ask for a new code.")
    return accounts.finish(request, auth.get_user(u["id"]), "email code")


# --------------------------------------------------------------------------- pages: the driver app

@router.get("/d")
@router.get("/d/")
def driver_home(request: Request):
    return RedirectResponse("/d/today" + (f"?{request.url.query}" if request.url.query else ""), status_code=303)


@router.get("/d/welcome", response_class=HTMLResponse)
def driver_welcome(request: Request):
    who = _who(request)
    if not who:
        return _no_driver(request)
    return _page(request, "welcome.html", who, tab="")


@router.get("/d/today", response_class=HTMLResponse)
def driver_today(request: Request):
    who = _who(request)
    if not who:
        return _no_driver(request)
    did = who[1]["id"]
    t = money.today()
    loads = my_loads(did, t - timedelta(days=28), t + timedelta(days=21))
    active = sorted([r for r in loads if r["status"] in ("booked", "loaded")],
                    key=lambda r: (r["status"] != "loaded", r["pu_day"] or date.max, r["id"]))
    cur = details(did, active[0]["id"]) if active else None
    return _page(request, "today.html", who, tab="today", reminders=bol_reminders(loads), cur=cur,
                 nxt=active[1] if len(active) > 1 else None, words=STATUS_WORDS)


@router.get("/d/loads", response_class=HTMLResponse)
def driver_loads(request: Request, week: str = "this"):
    who = _who(request)
    if not who:
        return _no_driver(request)
    off = {"last": -7, "this": 0, "next": 7}.get(week, 0)
    week = week if week in ("last", "next") else "this"
    ws = money.week_start(money.today()) + timedelta(days=off)
    rows = sorted(my_loads(who[1]["id"], ws, ws + timedelta(days=7)), key=lambda r: (r["pu_day"] or date.max, r["id"]),
                  reverse=True)
    return _page(request, "loads.html", who, tab="loads", rows=rows, week=week, ws=ws, we=ws + timedelta(days=6),
                 words=STATUS_WORDS)


@router.get("/d/loads/{load_id}", response_class=HTMLResponse)
def driver_load(request: Request, load_id: int):
    who = _who(request)
    if not who:
        return _no_driver(request)
    x = details(who[1]["id"], load_id)
    if not x:
        return _page(request, "missing.html", who, tab="loads")
    qp = request.query_params
    note = ("bol" if qp.get("sent") == "bol" else "doc" if qp.get("sent") == "doc" else "queued" if qp.get("queued") else None)
    return _page(request, "load.html", who, tab="loads", x=x, words=STATUS_WORDS, note=note)


@router.get("/d/loads/{load_id}/rc")
def driver_rc(request: Request, load_id: int):
    who = _who(request)
    if not who:
        return _no_driver(request)
    if not my_load(who[1]["id"], load_id):
        return _page(request, "missing.html", who, tab="loads")
    from . import newload
    mine = newload.ratecon(load_id)          # v5.1.1: a rate con attached in the app wins
    if mine:
        return newload.pdf_response(*mine)
    with db.conn() as c:
        f = c.execute(f"""SELECT drive_file_id, name FROM files f WHERE f.load_id = %s AND f.status = 'done'
                            AND f.drive_file_id IS NOT NULL AND NOT {loadstore.SUPERSEDED}
                          ORDER BY f.uploaded_at DESC NULLS LAST LIMIT 1""", (load_id,)).fetchone()
    if not f:
        return _page(request, "missing.html", who, tab="loads", what="rate con")
    try:
        from . import drive
        data = drive.download(f["drive_file_id"])
    except Exception:  # noqa: BLE001
        return _page(request, "missing.html", who, tab="loads", what="rate con", later=True)
    name = f["name"] if f["name"].lower().endswith(".pdf") else f["name"] + ".pdf"
    return Response(data, media_type="application/pdf",
                    headers={"Content-Disposition": f"inline; filename=\"{quote(name)}\"", "Cache-Control": "private, no-store"})


# --------------------------------------------------------------------------- v5.2 the scanner: BOLs and other documents

SCAN_JS = "/static/scan.js"
OPENCV_JS = "/static/vendor/opencv/opencv-4.12.0.js"
_REF = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
MAX_SCAN_PAGES = 30


def _drops(x: dict) -> list[dict]:
    return [s for s in x["stops"] if s["kind"] == "drop"]


@router.get("/d/loads/{load_id}/scan", response_class=HTMLResponse)
def driver_scan(request: Request, load_id: int, what: str = "bol", stop: str = ""):
    """The scanner page. what=bol (stop = a drop's id, 'all' = one BOL for every stop, '' = the first one missing)
    or what=doc (the driver picks the type, the stop and an amount first)."""
    from . import loaddocs
    who = _who(request)
    if not who:
        return _no_driver(request)
    x = details(who[1]["id"], load_id)
    if not x:
        return _page(request, "missing.html", who, tab="loads")
    back = f"/d/loads/{load_id}{_page_q(who)}"
    drops = _drops(x)
    ctx = {"x": x, "what": "doc" if what == "doc" else "bol", "back": back, "read_only": who[2],
           "cv_js": OPENCV_JS, "scan_js": SCAN_JS}
    if ctx["what"] == "bol":
        if not drops:
            return RedirectResponse(back, status_code=303)
        if stop == "all" and len(drops) > 1:
            target, text = "all", "One BOL for all stops"
        else:
            pick = next((d for d in drops if str(d["id"]) == stop), None) or \
                next((d for d in drops if d["bol"] not in ("ok", "review")), None) or drops[0]
            target, text = str(pick["id"]), f"{pick['label']} · {pick['name'] or pick['addr']}"
        ctx.update(target=target, target_text=text, post=f"/d/loads/{load_id}/bols")
    else:
        ctx.update(kinds=loaddocs.KINDS, with_amount=loaddocs.WITH_AMOUNT, stops=loaddocs.stop_choices(load_id),
                   post=f"/d/loads/{load_id}/docs")
    return _page(request, "scan.html", who, tab="loads", plain=True, **ctx)


def _page_q(who) -> str:
    return f"?driver={who[1]['id']}" if who[2] else ""


async def _pages(form) -> list[tuple[bytes, str, str]]:
    out = []
    for f in form.getlist("pages")[:MAX_SCAN_PAGES + 1]:
        if hasattr(f, "read"):
            data = await f.read(config.MAX_UPLOAD_MB * 1024 * 1024 + 1)
            if data:
                out.append((data, f.filename or "page.jpg", f.content_type or ""))
    return out


def _send_check(request: Request, load_id: int):
    """-> (user, driver, details) for a driver sending to his own load, or a JSON error response."""
    who = _who(request)
    if not who:
        return JSONResponse({"error": "Sign in again to send it."}, status_code=401)
    if who[2]:
        return JSONResponse({"error": "View as driver is read only."}, status_code=403)
    x = details(who[1]["id"], load_id)
    if not x:
        return JSONResponse({"error": "This load isn't in your app."}, status_code=404)
    return who[0], who[1], x


@router.post("/d/loads/{load_id}/bols")
async def driver_send_bol(request: Request, load_id: int):
    from . import bols
    form = await request.form()
    chk = _send_check(request, load_id)
    if isinstance(chk, Response):
        return chk
    u, d, x = chk
    ref = str(form.get("ref") or "")
    ref = ref if _REF.match(ref) else None
    stop = str(form.get("stop") or "")
    cam = re.sub(r"[^A-Za-z0-9+x_-]", "", str(form.get("cam") or ""))[:40] or None
    drops = _drops(x)
    if stop == "all" and len(drops) > 1:
        stop_id, all_stops = None, True
    else:
        pick = next((s for s in drops if str(s["id"]) == stop), None)
        if not pick and len(drops) != 1:
            return JSONResponse({"error": "Pick which stop the BOL is for."}, status_code=400)
        stop_id, all_stops = (pick or drops[0])["id"], False
    files = await _pages(form)
    if not files:
        return JSONResponse({"error": "No pages in it - scan the BOL again."}, status_code=400)
    if len(files) > MAX_SCAN_PAGES:
        return JSONResponse({"error": f"Up to {MAX_SCAN_PAGES} pages in one BOL."}, status_code=400)

    def _save():
        if ref:
            with db.conn() as c:
                same = c.execute("SELECT id FROM bols WHERE client_ref = %s", (ref,)).fetchone()
            if same:
                return same["id"], True
        bid = bols.create(load_id=load_id, stop_id=stop_id, driver_id=d["id"], source="app", status="review",
                          sender=d["name"], files=files, all_stops=all_stops)
        with db.conn() as c:
            c.execute("UPDATE bols SET user_id = %s, client_ref = %s, scan_info = %s WHERE id = %s", (u["id"], ref, cam, bid))
        return bid, False
    try:
        bid, dup = await run_in_threadpool(_save)
    except bols.BolError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    except Exception as e:  # noqa: BLE001  (two sends of the same ref at the same moment)
        if ref and "client_ref" in str(e):
            return JSONResponse({"ok": True, "dup": True})
        raise
    return JSONResponse({"ok": True, "id": bid, "dup": dup})


@router.post("/d/loads/{load_id}/docs")
async def driver_send_doc(request: Request, load_id: int):
    from . import loaddocs
    form = await request.form()
    chk = _send_check(request, load_id)
    if isinstance(chk, Response):
        return chk
    u, d, _x = chk
    ref = str(form.get("ref") or "")
    files = await _pages(form)
    stop = str(form.get("stop") or "")

    def _save():
        return loaddocs.create(load_id=load_id, kind=str(form.get("kind") or ""), stop_id=int(stop) if stop.isdigit() else None,
                               title=str(form.get("title") or ""), amount=str(form.get("amount") or ""), driver_id=d["id"],
                               user_id=u["id"], source="app", files=files, client_ref=ref if _REF.match(ref) else None)
    try:
        did = await run_in_threadpool(_save)
        cam = re.sub(r"[^A-Za-z0-9+x_-]", "", str(form.get("cam") or ""))[:40] or None
        if cam:
            with db.conn() as c:
                c.execute("UPDATE load_docs SET scan_info = %s WHERE id = %s AND scan_info IS NULL", (cam, did))
    except loaddocs.DocError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return JSONResponse({"ok": True, "id": did})


@router.get("/d/loads/{load_id}/docs/{doc_id}")
def driver_doc(request: Request, load_id: int, doc_id: int):
    from . import loaddocs
    who = _who(request)
    if not who:
        return _no_driver(request)
    d = loaddocs.get(doc_id)
    if not d or d["load_id"] != load_id or d["driver_id"] != who[1]["id"] or not my_load(who[1]["id"], load_id):
        return _page(request, "missing.html", who, tab="loads")
    return loaddocs.pdf_response(d)


@router.get("/d/settings", response_class=HTMLResponse)
def driver_settings(request: Request):
    who = _who(request)
    if not who:
        return _no_driver(request)
    u = driver_user(who[1]["id"]) if who[2] else who[0]
    from . import push
    return _page(request, "settings.html", who, tab="settings", pks=passkeys(u["id"]) if u else [],
                 push_prefs=push.prefs(who[1]["id"]), push_kinds=push.KINDS, push_on=bool(push.active_subs(who[1]["id"])),
                 push_company=push.settings()["kinds"])


# --------------------------------------------------------------------------- v5.3.0 notifications (push.py)

def _push_user(request: Request):
    """The signed-in driver for a push call (never the super admin viewing as a driver)."""
    u = _web().current_user(request)
    return u if u and u["role_key"] == "driver" and u.get("driver_id") else None


@router.get("/d/push/key")
def driver_push_key(request: Request):
    from . import push
    if not _web().current_user(request):
        return JSONResponse({"error": "Sign in again."}, status_code=401)
    return JSONResponse({"key": push.public_key()})


@router.post("/d/push/subscribe")
async def driver_push_subscribe(request: Request):
    from . import push
    u = _push_user(request)
    if not u:
        return JSONResponse({"error": "Only the driver can turn on notifications on his phone."}, status_code=403)
    try:
        data = await request.json()
        if not push._get("push:host"):                              # noqa: SLF001 - the address for the push claims
            push._put("push:host", request.url.hostname or "localhost")   # noqa: SLF001
        push.save_sub(u, data.get("sub") or {}, data.get("platform"))
    except (ValueError, TypeError, AttributeError):
        return JSONResponse({"error": "This phone's answer didn't look right - try again."}, status_code=400)
    return JSONResponse({"ok": True})


@router.post("/d/push/unsubscribe")
async def driver_push_unsubscribe(request: Request):
    from . import push
    u = _push_user(request)
    if u:
        try:
            push.drop_sub(u, (await request.json()).get("endpoint") or "")
        except (ValueError, TypeError, AttributeError):
            pass
    return JSONResponse({"ok": True})


@router.post("/d/push/state")
async def driver_push_state(request: Request):
    """The app says how it was opened (Home Screen / browser), the phone, and whether notifications are allowed."""
    from . import push
    u = _push_user(request)
    if not u:
        return JSONResponse({"ok": False})
    try:
        d = await request.json()
        push.report_state(u, str(d.get("mode") or ""), str(d.get("platform") or ""), str(d.get("perm") or ""))
    except (ValueError, TypeError, AttributeError):
        return JSONResponse({"ok": False}, status_code=400)
    return JSONResponse({"ok": True, "remind": bool(u.get("push_remind"))})


@router.post("/d/push/test")
def driver_push_test(request: Request):
    from . import push
    u = _push_user(request)
    if not u:
        return JSONResponse({"error": "Read only."}, status_code=403)
    if not push.active_subs(u["driver_id"]):
        return JSONResponse({"error": "Notifications aren't on on this phone yet."}, status_code=400)
    push.test(u["driver_id"])
    push.flush()
    return JSONResponse({"ok": True})


@router.post("/d/settings/push")
async def driver_push_prefs(request: Request):
    from . import push
    u = _push_user(request)
    if u:
        form = await request.form()
        push.set_prefs(u["driver_id"], {k: form.get(k) == "1" for k in push.KINDS})
        _web().flash(request, "Saved.")
    return RedirectResponse("/d/settings#push", status_code=303)


@router.post("/d/settings/passkeys/{pk_id}/delete")
def driver_delete_passkey(request: Request, pk_id: int):
    u = _web().current_user(request)
    if not u or u["role_key"] != "driver":
        return RedirectResponse("/d/settings", status_code=303)
    with db.conn() as c:
        c.execute("DELETE FROM user_passkeys WHERE id = %s AND user_id = %s", (pk_id, u["id"]))
    auth.log_event("passkey_removed", user_id=u["id"], by=u["id"])
    return RedirectResponse("/d/settings", status_code=303)


# --------------------------------------------------------------------------- office: App access card, Settings -> Driver app

def _back(request: Request, driver_id: int, msg: str, kind: str = "ok"):
    _web().flash(request, msg, kind)
    return RedirectResponse(f"/drivers/{driver_id}#app", status_code=303)


@router.post("/drivers/{driver_id}/app/invite")
def office_invite(request: Request, driver_id: int):
    ok, msg = send_invite(driver_id, request, auth.current_id())
    return _back(request, driver_id, msg, "ok" if ok else "error")


@router.post("/drivers/{driver_id}/app/off")
def office_off(request: Request, driver_id: int):
    set_access(driver_id, False, auth.current_id())
    return _back(request, driver_id, "App access turned off - he's signed out and his invite link stops working.")


@router.post("/drivers/{driver_id}/app/on")
def office_on(request: Request, driver_id: int):
    set_access(driver_id, True, auth.current_id())
    st = app_state(driver_id)
    return _back(request, driver_id, "App access on." + ("" if st["passkeys"] else " He has no Face ID yet - send him an invite."))


@router.post("/drivers/{driver_id}/app/passkeys/{pk_id}/delete")
def office_delete_passkey(request: Request, driver_id: int, pk_id: int):
    u = driver_user(driver_id)
    if u:
        with db.conn() as c:
            c.execute("DELETE FROM user_passkeys WHERE id = %s AND user_id = %s", (pk_id, u["id"]))
        auth.log_event("passkey_removed", user_id=u["id"], by=auth.current_id())
    return _back(request, driver_id, "Face ID removed for that phone.")


def _settings_page(request: Request, subj: str | None = None, body: str | None = None, error: str | None = None, **ctx):
    s0, b0 = invite_text()
    subj, body = (subj if subj is not None else s0), (body if body is not None else b0)
    vals = sample_vals(request)
    from . import push
    ctx.setdefault("push_rows", push.overview())
    ctx.setdefault("push_set", push.settings())
    return _web().render(request, "settings_driver_app.html", subj=subj, body=body, prev_subj=fill(subj, vals),
                         prev_body=fill(body, vals), fillins=FILLINS, days=session_days(), sees=sees_loads(), sees_opts=SEES,
                         gross=sees_gross(), error=error, mail_ready=mailer.enabled(), **ctx)


@router.get("/settings/driver-app", response_class=HTMLResponse)
def settings_driver_app(request: Request):
    return _settings_page(request)


@router.post("/settings/driver-app", response_class=HTMLResponse)
def settings_driver_app_save(request: Request, subject: str = Form(""), body: str = Form(""), days: int = Form(30),
                             sees: str = Form("sent"), gross: str = Form(""), action: str = Form("save")):
    if action == "default":
        _put("driver_invite_subject", None)
        _put("driver_invite_body", None)
        _web().flash(request, "The invite email is back to the default text.")
        return RedirectResponse("/settings/driver-app", status_code=303)
    subject, body = subject.strip(), body.replace("\r\n", "\n").strip()
    if action == "preview":
        return _settings_page(request, subject, body, previewing=True)
    err = None
    if not subject:
        err = "The subject can't be empty."
    elif "{invite_link}" not in body:
        err = "The message must have {invite_link} in it - that's his personal sign-in link."
    if err:
        return _settings_page(request, subject, body, error=err)
    _put("driver_invite_subject", None if subject == DEFAULT_SUBJECT else subject)
    _put("driver_invite_body", None if body == DEFAULT_BODY else body)
    _put("driver_session_days", str(max(7, min(90, days))))
    _put("driver_sees_loads", sees if sees in dict(SEES) else "sent")
    _put("driver_sees_gross", "1" if gross else "0")
    _CACHE["at"] = 0.0
    auth.log_event("settings_driver_app", by=auth.current_id(), detail=f"session {days} d, sees loads {sees}, gross {'on' if gross else 'off'}")
    _web().flash(request, "Saved - it applies to every driver.")
    return RedirectResponse("/settings/driver-app", status_code=303)


@router.post("/settings/driver-app/push")
async def settings_push_save(request: Request):
    from . import push
    f = await request.form()
    push.save_settings({k: f.get(f"k_{k}") == "1" for k in push.KINDS}, f.get("bol_hours"), f.get("quiet") == "1",
                       f.get("quiet_from") or "", f.get("quiet_to") or "")
    auth.log_event("settings_driver_app", by=auth.current_id(), detail="notifications")
    _web().flash(request, "Notification settings saved - they apply to every driver.")
    return RedirectResponse("/settings/driver-app#push", status_code=303)


@router.post("/settings/driver-app/push/test-all")
def settings_push_test_all(request: Request):
    from . import push
    n = 0
    for r in push.overview():
        if r["state"] == "on" and push.test(r["driver_id"]):
            n += 1
    push.flush()
    _web().flash(request, f"Test sent to {n} driver{'s' if n != 1 else ''}.")
    return RedirectResponse("/settings/driver-app#push", status_code=303)


@router.post("/settings/driver-app/push/{driver_id}/test")
def settings_push_test(request: Request, driver_id: int):
    from . import push
    if not push.active_subs(driver_id):
        _web().flash(request, "He has no phone with notifications on.", "error")
    else:
        push.test(driver_id)
        push.flush()
        _web().flash(request, "Test sent - it shows on his phone in a few seconds.")
    return RedirectResponse("/settings/driver-app#push", status_code=303)


@router.post("/settings/driver-app/push/{driver_id}/remind")
def settings_push_remind(request: Request, driver_id: int):
    from . import push
    push.remind(driver_id)
    _web().flash(request, "He'll see the 'turn on notifications' card (or the Home Screen steps) the next time he opens the app.")
    return RedirectResponse("/settings/driver-app#push", status_code=303)


@router.post("/settings/driver-app/test")
def settings_driver_app_test(request: Request, subject: str = Form(""), body: str = Form("")):
    me = _web().current_user(request)
    to = (me or {}).get("email")
    if not to:
        _web().flash(request, "Your account has no email to send the test to.", "error")
        return RedirectResponse("/settings/driver-app", status_code=303)
    vals = sample_vals(request)
    try:
        _mid, note = mailer.send(to, "[Test] " + fill(subject or invite_text()[0], vals), fill(body or invite_text()[1], vals))
        _web().flash(request, f"Test sent to {to}." + (f" ({note})" if note else ""))
    except mailer.MailError as e:
        _web().flash(request, f"The test couldn't be sent: {e}", "error")
    return RedirectResponse("/settings/driver-app", status_code=303)
