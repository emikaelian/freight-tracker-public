"""
v4.8.7 tests: a load Factoring counts as "Waiting for BOL" (marked delivered / paid up front, no BOL) is on the BOLs page's
Waiting for BOL list too, with why.
Run:  DATABASE_URL=postgresql://... python -m tests.test_v487
"""
import os
import tempfile
from datetime import datetime, timedelta

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols487-")
for _k in ("GEMINI_API_KEY", "MAPS_PROVIDER", "SMS_URL", "TEST_MODE", "BOL_WATCH_FOLDER_ID", "TELEGRAM_BOT_TOKEN", "MAIL_USER"):
    os.environ.pop(_k, None)

from app import bols, db, money  # noqa: E402


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        raise SystemExit(1)


db.init_schema()
T = money.today()
with db.conn() as c:
    c.execute("TRUNCATE settlements, settlement_lines, bols, stops, loads, files, drivers RESTART IDENTITY CASCADE")
    c.execute("INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
    c.execute("""INSERT INTO settings (key, value) VALUES ('pay_bol_rule_from', '2020-01-01T00:00:00-06:00')
                 ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""")
    d = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Test Driver', 'f-t') RETURNING id").fetchone()["id"]


def mk(bill, pu, delivered=False, loaded=True, pay_week=None):
    with db.conn() as c:
        lid = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, loaded_at, delivered_at, pay_week)
                           VALUES (%s, %s, %s, %s, 1400, %s, %s, %s) RETURNING id""",
                        (d, bill, pu, pu + timedelta(days=1), datetime.now(money.TZ) if loaded else None,
                         datetime.now(money.TZ) if delivered else None, pay_week)).fetchone()["id"]
        c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 1, 'pickup', 'DENVER', 'CO', %s)", (lid, pu))
        c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 2, 'drop', 'OMAHA', 'NE', %s)", (lid, pu + timedelta(days=1)))
    return lid


a = mk("4870001", T - timedelta(days=1), delivered=True)                 # marked delivered by hand, the drop is today
b = mk("4870002", T - timedelta(days=4))                                   # still Loaded, the drop date passed
f_ids = [r["id"] for r in money.fact_waiting()]
check(a in f_ids, "Factoring: waiting for a BOL")
check(a not in [r["id"] for r in bols.waiting()], "(4.8.6: not on the BOLs list)")
w = bols.waiting(extra_ids=f_ids)
check({a, b} <= {r["id"] for r in w}, "BOLs: both on Waiting for BOL now")
from fastapi.testclient import TestClient  # noqa: E402

from app.web import app  # noqa: E402
cl = TestClient(app)
from tests._auth import login as _login  # v5.0: email + password, then the authenticator code
_login(cl)
h = cl.get("/bols?tab=waiting").text
check(f'id="bw-{a}"' in h and "delivered, no BOL" in h and "the same loads as on Factoring" in h, "on the page, with why")
h = cl.get("/factoring").text
check("delivered / paid up front, no BOL" in h, "Factoring's card says which loads it counts")
print("ALL V4.8.7 TESTS PASSED")
