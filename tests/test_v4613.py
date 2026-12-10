"""
v4.6.13 tests: the settlement page's ⋮ menu (Edit numbers, extras on a load, Move), a load paid up front earlier isn't
on its own week's check, the printed sheet (PDF / Excel: company, NAME / CODE, Monday · made on · Wednesday, the new
deduction list, 8+ lines), 📨 Send to driver, Settings → Company, the driver's short code.
Run:  DATABASE_URL=postgresql://... python -m tests.test_v4613
"""
import io
import os
import tempfile
from datetime import date, datetime, timedelta
from decimal import Decimal

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols4613-")
for _k in ("GEMINI_API_KEY", "MAPS_PROVIDER", "SMS_URL", "TEST_MODE", "BOL_WATCH_FOLDER_ID", "TELEGRAM_BOT_TOKEN", "MAIL_USER"):
    os.environ.pop(_k, None)

from app import db, mailer, money, paysheet  # noqa: E402


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        raise SystemExit(1)


def q(sql, *a):
    with db.conn() as c:
        return c.execute(sql, a).fetchall()


db.init_schema()
TZ = money.TZ
WS = money.week_start(money.today()) - timedelta(days=14)     # a week whose deadline has passed
PW = WS - timedelta(days=7)
with db.conn() as c:
    c.execute("TRUNCATE settlements, settlement_lines, load_extras, bols, stops, loads, files, drivers RESTART IDENTITY CASCADE")
    c.execute("""INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""")
    c.execute("""INSERT INTO settings (key, value) VALUES ('pay_bol_rule_from', '2020-01-01T00:00:00-06:00')
                 ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""")
    eh = c.execute("""INSERT INTO drivers (name, folder_id, dispatch_pct, trailer_pct, address, email)
                      VALUES ('Elliot Harlow', 'f-e', 13, 0, '100 Test St, Denver, CO 80000', 'eh@example.com') RETURNING id""").fetchone()["id"]


