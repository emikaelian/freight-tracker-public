"""
v4.8.1 tests: ＋ a load that isn't in the app (on that check only), escrow in and out (saved before the app, put in / take out
on a check, money sent any day shown on the next check as 'already paid', the driver page history), the address in 2 lines,
fuel one line per purchase with its own Fee column (fees come off with Fuel + DEF), the printed sheet / Excel.
Run:  DATABASE_URL=postgresql://... python -m tests.test_v481
"""
import io
import os
import tempfile
from datetime import date, datetime, timedelta
from decimal import Decimal

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols481-")
for _k in ("GEMINI_API_KEY", "MAPS_PROVIDER", "SMS_URL", "TEST_MODE", "BOL_WATCH_FOLDER_ID", "TELEGRAM_BOT_TOKEN", "MAIL_USER"):
    os.environ.pop(_k, None)

from app import db, money, paysheet  # noqa: E402


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        raise SystemExit(1)


def q(sql, *a):
    with db.conn() as c:
        return c.execute(sql, a).fetchall()


db.init_schema()
TZ = money.TZ
T = money.today()
WS = money.week_start(T) - timedelta(days=14)
PW = WS - timedelta(days=7)
with db.conn() as c:
    c.execute("TRUNCATE settlements, settlement_lines, escrow_moves, bols, stops, loads, files, drivers RESTART IDENTITY CASCADE")
    c.execute("INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
    c.execute("""INSERT INTO settings (key, value) VALUES ('pay_bol_rule_from', '2020-01-01T00:00:00-06:00')
                 ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""")
    eh = c.execute("""INSERT INTO drivers (name, folder_id, dispatch_pct, escrow_week) VALUES ('Test Harlow', 'f-e', 13, 50) RETURNING id""").fetchone()["id"]


def mk(bill, pickup, amount):
    with db.conn() as c:
        lid = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, broker_name, loaded_at, delivered_at)
                           VALUES (%s, %s, %s, %s, %s, 'LANDSTAR', now(), now()) RETURNING id""",
                        (eh, bill, pickup, pickup + timedelta(days=2), amount)).fetchone()["id"]
        c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 1, 'pickup', 'FORT WORTH', 'TX', %s)", (lid, pickup))
        sd = c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 2, 'drop', 'DENVER', 'CO', %s) RETURNING id",
                       (lid, pickup + timedelta(days=2))).fetchone()["id"]
        c.execute("INSERT INTO bols (load_id, stop_id, source, status, decided_at) VALUES (%s, %s, 'upload', 'accepted', %s)",
                  (lid, sd, datetime.combine(pickup + timedelta(days=2), datetime.min.time(), TZ).replace(hour=12)))
    return lid


mk("4810001", PW + timedelta(days=1), 2000)
a = mk("4810002", WS + timedelta(days=1), 4000)

from fastapi.testclient import TestClient  # noqa: E402

from app.web import app  # noqa: E402
cl = TestClient(app)
from tests._auth import login as _login  # v5.0: email + password, then the authenticator code
_login(cl)
U = f"/settlements/{eh}/{WS.isoformat()}"
PAGE = f"/settlements?week={WS.isoformat()}&driver={eh}"

# ------------------------------------------------------------------ ＋ a load that isn't in the app
h = cl.get(PAGE).text
check("A load not in the app" in h and "One of his loads" in h and f'action="{U}/manual-load"' in h, "＋ Revenues: his loads / a load not in the app")
r = cl.post(f"{U}/manual-load", data={"bill": "LD-55210", "broker": "TQL", "pu_day": (WS + timedelta(days=4)).isoformat(), "pu_place": "Denver, CO",
                                      "dr_day": (WS + timedelta(days=5)).isoformat(), "dr_place": "Salina, KS", "amount": "2,200.00",
                                      "note": "cash load", "next": PAGE + "#revenue"}, follow_redirects=False)
sh = money.sheet(eh, WS)
m = [x for x in sh["rev"] if x.get("manual")]
check(r.status_code == 303 and len(m) == 1 and m[0]["amount"] == Decimal("2200.00") and m[0]["fee"] == Decimal("286.00")
      and m[0]["driver"] == Decimal("1914.00") and m[0]["delivery"] == WS + timedelta(days=5), "added: his dispatch %, driver pay worked out")
check(not q("SELECT 1 FROM loads WHERE bill_number = 'LD-55210'"), "on this check only - not a load in Loads")
check(sh["t"]["gross"] == Decimal("6200.00"), "counted in the check's revenues")
h = cl.get(PAGE).text
check("LD-55210" in h and "not in the app" in h and f'/settlement-lines/{m[0]["line_id"]}/load-edit' in h, "on the check with its tag and ⋮ Edit")
cl.post(f'/settlement-lines/{m[0]["line_id"]}/load-edit', data={"bill": "LD-55210", "broker": "TQL", "amount": "2200", "pct": "10", "driver_pay": "2000", "next": PAGE})
m = [x for x in money.sheet(eh, WS)["rev"] if x.get("manual")][0]
check(m["pct"] == Decimal("10") and m["fee"] == Decimal("220.00") and m["driver"] == Decimal("2000.00"), "edit: own %, typed driver pay")
r = cl.post(f"{U}/manual-load", data={"bill": "", "amount": "100"}, follow_redirects=True)
check("Type the load #" in r.text, "a load # is needed")
pdf_rev = paysheet.layout(money.sheet(eh, WS))["rev"]
check(any(x["load"] == "LD-55210" and x["broker"] == "TQL" for x in pdf_rev), "it prints like any load (Load#, Broker)")

# ------------------------------------------------------------------ fuel: one line per purchase, Fee column
cl.post(f"{U}/line", data={"kind": "fuel", "day": (WS + timedelta(days=2)).isoformat(), "amount": "700", "fee": "1.25", "dead_head": "40"})
cl.post(f"{U}/line", data={"kind": "fuel", "day": (WS + timedelta(days=2)).isoformat(), "cash_adv": "100", "fee": "3.00"})
sh = money.sheet(eh, WS)
check(len(sh["fuel"]) == 2 and sh["t"]["fees"] == Decimal("4.25") and sh["t"]["fuel_def"] == Decimal("704.25"), "two lines on one day; fees with Fuel + DEF")
f1 = [x for x in sh["fuel"] if x["amount"]][0]
cl.post(f"/settlement-lines/{f1['id']}/edit", data={"fee": "2.50", "next": PAGE})
check(money.sheet(eh, WS)["t"]["fees"] == Decimal("5.50"), "⋮ Edit changes the fee")
h = cl.get(PAGE + "&fuel=1").text
check("<th class=\"r\">Fee</th>" in h and "fees $5.50" in h and "Fuel + DEF + fees" in h, "Fee column and the totals line")
L = paysheet.layout(money.sheet(eh, WS))
check([f["fe"] for f in L["fuel"]] == [Decimal("2.50"), Decimal("3.00")], "the sheet gets the fees")
pdf = paysheet.pdf(money.sheet(eh, WS))
check(pdf[:4] == b"%PDF", "PDF prints")
from openpyxl import load_workbook  # noqa: E402
wb = load_workbook(io.BytesIO(paysheet.excel(money.sheet(eh, WS))))
vals = [c.value for row in wb.active.iter_rows() for c in row]
check("Fee" in vals and "Fuel Amt + DEF + Fee" in vals, "Excel: Fee column")

# ------------------------------------------------------------------ escrow in and out
cl.post(f"/drivers/{eh}/pay", data={"dispatch_pct": "13", "trailer_pct": "0", "escrow_week": "50", "escrow_start": "1,250.00",
                                    "street": "123 Example St, Apt 4", "city_line": "Aurora, CO 80012", "short_code": "TH"})
d_ = q("SELECT * FROM drivers WHERE id = %s", eh)[0]
check(d_["escrow_start"] == Decimal("1250.00") and d_["address"] == "123 Example St, Apt 4\nAurora, CO 80012", "Pay & info: saved before the app, address in 2 lines")
L = paysheet.layout(money.sheet(eh, WS))
check((L["addr1"], L["addr2"]) == ("123 Example St, Apt 4", "Aurora, CO 80012"), "the address prints on its 2 lines")
book = money.escrow_book(eh)
check(book["saved"] == Decimal("1250.00") and book["weekly"] == Decimal("50.00"), "escrow: saved now = the starting amount")
money.mark_paid(eh, PW)
check(money.escrow_book(eh)["saved"] == Decimal("1300.00"), "a paid check adds its weekly escrow")
r = cl.post(f"{U}/escrow-line", data={"direction": "in", "amount": "100", "note": "he asked to save more", "next": PAGE}, follow_redirects=False)
cl.post(f"{U}/escrow-line", data={"direction": "out", "amount": "300", "note": "truck repairs", "next": PAGE})
t = money.sheet(eh, WS)["t"]
check(t["escrow_week"] == Decimal("50.00") and t["escrow_in"] == Decimal("100.00") and t["escrow_out"] == Decimal("300.00")
      and t["escrow"] == Decimal("-150.00") and t["check"] == t["before_escrow"] + Decimal("150.00"),
      "on the check: − weekly − put in + taken out (here +$150 on the check)")
r = cl.post(f"{U}/escrow-line", data={"direction": "out", "amount": "99999", "next": PAGE}, follow_redirects=True)
check("He has $" in r.text, "can't take out more than he has")
book = money.escrow_book(eh)
check(book["pending"] == Decimal("-200.00") and book["after"] == Decimal("1100.00"), "the driver page shows it as on a check not paid yet")
day = WS + timedelta(days=8)                       # a Tuesday: shows on the check paid the next day
r = cl.post(f"/drivers/{eh}/escrow/add", data={"kind": "sent", "amount": "200", "day": day.isoformat(), "how": "Zelle", "note": "home"},
            follow_redirects=False)
mv = q("SELECT * FROM escrow_moves")[0]
check(r.status_code == 303 and mv["on_week"] == WS and mv["amount"] == Decimal("200.00"), "sent to him: shows on the next check paid (Wed)")
check(money._escrow_on_week(WS + timedelta(days=10)) == WS + timedelta(days=7), "sent after the Wednesday → the check after")
sh = money.sheet(eh, WS)
check(sh["esc_sent"] and sh["t"]["check"] == t["check"], "on the next check for his records - it doesn't change the check")
h = cl.get(PAGE).text
check("Escrow sent to him" in h and "already paid" in h and "held so far" not in h, "settlement: sent line 'already paid', no total saved")
L = paysheet.layout(sh)
check(L["esc_in"] == Decimal("150.00") and L["esc_out"] == Decimal("300.00") and len(L["esc_sent"]) == 1, "printed: Escrow row, paid out row, sent row")
book = money.escrow_book(eh)
check(book["saved"] == Decimal("1100.00") and [r_["state"] for r_ in book["rows"]].count("sent") == 1, "saved now drops the day it's sent")
h = cl.get(f"/drivers/{eh}").text
check('id="escrow"' in h and "Saved before the app" in h and "Sent to him · Zelle" in h and "Escrow saved" in h, "driver page: escrow history + card")
cl.post(f"/drivers/{eh}/escrow/add", data={"kind": "in", "amount": "25", "week": WS.isoformat()})
check(money.sheet(eh, WS)["t"]["escrow_in"] == Decimal("125.00"), "driver page ＋ Save more → on that check")
money.mark_paid(eh, WS)
book = money.escrow_book(eh)
check(book["saved"] == Decimal("1250.00") - Decimal("200.00") + Decimal("50") + Decimal("50") + Decimal("125") - Decimal("300"), "paid: the check's escrow counts")
cl.post(f"/escrow-moves/{mv['id']}/delete")
check(not q("SELECT 1 FROM escrow_moves"), "a sent line typed by mistake can be taken off")
print("ALL V4.8.1 TESTS PASSED")
