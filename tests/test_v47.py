"""
v4.7.0 tests: the NASTC fuel report (Fleet One / EFS weekly statement) -> each driver's settlement.
Uses a made-up statement in the same layout (the real one is never kept in the repo).
Run:  DATABASE_URL=postgresql://... python -m tests.test_v47
"""
import io
import os
import tempfile
from datetime import date, timedelta
from decimal import Decimal

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols47-")
for _k in ("GEMINI_API_KEY", "MAPS_PROVIDER", "SMS_URL", "TEST_MODE", "BOL_WATCH_FOLDER_ID", "TELEGRAM_BOT_TOKEN", "MAIL_USER"):
    os.environ.pop(_k, None)

from app import db, fuel, money  # noqa: E402


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        raise SystemExit(1)


def q(sql, *a):
    with db.conn() as c:
        return c.execute(sql, a).fetchall()


WS = money.week_start(money.today()) - timedelta(days=7)          # last week, Mon
d = [WS + timedelta(days=i) for i in range(7)]
f = lambda x: x.strftime("%m/%d/%Y")                               # noqa: E731
HEAD = """Fuel Transaction Summary
Fuel Type Count Total Volume Gross PPU Sub Total Discount Amount Net PPU Total Amount
Diesel 5 640.000 6.400 4,096.00 200.00 6.090 3,898.50
DEF 2 20.000 4.800 96.00 0.00 4.875 97.50
Statement Detail Legend
"""
PAGE = """Statement Period {a} - {b}
Account Summary
Statement Activity
Cash Adv 101.50
Diesel 3,898.50
DEF 97.50
Statement Total 4,097.50
Balance Summary
Beginning Balance 100.00
3 of 3Page:
Invoice Date:
TEST CARRIER LLC
DATE CATEGORY DESCRIPTION CARD UNIT PROMPT DATA
INVOICE # /
CHECK # LOC # LOCATION NAME ST QTY
GROSS
PPG
AMT FEES
TOTAL
AMT
{w0}/26 Beginning Balance {w0}/26 0.000 0.00 0.00 0.00 0.00 0.00 0.00 100.00
{d1} PMT Payment Receipt PMT 0.000 0.00 0.00 0.00 0.00 0.00 0.00 -100.00
{d0} Diesel ULTRA LOW SULFUR DIESEL 00111 501 N-TESTA 1593000001 514476 TA SOMEWHERE NE 100.000 6.40 0.00 0.00 640.00 30.00 0.00 610.00
DRIVEROV
{d0} DEF DIESEL EXHAUST FLUID UREA 00111 501 N-TESTA 1593000001 514476 TA SOMEWHERE NE 10.000 4.80 0.00 0.00 48.00 0.00 1.50 49.50
DRIVEROV
{d1} Diesel ULTRA LOW SULFUR DIESEL 00111 501 N-TESTA 1593000002 514566 TA OTHERPLACE KS 150.000 6.40 0.00 0.00 960.00 50.00 0.00 910.00
DRIVER
OV
{d1} Cash Adv CASH ADVANCE 00111 501 N-TESTA 1593000002 514566 TA OTHERPLACE KS 0.000 0.00 0.00 0.00 100.00 0.00 1.50 101.50
DRIVEROV
p/As-2019-02 / Am-2019-02
4 of 4Page:
Invoice Date:
DATE CATEGORY DESCRIPTION CARD UNIT PROMPT DATA
GROSS
AMT FEES
TOTAL
AMT
{d2} Diesel ULTRA LOW SULFUR DIESEL 00222 602 N-SECOND 1593000003 552909 PETRO SALINA KS 200.000 6.40 0.00 0.00 1,280.00 60.00 0.00 1,220.00
TESTER
{d2} DEF DIESEL EXHAUST FLUID UREA 00222 602 N-SECOND 1593000003 552909 PETRO SALINA KS 10.000 4.80 0.00 0.00 48.00 0.00 0.00 48.00
TESTER
{d3} Diesel ULTRA LOW SULFUR DIESEL 00333 999 N-NOBODY 1593000004 552909 PETRO SALINA KS 90.000 6.40 0.00 0.00 576.00 30.00 0.00 546.00
KNOWN
{d4} Diesel ULTRA LOW SULFUR DIESEL 00222 602 N-OTHER 1593000005 551434 FAT DOGS EXIT 179 NE 100.000 6.40 0.00 0.00 640.00 30.00 2.50 612.50
GUY
{w6}/26 Ending Balance {w6}/26 0.000 0.00 0.00 0.00 0.00 0.00 0.00 4,097.50
"""
TEXT = HEAD + PAGE.format(a=f(d[0]), b=f(d[6]), w0=d[0].strftime("%m/%d"), w6=d[6].strftime("%m/%d"),
                          d0=f(d[0]), d1=f(d[1]), d2=f(d[2]), d3=f(d[3]), d4=f(d[4]))

