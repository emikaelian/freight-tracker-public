"""
v5.0 Sign-in pages (email + password, then the authenticator code), first-time setup (own password, email,
authenticator, recovery codes), Face ID (passkeys), My account, and Settings -> Users / Roles / Sign-in log.
"""
import base64
import json
import time

import segno
from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from . import auth, config, db

router = APIRouter()


def _web():
    from . import web          # web imports this module: look it up when a request comes in
    return web


def _ip(request: Request) -> str:
    return request.client.host if request.client else ""


def _agent(request: Request) -> str:
    return request.headers.get("user-agent", "")


def page(request: Request, step: str, status: int = 200, **ctx):
    """The sign-in pages (no menu)."""
    ctx.update(step=step, test_mode=config.TEST_MODE)
    return _web().templates.TemplateResponse(request, "login.html", ctx, status_code=status)


# --------------------------------------------------------------------------- the half-done sign-in

def _pre(request: Request) -> dict | None:
    """Password given, code not yet: {'uid', 'sv', 't', ...}. None if missing or older than 10 minutes."""
    p = request.session.get("pre")
    if not p or time.time() - p.get("t", 0) > auth.PRE_LOGIN_MAX:
        return None
    u = auth.get_user(p["uid"])
    if not u or not u["active"] or u["session_version"] != p.get("sv"):
        return None
    return p


def _pre_user(request: Request):
    p = _pre(request)
    return (p, auth.get_user(p["uid"])) if p else (None, None)


def _restart(request: Request, msg: str = "Please sign in again."):
    request.session.pop("pre", None)
    request.session["login_msg"] = msg
    return RedirectResponse("/login", status_code=303)


def _next_step(request: Request, u: dict, p: dict):
    if u["must_change_password"]:
        return RedirectResponse("/login/password", status_code=303)
    if not u["email"] or not u["full_name"]:
        return RedirectResponse("/login/email", status_code=303)
    if not u["totp_secret"]:
        return RedirectResponse("/login/setup", status_code=303)
    if p.get("code_ok") or auth.trusted(u["id"], request.cookies.get(auth.TRUST_COOKIE)):
        return finish(request, u, "trusted device" if not p.get("code_ok") else p.get("how", "code"), p.get("trust"))
    return RedirectResponse("/login/code", status_code=303)


def finish(request: Request, u: dict, how: str, trust: bool = False, to: str | None = None):
    """Signed in: a fresh session (nothing from before it is kept)."""
    auth.succeeded(u["id"])
    auth.log_event("ok", user_id=u["id"], email=u["email"], detail=how, ip=_ip(request), agent=_agent(request))
    driver = u.get("role_key") == "driver"
    nxt = "/d/today" if driver else ((request.session.get("pre") or {}).get("next") or "/today")
    request.session.clear()
    request.session.update(uid=u["id"], sv=u["session_version"], last=int(time.time()))
    r = RedirectResponse(to or nxt, status_code=303)
    if driver:          # v5.1: this phone signs in as a driver - next time straight to the driver sign-in
        from . import driverapp
        driverapp.mark_driver_phone(r)
    if trust:
        r.set_cookie(auth.TRUST_COOKIE, auth.trust_device(u["id"], _agent(request)), max_age=auth.TRUST_DAYS * 86400,
                     httponly=True, samesite="lax", secure=config.SECURE_COOKIES, path="/")
    return r


def _safe_next(n: str | None) -> str | None:
    return n if n and n.startswith("/") and not n.startswith(("//", "/login", "/logout", "/passkey")) else None


# --------------------------------------------------------------------------- step 1: email + password

@router.get("/login", response_class=HTMLResponse)
def login_form(request: Request, next: str | None = None):
    if request.session.get("uid") and _web().current_user(request):
        return RedirectResponse("/today", status_code=303)
    msg = request.session.pop("login_msg", None)
    if next and _safe_next(next):
        request.session["after_login"] = _safe_next(next)
    return page(request, "login", error=None, msg=msg)


