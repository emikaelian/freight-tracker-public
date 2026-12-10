"""
v5.0 Personal logins: users, roles, what each role may do, password + authenticator code (2FA), trusted devices,
recovery codes, the login log.

- Passwords: Argon2 hashes. 2FA keys: encrypted (APP_ENCRYPTION_KEY, else a key made from SECRET_KEY).
- Roles and their permissions live in the database (Settings -> Roles). super_admin can do everything and is locked.
- Every web route belongs to an AREA (ROUTE_AREAS). Opening a page needs "view" on its area, changing something "edit".
  A route that matches no area is open to the super admin only (tests/test_v50 checks every route has an area).
"""
import base64
import contextvars
import hashlib
import re
import secrets
import time
from datetime import datetime, timedelta, timezone

import pyotp
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from cryptography.fernet import Fernet, InvalidToken

from . import config, db, vault

# --------------------------------------------------------------------------- areas and roles

# (key, label) - the rows of Settings -> Roles, in this order
AREAS = [
    ("loads", "Today, loads, rate cons, shipper list"),
    ("dispatch", "Dispatch: assign a driver, send the load"),
    ("bols", "BOLs"),
    ("messages", "Chat with drivers"),
    ("map", "Fleet map"),
    ("fleet", "Drivers, trucks, trailers"),
    ("settlements", "Settlements and driver pay"),
    ("factoring", "Factoring"),
    ("fuel", "Fuel reports"),
    ("reports", "Reports"),
    ("settings", "Settings (connections, ELD, Telegram, yards, company)"),
]
AREA_KEYS = [a for a, _ in AREAS]
LEVELS = ("none", "view", "edit")

BUILT_IN = [  # key, name, locked, default levels
    ("super_admin", "Super admin", True, {a: "edit" for a in AREA_KEYS}),
    ("admin", "Admin", False, {"loads": "edit", "dispatch": "edit", "bols": "edit", "messages": "edit", "map": "view",
                               "fleet": "edit", "settlements": "edit", "factoring": "edit", "fuel": "edit",
                               "reports": "view", "settings": "edit"}),
    ("dispatcher", "Dispatcher", False, {"loads": "edit", "dispatch": "edit", "bols": "edit", "messages": "edit",
                                         "map": "view", "fleet": "view", "settlements": "none", "factoring": "none",
                                         "fuel": "none", "reports": "none", "settings": "none"}),
    # v5.1: the driver app. Locked and not in the Settings -> Roles grid: a driver reaches only his own pages (/d/...)
    ("driver", "Driver", True, {a: "none" for a in AREA_KEYS}),
]