# ------------------------------------------------------------------ reading
r = fuel.parse_text(TEXT)
L = r["lines"]
check(len(L) == 8 and r["period"] == (d[0], d[6]), "8 lines read (balances / payment skipped), statement period")
check(L[0]["name_prompt"] == "N-TESTA DRIVEROV" and L[2]["name_prompt"] == "N-TESTA DRIVEROV", "name prompt put back together (also cut in two)")
check(L[0]["gross"] == Decimal("640.00") and L[0]["discount"] == Decimal("30.00") and L[0]["card_last4"] == "0111" and L[0]["unit"] == "501"
      and L[0]["gallons"] == Decimal("100.000") and L[0]["location"] == "TA SOMEWHERE" and L[0]["state"] == "NE", "line fields")
check(r["summary"] == {"cash": "101.50", "fuel": "3898.50", "def": "97.50", "fuel_gross": "4096.00", "discount": "200.00"},
      "the statement's own totals")

# ------------------------------------------------------------------ setup: drivers, trucks
db.init_schema()
with db.conn() as c:
    c.execute("TRUNCATE settlements, settlement_lines, fuel_reports, fuel_report_lines, truck_assignments, trucks, drivers RESTART IDENTITY CASCADE")
    a = c.execute("INSERT INTO drivers (name, folder_id, dispatch_pct) VALUES ('Testa Driverov', 'fa', 10) RETURNING id").fetchone()["id"]
    b = c.execute("INSERT INTO drivers (name, folder_id, dispatch_pct) VALUES ('Second Tester', 'fb', 10) RETURNING id").fetchone()["id"]
    o = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Other Guy', 'fo') RETURNING id").fetchone()["id"]
    for unit, drv in (("501", a), ("602", b)):
        t = c.execute("INSERT INTO trucks (unit_number) VALUES (%s) RETURNING id", (unit,)).fetchone()["id"]
        c.execute("INSERT INTO truck_assignments (driver_id, truck_id, start_date) VALUES (%s, %s, %s)", (drv, t, WS - timedelta(days=30)))
money.add_line(a, WS, "fuel", day=d[0], amount=Decimal("500"), dead_head=Decimal("40"))     # typed by hand earlier

# a PDF in that layout
from reportlab.lib.pagesizes import letter  # noqa: E402
from reportlab.pdfgen import canvas  # noqa: E402
buf = io.BytesIO()
cv = canvas.Canvas(buf, pagesize=(1400, 2400))
y = 2380
for line in TEXT.splitlines():
    cv.setFont("Helvetica", 7)
    cv.drawString(10, y, line)
    y -= 10
cv.save()
pdf = buf.getvalue()
check(len(fuel.parse(pdf, "s.pdf")["lines"]) == 8, "the PDF reads the same")

from fastapi.testclient import TestClient  # noqa: E402

from app.web import app  # noqa: E402
cl = TestClient(app)
from tests._auth import login as _login  # v5.0: email + password, then the authenticator code
_login(cl)
h = cl.get(f"/settlements?week={WS.isoformat()}&driver={a}").text
check("Upload fuel report" not in h and "Fuel reports" in h, "v4.8: no fuel report button on Settlements (Fuel reports is in the menu)")
check("Choose the fuel report" in cl.get("/settlements/fuel").text, "the upload page")

r = cl.post("/settlements/fuel", files={"file": ("EFS_Statement.pdf", pdf, "application/pdf")}, follow_redirects=False)
rid = int(r.headers["location"].rsplit("/", 1)[1])
ck = fuel.check(rid)
check(not ck["diffs"] and ck["summary"], "totals match the report to the cent")
check(fuel.get(rid)["status"] == "draft" and not q("SELECT 1 FROM settlement_lines WHERE source = 'nastc'"), "nothing on the checks yet")
g = {x["driver_id"]: x for x in ck["groups"]}
check(g[a]["fuel"] == Decimal("1600.00") and g[a]["def"] == Decimal("49.50") and g[a]["cash"] == Decimal("101.50") and g[a]["disc"] == Decimal("80.00"),
      "Testa: fuel at the gross price (+ fees), DEF + fee, cash advance + fee, discount")