@router.post("/login")
def login(request: Request, email: str = Form(""), password: str = Form("")):
    ip, agent = _ip(request), _agent(request)
    if auth.ip_blocked(ip):
        auth.log_event("too_many_tries", email=email, ip=ip, agent=agent)
        return page(request, "login", 429, email=email, error="Too many tries from this network. Wait 15 minutes and try again.")
    u = auth.find_login(email)
    if u and auth.is_locked(u):
        auth.log_event("locked", user_id=u["id"], email=email, ip=ip, agent=agent)
        return page(request, "login", 423, email=email,
                    error=f"Too many wrong tries - this account is locked for {auth.LOCK_MIN} minutes.")
    if u and u["active"] and u["must_change_password"] and not auth.check_password(u["password_hash"], password):
        password = auth.tidy_temp_password(password)       # v5.2.6: a pasted temporary password with spaces / capitals
    if not u or not u["active"] or not auth.check_password(u["password_hash"] if u else None, password):
        auth.ip_failed(ip)
        if u and u["active"]:
            locked = auth.failed(u["id"])
            auth.log_event("locked" if locked else "wrong_password", user_id=u["id"], email=email, ip=ip, agent=agent)
        else:
            auth.log_event("unknown_email" if not u else "disabled_user", user_id=u["id"] if u else None,
                           email=email, ip=ip, agent=agent)
        return page(request, "login", 401, email=email, error="Wrong email or password.")
    nxt = request.session.pop("after_login", None)
    request.session.pop("pre", None)
    request.session["pre"] = {"uid": u["id"], "sv": u["session_version"], "t": int(time.time()), "next": nxt}
    return _next_step(request, u, request.session["pre"])


# --------------------------------------------------------------------------- first sign-in: own password, email

@router.get("/login/password", response_class=HTMLResponse)
def new_password_form(request: Request):
    p, u = _pre_user(request)
    if not u:
        return _restart(request)
    return page(request, "password", user=u, error=None)


@router.post("/login/password")
def new_password(request: Request, password: str = Form(""), password2: str = Form(""), current: str = Form("")):
    p, u = _pre_user(request)
    if not u:
        return _restart(request)
    err = auth.password_problem(password, u["email"])
    if not err and password != password2:
        err = "The two passwords are not the same."
    if not err and auth.check_password(u["password_hash"], password):
        err = "Choose a new password - not the temporary one."
    if err:
        return page(request, "password", 400, user=u, error=err)
    auth.change_password(u["id"], password, by=u["id"])
    u = auth.get_user(u["id"])
    p.update(sv=u["session_version"], t=int(time.time()))
    request.session["pre"] = p
    return _next_step(request, u, p)


@router.get("/login/email", response_class=HTMLResponse)
def email_form(request: Request):
    p, u = _pre_user(request)
    if not u:
        return _restart(request)
    return page(request, "email", user=u, error=None)


@router.post("/login/email")
def set_email(request: Request, email: str = Form(""), full_name: str = Form("")):
    p, u = _pre_user(request)
    if not u:
        return _restart(request)
    try:
        em = auth.clean_email(email)
        if not full_name.strip():
            raise auth.UserError("Type your name.")
        with db.conn() as c:
            if c.execute("SELECT 1 FROM users WHERE lower(email) = %s AND id <> %s", (em, u["id"])).fetchone():
                raise auth.UserError("Someone already uses that email.")
            c.execute("UPDATE users SET email = %s, full_name = %s WHERE id = %s", (em, full_name.strip(), u["id"]))
    except auth.UserError as e:
        return page(request, "email", 400, user=u, error=str(e), email=email, full_name=full_name)
    auth.log_event("email_set", user_id=u["id"], email=em, by=u["id"])
    return _next_step(request, auth.get_user(u["id"]), p)


# --------------------------------------------------------------------------- authenticator setup

