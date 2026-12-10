"""
v5.3.7 tests: Reports → Week sheet - the week sheet moved from Today: only loads sent to their driver (or already Loaded /
Delivered), no card for a driver with none (away all week), a driver away part of the week keeps his sent loads,
Excel / Print, the old links open it. All data is made up.

    DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/t_v537 python -m tests.test_v537
"""
import io
import os
import sys
import tempfile
from datetime import timedelta

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols537-")
for _k in ("GEMINI_API_KEY", "MAPS_PROVIDER", "SMS_URL", "TEST_MODE", "BOL_WATCH_FOLDER_ID", "TELEGRAM_BOT_TOKEN", "MAIL_USER"):
    os.environ.pop(_k, None)

from app import auth, board, db, driverapp  # noqa: E402

FAILS = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


db.init_schema()
t = board.today()
ws = board.week_start(t)
with db.conn() as c:
    c.execute("TRUNCATE driver_messages, driver_away, stops, loads, drivers RESTART IDENTITY CASCADE")
    c.execute("INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
    amy = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Amy Sent', 'f-a') RETURNING id").fetchone()["id"]
    bob = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Bob Unsent', 'f-b') RETURNING id").fetchone()["id"]
    cal = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Cal Away', 'f-c') RETURNING id").fetchone()["id"]
    dee = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Dee Partly', 'f-d') RETURNING id").fetchone()["id"]


def mk(d, bill, day, amt, status="booked", sent_to=None):
    with db.conn() as c:
        lid = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, broker_name, loaded_at, delivered_at)
                           VALUES (%s, %s, %s, %s, %s, 'MADE UP', CASE WHEN %s THEN now() END, CASE WHEN %s THEN now() END) RETURNING id""",
                        (d, bill, day, day + timedelta(days=1), amt, status in ("loaded", "delivered"), status == "delivered")).fetchone()["id"]
        c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 1, 'pickup', 'TESTVILLE', 'TX', %s)", (lid, day))
        c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 2, 'drop', 'SAMPLETON', 'CO', %s)", (lid, day + timedelta(days=1)))
        if sent_to:
            c.execute("""INSERT INTO driver_messages (load_id, driver_id, kind, ok, sent_at, channel)
                         VALUES (%s, %s, 'load', TRUE, now(), 'email')""", (lid, sent_to))
    return lid


a1 = mk(amy, "TST-1", ws + timedelta(days=1), 1000, sent_to=amy)          # sent, booked
a2 = mk(amy, "TST-2", ws + timedelta(days=2), 2000, "delivered")          # delivered (sent before)
a3 = mk(amy, "TST-3", ws + timedelta(days=3), 3000)                       # not sent
b1 = mk(bob, "TST-4", ws + timedelta(days=1), 4000)                       # not sent
b2 = mk(bob, "TST-5", ws + timedelta(days=2), 5000, sent_to=amy)          # sent to another driver, then given to Bob
d1 = mk(dee, "TST-6", ws + timedelta(days=4), 6000, sent_to=dee)          # sent, Dee away Mon-Wed
with db.conn() as c:
    for d, a, b in ((cal, ws, ws + timedelta(days=7)), (dee, ws, ws + timedelta(days=3))):
        c.execute("INSERT INTO driver_away (driver_id, start_date, back_on) VALUES (%s, %s, %s)", (d, a, b))

sh = board.sent_week_sheet(ws)
cards = {cd["name"]: [x["id"] for x in cd["loads"]] for cd in sh["cards"]}
check(cards.get("Amy Sent") == [a1, a2], "sent + delivered loads; the one not sent isn't there")
check("Bob Unsent" not in cards, "a driver with nothing sent to him: no card (a load sent to someone else doesn't count)")
check("Cal Away" not in cards, "away all week: no card")
check(cards.get("Dee Partly") == [d1], "away part of the week: his sent load stays")
check(sh["total"] == 1000 + 2000 + 6000 and sh["n"] == 3, "totals count only what's on the sheet")
check(all(not cd["note"] for cd in sh["cards"]), "no 'needs a load' / away notes")

from fastapi.testclient import TestClient  # noqa: E402
from app.web import app  # noqa: E402
from tests._auth import login as _login  # noqa: E402
cl = TestClient(app)
_login(cl)
h = cl.get("/reports").text
check('href="/reports/weeksheet"' in h and ">Week sheet</a>" in h, "Reports: the Week sheet button")
h = cl.get("/reports/weeksheet").text
check("Week sheet · week" in h and "AMY SENT" in h and "DEE PARTLY" in h and "BOB UNSENT" not in h and "CAL AWAY" not in h, "the page")
check("$9,000" in h and "Send loads" not in h and "not sent yet" not in h and "sa-box" not in h, "week total; no Send loads / not sent / tick boxes")
check(">Excel</a>" in h and "window.print()" in h and "/reports/weeksheet?date=" in h, "Excel, Print, ‹ Prev / Next ›")
r = cl.get("/today?view=sheet", follow_redirects=False)
check(r.status_code == 303 and r.headers["location"].startswith("/reports/weeksheet"), "the old Week sheet link opens Week sheet")
r = cl.get(f"/reports/weeksheet.xlsx?date={ws.isoformat()}")
from openpyxl import load_workbook  # noqa: E402
vals = [c.value for row in load_workbook(io.BytesIO(r.content)).active.iter_rows() for c in row if c.value is not None]
check(r.status_code == 200 and "AMY SENT" in vals and "Thu Testville, TX" not in vals and 4000 not in vals and 6000 in vals, "Excel: only what's on the sheet")
check(auth.area_for("/reports/weeksheet") == "reports" and auth.area_for("/reports/weeksheet.xlsx") == "reports", "in the reports area")
V = driverapp.VERSION
check(V.startswith("5.") and f"?v={V}" in open("app/templates/base.html").read()
      and f"ft-static-{V}" in open("app/static/sw.js").read(), "version 5.3.7 or later")
print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