check(g[a]["state"] == "hand" and g[a]["hand"] == 1, "...he has fuel typed by hand that week: replace / keep both")
needs = ck["needs"]
check(len(needs) == 2 and any("Nobody had truck 999" in x["problem"] for x in needs)
      and any("The truck says Second Tester" in x["problem"] for x in needs), "Needs you: unknown truck; truck vs card name")
other = [x for x in needs if x["unit"] == "602"][0]
check([o_["name"] for o_ in other["options"]] == ["Second Tester", "Other Guy"], "...the choices: the truck's driver, the card name's driver")
h = cl.get(f"/settlements/fuel/{rid}").text
check("✓ totals match the report to the cent" in h and "Put on the settlements" in h and "Needs you (2)" in h, "check page")
r = cl.post("/settlements/fuel", files={"file": ("EFS_Statement.pdf", pdf, "application/pdf")}, follow_redirects=False)
check(r.headers["location"].endswith(f"/settlements/fuel/{rid}"), "the same report twice is refused (back to the first one)")

cl.post(f"/settlements/fuel/{rid}/driver", data={"line_id": [str(i) for i in other["ids"]], "driver_id": ["", str(o)]}, follow_redirects=False)
check(q("SELECT driver_id, match FROM fuel_report_lines WHERE id = %s", other["ids"][0])[0]["driver_id"] == o, "Needs you: picked Other Guy")
drv = q("SELECT id, name FROM drivers")
x = {"kind": "fuel", "unit": "777", "tx_date": d[0], "name_prompt": "N-TESTA DRIVEROV"}
check(fuel.match_line(x, drv)[:2] == (a, "name"), "nobody had that truck in the app, the card name fits one driver: his")

# a paid week waits
with db.conn() as c:
    pass
money.mark_paid(b, WS)
r = cl.post(f"/settlements/fuel/{rid}/apply", data={f"mode_{a}": "replace"}, follow_redirects=False)
check(fuel.get(rid)["status"] == "applied", "Put on the settlements")
sh = money.sheet(a, WS)
d0 = [x for x in sh["fuel"] if x["source"] == "nastc" and x["day"] == d[0]]
check(not [x for x in sh["fuel"] if x["source"] == "hand"] and len(d0) == 1
      and d0[0]["amount"] == Decimal("640.00") and d0[0]["dead_head"] == Decimal("30.00")
      and d0[0]["def_amt"] == Decimal("48.00") and d0[0]["fee"] == Decimal("1.50"),
      "v5.2.8 replace: the typed line went; diesel + DEF at the same station = one line, the fee in its own column, discount in Dead head")
d1 = [x for x in sh["fuel"] if x["day"] == d[1] and x["source"] == "nastc"]
check(len(d1) == 1 and d1[0]["amount"] == Decimal("960.00") and d1[0]["cash_adv"] == Decimal("100.00") and d1[0]["fee"] == Decimal("1.50")
      and len(d1[0]["detail"]) == 2 and d1[0]["detail"][0]["where"] == "TA OTHERPLACE KS",
      "v5.2.8: a cash advance at the same station = the same line (Cash Adv column), its fee in Fee; both purchases kept for the tooltip")
check(not [x for x in sh["rev"] if x["bill"] == "Fuel discount"] and sh["t"]["dead_head"] == Decimal("80.00")
      and sh["t"]["dispatch"] == 0, "the discount is back in Dead head (no dispatch % on it), like the driver's sheet")
check(sh["t"]["fuel"] == Decimal("1600.00") and sh["t"]["def"] == Decimal("48.00") and sh["t"]["cash_adv"] == Decimal("100.00")
      and sh["t"]["fees"] == Decimal("3.00") and sh["t"]["fuel_def"] == Decimal("1651.00"),
      "the check's fuel totals (fees come off with Fuel + DEF; the check is the same as before)")
check(not q("SELECT 1 FROM settlement_lines x JOIN settlements s ON s.id = x.settlement_id WHERE s.driver_id = %s AND x.source = 'nastc'", b),
      "Second Tester's check is marked paid: his lines wait")
og = money.sheet(o, WS)
check(og["fuel"] and og["fuel"][0]["amount"] + og["fuel"][0]["fee"] == Decimal("642.50"), "Other Guy (picked by hand): fuel + fee")
h = cl.get(f"/settlements?week={WS.isoformat()}&driver={a}").text
check(f'id="fp-' in h and "SOMEWHERE" in h and "Back to the report numbers" not in h, "settlement page: NASTC lines with ⋮, Fuel report in")

