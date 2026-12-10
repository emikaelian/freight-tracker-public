"""v5.0: sign the test client in through the real login (email + password, then the authenticator code).
The first start makes the old admin (ADMIN_USER / ADMIN_PASSWORD) the super admin; here he gets a test email and a
known authenticator key, so the code can be worked out like a phone would."""
import os

import pyotp

from app import auth, db

EMAIL = "admin@example.com"
SECRET = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"


def ready_admin() -> None:
    auth.ready()        # some suites make the TestClient without "with" - the app's startup didn't run
    with db.conn() as c:
        c.execute("""UPDATE users SET email = COALESCE(email, %s), full_name = CASE WHEN full_name = '' THEN 'Test Admin'
                     ELSE full_name END, totp_secret = COALESCE(totp_secret, %s), must_change_password = FALSE
                     WHERE id = (SELECT min(id) FROM users)""", (EMAIL, auth.seal(SECRET)))


def login(cl, email: str = EMAIL, password: str | None = None, secret: str = SECRET):
    if email == EMAIL:
        ready_admin()
    with db.conn() as c:     # a code works only once - tests sign in many times within 30 seconds
        c.execute("UPDATE users SET totp_last_step = NULL, failed_logins = 0, locked_until = NULL WHERE lower(email) = %s",
                  (email.lower(),))
    auth._IP_TRIES.clear()   # noqa: SLF001
    r = cl.post("/login", data={"email": email, "password": password or os.environ.get("ADMIN_PASSWORD", "pw")})
    if r.url.path == "/login/code":
        r = cl.post("/login/code", data={"code": pyotp.TOTP(secret).now()})
    assert r.status_code == 200 and not r.url.path.startswith("/login"), f"test login failed: {r.status_code} {r.url}"
    return r