# Which area each address belongs to. First match wins. "public" = no login, "any" = every signed-in user,
# "super" = super admin only.
ROUTE_AREAS = [
    (r"^/(invite/|d/login(/|$))", "public"),                  # v5.1: driver invite link + driver sign-in (Face ID / email code)
    (r"^/d(/|$)", "driver"),                                    # v5.1: the driver app - drivers only (super admin: view as driver)
    (r"^/(login|logout|static|healthz|manifest\.webmanifest|sw\.js|favicon\.ico|apple-touch-icon\.png|passkey/login)(/|$|\?)", "public"),
    (r"^/settings/(users|roles|log)(/|$)", "super"),
    (r"^/settings/backup(/|$)", "super"),                       # v5.3.0: the whole database - super admin only
    (r"^/($|account(/|$)|events$|search(/|$)|pickers\.json$|passkey/(?!login)|bols/count$|messages/count$|nav$|jobs/)", "any"),   # v5.3.12: /nav = the menu
    (r"^/loads/\d+/(assign|send|leg/\d+/assign)$", "dispatch"),
    (r"^/(loads/send-many|unassigned/assign)(/|$)", "dispatch"),
    (r"^/drivers/\d+/send-via$", "dispatch"),
    (r"^/loads/\d+/(bols|bol-skip|ask-bol)(/|$)", "bols"),
    (r"^/loads/\d+/docs(/|$)", "bols"),                          # v5.2: other documents of a load
    (r"^/bols(/|$)", "bols"),
    (r"^/loads/\d+/factored$", "factoring"),
    (r"^/factoring(/|\.xlsx|$)", "factoring"),
    (r"^/settlements/fuel(/|$)", "fuel"),
    (r"^/(settlements|settlement-lines|escrow-moves)(/|$)", "settlements"),
    (r"^/drivers/\d+/(pay|escrow)(/|$)", "settlements"),
    (r"^/loads/\d+/(pay|pay-edit|pay-back|after-paid)$", "settlements"),
    (r"^/reports(/|$)", "reports"),
    (r"^/messages(/|$)", "messages"),
    (r"^/fleet/map$", "map"),
    (r"^/(fleet|drivers|trucks|trailers|equipment|assignments|driver-docs)(/|$)", "fleet"),
    (r"^/(settings|eld|telegram|sync|yards)(/|$)", "settings"),
    (r"^/(today|loads|unassigned|review|export\.csv|charges|load-extras|files|shipper-list)(/|\.xlsx|$)", "loads"),
    (r"^/brokers(/|$)", "loads"),                                 # v5.4.0: brokers + their loads
]
_ROUTE_RX = [(re.compile(rx), area) for rx, area in ROUTE_AREAS]


def area_for(path: str) -> str:
    for rx, area in _ROUTE_RX:
        if rx.search(path):
            return area
    return "super"


def need_for(method: str) -> str:
    return "view" if method.upper() in ("GET", "HEAD", "OPTIONS") else "edit"


def seed() -> None:
    """Built-in roles with their starting permissions (only when a role is new: changes made in Settings stay)."""
    with db.conn() as c:
        for key, name, locked, levels in BUILT_IN:
            row = c.execute("SELECT id FROM roles WHERE key = %s", (key,)).fetchone()
            if row:
                if key == "super_admin":   # super admin always has everything, also for areas added later
                    for a in AREA_KEYS:
                        c.execute("""INSERT INTO role_permissions (role_id, area, level) VALUES (%s, %s, 'edit')
                                     ON CONFLICT (role_id, area) DO UPDATE SET level = 'edit'""", (row["id"], a))
                continue
            rid = c.execute("""INSERT INTO roles (key, name, built_in, locked) VALUES (%s, %s, TRUE, %s)
                               ON CONFLICT (name) DO UPDATE SET key = EXCLUDED.key, built_in = TRUE RETURNING id""",
                            (key, name, locked)).fetchone()["id"]
            for a, lv in levels.items():
                c.execute("""INSERT INTO role_permissions (role_id, area, level) VALUES (%s, %s, %s)
                             ON CONFLICT DO NOTHING""", (rid, a, lv))
    forget_roles()


_ROLES: dict = {"at": 0.0, "map": {}}


def forget_roles() -> None:
    _ROLES["at"] = 0.0


def role_perms(role_id: int) -> dict:
    """{area: level} for one role (cached a few seconds; cleared at once when roles change)."""
    if time.time() - _ROLES["at"] > 10:
        m: dict = {}
        with db.conn() as c:
            for r in c.execute("SELECT role_id, area, level FROM role_permissions"):
                m.setdefault(r["role_id"], {})[r["area"]] = r["level"]
        _ROLES["map"], _ROLES["at"] = m, time.time()
    return _ROLES["map"].get(role_id, {})


def allowed(user: dict | None, area: str, need: str = "view") -> bool:
    if area == "public":
        return True
    if not user:
        return False
    if user.get("role_key") == "driver":          # v5.1: drivers reach the driver app only
        return area == "driver"
    if area == "driver":                          # office users: only the super admin, to look (View as driver)
        return user.get("role_key") == "super_admin" and need == "view"
    if user.get("role_key") == "super_admin":
        return True
    if area == "any":
        return True
    if area == "super":
        return False
    lv = role_perms(user["role_id"]).get(area, "none")
    return lv == "edit" or (need == "view" and lv == "view")