def _qr_svg(uri: str) -> str:
    """v5.2.6: an SVG that scales to its box (viewBox, no fixed size) - before, the page's 200 px box cut off the right and
    bottom of a bigger code (long email) and phones couldn't read it. Margin of 4 squares (the QR standard)."""
    return segno.make(uri, error="m").svg_inline(scale=5, border=4, dark="#111827", light="#ffffff", omitsize=True)


@router.get("/login/setup", response_class=HTMLResponse)
def setup_form(request: Request):
    p, u = _pre_user(request)
    if not u:
        return _restart(request)
    if u["totp_secret"] and not p.get("redo"):
        return _next_step(request, u, p)
    if not p.get("totp"):
        p["totp"] = auth.new_totp_secret()
        request.session["pre"] = p
    uri = auth.totp_uri(p["totp"], u["email"])
    return page(request, "setup", user=u, qr=_qr_svg(uri), key=" ".join(p["totp"][i:i + 4] for i in range(0, len(p["totp"]), 4)),
                uri=uri, error=None)


@router.post("/login/setup")
def setup_confirm(request: Request, code: str = Form(""), trust: str = Form("")):
    p, u = _pre_user(request)
    if not u or not p.get("totp"):
        return _restart(request)
    step = auth.totp_step(p["totp"], code)
    if step is None:
        auth.log_event("wrong_code", user_id=u["id"], email=u["email"], detail="setup", ip=_ip(request), agent=_agent(request))
        uri = auth.totp_uri(p["totp"], u["email"])
        return page(request, "setup", 400, user=u, qr=_qr_svg(uri), uri=uri,
                    key=" ".join(p["totp"][i:i + 4] for i in range(0, len(p["totp"]), 4)),
                    error="That code didn't match. Type the 6 digits the app shows now.")
    with db.conn() as c:
        c.execute("UPDATE users SET totp_secret = %s, totp_last_step = %s WHERE id = %s", (auth.seal(p["totp"]), step, u["id"]))
    auth.log_event("2fa_set_up", user_id=u["id"], email=u["email"], by=u["id"], ip=_ip(request))
    p.pop("totp", None)
    p.pop("redo", None)
    p.update(code_ok=True, how="new authenticator", trust=bool(trust), codes=auth.new_recovery_codes(u["id"]))
    request.session["pre"] = p
    return RedirectResponse("/login/recovery-codes", status_code=303)


@router.get("/login/recovery-codes", response_class=HTMLResponse)
def codes_page(request: Request):
    p, u = _pre_user(request)
    if not u or not p.get("codes"):
        return _restart(request)
    return page(request, "codes", user=u, codes=p["codes"], error=None)


@router.post("/login/recovery-codes")
def codes_saved(request: Request, saved: str = Form("")):
    p, u = _pre_user(request)
    if not u or not p.get("codes"):
        return _restart(request)
    if not saved:
        return page(request, "codes", 400, user=u, codes=p["codes"], error="Tick the box once the codes are saved.")
    p.pop("codes", None)
    request.session["pre"] = p
    return _next_step(request, auth.get_user(u["id"]), p)


# --------------------------------------------------------------------------- every sign-in: the code

@router.get("/login/code", response_class=HTMLResponse)
def code_form(request: Request, recovery: int = 0):
    p, u = _pre_user(request)
    if not u:
        return _restart(request)
    return page(request, "recovery" if recovery else "code", user=u, error=None)


