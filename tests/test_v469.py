"""
v4.6.9 tests: the Week sheet (a card per driver A-Z for the pay week: PU / AMOUNT / DEL + total, Excel), the Today list
for the rest of the week / next week, the view switch that remembers the last view, and Send loads… on every view.
Run:  DATABASE_URL=postgresql://... python -m tests.test_v469
"""
import io
import os
import tempfile
from datetime import timedelta

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols469-")
os.environ["CHAT_DIR"] = tempfile.mkdtemp(prefix="chat469-")
os.environ["TELEGRAM_BOT_TOKEN"] = "123:TEST-TOKEN"
os.environ["MAIL_USER"] = "me@example.com"
os.environ["MAIL_PASSWORD"] = "abcd efgh ijkl mnop"
for _k in ("GEMINI_API_KEY", "MAPS_PROVIDER", "SMS_URL", "TEST_MODE", "BOL_WATCH_FOLDER_ID"):
    os.environ.pop(_k, None)

from app import board, db, mailer, telegram  # noqa: E402


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        raise SystemExit(1)


def q(sql, *a):
    with db.conn() as c:
        return c.execute(sql, a).fetchall()


telegram.call = lambda method, files=None, http_timeout=30, **p: {"message_id": 1, "username": "ft_test_bot"}


class FakeSMTP:
    def __init__(self, *a, **k): pass
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def starttls(self, context=None): pass
    def login(self, u, p): pass
    def send_message(self, m, to_addrs=None): pass


mailer.smtplib.SMTP = FakeSMTP

db.init_schema()
t = board.today()
ws = board.week_start(t)
check(ws.weekday() == 0 and ws <= t < ws + timedelta(days=7), f"the week starts on the Monday on or before today ({ws})")
with db.conn() as c:
    c.execute("TRUNCATE bols, driver_messages, stops, loads, files, drivers, driver_away RESTART IDENTITY CASCADE")
    c.execute("""INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01')
                 ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""")
    zed = c.execute("INSERT INTO drivers (name, folder_id, email) VALUES ('Zane Zimmer', 'f-z', 'z@example.com') RETURNING id").fetchone()["id"]
    abe = c.execute("INSERT INTO drivers (name, folder_id, email) VALUES ('Arnold Bagwell', 'f-a', 'a@example.com') RETURNING id").fetchone()["id"]
    c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Mike Idle', 'f-m')")
    c.execute("INSERT INTO drivers (name, folder_id, active) VALUES ('Old Gone', 'f-o', FALSE)")


