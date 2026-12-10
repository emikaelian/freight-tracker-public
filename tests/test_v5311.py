"""
v5.3.11 tests: buttons without a page reload, part 3 - Settings (+ Users, Roles, Sign-in log, ELD, Driver app, Backup),
Reports + Week sheet, Chat (Messages), Shipper list, Rate cons, New load, Edit load; Compact follows a swap; the search list
shows over the Fleet map (owner, 11/04); the driver's phone first on his page (owner, 11/04). My account stays a normal page.

    DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/t_v5311 python -m tests.test_v5311
"""
import os
import re
import sys
import tempfile
from datetime import timedelta

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols5311-")
for _k in ("GEMINI_API_KEY", "MAPS_PROVIDER", "SMS_URL", "TEST_MODE", "BOL_WATCH_FOLDER_ID", "TELEGRAM_BOT_TOKEN", "MAIL_USER"):
    os.environ.pop(_k, None)

from app import db, driverapp, money  # noqa: E402

FAILS = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


db.init_schema()
T = money.today()
with db.conn() as c:
    c.execute("TRUNCATE bols, stops, loads, files, drivers, trucks RESTART IDENTITY CASCADE")
    d = c.execute("INSERT INTO drivers (name, folder_id, dispatch_pct, phone) VALUES ('Amy Testdriver', 'f-a', 10, '555-010-0199') RETURNING id").fetchone()["id"]
    n = c.execute("INSERT INTO drivers (name, folder_id, dispatch_pct) VALUES ('Nophone Person', 'f-n', 10) RETURNING id").fetchone()["id"]
    lid = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, broker_name)
                       VALUES (%s, 'TST-1', %s, %s, 1000, 'MADE UP BROKER') RETURNING id""", (d, T, T + timedelta(days=1))).fetchone()["id"]

from fastapi.testclient import TestClient  # noqa: E402
from app.web import app  # noqa: E402
from tests._auth import login as _login  # noqa: E402
cl = TestClient(app, headers={"Origin": "http://testserver"})
_login(cl)


def soft(url):
    m = re.search(r'<main data-soft="([^"]*)">', cl.get(url).text)
    return m.group(1) if m else None


SET = "/settings /settings/users /settings/roles /settings/log /settings/eld /settings/driver-app /settings/backup"
for u in ("/settings", "/settings/users", "/settings/roles", "/settings/log", "/settings/eld", "/settings/driver-app", "/settings/backup"):
    check(soft(u) == SET, f"{u}: in place (its links to the other Settings pages too)")
check(soft("/reports") == soft("/reports/weeksheet") == "/reports /reports/weeksheet", "Reports + Week sheet")
check(soft("/messages") == "/messages", "Chat (Messages)")
check(soft("/shipper-list") == "/shipper-list", "Shipper list")
check(soft("/files") == "/files", "Rate cons")
check(soft("/loads/new") == "/loads/new", "New load")
check(soft(f"/loads/{lid}/edit") == f"/loads/{lid}/edit", "Edit load")
check(soft("/account") is None and soft("/fleet/map") is None, "My account and Fleet → Map stay normal pages")
check('onchange="this.form.submit()"' not in open("app/templates/files.html").read(), "Rate cons: its lists send in place (requestSubmit)")

# ---- Compact follows a swap (it's on <body>)
js = open("app/static/app.js").read()
check("document.body.classList.toggle('compact', doc.body.classList.contains('compact'))" in js, "Settings → Compact: the whole page follows without a reload")

# ---- the search list over the Fleet map
css = open("app/static/style.css").read()
check(re.search(r"\.fm-page \{ isolation: isolate; \}", css) is not None,
      "Fleet map: the map's layers stay inside the map box (the search suggestions show on top)")

# ---- the driver's phone first
h = cl.get(f"/drivers/{d}").text
sub = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", h[h.index('<p class="ph-sub">'):h.index("</p>", h.index('<p class="ph-sub">'))])).strip()
check(sub.startswith("555-010-0199 · no truck · no trailer · dispatch 10%") and sub.count("555-010-0199") == 1, f"driver's page: the phone first ({sub[:50]}…)")
check('href="tel:555-010-0199"' in h, "…still a call link")
h = cl.get(f"/drivers/{n}").text
sub = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", h[h.index('<p class="ph-sub">'):h.index("</p>", h.index('<p class="ph-sub">'))])).strip()
check(sub.startswith("no truck · no trailer"), "no phone saved: starts with the truck as before")

V = driverapp.VERSION
check(tuple(map(int, V.split("."))) >= (5, 3, 11) and f"?v={V}" in open("app/templates/base.html").read()
      and f"ft-static-{V}" in open("app/static/sw.js").read(), "version 5.3.11 or later")

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
