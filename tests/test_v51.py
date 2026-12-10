"""
v5.1 tests: the driver app, step 1 - invite by email -> Face ID, sign in with Face ID or a code by email, Today /
Loads / load page / rate con, no money on driver pages, "when a driver sees a load" (sent / assigned), a driver
can't reach office pages, super admin "View as driver", 30-day driver session, turn app access off / on,
Settings -> Driver app (invite text, needs {invite_link}), Driver role kept out of Roles / Users.
All data is made up.

    DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/t_v51 python -m tests.test_v51
"""
import base64
import json
import os
import re
import sys
import time
from datetime import timedelta

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.pop("TEST_MODE", None)
os.environ["MAIL_USER"] = "office@example.com"
os.environ["MAIL_PASSWORD"] = "not-a-real-password"

import html as _html  # noqa: E402
import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from itsdangerous import TimestampSigner  # noqa: E402

from app import auth, config, db, driverapp, mailer, money  # noqa: E402
from tests import _auth  # noqa: E402
from tests._softkey import SoftKey  # noqa: E402

_text = httpx.Response.text
httpx.Response.text = property(lambda self: _html.unescape(_text.fget(self)))
from app.web import app  # noqa: E402
from app import drive  # noqa: E402

FAILS = []
SENT = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


mailer.send = lambda to, subject, body, attachments=None, **k: (SENT.append((to, subject, body)) or ("<id>", ""))
drive.download = lambda fid, *a, **k: b"%PDF-1.4 made-up rate con " + fid.encode()

ORIGIN = {"Origin": "http://testserver"}


def new_client():
    return TestClient(app, headers=ORIGIN)


def link_from(body: str) -> str:
    m = re.search(r"https?://[^\s]+/invite/([A-Za-z0-9_\-]+)", body)
    return m.group(1) if m else ""


def setup_face_id(cl, token, key):
    o = cl.post(f"/invite/{token}/options")
    if o.status_code != 200:
        return o
    return cl.post(f"/invite/{token}/finish", content=json.dumps(key.create(o.json())),
                   headers={"Content-Type": "application/json"})


def face_id_login(cl, key):
    o = cl.post("/passkey/login/options").json()
    return cl.post("/passkey/login/finish", content=json.dumps(key.get(o)), headers={"Content-Type": "application/json"})


def age_session(cl, seconds):
    signer = TimestampSigner(config.SECRET_KEY)
    raw = [k.value for k in cl.cookies.jar if k.name == "freight_session"][-1]
    data = json.loads(base64.b64decode(signer.unsign(raw.encode())))
    data["last"] = int(time.time()) - seconds
    cl.cookies.delete("freight_session")
    cl.cookies.set("freight_session", signer.sign(base64.b64encode(json.dumps(data).encode())).decode())


# ====================================================================== made-up data
db.init_schema()
with db.conn() as c:
    c.execute("TRUNCATE login_events, user_passkeys, user_trusted_devices, user_recovery_codes, users, role_permissions, roles "
              "RESTART IDENTITY CASCADE")
    c.execute("TRUNCATE loads, drivers, trucks, files RESTART IDENTITY CASCADE")
    c.execute("TRUNCATE driver_invites, login_codes RESTART IDENTITY CASCADE")
    c.execute("DELETE FROM settings WHERE key LIKE 'driver_%%'")
    c.execute("""INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""")
    c.execute("""INSERT INTO settings (key, value) VALUES ('pay_bol_rule_from', '2020-01-01T00:00:00-06:00')
                 ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""")
auth._READY["done"] = False      # noqa: SLF001
auth._IP_TRIES.clear()           # noqa: SLF001
auth.forget_roles()
driverapp._CACHE["at"] = 0.0     # noqa: SLF001