def mk(bill, pickup, amount, bol=True, pay_week=None):
    with db.conn() as c:
        lid = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, broker_name, loaded_at, delivered_at, pay_week)
                           VALUES (%s, %s, %s, %s, %s, 'LANDSTAR', now(), now(), %s) RETURNING id""",
                        (eh, bill, pickup, pickup + timedelta(days=2), amount, pay_week)).fetchone()["id"]
        c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 1, 'pickup', 'FORT WORTH', 'TX', %s)", (lid, pickup))
        sd = c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 2, 'drop', 'DENVER', 'CO', %s) RETURNING id",
                       (lid, pickup + timedelta(days=2))).fetchone()["id"]
        if bol:
            c.execute("INSERT INTO bols (load_id, stop_id, source, status, decided_at) VALUES (%s, %s, 'upload', 'accepted', %s)",
                      (lid, sd, datetime.combine(pickup + timedelta(days=2), datetime.min.time(), TZ).replace(hour=18)))
    return lid


a = mk("3101148", WS + timedelta(days=1), 4800)
b = mk("3449404", WS + timedelta(days=3), 2800)
up = mk("3280537", WS + timedelta(days=2), 1400, pay_week=PW)          # picked up this week, paid up front last week

ids = [r["id"] for r in money.week_loads(WS, eh)]
check(a in ids and b in ids and up not in ids, "the up-front load isn't on its own week's check")
check(up in [r["id"] for r in money.week_loads(PW, eh)], "... it's on the earlier check")
sh = money.sheet(eh, WS)
check([e["id"] for e in sh["earlier"]] == [up] and sh["earlier"][0]["week_end"] == PW + timedelta(days=6),
      "'Already paid up front on the earlier check' note")
check(money.week_info(WS)["pay_label"] == f"paid Wed {WS + timedelta(days=9):%m/%d}", "pay label: Wednesday")
pw_rev = {r["load_id"]: r for r in money.sheet(eh, PW)["rev"]}
check(pw_rev[up]["tag"] == "paid up front", "tag under the load # only when unusual")
check(all(r["tag"] == "" for r in sh["rev"]), "no tag on normal loads")
check(money.DEDUCTIONS == ["Truck/Trailer", "Insurance", "IFTA", "2290", "Drug Test", "Tollways", "Miscellaneous", "Log Books", "Parking",
                           "Lumpers/Delivery"], "the deduction list from the driver's sheet")

# ------------------------------------------------------------------ ⋮ Edit numbers
check(q("SELECT 1 FROM settlements WHERE driver_id = %s AND week_start = %s", eh, WS) == [], "no settlement row before anything is typed")
money.set_pay(a, amount=Decimal("4700"), note="short-paid $100")
s = money.get_settlement(eh, WS)
check(s and s["made_on"] == money.today(), "the first edit makes the settlement - made today (2nd date on the sheet)")
r = {x["load_id"]: x for x in money.sheet(eh, WS)["rev"] if x["load_id"]}
check(r[a]["amount"] == Decimal("4700.00") and r[a]["fee"] == Decimal("611.00") and r[a]["driver"] == Decimal("4089.00")
      and r[a]["edited"] and r[a]["rc_amount"] == Decimal("4800.00"), "Edit: amount (the rate con stays)")
money.set_pay(a, pct=Decimal("10"), driver=Decimal("4000"))
r = {x["load_id"]: x for x in money.sheet(eh, WS)["rev"] if x["load_id"]}
check(r[a]["amount"] == Decimal("4800.00") and r[a]["fee"] == Decimal("480.00") and r[a]["driver"] == Decimal("4000.00"), "Edit: % and typed driver pay")
money.set_pay(a)
r = {x["load_id"]: x for x in money.sheet(eh, WS)["rev"] if x["load_id"]}
check(not r[a]["edited"] and r[a]["driver"] == Decimal("4176.00"), "Reset to the rate con numbers")
try:
    money.set_pay(a, pct=Decimal("120"))
    check(False, "percent over 100 refused")
except ValueError:
    check(True, "percent over 100 refused")

# ------------------------------------------------------------------ extras on a load
x1 = money.add_extra(b, "Layover", Decimal("150"), WS + timedelta(days=4), False, "waited at receiver")
sh = money.sheet(eh, WS)
rows = sh["rev"]
i = [k for k, x in enumerate(rows) if x.get("load_id") == b][0]
check(rows[i + 1].get("extra_of") == b and rows[i + 1]["driver"] == Decimal("150.00") and rows[i + 1]["fee"] == 0,
      "layover right under its load, driver gets 100%")
check(sh["t"]["driver_rev"] == Decimal("4176.00") + Decimal("2436.00") + Decimal("150.00") and sh["t"]["gross"] == Decimal("7750.00"),
      "totals include the layover")
x2 = money.add_extra(b, "Detention", Decimal("100"), None, True)
d2 = [x for x in money.sheet(eh, WS)["rev"] if x.get("extra_id") == x2][0]
check(d2["fee"] == Decimal("13.00") and d2["driver"] == Decimal("87.00"), "'take dispatch % from it' when ticked")
money.delete_extra(x2)
check(not [x for x in money.sheet(eh, WS)["rev"] if x.get("extra_id") == x2], "remove an extra")
money.move([b], WS + timedelta(days=7), "test")
check(any(x.get("extra_of") == b for x in money.sheet(eh, WS + timedelta(days=7))["rev"]), "the extra goes with the load to another check")
money.move([b], None)

# ------------------------------------------------------------------ deductions, printed sheet
money.add_line(eh, WS, "deduction", label="Miscellaneous", amount=Decimal("915.18"), reason="WEEK 10/12-10/19", day=WS + timedelta(days=9))
money.add_line(eh, WS, "fuel", day=WS + timedelta(days=1), amount=Decimal("894.15"), def_amt=Decimal("47.05"), dead_head=Decimal("68.88"))
with db.conn() as c:
    c.execute("UPDATE drivers SET short_code = 'EH' WHERE id = %s", (eh,))
    for k, v in (("company_name", "TEST TRANSPORT LLC"), ("company_address", "1 Main St\nAurora, CO 80016"),
                 ("company_phone", "303-000-0000"), ("company_email", "office@example.com")):
        c.execute("INSERT INTO settings (key, value) VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (k, v))
sh = money.sheet(eh, WS)
L = paysheet.layout(sh)
check(L["name"] == "ELLIOT HARLOW / EH" and L["dates"] == (WS, money.today(), WS + timedelta(days=9))
      and L["addr1"] == "100 Test St" and L["addr2"] == "Denver, CO 80000", "sheet: NAME / CODE, Monday · made on · Wednesday, address on 2 lines")
check([x["name"] for x in L["ded"]][:10] == money.DEDUCTIONS and [x for x in L["ded"] if x["amount"]][0]["name"] == "Miscellaneous",
      "sheet: every deduction of the list, the typed one filled in")
data = money.pdf(sh)
from pypdf import PdfReader  # noqa: E402
txt = "\n".join(p.extract_text() for p in PdfReader(io.BytesIO(data)).pages)
check(data[:4] == b"%PDF" and "TEST TRANSPORT LLC" in txt and "ELLIOT HARLOW / EH" in txt and "Weekly Settlement" in txt
      and f"{WS + timedelta(days=9):%m/%d/%Y}" in txt and "Lumpers/Delivery" in txt and "Total Check Paid" in txt
      and "3449404 Layover" in txt and "LANDSTAR" in txt, "PDF in the sheet layout")
from openpyxl import load_workbook  # noqa: E402
wb = load_workbook(io.BytesIO(money.excel(sh)))
vals = [c.value for row in wb.active.iter_rows() for c in row if c.value is not None]
check("ELLIOT HARLOW / EH" in vals and "Log Books" in vals and "Driver pay" in vals and "Total Check Paid" in vals
      and "TEST TRANSPORT LLC" in vals and wb.active.column_dimensions["H"].hidden, "Excel in the sheet layout (trailer columns hidden at 0%)")
check(paysheet.summary_line(sh) == f"Settlement {WS:%m/%d}–{WS + timedelta(days=6):%m/%d} · paid Wed {WS + timedelta(days=9):%m/%d} · "
      + paysheet._m(sh["t"]["check"]), "the line sent with the PDF")

# ------------------------------------------------------------------ pages
from fastapi.testclient import TestClient  # noqa: E402

from app.web import app  # noqa: E402
cl = TestClient(app)
from tests._auth import login as _login  # v5.0: email + password, then the authenticator code
_login(cl)
h = cl.get(f"/settlements?week={WS.isoformat()}&driver={eh}").text
check('id="rp-%d"' % a in h and "Edit numbers" in h and "Add layover / detention" in h and "Move to another check" in h,
      "page: ⋮ menu and the panel under each load")
check("↳ Layover" in h and "driver gets 100%" in h and "Already paid up front on the" in h and "3280537" in h, "page: layover line, up-front note")
check("<th>Broker</th>" not in h and "BOL in" in h and ">Drop<" in h and "Driver pay" in h, "page: compact columns")
check(("📨 Send &amp; pay" in h or "📨 Send & pay" in h) and f"/settlements/{eh}/{WS.isoformat()}.pdf" in h, "page: Print / PDF and Send to driver")
nxt = f"/settlements?week={WS.isoformat()}&driver={eh}"
r = cl.post(f"/loads/{a}/pay-edit", data={"amount": "$4,750", "pct": "", "note": "lumper", "next": nxt}, follow_redirects=False)
check(r.status_code == 303 and q("SELECT pay_amount, pay_edit_note FROM loads WHERE id = %s", a)[0]["pay_amount"] == Decimal("4750.00"),
      "POST Edit numbers")
r = cl.post(f"/loads/{a}/pay-edit", data={"reset": "1", "next": nxt}, follow_redirects=False)
check(q("SELECT pay_amount FROM loads WHERE id = %s", a)[0]["pay_amount"] is None, "POST Reset")
r = cl.post(f"/loads/{a}/extras", data={"kind": "TONU", "amount": "250", "next": nxt}, follow_redirects=False)
xid = q("SELECT id FROM load_extras WHERE load_id = %s AND kind = 'TONU'", a)
check(r.status_code == 303 and xid, "POST add an extra")
cl.post(f"/load-extras/{xid[0]['id']}/delete", data={"next": nxt}, follow_redirects=False)
check(not q("SELECT id FROM load_extras WHERE load_id = %s AND kind = 'TONU'", a), "POST remove an extra")
r = cl.get(f"/settlements/{eh}/{WS.isoformat()}.pdf")
check(r.status_code == 200 and r.headers["content-type"] == "application/pdf" and "inline" in r.headers["content-disposition"], "GET the PDF")
check(cl.get(f"/settlements/{eh}/{WS.isoformat()}.xlsx").status_code == 200, "GET the Excel")
r = cl.post("/settings/company", data={"company_name": "NEW NAME LLC", "company_address": "x", "company_phone": "1", "company_email": "e@x.com"},
            follow_redirects=False)
check(money.company()["name"] == "NEW NAME LLC" and "NEW NAME LLC" in cl.get("/settings").text, "Settings → Company")
cl.post(f"/drivers/{eh}/pay", data={"dispatch_pct": "13", "trailer_pct": "5", "escrow_week": "0", "address": "100 Test St, Denver, CO 80000",
                                    "short_code": "EHX"}, follow_redirects=False)
d = q("SELECT short_code, trailer_pct FROM drivers WHERE id = %s", eh)[0]
check(d["short_code"] == "EHX" and d["trailer_pct"] == 5, "driver page: short code")
h = cl.get(f"/settlements?week={WS.isoformat()}&driver={eh}").text
check("Trailer %" in h and "/ EHX" in h, "trailer columns only when he has a trailer %")

# ------------------------------------------------------------------ 📨 Send to driver
res = paysheet.send(eh, WS)
check(not res[0][0] and "No way to reach" in res[0][1], "send: says so when there's no way to reach him")
sent = []
mailer.enabled = lambda: True
mailer.send = lambda to, subject, body, attachments=None, **k: (sent.append((to, subject, attachments)) or ("<id>", ""))
r = cl.post(f"/settlements/{eh}/{WS.isoformat()}/send", follow_redirects=False)
from tests import _jobs  # noqa: E402 - v5.4.2: sent in the background
_jobs.wait()
s = money.get_settlement(eh, WS)
check(r.status_code == 303 and sent and sent[0][0] == "eh@example.com" and sent[0][2][0][0][:4] == b"%PDF"
      and sent[0][1].startswith("Settlement ") and s["sent_at"] and s["sent_via"] == "email", "send: PDF by email (his usual way), Sent logged")
h = cl.get(f"/settlements?week={WS.isoformat()}&driver={eh}").text
check("📨 Send again" in h and "✓ Paid" in h and "Sent " in h and money.is_paid(eh, WS), "page shows when it was sent (v5.3.1: and the check is paid)")

# ------------------------------------------------------------------ paid lock
money.mark_paid(eh, WS)
try:
    money.add_extra(b, "Layover", Decimal("50"))
    check(False, "paid check refuses extras")
except ValueError:
    check(True, "paid check refuses extras")
r = cl.post(f"/loads/{b}/pay-edit", data={"amount": "1", "next": nxt}, follow_redirects=False)
check(q("SELECT pay_amount FROM loads WHERE id = %s", b)[0]["pay_amount"] is None, "paid check refuses Edit numbers")
sh = money.sheet(eh, WS)
check(not sh["live"] and any(x.get("extra_of") == b for x in sh["rev"]) and money.pdf(sh)[:4] == b"%PDF", "paid snapshot keeps the layover; PDF of a paid check")
h = cl.get(f"/settlements?week={WS.isoformat()}&driver={eh}").text
check("row-menu" not in h, "no ⋮ on a paid check")
print("ALL PASS")
