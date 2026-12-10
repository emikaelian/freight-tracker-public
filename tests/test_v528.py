"""
v5.2.8 tests: fuel from the report -> one settlement line per STATION a day (accounting): fuel, DEF, a cash advance and a
second fuel purchase at the same station on the same day go on one line, each in its own column; another station or
another day = another line. Totals don't change. All data is made up.

    DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/t_v528 python -m tests.test_v528
"""
import io
import os
import sys
import tempfile
from datetime import timedelta
from decimal import Decimal

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols528-")
for _k in ("GEMINI_API_KEY", "MAPS_PROVIDER", "SMS_URL", "TEST_MODE", "BOL_WATCH_FOLDER_ID", "TELEGRAM_BOT_TOKEN", "MAIL_USER"):
    os.environ.pop(_k, None)

from app import db, driverapp, fuel, money, paysheet  # noqa: E402

FAILS = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


db.init_schema()
WS = money.week_start(money.today()) - timedelta(days=14)
D1, D2 = WS + timedelta(days=1), WS + timedelta(days=2)
with db.conn() as c:
    c.execute("TRUNCATE settlements, settlement_lines, fuel_reports, fuel_report_lines, drivers RESTART IDENTITY CASCADE")
    dr = c.execute("INSERT INTO drivers (name, folder_id, dispatch_pct) VALUES ('Sam Testdriver', 'f-s', 12) RETURNING id").fetchone()["id"]
    rid = c.execute("INSERT INTO fuel_reports (file_hash, file_name) VALUES ('made-up', 'made-up.pdf') RETURNING id").fetchone()["id"]
    # (day, kind, item, location, state, gallons, price, gross, discount, fees)
    rows = [
        (D1, "fuel", "Diesel", "TA SOMEWHERE", "NE", 100, 6.40, 640.00, 30.00, 0),        # station A, day 1
        (D1, "def", "DEF", "TA SOMEWHERE", "NE", 10, 4.80, 48.00, 0, 1.50),              # + DEF, same station
        (D1, "cash", "Cash Adv", "ta  somewhere", "ne", 0, 0, 100.00, 0, 1.50),           # + cash advance (spaces/case differ)
        (D1, "fuel", "Reefer", "TA SOMEWHERE", "NE", 20, 6.40, 128.00, 5.00, 0),          # + 2nd fuel purchase, same station
        (D1, "fuel", "Diesel", "PILOT ELSEWHERE", "KS", 50, 6.00, 300.00, 10.00, 0),      # another station, same day
        (D2, "fuel", "Diesel", "TA SOMEWHERE", "NE", 80, 6.50, 520.00, 20.00, 0),         # station A again, another day
        (D2, "def", "DEF", None, None, 5, 4.00, 20.00, 0, 0),                             # no station name: its own line
    ]
    for i, r in enumerate(rows, 1):
        c.execute("""INSERT INTO fuel_report_lines (report_id, seq, tx_date, kind, item, unit, card_last4, location, state,
                                                    gallons, price, gross, discount, fees, driver_id, match)
                     VALUES (%s, %s, %s, %s, %s, '501', '0111', %s, %s, %s, %s, %s, %s, %s, %s, 'truck')""",
                  (rid, i, r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7], r[8], r[9], dr))

res = fuel.apply(rid)
sh = money.sheet(dr, WS)
fl = [x for x in sh["fuel"] if x["source"] == "nastc"]
check(res["lines"] == 4 and len(fl) == 4, "7 purchases -> 4 lines (same station + same day = one line)")

a1 = [x for x in fl if x["day"] == D1 and "SOMEWHERE" in x["detail"][0]["where"].upper()]
check(len(a1) == 1, "station A, day 1: diesel + DEF + cash advance + reefer = ONE line (name spaces / capitals don't matter)")
a1 = a1[0]
check(a1["amount"] == Decimal("768.00") and a1["def_amt"] == Decimal("48.00") and a1["cash_adv"] == Decimal("100.00")
      and a1["fee"] == Decimal("3.00") and a1["dead_head"] == Decimal("35.00"),
      "…each in its own column: Fuel $768 (640 + 128), DEF $48, Cash Adv $100, Fee $3, Dead head $35")
check(len(a1["detail"]) == 4 and [d_["item"] for d_ in a1["detail"]] == ["Diesel", "DEF", "Cash Adv", "Reefer"],
      "…and every purchase is kept under the line, in the report's order")
check(len([x for x in fl if x["day"] == D1]) == 2, "another station the same day = another line")
check(len([x for x in fl if x["day"] == D2]) == 2, "same station another day = another line; no station name = its own line")

t = sh["t"]
check(t["fuel"] == Decimal("1588.00") and t["def"] == Decimal("68.00") and t["cash_adv"] == Decimal("100.00")
      and t["fees"] == Decimal("3.00") and t["dead_head"] == Decimal("65.00"), "the check's totals are the same as one line per purchase")

# Edit -> back to the report's numbers works on the combined line
cl_ = None
with db.conn() as c:
    c.execute("UPDATE settlement_lines SET amount = 700, edited = TRUE WHERE id = %s", (a1["id"],))
fuel.reset_line(a1["id"])
x = [y for y in money.sheet(dr, WS)["fuel"] if y["id"] == a1["id"]][0]
check(x["amount"] == Decimal("768.00") and x["def_amt"] == Decimal("48.00") and x["cash_adv"] == Decimal("100.00") and not x["edited"],
      "Back to the report's numbers: the combined line's sums")

# the printed sheet / Excel: one row per line
L = paysheet.layout(money.sheet(dr, WS))
check(len(L["fuel"]) == 4, "printed sheet: 4 fuel rows")
from openpyxl import load_workbook  # noqa: E402
wb = load_workbook(io.BytesIO(paysheet.excel(money.sheet(dr, WS))))
vals = [c.value for row in wb.active.iter_rows() for c in row]
check(768 in vals or 768.0 in vals, "Excel: the combined fuel amount")

# the settlement page: '4 purchases' under the station, not '4 stops'
from fastapi.testclient import TestClient  # noqa: E402
from app.web import app  # noqa: E402
from tests._auth import login as _login  # noqa: E402
cl = TestClient(app)
_login(cl)
h = cl.get(f"/settlements?week={WS.isoformat()}&driver={dr}").text
check("TA SOMEWHERE NE · 4 purchases" in h, "settlement page: the station · 4 purchases")

# Undo takes the combined lines off
fuel.undo(rid)
check(not [x for x in money.sheet(dr, WS)["fuel"] if x["source"] == "nastc"], "Undo this report takes the combined lines off")

check(len(fuel.station_groups([{"tx_date": D1, "seq": 1, "location": "A", "state": "NE"},
                               {"tx_date": D1, "seq": 2, "location": "A", "state": "KS"}])) == 2, "same name, another state = another station")

V = driverapp.VERSION
check(V.startswith("5.") and f"?v={V}" in open("app/templates/base.html").read()
      and f"ft-static-{V}" in open("app/static/sw.js").read(), "version 5.2.8 or later")

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