def mk(driver, bill, day, amt, status="booked", city="DENVER", st="CO", dcity="MESQUITE", dst="TX"):
    with db.conn() as c:
        lid = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, broker_name,
                                              loaded_at, delivered_at)
                           VALUES (%s, %s, %s, %s, %s, 'Landstar', CASE WHEN %s THEN now() END, CASE WHEN %s THEN now() END)
                           RETURNING id""",
                        (driver, bill, day, day + timedelta(days=1), amt, status in ("loaded", "delivered"), status == "delivered")).fetchone()["id"]
        c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 1, 'pickup', %s, %s, %s)", (lid, city, st, day))
        c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 2, 'drop', %s, %s, %s)", (lid, dcity, dst, day + timedelta(days=1)))
    return lid


a1 = mk(abe, "7001", ws, 2850, "delivered")
a2 = mk(abe, "7002", ws + timedelta(days=3), 3100)
z1 = mk(zed, "7003", ws + timedelta(days=2), 1900, "loaded", "LEXINGTON", "NE", "FORT WORTH", "TX")
nd = mk(None, "7004", ws + timedelta(days=4), 1500)
nxt = mk(zed, "7005", ws + timedelta(days=8), 2200)            # next week
old = mk(zed, "7006", ws - timedelta(days=2), 999)              # last week

sh = board.week_sheet(ws)
names = [cd["name"] for cd in sh["cards"]]
check(names == ["Arnold Bagwell", "Mike Idle", "Zane Zimmer", "No driver yet"], f"cards A→Z, active only, loads with no driver last: {names}")
ab = sh["cards"][0]
check([x["id"] for x in ab["loads"]] == [a1, a2] and ab["total"] == 5950, "a driver's loads of the week in pickup order + total")
check(ab["loads"][0]["pu"] == "Denver, CO" and ab["loads"][0]["dr"] == "Mesquite, TX", "PU / DEL places")
check(sh["total"] == 2850 + 3100 + 1900 + 1500 and sh["n"] == 4, "week total and count (not last week, not next week)")
check(not sh["cards"][1]["loads"] and sh["cards"][3]["note"] == "assign a driver", "a driver with nothing still has his card; no-driver card says so")
sh2 = board.week_sheet(ws + timedelta(days=7))
check([x["id"] for cd in sh2["cards"] for x in cd["loads"]] == [nxt] and not sh2["this_week"], "next week's sheet")

from fastapi.testclient import TestClient  # noqa: E402

from app.web import app  # noqa: E402

cl = TestClient(app)
from tests._auth import login as _login  # v5.0: email + password, then the authenticator code
_login(cl)

# v5.3.7: the Week sheet moved to Reports → Week sheet (only loads sent to the driver or already Loaded / Delivered)
h = cl.get("/today?view=sheet", follow_redirects=True).text
check("Week sheet · week" in h and "ARNOLD BAGWELL" in h and "ZANE ZIMMER" in h, "/today?view=sheet opens Reports → Week sheet")
check("MIKE IDLE" not in h and "No driver yet".upper() not in h, "no card for a driver with nothing sent, none for loads with no driver")
check("$2,850" in h and "$3,100" not in h and "$4,750" in h, "only loaded / delivered (not sent yet = not there); week total of those")
check(h.index("ARNOLD BAGWELL") < h.index("ZANE ZIMMER"), "A→Z on the page")
check(f'href="/reports/weeksheet?date={(ws + timedelta(days=7)).isoformat()}"' in h, "Next › goes to next week")
check("Week sheet" not in cl.get("/today?view=today").text.split('class="view-switch"')[1][:800], "no Week sheet tab on Today")
r = cl.get(f"/today/sheet.xlsx?date={ws.isoformat()}")
check(r.status_code == 200 and r.content[:2] == b"PK", "Excel download (the old link too)")
from openpyxl import load_workbook  # noqa: E402
wb = load_workbook(io.BytesIO(r.content))
vals = [c.value for row in wb.active.iter_rows() for c in row if c.value is not None]
check("ARNOLD BAGWELL" in vals and "PU" in vals and "AMOUNT" in vals and 2850 in vals and 3100 not in vals, "Excel: names, PU / AMOUNT / DEL, only sent")

# view switch remembers the last view (only from the switch)
cl.cookies.clear()
from tests._auth import login as _login  # v5.0: email + password, then the authenticator code
_login(cl)
h = cl.get("/today").text
check("Today ·" in h, "first time: Today")
cl.get("/today?view=preloads&rv=1")
h = cl.get("/today").text
check("<h1>Preloads</h1>" in h, "/today opens the last view picked in the switch")
cl.get("/today?view=calendar")
check("<h1>Preloads</h1>" in cl.get("/today").text, "a link without the switch doesn't change it")
cl.get("/today?view=today&rv=1")
check("Today ·" in cl.get("/today").text, "back to Today")

# Today list: the rest of the week, next week
h = cl.get("/today?view=today&days=two").text
check("Show the rest of this week" in h or (t + timedelta(days=2)) >= ws + timedelta(days=7), "Today + Tomorrow: the button to show the rest")
check('class="days-pick"' in h and "Next week ▾" in h, "Days switch + Next week button")
h = cl.get("/today?days=next").text
days_shown = [(t + timedelta(days=i)) for i in range(2, 14) if (t + timedelta(days=i)) < ws + timedelta(days=14)]
check(all(f'id="day-{d.isoformat()}"' in h for d in days_shown), f"+ Next week: a list per day to the end of next week ({len(days_shown)} days)")
check("· next week" in h and 'next-week' in h, "next week's days are marked")
check(f"/loads/{nxt}" in h and 'id="sa-day-' in h, "next week's load is listed, with Send loads per day")
check("Hide next week" in cl.get("/today").text, "the choice is remembered")
cl.get("/today?view=drivers&rv=1")
check("Today ·" in cl.get("/today?days=two").text, "picking days opens the Today list even when another view is remembered")

# Send loads… on Week by driver and Preloads
h = cl.get(f"/today?view=drivers&date={ws.isoformat()}").text
check('id="sa-week"' in h and "sa-listsec" in h, "Week by driver: Send loads… list")
h = cl.get("/today?view=preloads").text
check("Preloads" in h, "Preloads page still renders")
print("ALL PASS")
