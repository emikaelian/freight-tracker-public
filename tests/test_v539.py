"""
v5.3.9 tests: Settlements and Factoring buttons work without reloading the page (the page marks itself data-soft; app.js
sends the form in the background and puts the new <main> in place). The server works exactly as before - a form sent
in the background gets the same redirect + page. The real clicks are checked in tests/soft_browser_check.py (Playwright).

    DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/t_v539 python -m tests.test_v539
"""
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols539-")
for _k in ("GEMINI_API_KEY", "MAPS_PROVIDER", "SMS_URL", "TEST_MODE", "BOL_WATCH_FOLDER_ID", "TELEGRAM_BOT_TOKEN", "MAIL_USER"):
    os.environ.pop(_k, None)

from app import db, driverapp, money  # noqa: E402

FAILS = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


db.init_schema()
TZ = money.TZ
WS = money.week_start(money.today()) - timedelta(days=21)
with db.conn() as c:
    c.execute("TRUNCATE settlements, settlement_lines, escrow_moves, bols, stops, loads, files, drivers, check_order RESTART IDENTITY CASCADE")
    c.execute("INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
    c.execute("""INSERT INTO settings (key, value) VALUES ('pay_bol_rule_from', '2020-01-01T00:00:00-06:00')
                 ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""")
    amy = c.execute("INSERT INTO drivers (name, folder_id, dispatch_pct) VALUES ('Amy Testdriver', 'f-a', 10) RETURNING id").fetchone()["id"]
    for bill, day, amt in (("TST-1", 1, 1000), ("TST-2", 2, 3000)):
        lid = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, broker_name, loaded_at, delivered_at)
                           VALUES (%s, %s, %s, %s, %s, 'MADE UP BROKER', now(), now()) RETURNING id""",
                        (amy, bill, WS + timedelta(days=day), WS + timedelta(days=day + 1), amt)).fetchone()["id"]
        c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 1, 'pickup', 'TESTVILLE', 'TX', %s)", (lid, WS))
        sd = c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 2, 'drop', 'SAMPLETON', 'CO', %s) RETURNING id",
                       (lid, WS + timedelta(days=day + 1))).fetchone()["id"]
        c.execute("INSERT INTO bols (load_id, stop_id, source, status, decided_at) VALUES (%s, %s, 'upload', 'accepted', %s)",
                  (lid, sd, datetime.combine(WS + timedelta(days=day + 1), datetime.min.time(), TZ).replace(hour=12)))

from fastapi.testclient import TestClient  # noqa: E402
from app.web import app  # noqa: E402
from tests._auth import login as _login  # noqa: E402
cl = TestClient(app, headers={"Origin": "http://testserver"})
_login(cl)

# ---- which pages work in place
pages = {f"/settlements?week={WS.isoformat()}&driver={amy}": '/settlements /settlements/totals',
         "/settlements/totals": '/settlements /settlements/totals', "/factoring": '/factoring'}
for url, val in pages.items():
    h = cl.get(url).text
    check(f'<main data-soft="{val}">' in h, f"{url.split('?')[0]}: <main data-soft> (buttons work in place)")
for url in ("/account",):      # v5.3.10 / 5.3.11: the other pages moved in (test_v5310, test_v5311)
    check("<main>" in cl.get(url).text, f"{url}: not yet (opens as before)")

# ---- a form sent in the background gets the same answer as before (redirect → the page with its message)
r = cl.post(f"/settlements/{amy}/{WS.isoformat()}/sort", data={"col": "amount"}, headers={"X-FT-Soft": "1"}, follow_redirects=False)
check(r.status_code in (302, 303) and "/settlements?week=" in r.headers["location"], "sort: the same redirect as before")
with db.conn() as c:
    check(c.execute("SELECT rev_sort FROM settlements WHERE driver_id = %s AND week_start = %s", (amy, WS)).fetchone()["rev_sort"]
          .startswith("amount"), "…and the order is saved on the server (the sheet, PDF and Send use it)")
r = cl.post(f"/settlements/{amy}/{WS.isoformat()}/paid", data={"on": "1"}, headers={"X-FT-Soft": "1"})
check(money.is_paid(amy, WS) and '<main data-soft=' in r.text and 'class="flash' in r.text,
      "Mark paid in the background: paid; the page that comes back has its message (shown in place)")

# ---- app.js: the mechanism and the page scripts that come back to life after a swap
js = open("app/static/app.js").read()
check("window.ftSoft" in js and "main[data-soft]" in js and "new DOMParser()" in js and "history.pushState" in js,
      "app.js: forms + links inside the page are sent in the background and the new page part is put in place")
check("window.addEventListener('submit'" in js and "e.defaultPrevented" in js, "…after the page's own checks (Are you sure? …)")
check("if (busy) return;" in js and "b.disabled = true" in js, "…one at a time (no double Send & pay)")
check("isFile(u)" in js and "content-disposition" in js, "…files (.pdf, .xlsx) open as before; a zip comes back as a download")
check("htmx.process(nm)" in js and "window.ftPage.run()" in js, "…the new part gets its scripts (htmx, tick boxes, drag, ⋮)")
fact = js[js.index("v5.2.5 Factoring: tick boxes"):js.index("v5.3.4 / v5.3.5 Settlements")]
sett = js[js.index("v5.3.4 / v5.3.5 Settlements"):js.index("v5.3.9: buttons work without reloading")]
check("location.reload()" not in fact and "location.reload()" not in sett and fact.count("window.ftSoft.reload()") == 2
      and "window.ftSoft.reload()" in sett, "dragging ⋮⋮ (Factoring, Settlements) redraws in place, no reload")
check("window.ftPage.add(function (signal)" in fact and "window.ftPage.add(function (signal)" in sett and "}, on);" in sett,
      "their listeners on the page are replaced after a swap (not doubled)")
check('onchange="this.form.submit()"' not in open("app/templates/factoring.html").read(), "Factoring phone Sort list: requestSubmit (works in place)")
css = open("app/static/style.css").read()
check("html.ft-busy main[data-soft]" in css and "pointer-events: none" in css, "while it works: the page dims, no clicks in between")
check('{% block main_attrs %}' in open("app/templates/base.html").read(), "base.html: pages mark themselves")

V = driverapp.VERSION
check(tuple(map(int, V.split("."))) >= (5, 3, 9) and f"?v={V}" in open("app/templates/base.html").read()
      and f"ft-static-{V}" in open("app/static/sw.js").read(), "version 5.3.9 or later")

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