@router.post("/login/code")
def code_check(request: Request, code: str = Form(""), recovery: str = Form(""), trust: str = Form("")):
    p, u = _pre_user(request)
    if not u or not u["totp_secret"]:
        return _restart(request)
    ip, agent = _ip(request), _agent(request)
    if auth.is_locked(u):
        return _restart(request, f"Too many wrong tries - this account is locked for {auth.LOCK_MIN} minutes.")
    if recovery:
        if auth.use_recovery_code(u["id"], recovery):
            auth.log_event("recovery_code_used", user_id=u["id"], email=u["email"], ip=ip, agent=agent,
                           detail=f"{auth.recovery_left(u['id'])} left")
            # lost phone: set the authenticator up again right away (on the new phone)
            p.update(redo=True, t=int(time.time()))
            p.pop("totp", None)
            request.session["pre"] = p
            return RedirectResponse("/login/setup", status_code=303)
        locked = auth.failed(u["id"])
        auth.log_event("locked" if locked else "wrong_code", user_id=u["id"], email=u["email"], detail="recovery code",
                       ip=ip, agent=agent)
        if locked:
            return _restart(request, f"Too many wrong tries - this account is locked for {auth.LOCK_MIN} minutes.")
        return page(request, "recovery", 400, user=u, error="That recovery code didn't work (each code works once).")
    secret = auth.unseal(u["totp_secret"])
    step = auth.totp_step(secret, code, after=u["totp_last_step"]) if secret else None
    if step is None:
        locked = auth.failed(u["id"])
        auth.log_event("locked" if locked else "wrong_code", user_id=u["id"], email=u["email"], ip=ip, agent=agent)
        if locked:
            return _restart(request, f"Too many wrong tries - this account is locked for {auth.LOCK_MIN} minutes.")
        return page(request, "code", 400, user=u, error="Wrong code. Type the 6 digits your authenticator app shows now.")
    with db.conn() as c:
        c.execute("UPDATE users SET totp_last_step = %s WHERE id = %s", (step, u["id"]))
    return finish(request, u, "password + code", bool(trust))


# --------------------------------------------------------------------------- sign out

@router.get("/logout")
def logout(request: Request):
    uid = request.session.get("uid")
    if uid:
        auth.log_event("logout", user_id=uid, ip=_ip(request))
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


# --------------------------------------------------------------------------- Face ID / Touch ID (passkeys)

def _b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _rp(request: Request) -> tuple[str, str]:
    """(rp id = the site's name, the exact origin). PASSKEY_DOMAIN in .env wins (e.g. app.example.com)."""
    host = (config.PASSKEY_DOMAIN or request.url.hostname or "localhost").strip()
    if config.PASSKEY_DOMAIN:
        origin = f"https://{host}"
    else:
        port = request.url.port
        origin = f"{request.url.scheme}://{host}" + (f":{port}" if port and port not in (80, 443) else "")
    return host, origin


@router.post("/passkey/register/options")
def passkey_register_options(request: Request):
    from webauthn import generate_registration_options, options_to_json
    from webauthn.helpers.structs import (AuthenticatorSelectionCriteria, PublicKeyCredentialDescriptor,
                                          ResidentKeyRequirement, UserVerificationRequirement)
    from webauthn.helpers import base64url_to_bytes
    u = _web().current_user(request)
    if not u:
        return JSONResponse({"error": "Sign in first."}, status_code=401)
    rp_id, _ = _rp(request)
    with db.conn() as c:
        have = [r["credential_id"] for r in c.execute("SELECT credential_id FROM user_passkeys WHERE user_id = %s", (u["id"],))]
    opts = generate_registration_options(
        rp_id=rp_id, rp_name="Freight Tracker", user_id=str(u["id"]).encode(),
        user_name=u["email"] or u["full_name"] or f"user-{u['id']}",          # v5.1: drivers have no email login
        user_display_name=u["full_name"] or u["email"],
        authenticator_selection=AuthenticatorSelectionCriteria(resident_key=ResidentKeyRequirement.REQUIRED,
                                                               user_verification=UserVerificationRequirement.REQUIRED),
        exclude_credentials=[PublicKeyCredentialDescriptor(id=base64url_to_bytes(x)) for x in have])
    request.session["pk_reg"] = {"ch": _b64u(opts.challenge), "t": int(time.time())}
    return Response(options_to_json(opts), media_type="application/json")