# ------------------------------------------------------------------ edit a line on the settlement, back to the report numbers
lid = [x for x in sh["fuel"] if x["day"] == d[0] and x["source"] == "nastc"][0]["id"]
r = cl.post(f"/settlement-lines/{lid}/edit", data={"amount": "600", "def_amt": "49.50", "cash_adv": "0", "dead_head": "25", "note": "split",
                                                  "next": f"/settlements?week={WS.isoformat()}&driver={a}"}, follow_redirects=False)
x = q("SELECT * FROM settlement_lines WHERE id = %s", lid)[0]
check(x["amount"] == Decimal("600.00") and x["dead_head"] == Decimal("25.00") and x["edited"] and x["note"] == "split", "Edit: fuel and dead head")
h = cl.get(f"/settlements?week={WS.isoformat()}&driver={a}").text
check("edited" in h and "Back to the report numbers" in h, "edited tag, Back to the report numbers")
cl.post(f"/settlement-lines/{lid}/edit", data={"reset": "1"}, follow_redirects=False)
x = q("SELECT * FROM settlement_lines WHERE id = %s", lid)[0]
check(x["amount"] == Decimal("640.00") and not x["edited"] and x["dead_head"] == Decimal("30.00"), "back to the report's numbers")
money.add_line(a, WS, "revenue", label="BONUS", amount=Decimal("100"), pct=Decimal("0"))
bl = [x for x in money.sheet(a, WS)["rev"] if x["bill"] == "BONUS"][0]["line_id"]
cl.post(f"/settlement-lines/{bl}/edit", data={"amount": "70"}, follow_redirects=False)
check([x for x in money.sheet(a, WS)["rev"] if x["bill"] == "BONUS"][0]["amount"] == Decimal("70.00"), "a line added to the check can be edited too")

# ------------------------------------------------------------------ Second Tester's lines after undoing 'paid'; Undo the report
money.unmark_paid(b, WS)
cl.post(f"/settlements/fuel/{rid}/apply", data={}, follow_redirects=False)
check(money.sheet(b, WS)["t"]["fuel"] == Decimal("1280.00"), "press it again: the lines that waited go on")
money.mark_paid(o, WS)
r = cl.post(f"/settlements/fuel/{rid}/undo", follow_redirects=True)
check(fuel.get(rid)["status"] == "applied" and "marked paid" in r.text, "Undo refused while a check with its lines is paid")
money.unmark_paid(o, WS)
cl.post(f"/settlements/fuel/{rid}/undo", follow_redirects=False)
sh = money.sheet(a, WS)
check(fuel.get(rid)["status"] == "undone" and not q("SELECT 1 FROM settlement_lines WHERE source = 'nastc'")
      and [(x["amount"], x["dead_head"]) for x in sh["fuel"]] == [(Decimal("500.00"), Decimal("40.00"))],
      "Undo: the report's lines are gone, the typed line is back")
r = cl.post("/settlements/fuel", files={"file": ("EFS_Statement.pdf", pdf, "application/pdf")}, follow_redirects=False)
check("/settlements/fuel/" in r.headers["location"] and not r.headers["location"].endswith(f"/{rid}"), "after Undo it can be uploaded again")
rid2 = int(r.headers["location"].rsplit("/", 1)[1])
cl.post(f"/settlements/fuel/{rid2}/apply", data={f"mode_{a}": "keep"}, follow_redirects=False)
sh = money.sheet(a, WS)
check(any(x["source"] == "hand" and x["amount"] == Decimal("500.00") for x in sh["fuel"]) and sh["t"]["fuel"] == Decimal("2100.00"), "keep both")

# ------------------------------------------------------------------ a CSV export works too; a file that isn't a report
csv_ = "Transaction Date,Item,Card,Unit,Driver,Location,State,Gallons,Price,Discount,Fees,Amount\n" \
       f"{f(d[5])},Diesel,00111,501,N-TESTA DRIVEROV,LOVES,CO,50,6.00,10.00,0,300.00\n"
r = fuel.parse(csv_.encode(), "x.csv")
check(len(r["lines"]) == 1 and r["lines"][0]["kind"] == "fuel" and r["lines"][0]["gross"] == Decimal("300.00"), "CSV export")
try:
    fuel.parse(b"%PDF-1.4 not really", "x.pdf")
    check(False, "a broken PDF is refused")
except fuel.FuelError:
    check(True, "a broken PDF is refused")
print("ALL PASS")
