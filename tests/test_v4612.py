"""
v4.6.12 tests: the settlement page with Mon-Sun weeks by pickup and BOLs by Tue 2 PM - Why on this check, BOL in,
Not on this check + Pay up front, + Add a load, Move…, the ⏰ warning before 2 PM; the load page's check; Factoring by day;
old Tuesday weeks moved to Mondays.
Run:  DATABASE_URL=postgresql://... python -m tests.test_v4612
"""
import os
import tempfile
from datetime import datetime, timedelta

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols4612-")
for _k in ("GEMINI_API_KEY", "MAPS_PROVIDER", "SMS_URL", "TEST_MODE", "BOL_WATCH_FOLDER_ID", "TELEGRAM_BOT_TOKEN", "MAIL_USER"):
    os.environ.pop(_k, None)

from app import db, money  # noqa: E402


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        raise SystemExit(1)


def q(sql, *a):
    with db.conn() as c:
        return c.execute(sql, a).fetchall()


db.init_schema()
TZ = money.TZ
now = datetime.now(TZ)
cw = money.week_start(now.date())          # this week (Mon)
pw = cw - timedelta(days=7)                # last week
with db.conn() as c:
    c.execute("TRUNCATE settlements, settlement_lines, bols, stops, loads, files, drivers RESTART IDENTITY CASCADE")
    c.execute("""INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""")
    c.execute("""INSERT INTO settings (key, value) VALUES ('pay_bol_rule_from', '2020-01-01T00:00:00-06:00')
                 ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""")
    al = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Alfred Chandler', 'f-a') RETURNING id").fetchone()["id"]


def mk(bill, pickup, bol_at=None, status="delivered", amount=1500):
    with db.conn() as c:
        lid = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, broker_name, loaded_at, delivered_at)
                           VALUES (%s, %s, %s, %s, %s, 'Landstar', CASE WHEN %s THEN now() END, CASE WHEN %s THEN now() END) RETURNING id""",
                        (al, bill, pickup, pickup + timedelta(days=1), amount, status != "booked", status == "delivered")).fetchone()["id"]
        c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 1, 'pickup', 'FORT WORTH', 'TX', %s)", (lid, pickup))
        sd = c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 2, 'drop', 'DENVER', 'CO', %s) RETURNING id",
                       (lid, pickup + timedelta(days=1))).fetchone()["id"]
        if bol_at:
            c.execute("INSERT INTO bols (load_id, stop_id, source, status, decided_at) VALUES (%s, %s, 'upload', 'accepted', %s)", (lid, sd, bol_at))
    return lid


a = mk("2920657", pw + timedelta(days=1), datetime.combine(pw + timedelta(days=2), datetime.min.time(), TZ).replace(hour=9))
b = mk("3061120", pw + timedelta(days=5), None, status="loaded")          # last week, on the road
c_ = mk("3070055", cw + timedelta(days=8), None, status="booked")          # next week, booked
d = mk("2871002", pw - timedelta(days=6), datetime.combine(pw, datetime.min.time(), TZ).replace(hour=10))   # 2 weeks ago, BOL in its own week

from fastapi.testclient import TestClient  # noqa: E402

from app.web import app  # noqa: E402

cl = TestClient(app)
from tests._auth import login as _login  # v5.0: email + password, then the authenticator code
_login(cl)
h = cl.get(f"/settlements?week={pw.isoformat()}&driver={al}").text
check('title="BOL in ' in h and "Why on this check" not in h and "⋮" in h, "revenues: BOL time on the load # (v4.6.13: no BOL in / Why columns, ⋮ menu)")
check("Not on this check" in h and "3061120" in h and "Pay up front" in h, "Not on this check: last week's load on the road, Pay up front")
check("+ Add a load to this check" in h and "3070055" in h, "+ Add a load: his load from another week")
check(f"Mon {pw:%m/%d}" in h and "Sun" in h and "paid Wed" in h, "week label Mon–Sun, paid Wed (v4.6.13)")
before = now < money.deadline(pw)
check(("still waiting for" in h) == before, f"⏰ warning only before Tue 2 PM (before now: {before})")

r = cl.post(f"/settlements/{al}/{pw.isoformat()}/move", data={"load_id": b, "to": "this", "note": "driver asked"}, follow_redirects=False)
lw = money.load_week(b)
check(r.status_code in (302, 303) and lw["week"] == pw and lw["up_front"] and lw["pay_note"] == "driver asked", "Pay up front: on this check, no BOL needed")
h = cl.get(f"/settlements?week={pw.isoformat()}&driver={al}").text
check("paid up front" in h and "driver asked" in h, "the check shows it's up front, with why")

cl.post(f"/settlements/{al}/{pw.isoformat()}/move", data={"load_id": c_, "to": "this"}, follow_redirects=False)
check(money.load_week(c_)["week"] == pw, "+ Add a load: next week's load on this check")
cl.post(f"/settlements/{al}/{pw.isoformat()}/move", data={"load_id": a, "to": "next", "note": "wrong week"}, follow_redirects=False)
check(money.load_week(a)["week"] == cw and money.load_week(a)["moved"], "Move… → next week, tagged moved")
cl.post(f"/settlements/{al}/{pw.isoformat()}/move", data={"load_id": a, "to": "back"}, follow_redirects=False)
check(money.load_week(a)["week"] == pw and not money.load_week(a)["moved"], "Move… → back to its own week")

h = cl.get(f"/loads/{b}").text
check("Driver's check:" in h and f"week of {pw:%m/%d}" in h and "up front" in h, "load page: which check it's on")
h = cl.get(f"/loads/{c_}").text
check("Driver's check:" in h, "load page: shows the check for a moved booked load")

h = cl.get("/factoring?view=wait").text
check("3061120" in h and "Paid up front, still on the road" in h, "Factoring → Waiting for BOL: the up-front load")
h = cl.get("/factoring").text
check("2920657" in h and "2871002" in h and "Ready to upload" in h, "Factoring → Ready to upload")

# old Tuesday weeks (v4.5 data) move to the Monday before
tue = pw + timedelta(days=1)
with db.conn() as c:
    c.execute("UPDATE loads SET pay_week = %s WHERE id = %s", (tue, d))
    c.execute("INSERT INTO settlements (driver_id, week_start) VALUES (%s, %s)", (al, tue))
db.init_schema()
check(q("SELECT pay_week FROM loads WHERE id = %s", d)[0]["pay_week"] == pw
      and q("SELECT 1 FROM settlements WHERE driver_id = %s AND week_start = %s", al, pw), "old Tuesday weeks → Mondays")
print("ALL PASS")
