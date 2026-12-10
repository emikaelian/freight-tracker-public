"""
v5.3.10 tests: buttons without a page reload, part 2 - Loads, the load page, Today, BOLs, Fuel, a driver's page, Fleet
tabs (not the map). Their own scripts come back after a swap (a page's <script> blocks run again, the map's files are
added to <head>, the side panel / BOL preview / chat box / sound boxes bind to the new page). The server is unchanged.
The real clicks: tests/soft_browser_check.py (Playwright).

    DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/t_v5310 python -m tests.test_v5310
"""
import os
import re
import sys
import tempfile
from datetime import timedelta

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols5310-")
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
    c.execute("INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
    d = c.execute("INSERT INTO drivers (name, folder_id, dispatch_pct) VALUES ('Amy Testdriver', 'f-a', 10) RETURNING id").fetchone()["id"]
    lid = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, broker_name)
                       VALUES (%s, 'TST-1', %s, %s, 1000, 'MADE UP BROKER') RETURNING id""", (d, T, T + timedelta(days=1))).fetchone()["id"]
    c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date, lat, lng) VALUES (%s, 1, 'pickup', 'TESTVILLE', 'TX', %s, 32.7, -97.1)", (lid, T))
    c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date, lat, lng) VALUES (%s, 2, 'drop', 'SAMPLETON', 'CO', %s, 39.7, -104.9)",
              (lid, T + timedelta(days=1)))

from fastapi.testclient import TestClient  # noqa: E402
from app.web import app  # noqa: E402
from tests._auth import login as _login  # noqa: E402
cl = TestClient(app, headers={"Origin": "http://testserver"})
_login(cl)


def soft(url):
    m = re.search(r'<main data-soft="([^"]*)">', cl.get(url).text)
    return m.group(1) if m else None


# ---- which pages work in place now (and what their own views are)
check(soft("/loads") == "/loads" and soft("/loads?tab=road") == "/loads", "Loads (all tabs)")
check(soft(f"/loads/{lid}") == f"/loads/{lid}", "the load page (its own address)")
check(soft("/today") == "/today", "Today")
check(soft("/bols") == "/bols", "BOLs")
check(soft("/settlements/fuel") == "/settlements/fuel", "Fuel reports")
check(soft(f"/drivers/{d}") == f"/drivers/{d}", "a driver's page")
check(soft("/fleet/drivers") == soft("/fleet/trucks") == "/fleet/drivers /fleet/trucks /fleet/trailers", "Fleet → Drivers / Trucks / Trailers")
check(soft("/fleet/map") is None, "Fleet map: not in place (the map is made once and refreshes itself)")
check(soft("/account") is None, "My account: stays a normal page (Face ID / sign-in setup)")

# ---- the load page's map script is inside <main>: it runs again after a swap
h = cl.get(f"/loads/{lid}").text
main = h[h.index("<main"):h.index("</main>")]
check("L.map('map'" in main and "/static/vendor/leaflet/leaflet.js" in main and "leaflet.css" in h[:h.index("<main")],
      "load page: the map's script is in <main> (runs again), its style in <head> (added when missing)")

js = open("app/static/app.js").read()
soft_js = js[js.index("v5.3.9: buttons work without reloading"):]
check("function runScripts(root)" in soft_js and "function headAssets(doc)" in soft_js and "text/x-ft-wait" in soft_js,
      "app.js: a swap adds the new page's <head> files and runs its own scripts, in order")
check("htmxEvent('htmx:beforeSwap', old)" in soft_js and "htmxEvent('htmx:afterSwap', nm)" in soft_js,
      "…the open row / panel / calendar day is kept like after a live refresh")
check("window.__ftBaseTitle = doc.title" in soft_js and "window.__ftBaseTitle" in js[:js.index("v4.6.0: chat with drivers")],
      "…the tab title (with its (2) count) follows the new page")
peek = js[js.index("v4.8: Loads - a click on a row"):js.index("v4.8: BOLs - a click on a BOL")]
pv = js[js.index("v4.8: BOLs - a click on a BOL"):js.index("v5.0: installable web app")]
check("window.ftPage.add(function (signal)" in peek and "}, o);" in peek, "Loads side panel: bound again after a swap")
check("window.ftPage.add(function (signal)" in pv and "}, o);" in pv, "BOL preview: bound again after a swap")
chat = js[js.index("v4.6.0: chat with drivers"):js.index("v4.6.6: send many loads")]
check("var nbox = document.getElementById('chat-msgs');" in chat and chat.count("window.ftPage.add(") == 2,
      "chat box + its Send form: bound again after a swap (never twice)")
check(js.count("window.ftPage.run();") == 2, "the page scripts run once at the start (and after each swap)")
bol = js[js.index("v4.4.0: BOLs to review"):js.index("v4.4.0: [data-copy")]
check("setTimeout(function () { if (window.ftSoft) window.ftSoft.reload(); else location.reload(); }, 600)" in bol, "a new BOL on the BOLs page: the list redraws in place")
check("form.submit(); });" not in open("app/templates/_loads_all.html").read(), "Loads filters: requestSubmit (works in place)")

V = driverapp.VERSION
check(tuple(map(int, V.split("."))) >= (5, 3, 10) and f"?v={V}" in open("app/templates/base.html").read()
      and f"ft-static-{V}" in open("app/static/sw.js").read(), "version 5.3.10 or later")

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