def roles() -> list[dict]:
    with db.conn() as c:
        rows = c.execute("""SELECT r.*, (SELECT count(*) FROM users u WHERE u.role_id = r.id) AS users
                            FROM roles r WHERE r.key IS DISTINCT FROM 'driver'
                            ORDER BY r.locked DESC, r.built_in DESC, r.id""").fetchall()
    for r in rows:
        r["perms"] = {a: role_perms(r["id"]).get(a, "none") for a in AREA_KEYS}
    return rows


# --------------------------------------------------------------------------- who is acting (for "who did what")

CURRENT: contextvars.ContextVar = contextvars.ContextVar("ft_user", default=None)


def current_id() -> int | None:
    u = CURRENT.get()
    return u["id"] if u else None


def current_name() -> str | None:
    u = CURRENT.get()
    return (u.get("full_name") or u.get("email")) if u else None


# --------------------------------------------------------------------------- passwords, 2FA keys, codes

_ph = PasswordHasher()
MIN_PASSWORD = 12
_COMMON = {"password", "password1", "password12", "password123", "password1234", "123456789012", "qwertyuiopas",
           "freighttracker", "letmein12345", "welcome12345", "trucking1234", "dispatch1234", "iloveyou1234",
           "aaaaaaaaaaaa", "111111111111", "000000000000", "qwerty123456", "admin1234567", "changeme1234"}


def hash_password(pw: str) -> str:
    return _ph.hash(pw)


def check_password(stored: str | None, pw: str) -> bool:
    if not stored:
        _ph.hash(pw)       # same time as a real check
        return False
    try:
        return _ph.verify(stored, pw)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def password_problem(pw: str, email: str | None = None) -> str | None:
    """None if the password is OK, else what's wrong (plain words)."""
    if len(pw or "") < MIN_PASSWORD:
        return f"Use at least {MIN_PASSWORD} characters."
    low = pw.lower()
    if low in _COMMON or len(set(low)) < 4:
        return "That password is too easy to guess."
    if email and email.split("@")[0].lower() in low and len(email.split("@")[0]) >= 4:
        return "Don't use your email name in the password."
    return None


def temp_password() -> str:
    """For new users and resets: 4 groups of 4, easy to read out (no 0/O, 1/l)."""
    abc = "abcdefghjkmnpqrstuvwxyz23456789"
    return "-".join("".join(secrets.choice(abc) for _ in range(4)) for _ in range(4))


def tidy_temp_password(pw: str) -> str:
    """v5.2.6: a temporary password as typed or pasted -> the way the app made it: no spaces, lowercase, any dash -> '-',
    16 letters without dashes -> 4 groups. Used only for accounts still on a temporary password."""
    core = re.sub(r"[\s\-\u2010-\u2015\u2212_]", "", pw or "").lower()       # just the 16 letters / numbers
    if re.fullmatch(r"[a-z0-9]{16}", core):
        return "-".join(core[i:i + 4] for i in range(0, 16, 4))
    return re.sub(r"[\u2010-\u2015\u2212_]", "-", re.sub(r"\s+", "", pw or "")).lower().strip("-")


def _fernet_2fa() -> tuple[str, Fernet]:
    if vault.available():
        return "a", vault._fernet()                   # noqa: SLF001
    k = hashlib.sha256(("ft-2fa:" + (config.SECRET_KEY or "")).encode()).digest()
    return "s", Fernet(base64.urlsafe_b64encode(k))


def seal(secret: str) -> str:
    tag, f = _fernet_2fa()
    return tag + ":" + f.encrypt(secret.encode()).decode()


