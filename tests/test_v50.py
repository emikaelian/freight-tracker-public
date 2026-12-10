"""
v5.0 tests: personal logins with email + password + authenticator code, first-time setup, recovery codes, trusted
devices, lockout, roles and permissions (Settings -> Roles), Settings -> Users, sign out everywhere, 48 hours without
use, requests from other sites, every route has an area, installable web app, who did what, emergency commands.

    DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/t_v50 python -m tests.test_v50
"""
import base64
import io
import json
import os
import re
import sys
import time
from contextlib import redirect_stdout

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ.setdefault("ADMIN_USER", "admin")

import pyotp  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from itsdangerous import TimestampSigner  # noqa: E402

import html as _html  # noqa: E402
import httpx  # noqa: E402

from app import auth, config, db  # noqa: E402

_text = httpx.Response.text
httpx.Response.text = property(lambda self: _html.unescape(_text.fget(self)))   # read pages as a person would (can't, not can&#39;t)
from app.web import app  # noqa: E402

FAILS = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


def fresh_db():
    db.init_schema()
    with db.conn() as c:
        c.execute("TRUNCATE login_events, user_passkeys, user_trusted_devices, user_recovery_codes, users, role_permissions, roles "
                  "RESTART IDENTITY CASCADE")
        c.execute("TRUNCATE loads, drivers RESTART IDENTITY CASCADE")
    auth._READY["done"] = False      # noqa: SLF001
    auth._IP_TRIES.clear()           # noqa: SLF001
    auth.forget_roles()


def key_from(html: str) -> str:
    m = re.search(r'<code class="key">([A-Z2-7 ]+)</code>', html)
    return m.group(1).replace(" ", "") if m else ""


def codes_from(html: str) -> list[str]:
    return re.findall(r"<li><code>([a-z0-9]{5}-[a-z0-9]{5})</code></li>", html)


def unlock(email):
    with db.conn() as c:
        c.execute("UPDATE users SET totp_last_step = NULL, failed_logins = 0, locked_until = NULL WHERE lower(email) = %s", (email,))
    auth._IP_TRIES.clear()           # noqa: SLF001


def sign_in(cl, email, pw, secret):
    unlock(email)
    r = cl.post("/login", data={"email": email, "password": pw})
    if r.url.path == "/login/code":
        r = cl.post("/login/code", data={"code": pyotp.TOTP(secret).now()})
    return r


