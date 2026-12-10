"""
v5.2.6 tests: sign-in fixes.
- The authenticator QR code scales to its box (before, the page cut off its right and bottom -> phones couldn't read it).
- The temporary password is shown in its own box with Copy (once), and a pasted temporary password with spaces,
  capitals or a long dash still works. A person's own password is still checked exactly. All data is made up.

    DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/t_v526 python -m tests.test_v526
"""
import os
import re
import sys

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ.setdefault("ADMIN_USER", "admin")

import pyotp  # noqa: E402
import segno  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import accounts, auth, db, driverapp  # noqa: E402

FAILS = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


db.init_schema()
db.init_schema()
with db.conn() as c:
    c.execute("TRUNCATE login_events, user_passkeys, user_trusted_devices, user_recovery_codes, users, role_permissions, roles "
              "RESTART IDENTITY CASCADE")
auth._READY["done"] = False      # noqa: SLF001
auth._IP_TRIES.clear()           # noqa: SLF001
auth.forget_roles()

from app.web import app  # noqa: E402
from tests._auth import login as _login  # noqa: E402

# ---- the QR code
uri = auth.totp_uri(pyotp.random_base32(), "a.rather-long.dispatcher-name@made-up-trucking.example")
svg = accounts._qr_svg(uri)                                   # noqa: SLF001
n = segno.make(uri, error="m").symbol_size(scale=5, border=4)[0]
check(f'viewBox="0 0 {n} {n}"' in svg and not re.search(r"<svg[^>]*\swidth=", svg),
      "QR: scales to its box (viewBox, no fixed width/height)")
check(segno.make(uri, error="m").symbol_size(scale=1, border=4)[0] - segno.make(uri, error="m").symbol_size(scale=1, border=0)[0] == 8,
      "QR: white margin of 4 squares")
css = open("app/static/style.css").read()
check(".qr svg { width: 230px; height: 230px; max-width: 100%;" in css, "QR: shown at 230 px (fits a phone)")

cl = TestClient(app)
_login(cl)
with db.conn() as c:
    role = c.execute("SELECT id FROM roles WHERE key = 'dispatcher'").fetchone()["id"]

# ---- the temporary password in its own box
r = cl.post("/settings/users/add", data={"full_name": "Pat Example", "email": "pat@example.com", "role_id": role})
m = re.search(r'id="temp-pw"[^>]*value="([a-z0-9-]{19})"', r.text)
temp = m.group(1) if m else ""
check(bool(m) and 'data-copy="temp-pw"' in r.text and "Added: Pat Example" in r.text, "new person: temporary password in its own box with Copy")
check("Temporary password:" not in r.text, "…not inside a sentence any more")
check('id="temp-pw"' not in cl.get("/settings/users").text, "…shown only once")

# ---- signing in with it, pasted the messy way
def first_step(pw):
    auth._IP_TRIES.clear()                                     # noqa: SLF001
    with db.conn() as c:
        c.execute("UPDATE users SET failed_logins = 0, locked_until = NULL WHERE email = 'pat@example.com'")
    p = TestClient(app)
    return p, p.post("/login", data={"email": "pat@example.com", "password": pw})


for label, pw in (("exact", temp), ("with spaces around", f"  {temp} \n"), ("in capitals", temp.upper()),
                  ("with long dashes", temp.replace("-", "–")), ("without dashes", temp.replace("-", "")),
                  ("with spaces instead of dashes", temp.replace("-", " "))):
    p, r = first_step(pw)
    check(r.url.path == "/login/password", f"temporary password {label} works")
p, r = first_step(temp[:-1] + ("a" if temp[-1] != "a" else "b"))
check(r.status_code == 401 and "Wrong email or password" in r.text, "a wrong temporary password is still refused")
with db.conn() as c:
    ev = c.execute("SELECT event FROM login_events WHERE email = 'pat@example.com' ORDER BY id DESC LIMIT 1").fetchone()
check(ev and ev["event"] == "wrong_password", "…and the sign-in log says wrong_password")

# ---- after she chooses her own password: checked exactly
p, r = first_step(f" {temp} ")
r = p.post("/login/password", data={"password": "three Trucks to Omaha", "password2": "three Trucks to Omaha"})
r = p.get("/login/setup")
check(r.status_code == 200 and "<svg viewBox=" in r.text, "setup page: the QR code that scales")
p2 = TestClient(app)
r = p2.post("/login", data={"email": "pat@example.com", "password": "three trucks to omaha"})
check(r.status_code == 401, "her own password is checked exactly (capitals matter)")
auth._IP_TRIES.clear()                                         # noqa: SLF001
r = p2.post("/login", data={"email": "pat@example.com", "password": " three Trucks to Omaha"})
check(r.status_code == 401, "…and a space matters too")

# ---- Reset password -> the same box
with db.conn() as c:
    uid = c.execute("SELECT id FROM users WHERE email = 'pat@example.com'").fetchone()["id"]
r = cl.post(f"/settings/users/{uid}/reset-password")
check('id="temp-pw"' in r.text and "New temporary password for Pat Example" in r.text, "Reset password: new temporary password in the box")

check(auth.tidy_temp_password("ABCD efgh—JKMN pqrs") == "abcd-efgh-jkmn-pqrs", "tidy: spaces, capitals, long dash")
V = driverapp.VERSION
check(V.startswith("5.") and f"?v={V}" in open("app/templates/base.html").read()
      and f"ft-static-{V}" in open("app/static/sw.js").read(), "version 5.2.6 or later")

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