@router.post("/passkey/register/finish")
async def passkey_register_finish(request: Request):
    from webauthn import verify_registration_response
    from webauthn.helpers import base64url_to_bytes
    u = _web().current_user(request)
    st = request.session.pop("pk_reg", None)
    if not u or not st or time.time() - st["t"] > 300:
        return JSONResponse({"error": "That took too long - try again."}, status_code=400)
    body = await request.json()
    rp_id, origin = _rp(request)
    try:
        v = verify_registration_response(credential=body, expected_challenge=base64url_to_bytes(st["ch"]),
                                         expected_rp_id=rp_id, expected_origin=origin, require_user_verification=True)
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": f"Face ID couldn't be added ({str(e)[:120]})."}, status_code=400)
    with db.conn() as c:
        c.execute("""INSERT INTO user_passkeys (user_id, credential_id, public_key, sign_count, device)
                     VALUES (%s, %s, %s, %s, %s) ON CONFLICT (credential_id) DO NOTHING""",
                  (u["id"], _b64u(v.credential_id), v.credential_public_key, v.sign_count, auth.device_name(_agent(request))))
    auth.log_event("passkey_added", user_id=u["id"], email=u["email"], by=u["id"], ip=_ip(request), agent=_agent(request))
    return JSONResponse({"ok": True})


@router.post("/passkey/login/options")
def passkey_login_options(request: Request):
    from webauthn import generate_authentication_options, options_to_json
    from webauthn.helpers.structs import UserVerificationRequirement
    rp_id, _ = _rp(request)
    opts = generate_authentication_options(rp_id=rp_id, user_verification=UserVerificationRequirement.REQUIRED)
    request.session["pk_auth"] = {"ch": _b64u(opts.challenge), "t": int(time.time())}
    return Response(options_to_json(opts), media_type="application/json")


@router.post("/passkey/login/finish")
async def passkey_login_finish(request: Request):
    from webauthn import verify_authentication_response
    from webauthn.helpers import base64url_to_bytes
    st = request.session.pop("pk_auth", None)
    ip, agent = _ip(request), _agent(request)
    if not st or time.time() - st["t"] > 300:
        return JSONResponse({"error": "That took too long - try again."}, status_code=400)
    if auth.ip_blocked(ip):
        return JSONResponse({"error": "Too many tries from this network. Wait 15 minutes."}, status_code=429)
    body = await request.json()
    cred_id = str(body.get("id") or "")
    with db.conn() as c:
        pk = c.execute("SELECT * FROM user_passkeys WHERE credential_id = %s", (cred_id,)).fetchone()
    u = auth.get_user(pk["user_id"]) if pk else None
    driver_ok = bool(u and u["role_key"] == "driver" and u["driver_id"] and u["driver_active"] and not u["app_off_at"])
    if not pk or not u or not u["active"] or not (u["totp_secret"] or driver_ok) or auth.is_locked(u):
        auth.ip_failed(ip)
        auth.log_event("passkey_refused", user_id=u["id"] if u else None, ip=ip, agent=agent)
        return JSONResponse({"error": "This Face ID isn't set up for Freight Tracker. Sign in with your email."}, status_code=400)
    rp_id, origin = _rp(request)
    try:
        v = verify_authentication_response(credential=body, expected_challenge=base64url_to_bytes(st["ch"]),
                                           expected_rp_id=rp_id, expected_origin=origin,
                                           credential_public_key=bytes(pk["public_key"]),
                                           credential_current_sign_count=pk["sign_count"], require_user_verification=True)
    except Exception:  # noqa: BLE001
        auth.ip_failed(ip)
        auth.log_event("passkey_refused", user_id=u["id"], ip=ip, agent=agent)
        return JSONResponse({"error": "Face ID didn't work. Try again or sign in with your email."}, status_code=400)
    with db.conn() as c:
        c.execute("UPDATE user_passkeys SET sign_count = %s, last_used_at = now() WHERE id = %s", (v.new_sign_count, pk["id"]))
    r = finish(request, u, "Face ID")          # the new session goes out with this answer (session cookie)
    out = JSONResponse({"ok": True, "next": r.headers["location"]})
    for k, v in r.raw_headers:                 # v5.1: and the "driver phone" cookie finish() may have set
        if k.lower() == b"set-cookie":
            out.raw_headers.append((k, v))
    return out