# ====================================================================== first start: the old admin becomes super admin
fresh_db()
with TestClient(app) as cl:
    with db.conn() as c:
        users = c.execute("SELECT u.*, r.key FROM users u JOIN roles r ON r.id = u.role_id").fetchall()
        roles = {r["key"]: r["id"] for r in c.execute("SELECT * FROM roles")}
    check(len(users) == 1 and users[0]["key"] == "super_admin" and users[0]["email"] is None
          and users[0]["legacy_username"] == "admin", "first start: the old admin login becomes the super admin (no email yet)")
    check({"super_admin", "admin", "dispatcher"} <= set(roles), "built-in roles: super admin, admin, dispatcher")
    check(auth.role_perms(roles["dispatcher"]).get("settlements") == "none"
          and auth.role_perms(roles["dispatcher"]).get("loads") == "edit"
          and auth.role_perms(roles["admin"]).get("settlements") == "edit", "starting permissions per role")

    r = cl.get("/today", follow_redirects=False)
    check(r.status_code == 303 and r.headers["location"].startswith("/login"), "pages need sign-in")
    r = cl.get("/fleet/drivers", follow_redirects=False)
    check("next=" in r.headers["location"], "the sign-in page remembers where you were going")
    check(cl.post("/login", data={"email": "admin", "password": "wrong"}).status_code == 401, "wrong password refused")
    check(cl.post("/login", data={"email": "nobody@example.com", "password": "pw"}).status_code == 401
          and "Wrong email or password" in cl.post("/login", data={"email": "nobody@x.com", "password": "pw"}).text,
          "unknown email gets the same answer as a wrong password")

    # first sign-in: old username + password -> name and email -> authenticator -> recovery codes
    r = cl.post("/login", data={"email": "admin", "password": "pw"})
    check(r.url.path == "/login/email", "first sign-in asks for name and email")
    check(cl.get("/today", follow_redirects=False).status_code == 303, "not in the app before 2FA is set up")
    r = cl.post("/login/email", data={"email": "not-an-email", "full_name": "Sergiy"})
    check(r.status_code == 400, "a wrong email is refused")
    r = cl.post("/login/email", data={"email": "Owner@Example.com", "full_name": "Sergiy"})
    check(r.url.path == "/login/setup" and "<svg" in r.text and "Passwords" in r.text, "then the authenticator page with a QR code")
    secret = key_from(r.text)
    check(len(secret) == 32, "the key is shown for typing in")
    r = cl.post("/login/setup", data={"code": "000000"})
    check(r.status_code == 400 and "didn't match" in r.text, "a wrong code doesn't turn 2FA on")
    r = cl.post("/login/setup", data={"code": pyotp.TOTP(secret).now()})
    codes = codes_from(r.text)
    check(r.url.path == "/login/recovery-codes" and len(codes) == 10, "10 recovery codes shown once")
    check(cl.post("/login/recovery-codes", data={}).status_code == 400, "must tick 'I saved these codes'")
    r = cl.post("/login/recovery-codes", data={"saved": "1"})
    check(r.status_code == 200 and r.url.path == "/today" and "Sergiy" in r.text, "signed in after setup; name in the menu")
    with db.conn() as c:
        me = c.execute("SELECT * FROM users WHERE id = 1").fetchone()
    check(me["email"] == "owner@example.com" and me["totp_secret"].startswith(("a:", "s:"))
          and secret not in me["totp_secret"], "email saved in lower case; the 2FA key is stored encrypted")
    check(me["password_hash"].startswith("$argon2"), "password stored as an Argon2 hash")
    check("Users" in cl.get("/settings").text and cl.get("/settings/users").status_code == 200, "super admin sees Settings → Users")

    # sign out, sign in again: email + password + code; old username no longer works
    cl.get("/logout")
    check(cl.get("/today", follow_redirects=False).status_code == 303, "signed out")
    check(cl.post("/login", data={"email": "admin", "password": "pw"}).status_code == 401, "the old username stops working once the email is set")
    r = cl.post("/login", data={"email": "OWNER@example.com", "password": "pw"})
    check(r.url.path == "/login/code", "every sign-in asks for the code")
    check(cl.post("/login/code", data={"code": "123456"}).status_code == 400, "wrong code refused")
    unlock("owner@example.com")           # the setup a moment ago used this 30-second code already
    code = pyotp.TOTP(secret).now()
    r = cl.post("/login/code", data={"code": code, "trust": "1"})
    check(r.url.path == "/today" and cl.cookies.get(auth.TRUST_COOKIE), "right code signs in; 'trust this device' sets a cookie")
    cl.get("/logout")
    with db.conn() as c:
        c.execute("UPDATE users SET totp_last_step = NULL WHERE id = 1")
    r = cl.post("/login", data={"email": "owner@example.com", "password": "pw"})
    check(r.url.path == "/today", "a trusted device skips the code (password still asked)")
    cl.get("/logout")
    trust = cl.cookies.get(auth.TRUST_COOKIE)
    cl.cookies.delete(auth.TRUST_COOKIE)
    r = cl.post("/login", data={"email": "owner@example.com", "password": "pw"})
    check(r.url.path == "/login/code", "another device asks for the code")
    with db.conn() as c:
        c.execute("UPDATE users SET totp_last_step = %s WHERE id = 1", (int(time.time()) // 30 + 1,))
    check(cl.post("/login/code", data={"code": pyotp.TOTP(secret).now()}).status_code == 400, "a code works only once")

    # recovery code: works once, then the authenticator is set up again
    unlock("owner@example.com")
    r = cl.post("/login", data={"email": "owner@example.com", "password": "pw"})
    r = cl.post("/login/code", data={"recovery": codes[0].upper()})
    check(r.url.path == "/login/setup", "a recovery code lets you in and asks to set up the authenticator again")
    secret = key_from(r.text)
    r = cl.post("/login/setup", data={"code": pyotp.TOTP(secret).now()})
    codes2 = codes_from(r.text)
    r = cl.post("/login/recovery-codes", data={"saved": "1"})
    check(r.url.path == "/today" and codes2 and codes2 != codes, "new authenticator + new recovery codes")
    cl.get("/logout")
    unlock("owner@example.com")
    cl.post("/login", data={"email": "owner@example.com", "password": "pw"})
    check(cl.post("/login/code", data={"recovery": codes[1]}).status_code == 400, "old recovery codes stop working")

    # lockout after 5 wrong tries
    cl.get("/logout")
    unlock("owner@example.com")
    for _ in range(4):
        cl.post("/login", data={"email": "owner@example.com", "password": "nope"})
    r = cl.post("/login", data={"email": "owner@example.com", "password": "nope"})
    r = cl.post("/login", data={"email": "owner@example.com", "password": "pw"})
    check(r.status_code == 423 and "locked" in r.text, "5 wrong tries lock the account for 15 minutes")
    with db.conn() as c:
        ev = [e["event"] for e in c.execute("SELECT event FROM login_events ORDER BY id")]
    check("wrong_password" in ev and "locked" in ev and "ok" in ev and "recovery_code_used" in ev, "sign-in log records it all")
    auth._IP_TRIES.clear()           # noqa: SLF001
    for _ in range(auth.IP_MAX):
        auth.ip_failed("testclient")
    r = cl.post("/login", data={"email": "x@example.com", "password": "pw"})
    check(r.status_code == 429, "too many wrong tries from one network are stopped")
    unlock("owner@example.com")

    # ------------------------------------------------------------------ Settings -> Users
    OWNER_SECRET = secret
    r = sign_in(cl, "owner@example.com", "pw", OWNER_SECRET)
    check(r.url.path == "/today", "super admin signs in again")
    r = cl.post("/settings/users/add", data={"full_name": "Dana Dispatch", "email": "dana@example.com",
                                            "role_id": roles["dispatcher"]})
    m = re.search(r'id="temp-pw"[^>]*value="([a-z0-9-]{19})"', r.text)   # v5.2.6: own box with Copy
    check(r.url.path == "/settings/users" and m, "super admin adds a dispatcher; the temporary password is shown once")
    temp = m.group(1) if m else ""
    check(cl.post("/settings/users/add", data={"full_name": "X", "email": "DANA@example.com",
                                              "role_id": roles["admin"]}).text.count("already uses") == 1, "same email twice refused")
    r = cl.post("/settings/users/1/edit", data={"full_name": "Sergiy", "email": "owner@example.com", "role_id": roles["admin"]})
    check("always be one super admin" in r.text, "the last super admin can't be demoted")
    r = cl.post("/settings/users/1/active", data={"on": "0"})
    check("can't turn off your own" in r.text, "you can't turn off yourself")

    with TestClient(app) as d:          # Dana's phone
        r = d.post("/login", data={"email": "dana@example.com", "password": temp})
        check(r.url.path == "/login/password", "new user must choose her own password first")
        check(d.post("/login/password", data={"password": "short", "password2": "short"}).status_code == 400, "short password refused")
        check(d.post("/login/password", data={"password": "password1234", "password2": "password1234"}).status_code == 400,
              "an easy password refused")
        check(d.post("/login/password", data={"password": temp, "password2": temp}).status_code == 400
              or len(temp) < 12, "the temporary password can't be kept")
        r = d.post("/login/password", data={"password": "three trucks to omaha", "password2": "three trucks to omaha"})
        check(r.url.path == "/login/setup", "then the authenticator")
        dsec = key_from(r.text)
        r = d.post("/login/setup", data={"code": pyotp.TOTP(dsec).now()})
        r = d.post("/login/recovery-codes", data={"saved": "1"})
        check(r.url.path == "/today", "dispatcher signed in")
        nav = r.text
        check("Settlements" not in nav and "Factoring" not in nav and ">Settings<" not in nav and "Today" in nav and "BOLs" in nav,
              "dispatcher's menu hides money and settings")
        r = d.get("/settlements")
        check(r.status_code == 200 and "don't have access" in r.text, "dispatcher can't open settlements")
        check("don't have access" in d.get("/settings").text and "don't have access" in d.get("/settings/users").text
              and "don't have access" in d.get("/settings/roles").text, "dispatcher can't open settings, users, roles")
        check("don't have access" not in d.get("/fleet/drivers").text, "dispatcher can look at drivers (view)")
        r = d.post("/drivers", data={"name": "Nope", "folder": "x"}, follow_redirects=False)
        check(r.status_code == 200 and "don't have access" in r.text, "…but can't change them")
        r = d.post("/settlements/2026-01-05/1/paid", follow_redirects=False, headers={"HX-Request": "true"})
        check(r.status_code == 403, "a refused button on a live page answers 403 with a message")
        check(d.get("/account").status_code == 200 and "dana@example.com" in d.get("/account").text, "everyone has My account")

        # super admin opens settlements to dispatchers as View
        form = {f"p_{roles['dispatcher']}_{a}": lv for a, lv in auth.role_perms(roles["dispatcher"]).items()}
        form[f"p_{roles['dispatcher']}_settlements"] = "view"
        cl.post("/settings/roles/save", data=form)
        check("don't have access" not in d.get("/settlements").text, "permission changed in Settings → Roles works on the next click")
        r = d.post("/settlements/2026-01-05/1/paid", follow_redirects=False, headers={"HX-Request": "true"})
        check(r.status_code == 403, "View can look but not change")
        r = cl.post("/settings/roles/save", data={f"p_{roles['super_admin']}_settlements": "none"})
        check(auth.role_perms(roles["super_admin"]).get("settlements") == "edit", "the super admin's rights can't be lowered")

        # new role
        cl.post("/settings/roles/add", data={"name": "Accounting", "copy_from": roles["admin"]})
        with db.conn() as c:
            acc = c.execute("SELECT id FROM roles WHERE name = 'Accounting'").fetchone()
        check(acc and auth.role_perms(acc["id"]).get("settlements") == "edit", "a new role copied from Admin")
        check("Accounting" in cl.get("/settings/roles").text, "it shows on the Roles page")

        # turned off -> out at once; sign out everywhere; reset 2FA
        with db.conn() as c:
            did = c.execute("SELECT id FROM users WHERE email = 'dana@example.com'").fetchone()["id"]
        cl.post(f"/settings/users/{did}/active", data={"on": "0"})
        check(d.get("/today", follow_redirects=False).status_code == 303, "turned-off user is out on the next click")
        check(d.post("/login", data={"email": "dana@example.com", "password": "three trucks to omaha"}).status_code == 401,
              "and can't sign in")
        cl.post(f"/settings/users/{did}/active", data={"on": "1"})
        check(cl.post("/settings/roles/" + str(roles["dispatcher"]) + "/delete").text.count("Built-in roles") == 1,
              "built-in roles can't be deleted")
        r = sign_in(d, "dana@example.com", "three trucks to omaha", dsec)
        check(r.url.path == "/today", "turned on again")
        cl.post(f"/settings/users/{did}/sign-out")
        check(d.get("/today", follow_redirects=False).status_code == 303, "sign out everywhere ends her sessions")
        cl.post(f"/settings/users/{did}/reset-2fa")
        unlock("dana@example.com")
        r = d.post("/login", data={"email": "dana@example.com", "password": "three trucks to omaha"})
        check(r.url.path == "/login/setup", "after Reset 2FA she sets up the authenticator again")
        r = cl.post(f"/settings/users/{did}/reset-password")
        m = re.search(r'id="temp-pw"[^>]*value="([a-z0-9-]{19})"', r.text)
        check(bool(m), "reset password shows a new temporary password once")
        r = d.post("/login", data={"email": "dana@example.com", "password": m.group(1) if m else ""})
        check(r.url.path == "/login/password", "…and she must change it")

    # ------------------------------------------------------------------ My account
    r = cl.post("/account/password", data={"current": "wrong", "password": "a much longer password", "password2": "a much longer password"})
    check("not right" in r.text, "changing the password needs the current one")
    r = cl.post("/account/password", data={"current": "pw", "password": "a much longer password", "password2": "a much longer password"})
    check("Password changed" in r.text and cl.get("/today").url.path == "/today", "password changed - still signed in here")
    r = cl.post("/account/recovery-codes")
    check(len(codes_from(r.text)) == 10 and auth.recovery_left(1) == 10, "My account: make new recovery codes")
    check("Face ID" in cl.get("/account").text, "My account has the Face ID section")

    # ------------------------------------------------------------------ requests from other websites, 48 hours
    r = cl.post("/settings/compact", data={"on": "1"}, headers={"Origin": "https://evil.example"}, follow_redirects=False)
    check(r.status_code == 403, "a form sent from another website is blocked")
    r = cl.post("/settings/compact", data={"on": "1"}, headers={"Origin": "http://testserver"}, follow_redirects=False)
    check(r.status_code in (200, 303, 204), "the app's own forms work")
    raw = cl.cookies.get("freight_session")
    signer = TimestampSigner(config.SECRET_KEY)
    data = json.loads(base64.b64decode(signer.unsign(raw.encode())))
    data["last"] = int(time.time()) - auth.SESSION_IDLE - 60
    cl.cookies.set("freight_session", signer.sign(base64.b64encode(json.dumps(data).encode())).decode())
    check(cl.get("/today", follow_redirects=False).status_code == 303, "48 hours without using the app -> sign in again")
    cl.cookies.clear()                    # (the hand-made cookie above sits next to the real one)
    r = sign_in(cl, "owner@example.com", "a much longer password", OWNER_SECRET)
    check(r.url.path == "/today", "signs in with the new password")

    # ------------------------------------------------------------------ every route has an area
    missing, open_ = [], []
    for rt in app.routes:
        p = getattr(rt, "path", "")
        if not p or p.startswith("/static"):
            continue
        sample = re.sub(r"\{[^}]+\}", "1", p)
        a = auth.area_for(sample)
        if a == "super" and not sample.startswith("/settings/"):
            missing.append(p)
        if a == "public" and not sample.startswith(("/login", "/invite/", "/d/login", "/logout", "/healthz", "/manifest", "/sw.js", "/favicon", "/apple-touch",
                                                    "/passkey/login")):
            open_.append(p)
    check(not missing, f"every route belongs to an area {missing[:5]}")
    check(not open_, f"only sign-in pages are open without signing in {open_[:5]}")
    check(auth.area_for("/settlements/fuel") == "fuel" and auth.area_for("/settlements/2026-01-05/3/paid") == "settlements"
          and auth.area_for("/loads/7/send") == "dispatch" and auth.area_for("/loads/7") == "loads"
          and auth.area_for("/loads/7/bols") == "bols" and auth.area_for("/fleet/map") == "map"
          and auth.area_for("/drivers/4/pay") == "settlements", "areas: money, dispatch, BOLs, map split out")

    # ------------------------------------------------------------------ installable web app (no sign-in needed)
    with TestClient(app) as anon:
        m = anon.get("/manifest.webmanifest")
        j = m.json()
        check(m.status_code == 200 and j["display"] == "standalone" and j["start_url"] == "/today"
              and any(i.get("purpose") == "maskable" for i in j["icons"]), "manifest: full screen, opens Today, icons")
        sw = anon.get("/sw.js")
        check(sw.status_code == 200 and "javascript" in sw.headers["content-type"] and "/static/" in sw.text, "service worker served from the root")
        check(anon.get("/apple-touch-icon.png").status_code == 200 and anon.get("/static/icons/icon-512.png").status_code == 200,
              "iPhone and Android icons")
        check('rel="manifest"' in anon.get("/login").text, "the sign-in page links the manifest (Add to Home Screen)")
        r = anon.post("/passkey/login/options")
        check(r.status_code == 200 and r.json().get("challenge") and r.json().get("rpId") == "testserver", "Face ID sign-in: options")
        r = anon.post("/passkey/login/finish", json={"id": "bogus", "rawId": "bogus", "type": "public-key", "response": {}})
        check(r.status_code == 400, "an unknown Face ID is refused")
        check(anon.post("/passkey/register/options", headers={"Accept": "application/json"}).status_code == 401,
              "adding Face ID needs sign-in")
    r = cl.post("/passkey/register/options")
    check(r.status_code == 200 and r.json()["user"]["name"] == "owner@example.com"
          and r.json()["authenticatorSelection"]["residentKey"] == "required", "Face ID: add on this device (options)")

    # ------------------------------------------------------------------ who did what
    with db.conn() as c:
        drv = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Test Driver', 'f-t') RETURNING id").fetchone()["id"]
        lid = c.execute("INSERT INTO loads (bill_number, pickup_date, rate_usd) VALUES ('W1', current_date, 1000) RETURNING id").fetchone()["id"]
    cl.post(f"/loads/{lid}/assign", data={"driver_id": str(drv)})
    with db.conn() as c:
        row = c.execute("SELECT driver_id, assigned_by FROM loads WHERE id = %s", (lid,)).fetchone()
    check(row["driver_id"] == drv and row["assigned_by"] == 1, "assigning a driver records who did it")
    tok = auth.CURRENT.set(auth.get_user(1))
    check(auth.current_name() == "Sergiy", "the name used for chat messages")
    auth.CURRENT.reset(tok)

    # ------------------------------------------------------------------ emergency commands on the server
    from app import users as cli
    out = io.StringIO()
    with redirect_stdout(out):
        cli.main(["reset-password", "dana@example.com"])
        cli.main(["reset-2fa", "OWNER@example.com"])
        cli.main(["list"])
    o = out.getvalue()
    check("Temporary password for dana@example.com" in o and "2FA reset for owner@example.com" in o and "Dispatcher" in o,
          "server commands: reset password, reset 2FA, list")
    check(cl.get("/today", follow_redirects=False).status_code == 303, "reset 2FA signs the user out")

# ====================================================================== startup rules
check(auth.password_problem("short") and auth.password_problem("aaaaaaaaaaaaaaa") and not auth.password_problem("three trucks to omaha"),
      "password rules: 12+ characters, not too easy")
_s = config.SECRET_KEY
config.SECRET_KEY = ""
try:
    with TestClient(app):
        pass
    check(False, "SECRET_KEY is required")
except RuntimeError as e:
    check("SECRET_KEY" in str(e), "the app won't start without SECRET_KEY")
config.SECRET_KEY = _s

print()
if FAILS:
    print(f"{len(FAILS)} FAILED")
    sys.exit(1)
print("ALL V5.0 TESTS PASSED")