def unseal(token: str | None) -> str | None:
    if not token or ":" not in token:
        return None
    tag, body = token.split(":", 1)
    if tag == "a":
        f = vault._fernet()                           # noqa: SLF001
    else:
        f = Fernet(base64.urlsafe_b64encode(hashlib.sha256(("ft-2fa:" + (config.SECRET_KEY or "")).encode()).digest()))
    if not f:
        return None
    try:
        return f.decrypt(body.encode()).decode()
    except InvalidToken:
        return None


def new_totp_secret() -> str:
    return pyotp.random_base32()


def totp_uri(secret: str, email: str) -> str:
    return pyotp.TOTP(secret).provisioning_uri(name=email, issuer_name="Freight Tracker")


def totp_step(secret: str, code: str, after: int | None = None) -> int | None:
    """The time step the code belongs to (now ±30 s), or None. A step at or before `after` is refused (used once)."""
    code = re.sub(r"\D", "", code or "")
    if len(code) != 6:
        return None
    t = pyotp.TOTP(secret)
    now = int(time.time()) // 30
    for step in (now, now - 1, now + 1):
        if secrets.compare_digest(t.at(step * 30), code) and (after is None or step > after):
            return step
    return None


def _h(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def _norm_code(code: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (code or "").lower())


def new_recovery_codes(user_id: int) -> list[str]:
    """10 new one-time codes (the old ones stop working). Shown once - only their hashes are kept."""
    abc = "abcdefghjkmnpqrstuvwxyz23456789"
    codes = ["".join(secrets.choice(abc) for _ in range(5)) + "-" + "".join(secrets.choice(abc) for _ in range(5))
             for _ in range(10)]
    with db.conn() as c:
        c.execute("DELETE FROM user_recovery_codes WHERE user_id = %s", (user_id,))
        for cd in codes:
            c.execute("INSERT INTO user_recovery_codes (user_id, code_hash) VALUES (%s, %s)", (user_id, _h(_norm_code(cd))))
    return codes


def use_recovery_code(user_id: int, code: str) -> bool:
    with db.conn() as c:
        r = c.execute("""UPDATE user_recovery_codes SET used_at = now()
                         WHERE user_id = %s AND code_hash = %s AND used_at IS NULL RETURNING id""",
                      (user_id, _h(_norm_code(code)))).fetchone()
    return bool(r)


def recovery_left(user_id: int) -> int:
    with db.conn() as c:
        return c.execute("SELECT count(*) AS n FROM user_recovery_codes WHERE user_id = %s AND used_at IS NULL",
                         (user_id,)).fetchone()["n"]


# --------------------------------------------------------------------------- users

USER_SQL = """SELECT u.*, r.key AS role_key, r.name AS role_name, r.locked AS role_locked,
                     dr.active AS driver_active, dr.name AS driver_name
              FROM users u JOIN roles r ON r.id = u.role_id LEFT JOIN drivers dr ON dr.id = u.driver_id"""


def get_user(user_id: int | None) -> dict | None:
    if not user_id:
        return None
    with db.conn() as c:
        return c.execute(USER_SQL + " WHERE u.id = %s", (user_id,)).fetchone()


def find_login(login: str) -> dict | None:
    """By email - or, for the old admin who has no email yet, by his old username."""
    login = (login or "").strip().lower()
    if not login:
        return None
    with db.conn() as c:
        u = c.execute(USER_SQL + " WHERE lower(u.email) = %s", (login,)).fetchone()
        if not u:
            u = c.execute(USER_SQL + " WHERE u.email IS NULL AND lower(u.legacy_username) = %s", (login,)).fetchone()
    return u


def users() -> list[dict]:
    with db.conn() as c:
        rows = c.execute(USER_SQL + """ WHERE r.key IS DISTINCT FROM 'driver'
                         ORDER BY u.active DESC, r.locked DESC, lower(u.full_name), u.id""").fetchall()
        for u in rows:
            u["devices"] = c.execute("""SELECT id, device, created_at, last_used_at, expires_at FROM user_trusted_devices
                                        WHERE user_id = %s AND expires_at > now() ORDER BY created_at DESC""",
                                     (u["id"],)).fetchall()
            u["passkeys"] = c.execute("""SELECT id, device, created_at, last_used_at FROM user_passkeys
                                         WHERE user_id = %s ORDER BY created_at DESC""", (u["id"],)).fetchall()
    return rows


def ensure_first_admin() -> None:
    """First start of 5.0: the old admin login (ADMIN_USER / ADMIN_PASSWORD) becomes the first super admin.
    He signs in with them once, then gives his email (his login from then on) and sets up 2FA."""
    with db.conn() as c:
        if c.execute("SELECT 1 FROM users LIMIT 1").fetchone():
            return
        if not config.ADMIN_PASSWORD:
            raise RuntimeError("First start of 5.0: set ADMIN_PASSWORD in .env - it becomes the first super admin's password")
        rid = c.execute("SELECT id FROM roles WHERE key = 'super_admin'").fetchone()["id"]
        c.execute("""INSERT INTO users (legacy_username, full_name, role_id, password_hash)
                     VALUES (%s, %s, %s, %s)""",
                  (config.ADMIN_USER or "admin", "", rid, hash_password(config.ADMIN_PASSWORD)))
        c.execute("INSERT INTO login_events (event, detail) VALUES ('created', 'first super admin from the old admin login')")


_READY = {"done": False}


def ready() -> None:
    """Built-in roles + the first super admin. Runs at startup, and once more on the first request if startup was skipped."""
    if not _READY["done"]:
        seed()
        ensure_first_admin()
        _READY["done"] = True


class UserError(Exception):
    pass


def clean_email(email: str) -> str:
    email = (email or "").strip().lower()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise UserError("Type a valid email address.")
    return email


def _email_taken(c, email: str, not_id: int | None = None) -> bool:
    return bool(c.execute("SELECT 1 FROM users WHERE lower(email) = %s AND id IS DISTINCT FROM %s",
                          (email, not_id)).fetchone())


def create_user(full_name: str, email: str, role_id: int, by: int | None) -> tuple[int, str]:
    """-> (new user id, temporary password shown once)."""
    email = clean_email(email)
    full_name = (full_name or "").strip()
    if not full_name:
        raise UserError("Type the person's name.")
    pw = temp_password()
    with db.conn() as c:
        if _email_taken(c, email):
            raise UserError("Someone already uses that email.")
        if not c.execute("SELECT 1 FROM roles WHERE id = %s AND key IS DISTINCT FROM 'driver'", (role_id,)).fetchone():
            raise UserError("Pick a role.")
        uid = c.execute("""INSERT INTO users (email, full_name, role_id, password_hash, must_change_password, created_by)
                           VALUES (%s, %s, %s, %s, TRUE, %s) RETURNING id""",
                        (email, full_name, role_id, hash_password(pw), by)).fetchone()["id"]
    log_event("user_added", user_id=uid, by=by, email=email)
    return uid, pw


def _super_admins_left(c, without: int) -> int:
    return c.execute("""SELECT count(*) AS n FROM users u JOIN roles r ON r.id = u.role_id
                        WHERE r.key = 'super_admin' AND u.active AND u.id <> %s""", (without,)).fetchone()["n"]


def update_user(uid: int, full_name: str, email: str, role_id: int, by: int | None) -> None:
    email = clean_email(email)
    full_name = (full_name or "").strip()
    if not full_name:
        raise UserError("Type the person's name.")
    with db.conn() as c:
        u = c.execute(USER_SQL + " WHERE u.id = %s", (uid,)).fetchone()
        if not u:
            raise UserError("No such user.")
        if _email_taken(c, email, uid):
            raise UserError("Someone already uses that email.")
        new_role = c.execute("SELECT id, key FROM roles WHERE id = %s", (role_id,)).fetchone()
        if not new_role or new_role["key"] == "driver" or u["role_key"] == "driver":
            raise UserError("Pick a role." if not new_role or new_role["key"] == "driver" else "Drivers are managed on their driver page.")
        if u["role_key"] == "super_admin" and new_role["key"] != "super_admin" and not _super_admins_left(c, uid):
            raise UserError("There must always be one super admin - make someone else super admin first.")
        c.execute("UPDATE users SET full_name = %s, email = %s, role_id = %s WHERE id = %s",
                  (full_name, email, role_id, uid))
    if u["role_id"] != role_id:
        log_event("role_changed", user_id=uid, by=by, detail=f"{u['role_name']} -> role #{role_id}")
    else:
        log_event("user_changed", user_id=uid, by=by)


def set_active(uid: int, on: bool, by: int | None) -> None:
    with db.conn() as c:
        u = c.execute(USER_SQL + " WHERE u.id = %s", (uid,)).fetchone()
        if not u:
            raise UserError("No such user.")
        if not on and u["role_key"] == "super_admin" and not _super_admins_left(c, uid):
            raise UserError("You can't turn off the last super admin.")
        c.execute("UPDATE users SET active = %s, session_version = session_version + %s WHERE id = %s",
                  (on, 0 if on else 1, uid))
        if not on:
            c.execute("DELETE FROM user_trusted_devices WHERE user_id = %s", (uid,))
    log_event("enabled" if on else "disabled", user_id=uid, by=by)


def reset_password(uid: int, by: int | None) -> str:
    pw = temp_password()
    with db.conn() as c:
        c.execute("""UPDATE users SET password_hash = %s, must_change_password = TRUE, failed_logins = 0,
                     locked_until = NULL, session_version = session_version + 1 WHERE id = %s""", (hash_password(pw), uid))
    log_event("password_reset", user_id=uid, by=by)
    return pw


def reset_2fa(uid: int, by: int | None) -> None:
    """Authenticator, recovery codes, trusted devices and Face ID all removed; set up again at the next sign-in."""
    with db.conn() as c:
        c.execute("""UPDATE users SET totp_secret = NULL, totp_last_step = NULL, failed_logins = 0, locked_until = NULL,
                     session_version = session_version + 1 WHERE id = %s""", (uid,))
        for t in ("user_recovery_codes", "user_trusted_devices", "user_passkeys"):
            c.execute(f"DELETE FROM {t} WHERE user_id = %s", (uid,))   # noqa: S608 - fixed table names
    log_event("2fa_reset", user_id=uid, by=by)


def sign_out_everywhere(uid: int, by: int | None) -> None:
    with db.conn() as c:
        c.execute("UPDATE users SET session_version = session_version + 1 WHERE id = %s", (uid,))
        c.execute("DELETE FROM user_trusted_devices WHERE user_id = %s", (uid,))
    log_event("signed_out_everywhere", user_id=uid, by=by)


def change_password(uid: int, new: str, by: int | None, keep_session: bool = True) -> None:
    with db.conn() as c:
        c.execute("""UPDATE users SET password_hash = %s, must_change_password = FALSE,
                     session_version = session_version + 1 WHERE id = %s""", (hash_password(new), uid))
    log_event("password_changed", user_id=uid, by=by)


# --------------------------------------------------------------------------- roles (Settings -> Roles)

def set_permissions(role_id: int, levels: dict, by: int | None) -> None:
    with db.conn() as c:
        r = c.execute("SELECT * FROM roles WHERE id = %s", (role_id,)).fetchone()
        if not r:
            raise UserError("No such role.")
        if r["locked"]:
            raise UserError("The super admin can always do everything.")
        changed = []
        for a in AREA_KEYS:
            lv = levels.get(a)
            if lv not in LEVELS:
                continue
            old = c.execute("SELECT level FROM role_permissions WHERE role_id = %s AND area = %s", (role_id, a)).fetchone()
            if (old["level"] if old else "none") != lv:
                changed.append(f"{a}: {old['level'] if old else 'none'} -> {lv}")
            c.execute("""INSERT INTO role_permissions (role_id, area, level) VALUES (%s, %s, %s)
                         ON CONFLICT (role_id, area) DO UPDATE SET level = EXCLUDED.level""", (role_id, a, lv))
    forget_roles()
    if changed:
        log_event("permissions_changed", by=by, detail=f"{r['name']}: " + ", ".join(changed))


def add_role(name: str, copy_from: int | None, by: int | None) -> int:
    name = (name or "").strip()
    if not name:
        raise UserError("Type a name for the role.")
    with db.conn() as c:
        if c.execute("SELECT 1 FROM roles WHERE lower(name) = lower(%s)", (name,)).fetchone():
            raise UserError("There is already a role with that name.")
        rid = c.execute("INSERT INTO roles (name) VALUES (%s) RETURNING id", (name,)).fetchone()["id"]
        src = c.execute("SELECT key FROM roles WHERE id = %s AND key IS DISTINCT FROM 'driver'", (copy_from,)).fetchone() if copy_from else None
        for a in AREA_KEYS:
            lv = "none"
            if src:
                lv = "edit" if src["key"] == "super_admin" else role_perms(copy_from).get(a, "none")
            c.execute("INSERT INTO role_permissions (role_id, area, level) VALUES (%s, %s, %s)", (rid, a, lv))
    forget_roles()
    log_event("role_added", by=by, detail=name)
    return rid


def rename_role(role_id: int, name: str, by: int | None) -> None:
    name = (name or "").strip()
    if not name:
        raise UserError("Type a name for the role.")
    with db.conn() as c:
        r = c.execute("SELECT * FROM roles WHERE id = %s", (role_id,)).fetchone()
        if not r or r["locked"]:
            raise UserError("This role can't be renamed.")
        if c.execute("SELECT 1 FROM roles WHERE lower(name) = lower(%s) AND id <> %s", (name, role_id)).fetchone():
            raise UserError("There is already a role with that name.")
        c.execute("UPDATE roles SET name = %s WHERE id = %s", (name, role_id))
    log_event("role_renamed", by=by, detail=f"{r['name']} -> {name}")


def delete_role(role_id: int, by: int | None) -> None:
    with db.conn() as c:
        r = c.execute("SELECT * FROM roles WHERE id = %s", (role_id,)).fetchone()
        if not r or r["built_in"]:
            raise UserError("Built-in roles can't be deleted.")
        if c.execute("SELECT 1 FROM users WHERE role_id = %s", (role_id,)).fetchone():
            raise UserError("Someone still has this role - give them another role first.")
        c.execute("DELETE FROM roles WHERE id = %s", (role_id,))
    forget_roles()
    log_event("role_deleted", by=by, detail=r["name"])


# --------------------------------------------------------------------------- trusted devices

TRUST_DAYS = 30
TRUST_COOKIE = "ft_device"


def trust_device(uid: int, agent: str) -> str:
    token = secrets.token_urlsafe(32)
    with db.conn() as c:
        c.execute("""INSERT INTO user_trusted_devices (user_id, token_hash, device, expires_at)
                     VALUES (%s, %s, %s, now() + make_interval(days => %s))""",
                  (uid, _h(token), device_name(agent), TRUST_DAYS))
    return token


def trusted(uid: int, token: str | None) -> bool:
    if not token:
        return False
    with db.conn() as c:
        r = c.execute("""UPDATE user_trusted_devices SET last_used_at = now()
                         WHERE user_id = %s AND token_hash = %s AND expires_at > now() RETURNING id""",
                      (uid, _h(token))).fetchone()
    return bool(r)


def forget_device(device_id: int, uid: int | None = None) -> None:
    with db.conn() as c:
        if uid:
            c.execute("DELETE FROM user_trusted_devices WHERE id = %s AND user_id = %s", (device_id, uid))
        else:
            c.execute("DELETE FROM user_trusted_devices WHERE id = %s", (device_id,))


def device_name(agent: str | None) -> str:
    a = agent or ""
    os_ = next((n for k, n in (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"), ("Macintosh", "Mac"),
                               ("Windows", "Windows"), ("Linux", "Linux")) if k in a), "")
    br = next((n for k, n in (("Edg/", "Edge"), ("CriOS", "Chrome"), ("Chrome/", "Chrome"), ("FxiOS", "Firefox"),
                              ("Firefox/", "Firefox"), ("Safari/", "Safari")) if k in a), "")
    if "testclient" in a:
        return "test"
    return " · ".join(x for x in (os_, br) if x) or "Browser"


# --------------------------------------------------------------------------- lockout, rate limit, log

MAX_TRIES = 5
LOCK_MIN = 15
_IP_TRIES: dict = {}            # ip -> [timestamps]
IP_MAX, IP_WINDOW = 20, 15 * 60


def ip_blocked(ip: str) -> bool:
    now = time.time()
    tries = [t for t in _IP_TRIES.get(ip, []) if now - t < IP_WINDOW]
    _IP_TRIES[ip] = tries
    return len(tries) >= IP_MAX


def ip_failed(ip: str) -> None:
    _IP_TRIES.setdefault(ip, []).append(time.time())


def is_locked(u: dict) -> bool:
    return bool(u.get("locked_until") and u["locked_until"] > datetime.now(timezone.utc))


def failed(uid: int) -> bool:
    """One more wrong password/code. -> True when the account just got locked."""
    with db.conn() as c:
        r = c.execute("""UPDATE users SET failed_logins = failed_logins + 1,
                         locked_until = CASE WHEN failed_logins + 1 >= %s THEN now() + make_interval(mins => %s) END
                         WHERE id = %s RETURNING failed_logins""", (MAX_TRIES, LOCK_MIN, uid)).fetchone()
        if r and r["failed_logins"] >= MAX_TRIES:
            c.execute("UPDATE users SET failed_logins = 0 WHERE id = %s", (uid,))
            return True
    return False


def succeeded(uid: int) -> None:
    with db.conn() as c:
        c.execute("UPDATE users SET failed_logins = 0, locked_until = NULL, last_login_at = now() WHERE id = %s", (uid,))


def log_event(event: str, user_id: int | None = None, email: str | None = None, detail: str | None = None,
              by: int | None = None, ip: str | None = None, agent: str | None = None) -> None:
    with db.conn() as c:
        c.execute("""INSERT INTO login_events (user_id, email, event, detail, by_user, ip, agent)
                     VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                  (user_id, (email or None) and email[:200], event, detail, by, ip, (agent or "")[:300] or None))
        if secrets.randbelow(50) == 0:       # now and then: keep one year
            c.execute("DELETE FROM login_events WHERE at < now() - interval '1 year'")


def events(user_id: int | None = None, kind: str | None = None, limit: int = 200) -> list[dict]:
    q = """SELECT e.*, u.email AS user_email, u.full_name AS user_name, b.full_name AS by_name, b.email AS by_email
           FROM login_events e LEFT JOIN users u ON u.id = e.user_id LEFT JOIN users b ON b.id = e.by_user WHERE TRUE"""
    args: list = []
    if user_id:
        q += " AND e.user_id = %s"
        args.append(user_id)
    if kind == "problems":
        q += " AND e.event IN ('wrong_password', 'wrong_code', 'locked', 'unknown_email', 'too_many_tries')"
    q += " ORDER BY e.at DESC LIMIT %s"
    args.append(limit)
    with db.conn() as c:
        return c.execute(q, args).fetchall()


SESSION_IDLE = 48 * 3600       # 48 hours without using the app -> sign in again (drivers: Settings -> Driver app, 30 days)
COOKIE_MAX = 90 * 86400        # the session cookie itself lives up to 90 days; each user's limit is checked on the server
PRE_LOGIN_MAX = 10 * 60        # between the password and the code