# --------------------------------------------------------------------------- My account

def _account(request: Request, **ctx):
    u = _web().current_user(request)
    with db.conn() as c:
        devices = c.execute("""SELECT id, device, created_at, last_used_at, expires_at FROM user_trusted_devices
                               WHERE user_id = %s AND expires_at > now() ORDER BY created_at DESC""", (u["id"],)).fetchall()
        passkeys = c.execute("""SELECT id, device, created_at, last_used_at FROM user_passkeys
                                WHERE user_id = %s ORDER BY created_at DESC""", (u["id"],)).fetchall()
    return _web().render(request, "account.html", user=u, devices=devices, passkeys=passkeys,
                         codes_left=auth.recovery_left(u["id"]), **ctx)


@router.get("/account", response_class=HTMLResponse)
def account(request: Request):
    return _account(request)


@router.post("/account/password")
def account_password(request: Request, current: str = Form(""), password: str = Form(""), password2: str = Form("")):
    u = _web().current_user(request)
    err = None if auth.check_password(u["password_hash"], current) else "Your current password is not right."
    err = err or auth.password_problem(password, u["email"])
    if not err and password != password2:
        err = "The two new passwords are not the same."
    if err:
        _web().flash(request, err, "error")
        return RedirectResponse("/account", status_code=303)
    auth.change_password(u["id"], password, by=u["id"])
    request.session["sv"] = auth.get_user(u["id"])["session_version"]     # stay signed in here, out everywhere else
    _web().flash(request, "Password changed. You were signed out on your other devices.")
    return RedirectResponse("/account", status_code=303)


@router.post("/account/recovery-codes", response_class=HTMLResponse)
def account_codes(request: Request):
    u = _web().current_user(request)
    codes = auth.new_recovery_codes(u["id"])
    auth.log_event("recovery_codes_new", user_id=u["id"], by=u["id"])
    return _account(request, new_codes=codes)


@router.post("/account/devices/{device_id}/forget")
def account_forget_device(request: Request, device_id: int):
    u = _web().current_user(request)
    auth.forget_device(device_id, u["id"])
    _web().flash(request, "That device will ask for the code again.")
    return RedirectResponse("/account", status_code=303)


@router.post("/account/passkeys/{pk_id}/delete")
def account_delete_passkey(request: Request, pk_id: int):
    u = _web().current_user(request)
    with db.conn() as c:
        c.execute("DELETE FROM user_passkeys WHERE id = %s AND user_id = %s", (pk_id, u["id"]))
    auth.log_event("passkey_removed", user_id=u["id"], by=u["id"])
    _web().flash(request, "Face ID removed for that device.")
    return RedirectResponse("/account", status_code=303)


@router.post("/account/sign-out-everywhere")
def account_sign_out_everywhere(request: Request):
    u = _web().current_user(request)
    auth.sign_out_everywhere(u["id"], by=u["id"])
    request.session.clear()
    request.session["login_msg"] = "You were signed out on all your devices."
    return RedirectResponse("/login", status_code=303)


# --------------------------------------------------------------------------- Settings -> Users (super admin)

@router.get("/settings/users", response_class=HTMLResponse)
def users_page(request: Request, open: int = 0):
    from datetime import datetime, timezone
    return _web().render(request, "settings_users.html", users=auth.users(), roles=auth.roles(), open_id=open,
                         now_utc=datetime.now(timezone.utc), new_pw=request.session.pop("new_pw", None))


def _show_temp_pw(request: Request, uid: int, pw: str, added: bool) -> None:
    """v5.2.6: the temporary password goes in its own box with a Copy button (shown once), not inside a sentence."""
    u = auth.get_user(uid) or {}
    request.session["new_pw"] = {"uid": uid, "pw": pw, "added": added, "name": u.get("full_name") or u.get("email") or "",
                                 "email": u.get("email") or ""}