T = money.today()
with db.conn() as c:
    sam = c.execute("INSERT INTO drivers (name, folder_id, email) VALUES ('Sam Testdriver', 'f-s', 'sam@example.com') RETURNING id").fetchone()["id"]
    kim = c.execute("INSERT INTO drivers (name, folder_id, email) VALUES ('Kim Otherdriver', 'f-k', 'kim@example.com') RETURNING id").fetchone()["id"]
    noem = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Nomail Driver', 'f-n') RETURNING id").fetchone()["id"]
    tr = c.execute("INSERT INTO trucks (unit_number) VALUES ('T-901') RETURNING id").fetchone()["id"]
    c.execute("INSERT INTO truck_assignments (driver_id, truck_id, start_date) VALUES (%s, %s, '2026-01-01')", (sam, tr))

    def load(d, bill, pu, loaded=False, delivered=False, sent=True):
        lid = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, broker_name, loaded_at, delivered_at)
                           VALUES (%s, %s, %s, %s, 1777, 'Made Up Broker', %s, %s) RETURNING id""",
                        (d, bill, pu, pu + timedelta(days=2), (pu if loaded or delivered else None),
                         (pu + timedelta(days=2) if delivered else None))).fetchone()["id"]
        c.execute("""INSERT INTO stops (load_id, seq, kind, location_name, address, city, state, stop_date) VALUES
                     (%s, 1, 'pickup', 'Shipper Inc', '1 Test St', 'Denver', 'CO', %s),
                     (%s, 2, 'drop', 'Receiver LLC', '2 Sample Ave', 'Dallas', 'TX', %s)""",
                  (lid, pu, lid, pu + timedelta(days=2)))
        if sent:
            c.execute("INSERT INTO driver_messages (driver_id, load_id, channel, kind, ok) VALUES (%s, %s, 'email', 'load', TRUE)",
                      (d, lid))
        return lid
    l_booked = load(sam, "SAM-BOOKED", T + timedelta(days=1))
    l_loaded = load(sam, "SAM-LOADED", T - timedelta(days=1), loaded=True)
    l_deliv = load(sam, "SAM-DELIV", T - timedelta(days=3), delivered=True)
    l_unsent = load(sam, "SAM-UNSENT", T + timedelta(days=2), sent=False)
    l_kim = load(kim, "KIM-LOAD", T)
    c.execute("INSERT INTO files (drive_file_id, driver_id, name, status, load_id, uploaded_at) VALUES ('rc-sam-1', %s, 'SAM-LOADED RC', 'done', %s, now())",
              (sam, l_loaded))
    c.execute("INSERT INTO files (drive_file_id, driver_id, name, status, load_id, uploaded_at) VALUES ('rc-kim-1', %s, 'KIM RC', 'done', %s, now())",
              (kim, l_kim))

with TestClient(app, headers=ORIGIN) as oc:
    _auth.login(oc)
    admin_id = auth.find_login(_auth.EMAIL)["id"]

    # ------------------------------------------------------------------ Settings -> Driver app, the Driver role
    r = oc.get("/settings/driver-app")
    check(r.status_code == 200 and "{invite_link}" in r.text and "When a driver sees a load" in r.text,
          "Settings -> Driver app opens: the invite email text and when a driver sees a load")
    check(driverapp.sees_loads() == "sent" and driverapp.session_days() == 30 and not driverapp.sees_gross(),
          "defaults: a driver sees a load when it's sent to him, 30 days signed in, no gross")
    r = oc.post("/settings/driver-app", data={"subject": "Hi", "body": "no link here", "days": "30", "sees": "sent"})
    check("must have {invite_link}" in r.text and driverapp.invite_text()[1] == driverapp.DEFAULT_BODY,
          "the invite text can't be saved without {invite_link}")
    r = oc.post("/settings/driver-app", data={"subject": "Your {company} app", "body": "Hello {driver_name}, tap {invite_link} (until {expires})",
                                               "days": "30", "sees": "sent"})
    check(driverapp.invite_text() == ("Your {company} app", "Hello {driver_name}, tap {invite_link} (until {expires})"),
          "saving changes the invite text for every driver")
    check("Driver" not in [x["name"] for x in auth.roles()] and "Driver</" not in oc.get("/settings/roles").text,
          "the Driver role is not in Settings -> Roles")
    with db.conn() as c:
        drv_role = c.execute("SELECT id FROM roles WHERE key = 'driver'").fetchone()["id"]
    try:
        auth.create_user("Bad Idea", "bad@example.com", drv_role, admin_id)
        made = True
    except Exception:  # noqa: BLE001
        made = False
    check(not made, "an office user can't be given the Driver role")

    # ------------------------------------------------------------------ the invite
    r = oc.get(f"/drivers/{sam}")
    check(r.status_code == 200 and 'id="app"' in r.text and "Send invite" in r.text, "driver page: Driver app card with Send invite")
    r = oc.get(f"/drivers/{noem}")
    check("Add his email" in r.text or "no email" in r.text.lower(), "a driver without an email: the card asks for his email first")
    SENT.clear()
    r = oc.post(f"/drivers/{sam}/app/invite")
    check(r.status_code == 200 and len(SENT) == 1 and SENT[0][0] == "sam@example.com", "Send invite emails the driver")
    tok1 = link_from(SENT[0][2])
    check(bool(tok1) and "Hello Sam Testdriver" in SENT[0][2], "the email is the saved text with his name and his link")
    SENT.clear()
    oc.post(f"/drivers/{sam}/app/invite")
    tok2 = link_from(SENT[0][2]) if SENT else ""
    check(tok2 and tok2 != tok1, "a new invite has a new random link")
    with db.conn() as c:
        n_hash = c.execute("SELECT count(*) AS n FROM driver_invites WHERE token_hash = %s", (tok2,)).fetchone()["n"]
    check(n_hash == 0, "the link itself is not stored, only its hash")

    dc = new_client()
    check(dc.get(f"/invite/{tok1}").status_code == 410, "the first link stops working when a new invite is sent")
    r = dc.get(f"/invite/{tok2}")
    check(r.status_code == 200 and "data-invite-setup" in r.text and "Sam" in r.text, "the invite page: Set up Face ID")
    check(dc.get(f"/invite/{'x' * 40}").status_code == 410, "a made-up link doesn't work")

    # ------------------------------------------------------------------ Face ID from the invite
    key = SoftKey()
    r = setup_face_id(dc, tok2, key)
    check(r.status_code == 200 and r.json().get("next") == "/d/welcome", f"Face ID set up from the link -> welcome ({r.status_code} {r.text[:120]})")
    check(dc.cookies.get("ft_drv") == "1", "his phone is remembered as a driver phone (opens the driver sign-in)")
    check(dc.get(f"/invite/{tok2}").status_code == 410, "the link works only once")
    r = dc.get("/d/welcome")
    check(r.status_code == 200 and "Sam" in r.text, "welcome page")
    st = driverapp.app_state(sam)
    check(st["state"] == "active" and len(st["passkeys"]) == 1, "the office card shows him active with 1 Face ID")
    check("Sam Testdriver" not in [x["full_name"] for x in auth.users()], "drivers are not in Settings -> Users")

    # ------------------------------------------------------------------ his pages
    r = dc.get("/d/today")
    check(r.status_code == 200 and "SAM-LOADED" in r.text and "In transit" in r.text, "Today: the load he's on now (in transit)")
    check("BOL missing for SAM-DELIV" in r.text, "Today: reminder for the delivered load without a BOL")
    check("Truck T-901" in r.text, "header shows his truck")
    check("SAM-BOOKED" in r.text, "Today: his next load")
    r = dc.get("/d/loads")
    pages = r.text + dc.get("/d/loads?week=next").text + dc.get("/d/loads?week=last").text
    check("SAM-BOOKED" in pages and "SAM-DELIV" in pages, "Loads: his loads by week")
    check("SAM-UNSENT" not in pages, "Loads: a load not sent to him yet is not shown (setting: when we send it)")
    check("KIM-LOAD" not in pages, "Loads: another driver's load is never shown")
    r = dc.get(f"/d/loads/{l_loaded}")
    check(r.status_code == 200 and "Shipper Inc" in r.text and "Receiver LLC" in r.text and "maps.apple.com" in r.text,
          "load page: stops with Navigate")
    allp = pages + r.text + dc.get("/d/today").text + dc.get("/d/settings").text
    check("1777" not in allp and "1,777" not in allp and "Made Up Broker" not in allp,
          "no money and no broker on any driver page")
    r = dc.get(f"/d/loads/{l_loaded}/rc")
    check(r.status_code == 200 and r.headers["content-type"] == "application/pdf" and b"rc-sam-1" in r.content,
          "Rate con opens his RC PDF")
    r = dc.get(f"/d/loads/{l_kim}")
    check("isn't in your app" in r.text and "KIM-LOAD" not in r.text, "another driver's load page: not in your app")
    r = dc.get(f"/d/loads/{l_kim}/rc")
    check(r.headers["content-type"].startswith("text/html") and b"rc-kim-1" not in r.content, "another driver's rate con: no")
    check(f"/d/loads/{l_unsent}" and "SAM-UNSENT" not in dc.get(f"/d/loads/{l_unsent}").text, "an unsent load's page: not shown")

    # ------------------------------------------------------------------ sent vs assigned
    oc.post("/settings/driver-app", data={"subject": "Your {company} app", "body": "Hello {driver_name}, tap {invite_link}",
                                         "days": "30", "sees": "assigned"})
    check(driverapp.sees_loads() == "assigned", "setting saved: drivers see a load when it's assigned")
    pages = "".join(dc.get(f"/d/loads?week={w}").text for w in ("last", "this", "next"))
    check("SAM-UNSENT" in pages and "KIM-LOAD" not in pages, "assigned: the unsent load now shows (still not Kim's)")
    oc.post("/settings/driver-app", data={"subject": "Your {company} app", "body": "Hello {driver_name}, tap {invite_link}",
                                         "days": "30", "sees": "sent"})

    # ------------------------------------------------------------------ office pages are closed to drivers
    r = dc.get("/today", follow_redirects=False)
    check(r.status_code == 303 and r.headers["location"] == "/d/today", "a driver opening an office page goes to his Today")
    for p in ("/settlements", f"/drivers/{sam}", "/settings", "/fleet/drivers"):
        rr = dc.get(p, follow_redirects=False)
        if rr.status_code != 303 or rr.headers["location"] != "/d/today":
            check(False, f"driver can't open {p}")
            break
    else:
        check(True, "driver can't open settlements, driver pages, settings, fleet")
    r = dc.post(f"/drivers/{sam}/app/invite", follow_redirects=False)
    check(r.status_code == 403, "a driver can't send an office form (403)")
    r = dc.post("/settings/driver-app", data={"subject": "x", "body": "{invite_link}"}, follow_redirects=False)
    check(r.status_code == 403, "a driver can't change Settings -> Driver app")

    # ------------------------------------------------------------------ View as driver
    r = oc.get(f"/d/today?driver={sam}")
    check(r.status_code == 200 and "Viewing as Sam Testdriver" in r.text and "SAM-LOADED" in r.text and f"?driver={sam}" in r.text,
          "super admin: View as driver shows his Today (read only, links keep ?driver=)")
    check(oc.get("/d/today", follow_redirects=False).headers.get("location") == "/fleet/drivers",
          "super admin without ?driver= goes to the drivers list")
    with db.conn() as c:
        did = c.execute("SELECT id FROM roles WHERE key = 'dispatcher'").fetchone()["id"]
    uid, _pw = auth.create_user("Dana Dispatch", "dana@example.com", did, admin_id)
    with db.conn() as c:
        c.execute("UPDATE users SET password_hash = %s, totp_secret = %s, must_change_password = FALSE WHERE id = %s",
                  (auth.hash_password("dana long password 1"), auth.seal(_auth.SECRET), uid))
    xc = new_client()
    _auth.login(xc, "dana@example.com", "dana long password 1")
    r = xc.get(f"/d/today?driver={sam}", follow_redirects=False)
    check("SAM-LOADED" not in r.text and "Viewing as" not in r.text, f"a dispatcher can't View as driver ({r.status_code} {r.headers.get('location')})")
    SENT.clear()
    r = xc.post(f"/drivers/{kim}/app/invite", follow_redirects=False)
    check(not SENT and driverapp.app_state(kim)["state"] == "none", f"invites need Edit on Drivers (dispatcher has View) ({r.status_code} {r.headers.get('location')})")

    # ------------------------------------------------------------------ signing in again: Face ID
    dc.cookies.clear()
    dc.cookies.set("ft_drv", "1")
    r = dc.get("/today", follow_redirects=False)
    check(r.status_code == 303 and r.headers["location"].startswith("/d/login"), "a driver phone that's signed out opens the driver sign-in")
    r = dc.get("/d/login")
    check(r.status_code == 200 and "data-passkey-login" in r.text, "driver sign-in: Face ID button")
    r = face_id_login(dc, key)
    check(r.status_code == 200 and r.json().get("next") == "/d/today", f"Face ID signs him in to Today ({r.status_code} {r.text[:100]})")
    check(dc.get("/d/today").status_code == 200, "signed in")

    # ------------------------------------------------------------------ 30 days for drivers (48 h for the office)
    age_session(dc, 3 * 86400)
    check(dc.get("/d/today", follow_redirects=False).status_code == 200, "a driver is still signed in after 3 days without use")
    age_session(dc, 31 * 86400)
    r = dc.get("/d/today", follow_redirects=False)
    check(r.status_code == 303 and r.headers["location"].startswith("/d/login"), "after 30 days without use he signs in again")
    dc.cookies.clear()

    # ------------------------------------------------------------------ backup: a code by email
    ec = new_client()
    SENT.clear()
    r = ec.post("/d/login/email", data={"email": "nobody@example.com"})
    check(r.url.path == "/d/login/code" and not SENT, "an unknown email: same page, nothing sent (no guessing who's a driver)")
    ec = new_client()
    r = ec.post("/d/login/email", data={"email": "SAM@example.com "})
    m = re.search(r"\b(\d{6})\b", SENT[-1][1]) if SENT else None
    check(r.url.path == "/d/login/code" and m, "his email: a 6-digit code is emailed")
    code = m.group(1) if m else "000000"
    bad = "111111" if code != "111111" else "222222"
    for _ in range(5):
        r = ec.post("/d/login/code", data={"code": bad})
    auth._IP_TRIES.clear()       # noqa: SLF001
    r = ec.post("/d/login/code", data={"code": code})
    check(r.status_code == 400 and "didn't work" in r.text, "after 5 wrong tries even the right code stops working")
    ec.post("/d/login/email", data={"email": "sam@example.com"})
    code = re.search(r"\b(\d{6})\b", SENT[-1][1]).group(1)
    auth._IP_TRIES.clear()       # noqa: SLF001
    r = ec.post("/d/login/code", data={"code": code})
    check(r.url.path == "/d/today", "a new code signs him in")
    r = ec.post("/d/login/code", data={"code": code}, follow_redirects=False)
    check(r.status_code in (303, 400) and (r.status_code == 400 or r.headers["location"] != "/d/today"), "a code works once")

    # ------------------------------------------------------------------ turn off / on, inactive driver
    oc.post(f"/drivers/{sam}/app/off")
    check(ec.get("/d/today", follow_redirects=False).status_code == 303, "turn off: he's signed out at once")
    r = face_id_login(new_client(), key)
    check(r.status_code >= 400, "turn off: Face ID doesn't sign him in")
    check(driverapp.app_state(sam)["state"] == "off", "the card says app access is off")
    oc.post(f"/drivers/{sam}/app/on")
    fc = new_client()
    r = face_id_login(fc, key)
    check(r.status_code == 200 and r.json().get("next") == "/d/today", "turn on: his Face ID works again")
    with db.conn() as c:
        c.execute("UPDATE drivers SET active = FALSE WHERE id = %s", (sam,))
    check(fc.get("/d/today", follow_redirects=False).status_code == 303, "an inactive driver is signed out")
    with db.conn() as c:
        c.execute("UPDATE drivers SET active = TRUE WHERE id = %s", (sam,))

    # ------------------------------------------------------------------ the office stays at 48 h
    age_session(oc, 3 * 86400)
    check(oc.get("/today", follow_redirects=False).status_code == 303, "office users still sign in again after 48 hours")

    # ------------------------------------------------------------------ every new route has an area
    for p in ("/d/today", "/d/loads/1/rc", "/invite/abc", "/d/login/code", "/drivers/1/app/invite", "/settings/driver-app"):
        if auth.area_for(p) == "super" and not p.startswith("/settings/"):
            check(False, f"{p} has an area")
    check(auth.area_for("/d/today") == "driver" and auth.area_for("/invite/abc") == "public", "driver pages + invite have their areas")

    # ------------------------------------------------------------------ version
    base = open("app/templates/base.html").read()
    drv = open("app/templates/driver/_base.html").read()
    sw = open("app/static/sw.js").read()
    V = driverapp.VERSION     # later versions keep this test: the same version in every place
    check(f"?v={V}" in base and f"?v={V}" in drv and f"ft-static-{V}'" in sw and "/static/ptr.js" in sw, f"version {V} everywhere")

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
