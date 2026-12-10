"""
v4.8.0 tests: the new look. Number cards with trend lines, Settlements (＋ deduction / bonus, fuel days on the page, no fuel
report button), Factoring (⋮ per row, no tick boxes, All ready BOLs zip), Fuel reports by week (drivers, move a fuel line to
another driver), Loads tabs + the side view, Unassigned (Assign per row), BOL tabs, the search that does things, the back
link, the driver page (Needs attention, Checks, Documents with expiry), phone bits.
Run:  DATABASE_URL=postgresql://... python -m tests.test_v48
"""
import os
import tempfile
from datetime import date, datetime, timedelta
from decimal import Decimal

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols48-")
os.environ["DOCS_DIR"] = tempfile.mkdtemp(prefix="docs48-")
for _k in ("GEMINI_API_KEY", "MAPS_PROVIDER", "SMS_URL", "TEST_MODE", "BOL_WATCH_FOLDER_ID", "TELEGRAM_BOT_TOKEN", "MAIL_USER"):
    os.environ.pop(_k, None)

from app import db, driverdocs, fuel, kpi, money  # noqa: E402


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
WS = money.week_start(T) - timedelta(days=14)          # a week whose deadline has passed
with db.conn() as c:
    c.execute("TRUNCATE settlements, settlement_lines, load_extras, bols, stops, loads, files, drivers, driver_docs RESTART IDENTITY CASCADE")
    c.execute("INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
    c.execute("""INSERT INTO settings (key, value) VALUES ('pay_bol_rule_from', '2020-01-01T00:00:00-06:00')
                 ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""")
    eh = c.execute("""INSERT INTO drivers (name, folder_id, dispatch_pct, short_code) VALUES ('Test Harlow', 'f-e', 13, 'TH') RETURNING id""").fetchone()["id"]
    og = c.execute("""INSERT INTO drivers (name, folder_id, dispatch_pct) VALUES ('Other Guy', 'f-o', 10) RETURNING id""").fetchone()["id"]


def mk(bill, pickup, amount, driver=None, bol=True, delivered=True, loaded=True):
    with db.conn() as c:
        lid = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, broker_name, loaded_at, delivered_at, route_miles)
                           VALUES (%s, %s, %s, %s, %s, 'LANDSTAR', %s, %s, 800) RETURNING id""",
                        (driver if driver is not None else eh, bill, pickup, pickup + timedelta(days=2), amount,
                         datetime.now(TZ) if loaded else None, datetime.now(TZ) if delivered else None)).fetchone()["id"]
        c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 1, 'pickup', 'FORT WORTH', 'TX', %s)", (lid, pickup))
        sd = c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 2, 'drop', 'DENVER', 'CO', %s) RETURNING id",
                       (lid, pickup + timedelta(days=2))).fetchone()["id"]
        if bol:
            c.execute("INSERT INTO bols (load_id, stop_id, source, status, decided_at) VALUES (%s, %s, 'upload', 'accepted', %s)",
                      (lid, sd, datetime.combine(pickup + timedelta(days=2), datetime.min.time(), TZ).replace(hour=13, minute=30)))
    return lid


a = mk("4800001", WS + timedelta(days=1), 4800)
b = mk("4800002", WS + timedelta(days=3), 2800)
w = mk("4800003", T - timedelta(days=3), 1900, bol=False)                       # delivered, no BOL
r_ = mk("4800004", T, 2100, bol=False, delivered=False)                         # on the road today
un = mk("4800005", T + timedelta(days=1), 2500, driver=None, bol=False, delivered=False, loaded=False)
with db.conn() as c:
    c.execute("UPDATE loads SET driver_id = NULL WHERE id = %s", (un,))

# ------------------------------------------------------------------ number cards
check(kpi.points([1, 2, 3]) and kpi.points([5, 5, 5]) == "" and kpi.points([7]) == "", "trend line: points, nothing for a flat or 1-value line")
check(kpi.change([100, 110]) == ("↗ 10%", "up") and kpi.change([100, 90]) == ("↘ 10%", "dn") and kpi.change([0, 0]) == ("", "mu"), "change vs the week before")
c_ = kpi.card("Fuel", "$1", series=[100, 120], good_down=True)
check(c_["dc"] == "dn", "fuel going up is shown red (good_down)")
check(kpi.short_money(52500) == "$52.5k" and kpi.short_money(123456) == "$123k" and kpi.short_money(950) == "$950", "short money")
s_ = kpi.by_week("count(*)", "l.driver_id = %s", (eh,))
check(len(s_) == 10, "10 weeks of trend")

from fastapi.testclient import TestClient  # noqa: E402

from app.web import app  # noqa: E402
cl = TestClient(app)
from tests._auth import login as _login  # v5.0: email + password, then the authenticator code
_login(cl)

# ------------------------------------------------------------------ Settlements (board BD)
h = cl.get(f"/settlements?week={WS.isoformat()}&driver={eh}").text
check('class="kpis' in h and "Checks this week" in h and "<svg" in h, "settlements: number cards with trend lines")
check("Upload fuel report" not in h and "Fuel report in" not in h, "no fuel report button / link on Settlements")
check('class="plus-btn"' in h and 'value="deduction"' in h and 'value="revenue"' in h and "take dispatch % from it" in h,
      "＋ opens Deduction / Bonus with 'take dispatch %'")
check('<meta name="ft-here" content="Settlements · week' in h and "Test Harlow" in h.split('name="ft-here"')[1][:120], "the page says what it is (for the back link)")
url = f"/settlements/{eh}/{WS.isoformat()}/line"
cl.post(url, data={"kind": "revenue", "label": "BONUS", "amount": "100", "reason": "Clean inspection", "day": (WS + timedelta(days=2)).isoformat()})
bon = q("SELECT * FROM settlement_lines WHERE kind = 'revenue'")[0]
check(bon["pct"] == 0 and bon["reason"] == "Clean inspection", "a bonus: no dispatch % unless ticked")
cl.post(url, data={"kind": "revenue", "label": "BONUS", "amount": "200", "take_pct": "1"})
check(q("SELECT pct FROM settlement_lines WHERE kind = 'revenue' AND amount = 200")[0]["pct"] is None, "ticked: the driver's dispatch % is taken")
sh = money.sheet(eh, WS)
check(next(x for x in sh["rev"] if x.get("line_id") and x["amount"] == 200)["fee"] == Decimal("26.00"), "... 13% of 200")
r = cl.post(url, data={"kind": "deduction", "label": "Tollways", "amount": "46.75", "reason": "PikePass", "next": f"/settlements?week={WS.isoformat()}&driver={eh}#adjust"},
            follow_redirects=False)
check(r.status_code == 303 and r.headers["location"].endswith("#adjust"), "a deduction, back to the same place")
ded = q("SELECT * FROM settlement_lines WHERE kind = 'deduction'")[0]
cl.post(f"/settlement-lines/{ded['id']}/edit", data={"amount": "50", "reason": "PikePass 10/19", "day": (WS + timedelta(days=6)).isoformat(),
                                                     "next": "/settlements"})
ded = q("SELECT * FROM settlement_lines WHERE id = %s", ded["id"])[0]
check(ded["amount"] == Decimal("50.00") and ded["reason"] == "PikePass 10/19" and ded["day"] == WS + timedelta(days=6),
      "⋮ Edit a deduction: amount, note, date")
cl.post(url, data={"kind": "fuel", "day": (WS + timedelta(days=1)).isoformat(), "amount": "700", "dead_head": "40", "next": "/x"})
f1 = q("SELECT * FROM settlement_lines WHERE kind = 'fuel'")[0]
h = cl.get(f"/settlements?week={WS.isoformat()}&driver={eh}").text
check('class="fuel48"' in h and "1 day · fuel" in h and "dead head +$40.00" in h and f'id="fp-{f1["id"]}"' in h, "fuel: one line that opens to the days")
check("DEDUCTION · TOLLWAYS" in h.upper() and "+$100.00" in h and "−$50.00" in h, "deductions & bonuses list")
check(h.count('class="plus-menu') >= 2, "＋ Add a fuel line by hand is there too")
check("money-only" in h and "open this page there" in h, "phone: 'open on a computer'")

# ------------------------------------------------------------------ Fuel reports page (board BH)
h = cl.get(f"/settlements/fuel?week={WS.isoformat()}").text
check("Drivers on the report" in h and "Test Harlow" in h and "Upload fuel report" in h and "Choose the fuel report" in h, "fuel page: drivers, upload")
check("Other charges, deductions &amp; bonuses" in h and "Move to another driver" in h, "fuel page: other charges + ⋮ move")
r = cl.post(f"/settlement-lines/{f1['id']}/move-driver", data={"driver_id": str(og), "next": f"/settlements/fuel?week={WS.isoformat()}"}, follow_redirects=False)
check(r.status_code == 303 and money.sheet(og, WS)["fuel"][0]["id"] == f1["id"] and not money.sheet(eh, WS)["fuel"], "fuel line moved to the other driver's check")
r = cl.post(f"/settlement-lines/{f1['id']}/move-driver", data={"driver_id": str(og)}, follow_redirects=True)
check("his line already" in r.text, "moving to the same driver says so")
wv = fuel.week_view(WS)
check([g["name"] for g in wv["drivers"]] == ["Other Guy"] and wv["totals"]["fuel"] == Decimal("700.00"), "week view: who has fuel, totals")

# ------------------------------------------------------------------ Factoring (board BE)
h = cl.get("/factoring").text
check('type="checkbox" name="ids"' not in h and "Selected" not in h and "All ready BOLs (zip)" in h, "factoring: no tick boxes, no bar, All ready BOLs (zip)")
check("RC + BOLs (zip)" in h and "Mark uploaded to factoring" in h and "Move to another check" in h and "Open his check" in h, "factoring: ⋮ per row")
cl.post("/factoring/action", data={"ids": str(a), "action": "uploaded", "next": "/factoring"})
check(q("SELECT factored_at FROM loads WHERE id = %s", a)[0]["factored_at"], "⋮ Mark uploaded works for that one load")

# ------------------------------------------------------------------ Loads (boards AZ + BI)
h = cl.get("/loads").text
check('class="kpis' in h and "Loads this week" in h and "Waiting for BOL" in h and "On the road" in h, "loads: cards + tabs")
check(f'data-peek="/loads/{a}/peek"' in h and "Fort Worth TX → Denver CO" in h, "loads: one row per load with its route, opens on the side")
p = cl.get(f"/loads/{a}/peek").text
check("4800001" in p and "Open the load" in p and "Test Harlow" in p, "the side view")
h = cl.get("/loads?tab=road").text
check("4800004" in h and "4800001" not in h, "tab: On the road")
h = cl.get("/loads?tab=wait").text
check("4800003" in h and "4800001" not in h, "tab: Waiting for BOL")
h = cl.get("/loads?tab=today").text
check("4800004" in h and "4800002" not in h, "tab: Today")
h = cl.get("/loads?tab=unassigned").text
check("4800005" in h and "Assign</button>" in h and "It's a preload" in h and 'name="load_id"' not in h, "Unassigned: Assign per row, ⋮, no tick boxes")

# ------------------------------------------------------------------ BOLs tabs (board BF)
h = cl.get("/bols").text
check("Waiting for BOL" in h and 'id="bol-pv"' in h, "BOLs: tabs + the preview next to the list")
check('id="waiting"' in cl.get("/bols?tab=waiting").text, "BOLs: Waiting for BOL tab")

# ------------------------------------------------------------------ the search that does things
it = cl.get("/search/suggest", params={"q": "fuel"}).json()["items"]
check(it[0]["kind"] == "do" and it[0]["url"] == "/settlements/fuel", "'fuel' → the fuel report")
it = cl.get("/search/suggest", params={"q": "send"}).json()["items"]
check(it[0]["kind"] == "do" and "Send tomorrow" in it[0]["label"], "'send' → send tomorrow's loads")
it = cl.get("/search/suggest", params={"q": "harlow check"}).json()["items"]
check(it[0]["kind"] == "do" and it[0]["url"].startswith("/settlements?week=") and f"driver={eh}" in it[0]["url"], "'harlow check' → his check")
it = cl.get("/search/suggest", params={"q": "4800002"}).json()["items"]
check(any(i["kind"] == "load" for i in it) and not any(i["kind"] == "do" for i in it), "a load # still finds the load")

# ------------------------------------------------------------------ driver page (board BB): documents, Needs attention
check(driverdocs.state(T - timedelta(days=1), T) == "expired" and driverdocs.state(T + timedelta(days=10), T) == "soon"
      and driverdocs.state(T + timedelta(days=90), T) == "ok" and driverdocs.state(None) == "none", "document states")
r = cl.post(f"/drivers/{eh}/docs", data={"kind": "Medical card", "expires": (T + timedelta(days=12)).isoformat(), "note": "renew"},
            files={"file": ("med card.pdf", b"%PDF-1.4 test", "application/pdf")}, follow_redirects=False)
doc = q("SELECT * FROM driver_docs")[0]
check(r.status_code == 303 and doc["kind"] == "Medical card" and os.path.exists(doc["file_path"]) and doc["file_path"].startswith(os.environ["DOCS_DIR"]),
      "＋ a document: kept on the server in DOCS_DIR")
check(cl.get(f"/driver-docs/{doc['id']}/file").content == b"%PDF-1.4 test", "the file opens")
r = cl.post(f"/drivers/{eh}/docs", data={"kind": "CDL", "expires": ""}, follow_redirects=True)
check("Pick the file or type the expiry date" in r.text, "a document needs a file or a date")
r = cl.post(f"/drivers/{eh}/docs", data={"kind": "CDL"}, files={"file": ("x.exe", b"MZ", "application/octet-stream")}, follow_redirects=True)
check("A PDF or a photo" in r.text, "only PDFs / photos")
h = cl.get(f"/drivers/{eh}").text
check("Needs attention" in h and "Medical card expires" in h and "4800003" in h and "Ask for BOL" in h, "Needs attention: his document, his BOL")
check('class="kpis' in h and "Last check" in h and 'id="checks"' in h and 'id="docs"' in h and "in 12 days" in h, "driver page: cards, Checks, Documents")
check('data-back href="/fleet/drivers"' in h, "back link (remembers where you came from)")
cl.post(f"/driver-docs/{doc['id']}/edit", data={"expires": (T + timedelta(days=400)).isoformat(), "note": "renewed"})
check("Medical card expires" not in cl.get(f"/drivers/{eh}").text, "renewed: off Needs attention")
cl.post(f"/driver-docs/{doc['id']}/delete")
check(not q("SELECT 1 FROM driver_docs") and not os.path.exists(doc["file_path"]), "take a document off (the file too)")

# ------------------------------------------------------------------ the load page (board BA), Today, the menu
h = cl.get(f"/loads/{a}").text
check('class="kpis' in h and "Driver&#39;s check" in h or "Driver's check" in h, "load page: number cards")
check('data-back href=' in h and "Fort Worth, TX → Denver, CO" in h, "load page: back link, route line")
h = cl.get("/today").text
check("Pickups today" in h and "Deliveries today" in h, "Today: number cards")
check("Fuel reports" in h and "Search or do" in h and "data-more-menu" in h, "menu: Fuel reports, the search, phone More")
print("ALL V4.8 TESTS PASSED")