def _users_back(request: Request, msg: str | None = None, kind: str = "ok", open_id: int | None = None):
    if msg:
        _web().flash(request, msg, kind)
    return RedirectResponse("/settings/users" + (f"?open={open_id}#u{open_id}" if open_id else ""), status_code=303)


@router.post("/settings/users/add")
def users_add(request: Request, full_name: str = Form(""), email: str = Form(""), role_id: int = Form(0)):
    me = _web().current_user(request)
    try:
        uid, pw = auth.create_user(full_name, email, role_id, by=me["id"])
    except auth.UserError as e:
        return _users_back(request, str(e), "error")
    _show_temp_pw(request, uid, pw, True)
    return _users_back(request, f"{full_name.strip()} added.", "ok", uid)


@router.post("/settings/users/{uid}/edit")
def users_edit(request: Request, uid: int, full_name: str = Form(""), email: str = Form(""), role_id: int = Form(0)):
    me = _web().current_user(request)
    try:
        auth.update_user(uid, full_name, email, role_id, by=me["id"])
    except auth.UserError as e:
        return _users_back(request, str(e), "error", uid)
    return _users_back(request, "Saved.", "ok", uid)


@router.post("/settings/users/{uid}/active")
def users_active(request: Request, uid: int, on: int = Form(0)):
    me = _web().current_user(request)
    if uid == me["id"] and not on:
        return _users_back(request, "You can't turn off your own account.", "error", uid)
    try:
        auth.set_active(uid, bool(on), by=me["id"])
    except auth.UserError as e:
        return _users_back(request, str(e), "error", uid)
    return _users_back(request, "Turned on - they can sign in again." if on else "Turned off - signed out everywhere.", "ok", uid)


@router.post("/settings/users/{uid}/reset-password")
def users_reset_password(request: Request, uid: int):
    me = _web().current_user(request)
    pw = auth.reset_password(uid, by=me["id"])
    if uid == me["id"]:
        request.session["sv"] = auth.get_user(uid)["session_version"]
    _show_temp_pw(request, uid, pw, False)
    return _users_back(request, None, "ok", uid)


@router.post("/settings/users/{uid}/reset-2fa")
def users_reset_2fa(request: Request, uid: int):
    me = _web().current_user(request)
    auth.reset_2fa(uid, by=me["id"])
    if uid == me["id"]:
        request.session.clear()
        request.session["login_msg"] = "Your authenticator was reset - sign in and set it up again."
        return RedirectResponse("/login", status_code=303)
    return _users_back(request, "2FA reset. They set up the authenticator again at the next sign-in.", "ok", uid)


@router.post("/settings/users/{uid}/sign-out")
def users_sign_out(request: Request, uid: int):
    me = _web().current_user(request)
    auth.sign_out_everywhere(uid, by=me["id"])
    if uid == me["id"]:
        request.session.clear()
        return RedirectResponse("/login", status_code=303)
    return _users_back(request, "Signed out everywhere.", "ok", uid)


@router.post("/settings/users/{uid}/devices/{device_id}/forget")
def users_forget_device(request: Request, uid: int, device_id: int):
    auth.forget_device(device_id, uid)
    return _users_back(request, "That device will ask for the code again.", "ok", uid)


@router.post("/settings/users/{uid}/passkeys/{pk_id}/delete")
def users_delete_passkey(request: Request, uid: int, pk_id: int):
    me = _web().current_user(request)
    with db.conn() as c:
        c.execute("DELETE FROM user_passkeys WHERE id = %s AND user_id = %s", (pk_id, uid))
    auth.log_event("passkey_removed", user_id=uid, by=me["id"])
    return _users_back(request, "Face ID removed for that device.", "ok", uid)


# --------------------------------------------------------------------------- Settings -> Roles (super admin)

@router.get("/settings/roles", response_class=HTMLResponse)
def roles_page(request: Request):
    return _web().render(request, "settings_roles.html", roles=auth.roles(), areas=auth.AREAS)


