"""
v4.9.0 tests: the side menu BOLs counter = everything on the BOLs page (to review + waiting for BOL);
Settlements → Totals: paid checks only, weeks From → To, one driver (a line per week) or all drivers (a line per driver),
checks not marked paid listed but not counted, Excel.
Run:  DATABASE_URL=postgresql://... python -m tests.test_v490
"""
import io
import os
import tempfile
from datetime import datetime, timedelta
from decimal import Decimal

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols490-")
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
    d1 = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Test Able', 'f-a') RETURNING id").fetchone()["id"]
    d2 = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Test Baker', 'f-b') RETURNING id").fetchone()["id"]


def mk(drv, bill, pu, rate, pay_week=None, delivered=False):
    with db.conn() as c:
        lid = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, loaded_at, delivered_at, pay_week)
                           VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
                        (drv, bill, pu, pu + timedelta(days=1), rate, datetime.now(money.TZ),
                         datetime.now(money.TZ) if delivered else None, pay_week)).fetchone()["id"]
        c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 1, 'pickup', 'DENVER', 'CO', %s)", (lid, pu))
        c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 2, 'drop', 'OMAHA', 'NE', %s)", (lid, pu + timedelta(days=1)))
    return lid


# ---- BOLs counter: to review + waiting for BOL
mk(d1, "4900001", T - timedelta(days=4), 1000)            # still Loaded, drop date passed -> waiting for BOL
with db.conn() as c:
    c.execute("UPDATE loads SET bol_skip_at = NULL")
from fastapi.testclient import TestClient  # noqa: E402

from app.web import app  # noqa: E402
cl = TestClient(app)
from tests._auth import login as _login  # v5.0: email + password, then the authenticator code
_login(cl)
j = cl.get("/bols/count").json()
waiting_n = len(bols.waiting(limit=1000, extra_ids=[r["id"] for r in money.fact_waiting()]))
check(waiting_n >= 1, f"a load is waiting for a BOL ({waiting_n})")
check(j["all"] == j["n"] + waiting_n, f"/bols/count all = to review + waiting ({j['all']})")
h = cl.get("/today").text
check(f'data-bols-all="{j["all"]}"' in h and "data-bol-pill" in h, "the menu pill starts at the total")
with db.conn() as c:
    c.execute("DELETE FROM bols"); c.execute("DELETE FROM stops"); c.execute("DELETE FROM loads")

# ---- Totals: three weeks, two paid for driver 1, one left open
W3 = money.week_start(T) - timedelta(days=21)
W2, W1 = W3 + timedelta(days=7), W3 + timedelta(days=14)
mk(d1, "4900101", W3 + timedelta(days=1), 2000, pay_week=W3, delivered=True)
mk(d1, "4900102", W2 + timedelta(days=1), 3000, pay_week=W2, delivered=True)
mk(d1, "4900103", W1 + timedelta(days=1), 4000, pay_week=W1, delivered=True)
mk(d2, "4900201", W2 + timedelta(days=2), 5000, pay_week=W2, delivered=True)
money.add_line(d1, W3, "deduction", label="Insurance", amount=Decimal(300))
money.add_line(d1, W2, "deduction", label="Insurance", amount=Decimal(300))
money.add_line(d1, W2, "deduction", label="IFTA", amount=Decimal(50))
c3 = money.mark_paid(d1, W3)["check"]
c2 = money.mark_paid(d1, W2)["check"]
cb = money.mark_paid(d2, W2)["check"]

tt = money.totals(d1, W3, W1)
check(tt["tot"]["checks"] == 2 and [r["week"] for r in tt["rows"]] == [W2, W3], "one driver: a line per paid week")
check(tt["tot"]["check"] == c2 + c3, f"total = the paid checks only ({tt['tot']['check']})")
check(tt["tot"]["gross"] == 5000, "gross of the paid weeks only")
check([u["week"] for u in tt["unpaid"]] == [W1], "week not marked paid: listed, not counted")
ded = dict(tt["ded"])
check(ded.get("Insurance") == 600 and ded.get("IFTA") == 50 and tt["ded_total"] == 650, "deductions by type")
check(money.totals(d1, W1, W3)["tot"]["checks"] == 2, "From/To the wrong way round still works")

ta = money.totals(None, W3, W1)
by = {x["driver_id"]: x for x in ta["by_driver"]}
check(by[d1]["checks"] == 2 and by[d2]["checks"] == 1 and by[d2]["check"] == cb, "all drivers: a line per driver")
check(ta["tot"]["check"] == c2 + c3 + cb, "company total")

# pages + Excel
h = cl.get(f"/settlements/totals?driver={d1}&from={W3}&to={W1}").text
check("Week " in h and "isn't marked paid yet" in h and "Deductions by type" in h and "Insurance" in h, "one-driver page renders")
h = cl.get(f"/settlements/totals?from={W3}&to={W1}").text
check("Test Able" in h and "Test Baker" in h and "not marked paid yet" in h and "weeks →" in h, "all-drivers page renders")
h = cl.get(f"/settlements?week={W2}&driver={d1}").text
check("/settlements/totals?driver=" in h, "One week | Totals switch on the settlement page")
r = cl.get(f"/settlements/totals.xlsx?driver={d1}&from={W3}&to={W1}")
check(r.status_code == 200 and "spreadsheetml" in r.headers["content-type"], "Excel downloads")
from openpyxl import load_workbook  # noqa: E402
ws = load_workbook(io.BytesIO(r.content)).active
vals = [c.value for row in ws.iter_rows() for c in row if c.value is not None]
check("Test Able" in str(vals[0]) and any(v == "Insurance" for v in vals), "Excel has the title and deductions")
r = cl.get(f"/settlements/totals.xlsx?from={W3}&to={W1}")
check(r.status_code == 200 and "All drivers" in r.headers.get("content-disposition", ""), "all-drivers Excel")
print("ALL V4.9.0 TESTS PASSED")
