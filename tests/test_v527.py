"""
v5.2.7 tests: YTD under Escrow on the settlement sheet = everything the driver has saved as of that check
("saved before the app" + paid checks before it, any year + this check - money sent to him), frozen when the check is
marked paid. Same number on the screen, the PDF and the Excel. All data is made up.

    DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/t_v527 python -m tests.test_v527
"""
import io
import os
import sys
import tempfile
from datetime import date, datetime, timedelta
from decimal import Decimal

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols527-")
for _k in ("GEMINI_API_KEY", "MAPS_PROVIDER", "SMS_URL", "TEST_MODE", "BOL_WATCH_FOLDER_ID", "TELEGRAM_BOT_TOKEN", "MAIL_USER"):
    os.environ.pop(_k, None)

from app import db, driverapp, money, paysheet  # noqa: E402

FAILS = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


db.init_schema()
TZ = money.TZ
T = money.today()
W1 = money.week_start(T) - timedelta(days=21)
W2 = W1 + timedelta(days=7)
W0 = money.week_start(date(T.year - 1, 12, 1))          # a check paid last year
with db.conn() as c:
    c.execute("TRUNCATE settlements, settlement_lines, escrow_moves, bols, stops, loads, files, drivers RESTART IDENTITY CASCADE")
    c.execute("INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
    c.execute("""INSERT INTO settings (key, value) VALUES ('pay_bol_rule_from', '2020-01-01T00:00:00-06:00')
                 ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""")
    dr = c.execute("""INSERT INTO drivers (name, folder_id, dispatch_pct, escrow_week, escrow_start)
                      VALUES ('Sam Testdriver', 'f-s', 12, 500, 2000) RETURNING id""").fetchone()["id"]


def mk(bill, pickup, amount=4000):
    with db.conn() as c:
        lid = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, broker_name, loaded_at, delivered_at)
                           VALUES (%s, %s, %s, %s, %s, 'MADE UP BROKER', now(), now()) RETURNING id""",
                        (dr, bill, pickup, pickup + timedelta(days=1), amount)).fetchone()["id"]
        c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 1, 'pickup', 'TESTVILLE', 'TX', %s)", (lid, pickup))
        sd = c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 2, 'drop', 'SAMPLETON', 'CO', %s) RETURNING id",
                       (lid, pickup + timedelta(days=1))).fetchone()["id"]
        c.execute("INSERT INTO bols (load_id, stop_id, source, status, decided_at) VALUES (%s, %s, 'upload', 'accepted', %s)",
                  (lid, sd, datetime.combine(pickup + timedelta(days=1), datetime.min.time(), TZ).replace(hour=12)))


mk("TST-1", W1 + timedelta(days=1))
mk("TST-2", W2 + timedelta(days=1))


def ytd_on(ws):
    return paysheet.layout(money.sheet(dr, ws))["ytd_escrow"]


# the owner's example: $2,000 saved before the app, first check puts in $500 -> YTD $2,500 (it was $500 before 5.2.7)
sh = money.sheet(dr, W1)
check(sh["t"]["escrow"] == Decimal("500.00") and sh["esc_total"] == Decimal("2500.00") and ytd_on(W1) == Decimal("2500.00"),
      "first check: YTD = saved before the app + this check ($2,500)")
check(paysheet.layout(sh)["esc_in"] == Decimal("500.00"), "the Amount column stays this check's $500")
money.mark_paid(dr, W1)
check(ytd_on(W1) == Decimal("2500.00"), "marked paid: same YTD")

# next check: + the paid one, - money sent to him and shown on this check
sh = money.sheet(dr, W2)
check(sh["esc_total"] == Decimal("3000.00"), "next check: $2,000 + $500 (paid) + $500 (this one) = $3,000")
day = W2 + timedelta(days=8)                                   # Tuesday after the week -> shown on the W2 check
money.escrow_send(dr, day, 200, "Zelle", "made up")
check(money.sheet(dr, W2)["esc_total"] == Decimal("2800.00"), "money sent to him before this check comes off ($2,800)")
check(money.sheet(dr, W1)["esc_total"] == Decimal("2500.00"), "…but not off the earlier, paid check")

# the same number on the screen, the PDF and the Excel
from fastapi.testclient import TestClient  # noqa: E402
from app.web import app  # noqa: E402
from tests._auth import login as _login  # noqa: E402
cl = TestClient(app)
_login(cl)
h = cl.get(f"/settlements?week={W2.isoformat()}&driver={dr}").text
check("Escrow saved in total, after this check" in h and "$2,800.00" in h, "screen: total saved shown under the Escrow line")
from openpyxl import load_workbook  # noqa: E402
wb = load_workbook(io.BytesIO(paysheet.excel(money.sheet(dr, W2))))
vals = [c.value for row in wb.active.iter_rows() for c in row]
check(2800 in vals or Decimal("2800.00") in vals or 2800.0 in vals, "Excel: YTD = $2,800")
check("YTD" in [str(v) for v in vals], "Excel: the column title stays YTD")
pdf = paysheet.pdf(money.sheet(dr, W2))
check(pdf[:4] == b"%PDF", "PDF prints")

# frozen once paid: changing "saved before the app" later doesn't change a paid sheet
money.mark_paid(dr, W2)
with db.conn() as c:
    c.execute("UPDATE drivers SET escrow_start = 3000 WHERE id = %s", (dr,))
check(ytd_on(W1) == Decimal("2500.00") and ytd_on(W2) == Decimal("2800.00"), "paid checks keep their YTD (frozen)")
W3 = W2 + timedelta(days=7)
mk("TST-3", W3 + timedelta(days=1))
check(money.sheet(dr, W3)["esc_total"] == Decimal("3000") + 500 + 500 - 200 + 500, "a new check uses today's numbers ($4,300)")

# a check paid before 5.2.7 (no frozen number): worked out from the history
with db.conn() as c:
    c.execute("UPDATE settlements SET paid_totals = paid_totals - 'esc_total' WHERE driver_id = %s AND week_start = %s", (dr, W1))
check(ytd_on(W1) == Decimal("3500.00"), "older paid check: worked out (today's saved-before + its own $500)")

# last year's paid check counts too (it's a total, not this year only)
mk("TST-0", W0 + timedelta(days=1))
money.mark_paid(dr, W0)
check(money.sheet(dr, W3)["esc_total"] == Decimal("4800.00"), "a check paid last year counts in the total")

# an earlier check not marked paid yet doesn't count
with db.conn() as c:
    c.execute("UPDATE settlements SET paid_at = NULL, paid_totals = NULL WHERE driver_id = %s AND week_start = %s", (dr, W2))
check(money.sheet(dr, W3)["esc_total"] == Decimal("4300.00"), "an earlier check not paid yet doesn't count")

V = driverapp.VERSION
check(V.startswith("5.") and f"?v={V}" in open("app/templates/base.html").read()
      and f"ft-static-{V}" in open("app/static/sw.js").read(), "version 5.2.7 or later")

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