@router.post("/settings/roles/save")
async def roles_save(request: Request):
    me = _web().current_user(request)
    form = await request.form()
    try:
        for r in auth.roles():
            if r["locked"]:
                continue
            levels = {a: form.get(f"p_{r['id']}_{a}") for a in auth.AREA_KEYS}
            if any(levels.values()):
                auth.set_permissions(r["id"], levels, by=me["id"])
    except auth.UserError as e:
        _web().flash(request, str(e), "error")
        return RedirectResponse("/settings/roles", status_code=303)
    _web().flash(request, "Saved. Everyone with these roles sees the change on their next click.")
    return RedirectResponse("/settings/roles", status_code=303)


@router.post("/settings/roles/add")
def roles_add(request: Request, name: str = Form(""), copy_from: int = Form(0)):
    me = _web().current_user(request)
    try:
        auth.add_role(name, copy_from or None, by=me["id"])
    except auth.UserError as e:
        _web().flash(request, str(e), "error")
        return RedirectResponse("/settings/roles", status_code=303)
    _web().flash(request, f"Role {name.strip()} added - set what it can do below.")
    return RedirectResponse("/settings/roles", status_code=303)


@router.post("/settings/roles/{role_id}/rename")
def roles_rename(request: Request, role_id: int, name: str = Form("")):
    me = _web().current_user(request)
    try:
        auth.rename_role(role_id, name, by=me["id"])
    except auth.UserError as e:
        _web().flash(request, str(e), "error")
        return RedirectResponse("/settings/roles", status_code=303)
    _web().flash(request, "Renamed.")
    return RedirectResponse("/settings/roles", status_code=303)


@router.post("/settings/roles/{role_id}/delete")
def roles_delete(request: Request, role_id: int):
    me = _web().current_user(request)
    try:
        auth.delete_role(role_id, by=me["id"])
    except auth.UserError as e:
        _web().flash(request, str(e), "error")
        return RedirectResponse("/settings/roles", status_code=303)
    _web().flash(request, "Role deleted.")
    return RedirectResponse("/settings/roles", status_code=303)


# --------------------------------------------------------------------------- Settings -> Sign-in log (super admin)

EVENT_WORDS = {
    "ok": "Signed in", "wrong_password": "Wrong password", "wrong_code": "Wrong code", "locked": "Locked (too many tries)",
    "unknown_email": "Unknown email", "disabled_user": "Turned-off user tried", "too_many_tries": "Too many tries (network)",
    "recovery_code_used": "Used a recovery code", "logout": "Signed out", "2fa_set_up": "Set up the authenticator",
    "2fa_reset": "2FA reset", "password_changed": "Changed password", "password_reset": "Password reset",
    "user_added": "User added", "user_changed": "User changed", "role_changed": "Role changed", "enabled": "Turned on",
    "disabled": "Turned off", "signed_out_everywhere": "Signed out everywhere", "permissions_changed": "Permissions changed",
    "role_added": "Role added", "role_renamed": "Role renamed", "role_deleted": "Role deleted", "email_set": "Email set",
    "passkey_added": "Face ID added", "passkey_removed": "Face ID removed", "passkey_refused": "Face ID refused",
    "recovery_codes_new": "New recovery codes", "created": "First super admin created",
    # v5.1 driver app
    "invite_sent": "Driver invite sent", "invite_used": "Driver set up Face ID (invite)", "code_sent": "Driver sign-in code sent",
    "code_refused": "Driver code not sent", "app_off": "Driver app turned off", "app_on": "Driver app turned on",
    "settings_driver_app": "Driver app settings changed", "unlocked": "Unlocked (server command)",
}


@router.get("/settings/log", response_class=HTMLResponse)
def log_page(request: Request, user: int = 0, show: str = ""):
    return _web().render(request, "settings_log.html", events=auth.events(user or None, show or None),
                         users=auth.users(), user_f=user, show=show, words=EVENT_WORDS)
