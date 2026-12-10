"""
v4.5.0 tests: pay weeks, factoring (uploaded, move / pay up front, zip), settlements (the Excel math, trailer %,
cash advance, escrow, paid lock, YTD, Excel), search, new look pages.
Run:  DATABASE_URL=postgresql://... python -m tests.test_v45
"""
import io
import os
import tempfile
import zipfile
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols45-")
os.environ["APP_ENCRYPTION_KEY"] = "Zm9yLXRlc3RzLW9ubHktMzItYnl0ZXMtbG9uZy1rZXk="
for _k in ("TELEGRAM_BOT_TOKEN", "MAIL_USER", "MAIL_PASSWORD", "GEMINI_API_KEY", "MAPS_PROVIDER"):
    os.environ.pop(_k, None)

from app import db, drive, money  # noqa: E402


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        raise SystemExit(1)


def q(sql, *a):
    with db.conn() as c:
        return c.execute(sql, a).fetchall()


drive.download = lambda fid: b"%PDF-1.4 rate con " + fid.encode()

# ------------------------------------------------------------------ weeks (v4.6.12: Mon-Sun by pickup, BOL by Tue 2 PM)
check(money.week_start(date(2026, 10, 12)) == date(2026, 10, 12) and money.week_start(date(2026, 10, 18)) == date(2026, 10, 12)
      and money.week_start(date(2026, 10, 19)) == date(2026, 10, 19), "pay week = Monday..Sunday")
check(money.pay_date(date(2026, 10, 12)) == date(2026, 10, 20), "paid the Tuesday after")
dl = money.deadline(date(2026, 10, 12))
check(dl.date() == date(2026, 10, 20) and (dl.hour, dl.minute) == (14, 0), "BOLs by Tuesday 2:00 PM")
check(money.default_week(date(2026, 10, 19)) == date(2026, 10, 12) and money.default_week(date(2026, 10, 20)) == date(2026, 10, 12)
      and money.default_week(date(2026, 10, 21)) == date(2026, 10, 19), "default week = the check being made now")
info = money.week_info(date(2026, 10, 12))
check(info["label"] == "Week 42 · Mon 10/12 – Sun 10/18" and info["pay_label"] == "paid Wed 10/21", "week label")
TZ_ = money.TZ
check(money.rolled(date(2026, 10, 12), datetime(2026, 10, 20, 13, 59, tzinfo=TZ_)) == date(2026, 10, 12)
      and money.rolled(date(2026, 10, 12), datetime(2026, 10, 20, 14, 1, tzinfo=TZ_)) == date(2026, 10, 19)
      and money.rolled(date(2026, 10, 12), datetime(2026, 10, 28, 9, 0, tzinfo=TZ_)) == date(2026, 10, 26),
      "BOL by Tue 1:59 PM = this check; 2:01 PM = next; a week later = the one after")

# ------------------------------------------------------------------ data: Artie's week like his Excel sheet 1
db.init_schema()
WS = date(2026, 10, 12)
with db.conn() as c:
    c.execute("TRUNCATE settlements, settlement_lines, bols, driver_messages, stops, loads, files, drivers RESTART IDENTITY CASCADE")
    c.execute("""INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01')
                 ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""")
    c.execute("""INSERT INTO settings (key, value) VALUES ('pay_bol_rule_from', '2020-01-01T00:00:00-06:00')
                 ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""")
    ar = c.execute("INSERT INTO drivers (name, folder_id, email) VALUES ('Artie Upton', 'f-1', 'artie@example.com') RETURNING id").fetchone()["id"]
    bo = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Bruno Palmer', 'f-2') RETURNING id").fetchone()["id"]


def mk(driver, bill, amount, pickup, bol_at=None, delivered=True, broker="LANDSTAR"):
    """bol_at = when the BOL was accepted (office time)."""
    with db.conn() as c:
        lid = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, broker_name, loaded_at, delivered_at)
                           VALUES (%s, %s, %s, %s, %s, %s, now(), %s) RETURNING id""",
                        (driver, bill, pickup, pickup + timedelta(days=1), amount, broker,
                         datetime.now(timezone.utc) if delivered else None)).fetchone()["id"]
        c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 1, 'pickup', 'DENVER', 'CO', %s)", (lid, pickup))
        sd = c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 2, 'drop', 'OMAHA', 'NE', %s) RETURNING id",
                       (lid, pickup + timedelta(days=1))).fetchone()["id"]
        c.execute("INSERT INTO files (drive_file_id, driver_id, name, status, load_id, uploaded_at) VALUES (%s, %s, %s, 'done', %s, now())",
                  (f"rc-{bill}", driver, f"DENVER CO-OMAHA NE TRUCK 23048 {bill}.pdf", lid))
        if bol_at:
            c.execute("INSERT INTO bols (load_id, stop_id, source, status, decided_at) VALUES (%s, %s, 'upload', 'accepted', %s)",
                      (lid, sd, bol_at.replace(tzinfo=TZ_)))
    return lid


l1 = mk(ar, "4850534", 2800, date(2026, 10, 13), datetime(2026, 10, 14, 10, 0))
l2 = mk(ar, "4531644", 1800, date(2026, 10, 14), datetime(2026, 10, 15, 9, 0), broker="GREATWIDE")
l3 = mk(ar, "5217034", 2700, date(2026, 10, 18), datetime(2026, 10, 20, 13, 30))     # Sunday pickup, BOL Tue 1:30 PM: this check
l4 = mk(ar, "6000001", 1000, date(2026, 10, 18), datetime(2026, 10, 20, 15, 0))      # Sunday pickup, BOL Tue 3 PM: next check
l5 = mk(ar, "7000001", 2200, date(2026, 10, 17), delivered=False)                    # on the road, no BOL
l6 = mk(bo, "8000001", 3000, date(2026, 10, 15), datetime(2026, 10, 16, 18, 0))
l7 = mk(ar, "7100001", 1500, date(2026, 10, 19), datetime(2026, 10, 20, 9, 0))       # picked up next week

rows = money.week_loads(WS)
check([r["bill_number"] for r in rows if r["driver_id"] == ar] == ["4850534", "4531644", "5217034"],
      "check: picked up Mon..Sun with the BOL in by Tue 2 PM (3 PM = next check, no BOL = not on it, next week's pickup = not on it)")
check(sum(r["amount"] for r in rows) == Decimal("10300.00"), "week total")
nxt = {r["id"]: r for r in money.week_loads(WS + timedelta(days=7))}
check(l4 in nxt and nxt[l4]["why_kind"] == "roll" and "after its pay day" in nxt[l4]["why"] and l7 in nxt and nxt[l7]["why_kind"] == "ok",
      "the late BOL rolls to next week's check, tagged; next week's own pickup is there too")
w = money.waiting_loads(WS, ar)
check([x["id"] for x in w] == [l5], "Not on this check: the load still without a BOL")

# ------------------------------------------------------------------ settlement math (= the driver's Excel sheet)
for day, fuel, dfe, dh in ((date(2026, 10, 14), "292.40", "55.74", "26.85"), (date(2026, 10, 15), "307.06", "0", "75.29"),
                           (date(2026, 10, 18), "379.63", "0", "88.15")):
    money.add_line(ar, WS, "fuel", day=day, amount=Decimal(fuel), def_amt=Decimal(dfe), dead_head=Decimal(dh))
sh = money.sheet(ar, WS)
t = sh["t"]
check(t["gross"] == Decimal("7300.00") and t["dispatch"] == Decimal("730.00") and t["driver_rev"] == Decimal("6570.00"),
      "revenues: 7,300 gross, 10% = 730, driver 6,570 (Excel: 6570)")
check(t["fuel_def"] == Decimal("1034.83") and t["after_deductions"] == Decimal("5535.17"), "fuel + DEF 1,034.83 → total after deductions 5,535.17 (Excel)")
check(t["dead_head"] == Decimal("190.29") and t["check"] == Decimal("5725.46"), "+ dead head 190.29 → check 5,725.46 (Excel)")

money.add_line(ar, WS, "deduction", label="IFTA", amount=Decimal("286.36"), reason="Q4")
money.add_line(ar, WS, "revenue", label="BONUS LEVEL3", amount=Decimal("100"), pct=Decimal("0"))
money.add_line(ar, WS, "fuel", day=date(2026, 10, 16), cash_adv=Decimal("100"))
with db.conn() as c:
    c.execute("UPDATE drivers SET trailer_pct = 5, escrow_week = 50 WHERE id = %s", (ar,))
t = money.sheet(ar, WS)["t"]
# 7300 gross loads: dispatch 730, trailer 365; bonus 100 at 0%
check(t["gross"] == Decimal("7400.00") and t["trailer"] == Decimal("365.00") and t["driver_rev"] == Decimal("6305.00"),
      "trailer % of the gross (5%): 7,300 → 365; bonus line at 0%")
check(t["deductions"] == Decimal("286.36") and t["cash_adv"] == Decimal("100.00") and t["escrow"] == Decimal("50.00")
      and t["check"] == Decimal("6305.00") - Decimal("1034.83") - Decimal("286.36") + Decimal("190.29") - 100 - 50,
      "deductions, cash advance and escrow come off the check")

# ------------------------------------------------------------------ factoring: uploaded, move, pay up front
money.set_factored([l1, l2], True)
check(all(r["factored_at"] for r in money.week_loads(WS) if r["id"] in (l1, l2)), "Mark uploaded to factoring")
ready = [r["id"] for r in money.fact_ready()]
check(l3 in ready and l6 in ready and l1 not in ready and l5 not in ready, "Factoring → Ready to upload: BOL in, not uploaded yet")
n, stuck = money.move([l5], WS, "driver asked for an advance")
r5 = next(r for r in money.week_loads(WS) if r["id"] == l5)
check(n == 1 and r5["up_front"] and r5["pay_note"] == "driver asked for an advance" and "no BOL yet" in r5["why"],
      "pay up front: a load on the road, no BOL, moved to this week's check")
check(l5 in [r["id"] for r in money.fact_waiting()], "paid up front without a BOL: waits for its BOL on Factoring")
check(any(r["load_id"] == l5 and r["up_front"] for r in money.sheet(ar, WS)["rev"]), "it shows 'up front' on the settlement")
money.move([l3], WS + timedelta(days=7))
check(l3 not in [r["id"] for r in money.week_loads(WS)] and any(r["id"] == l3 and r["moved"] for r in money.week_loads(WS + timedelta(days=7))),
      "move a load to next week's check (tagged moved)")
money.move([l3], None)
check(l3 in [r["id"] for r in money.week_loads(WS)], "back to its own week")

# ------------------------------------------------------------------ paid lock + YTD
paid_t = money.mark_paid(ar, WS)
with db.conn() as c:
    c.execute("UPDATE drivers SET dispatch_pct = 20 WHERE id = %s", (ar,))
sh = money.sheet(ar, WS)
check(not sh["live"] and sh["t"]["check"] == paid_t["check"] and sh["dispatch_pct"] == Decimal("10"),
      "paid week keeps exactly what was paid (changing the % later doesn't change it)")
n, stuck = money.move([l1], WS + timedelta(days=7))
check(n == 0 and stuck == ["4850534"], "a load on a paid check can't be moved")
n, stuck = money.move([l4], WS)
check(n == 0 and stuck == ["6000001"], "nothing can be moved onto a paid check")
try:
    money.add_line(ar, WS, "deduction", label="Taxi", amount=Decimal(20))
    check(False, "paid week refuses new lines")
except ValueError:
    check(True, "paid week refuses new lines")
y = money.ytd(ar, WS)
check(y["weeks"] == 1 and y["check"] == paid_t["check"] and y["escrow_all"] == Decimal("50.00"), "YTD: paid checks and escrow held")
lst = {x["driver"]["id"]: x for x in money.week_drivers(WS)}
check(lst[ar]["status"] == "paid" and lst[bo]["status"] == "nofuel" and lst[bo]["loads"] == 1, "week list: Paid / No fuel")
money.unmark_paid(ar, WS)
check(money.sheet(ar, WS)["live"] and money.sheet(ar, WS)["dispatch_pct"] == Decimal("20"), "Undo paid: follows today's numbers again")
with db.conn() as c:
    c.execute("UPDATE drivers SET dispatch_pct = 10 WHERE id = %s", (ar,))

# ------------------------------------------------------------------ Excel, zip
from openpyxl import load_workbook  # noqa: E402
wb = load_workbook(io.BytesIO(money.excel(money.sheet(ar, WS))))
ws = wb.active
vals = [c.value for row in ws.iter_rows() for c in row if c.value is not None]
check("ARTIE UPTON" in vals and "Total Check Paid" in vals and "4850534" in vals and "IFTA" in vals and "Revenues" in vals,
      "settlement Excel in the driver's sheet layout")
data, problems = money.bol_zip([l1, l5])
z = zipfile.ZipFile(io.BytesIO(data))
names = z.namelist()
check(any(n.endswith("4850534.pdf") for n in names) and "_READ ME - missing.txt" in names and any("no accepted BOL" in p for p in problems),
      "Open BOLs: zip with the rate cons, and a note for loads without an accepted BOL")

# ------------------------------------------------------------------ pages
from fastapi.testclient import TestClient  # noqa: E402

from app.web import app  # noqa: E402
cl = TestClient(app)
from tests._auth import login as _login  # v5.0: email + password, then the authenticator code
_login(cl)
r = cl.get("/factoring")
check(r.status_code == 200 and "5217034" in r.text and "4850534" not in r.text and "Ready to upload" in r.text and "Tue 1:30 PM" in r.text,
      "Factoring page: Ready to upload, by the day the BOL came in")
r = cl.get("/factoring?view=up")
check("4850534" in r.text and "Uploaded ·" in r.text, "Uploaded: what was marked uploaded this week")
r = cl.get("/factoring?view=wait")
check("7000001" in r.text and "up front" in r.text and "Paid up front, still on the road" in r.text, "Waiting for BOL: incl. paid up front")
r = cl.post("/factoring/action", data={"ids": [str(l3)], "action": "uploaded", "next": "/factoring"}, follow_redirects=False)
check(r.status_code == 303 and q("SELECT factored_at FROM loads WHERE id = %s", l3)[0]["factored_at"] is not None, "bulk Mark uploaded")
r = cl.post("/factoring/action", data={"ids": [str(l1), str(l2)], "action": "zip", "week": WS.isoformat()})
check(r.status_code == 200 and r.headers["content-type"] == "application/zip", "Open BOLs (zip) download")
check(cl.get("/factoring.xlsx").status_code == 200 and cl.get("/factoring.xlsx?view=up").status_code == 200, "Factoring Excel")
r = cl.get(f"/settlements?week={WS.isoformat()}&driver={ar}")
check(r.status_code == 200 and "Total check paid" in r.text and "Send &amp; pay" in r.text and "BONUS LEVEL3" in r.text
      and "Bruno Palmer" in r.text, "Settlements page: the sheet + the drivers of the week")
r = cl.post(f"/settlements/{ar}/{WS.isoformat()}/line", data={"kind": "deduction", "label": "Parking", "amount": "abc"}, follow_redirects=False)
check(r.status_code == 303 and not q("SELECT 1 FROM settlement_lines WHERE label = 'Parking'"), "a wrong number isn't saved")
cl.post(f"/settlements/{ar}/{WS.isoformat()}/line", data={"kind": "deduction", "label": "Parking", "amount": "$250.00", "reason": "PMNT"})
check(q("SELECT amount FROM settlement_lines WHERE label = 'Parking'")[0]["amount"] == Decimal("250.00"), "add a deduction ($ and , are fine)")
cl.post(f"/settlements/{ar}/{WS.isoformat()}/paid", data={"on": "1"})
check(money.is_paid(ar, WS) and "✓ Paid" in cl.get(f"/settlements?week={WS.isoformat()}&driver={ar}").text, "Mark check paid from the page")
r = cl.get(f"/settlements/{ar}/{WS.isoformat()}.xlsx")
check(r.status_code == 200 and "spreadsheetml" in r.headers["content-type"], "settlement Excel download")
cl.post(f"/drivers/{bo}/pay", data={"dispatch_pct": "12", "trailer_pct": "3", "escrow_week": "25", "address": "Aurora, CO"})
d = q("SELECT dispatch_pct, trailer_pct, escrow_week FROM drivers WHERE id = %s", bo)[0]
check(d["dispatch_pct"] == Decimal("12") and d["trailer_pct"] == Decimal("3") and d["escrow_week"] == Decimal("25"), "driver page: Pay settings")
check('id="pay"' in cl.get(f"/drivers/{bo}").text, "driver page: Pay card")
# search
r = cl.get("/search?q=4531644", follow_redirects=False)
check(r.status_code == 303 and r.headers["location"] == f"/loads/{l2}", "search: an exact load # opens the load")
r = cl.get("/search?q=bruno")
check(r.status_code in (200, 303), "search: a driver")
r = cl.get("/search?q=zzzz")
check(r.status_code == 200 and "Nothing found" in r.text, "search: nothing found")
# new look
r = cl.get("/today")
check('class="sidenav"' in r.text and 'id="gsearch"' in r.text and 'class="attn"' in r.text and "Week by day" not in r.text
      and 'class="compact"' in r.text, "new look: left menu, search, one 'Needs attention' bar, 4 tabs, Compact on")
r = cl.get(f"/loads/{l2}")
check('class="steps head-steps"' in r.text and 'class="more-menu"' in r.text and 'id="add-charge"' in r.text and "status-card" not in r.text,
      "load page: status in the header, ⋯ More")
cl.post("/settings/compact", data={})
check('class="compact"' not in cl.get("/today").text, "Compact switch off")
cl.post("/settings/compact", data={"on": "on"})
print("\nALL V4.5 TESTS PASSED")

# ------------------------------------------------------------------ v4.5.1 fixes
with db.conn() as c:
    tr1 = c.execute("INSERT INTO trailers (trailer_number) VALUES ('A3839') RETURNING id").fetchone()["id"]
r = cl.post(f"/trailers/{tr1}/assign", data={"driver_id": str(bo), "start_date": "2026-10-10", "next": "/fleet/trailers"}, follow_redirects=False)
check(r.status_code == 303 and q("SELECT start_date FROM trailer_assignments WHERE trailer_id = %s AND driver_id = %s", tr1, bo)[0]["start_date"] == date(2026, 10, 10),
      "trailers: give a trailer to a driver from a past date")
check(q("SELECT trailer_number FROM loads_ext WHERE id = %s", l6)[0]["trailer_number"] == "A3839", "his load picked up after that date uses the trailer")
cl.post(f"/trailers/{tr1}/assign", data={"driver_id": str(ar), "start_date": "2026-10-15"})
h = q("SELECT driver_id, start_date, end_date FROM trailer_assignments WHERE trailer_id = %s ORDER BY start_date", tr1)
check(h[0]["end_date"] == date(2026, 10, 14) and h[1]["driver_id"] == ar, "moving it to another driver ends the previous one the day before")
r = cl.post(f"/trailers/{tr1}/assign", data={"driver_id": str(bo), "start_date": "2026-10-12"}, follow_redirects=True)
check("is with Artie Upton from 10/15/2026" in r.text, "can't put it on a day another driver has it later (says who)")
page = cl.get("/fleet/trailers?day=2026-10-12").text
check("On Mon 10/12" in page and "Bruno Palmer" in page and 'id="th-%d"' % tr1 in page and "Give to driver" in page,
      "trailers page: who had each trailer on a chosen day + history")
cl.post(f"/trailers/{tr1}/assign", data={"driver_id": "none", "start_date": "2026-10-18"})
check(q("SELECT end_date FROM trailer_assignments WHERE trailer_id = %s AND driver_id = %s", tr1, ar)[0]["end_date"] == date(2026, 10, 17),
      "'Nobody (he dropped it)' ends it")
r = cl.get("/loads")
check("4850534" in r.text and "8000001" in r.text and 'value="all" selected' in r.text, "Loads shows all loads by default")
r = cl.get(f"/loads/{l6}")
check('class="card assign-lane"' in r.text and "Preloaded on trailer" in r.text and "Change driver" in r.text, "load page: driver + trailer in one lane")
r = cl.get("/fleet/drivers")
check('id="brand-toggle"' in r.text and 'class="tabs fleet-tabs"' in r.text and "<h1>Drivers" in r.text,
      "app name opens the menu; fleet tabs only on phones; page title = the menu item")
print("\nALL V4.5.1 TESTS PASSED")

# ------------------------------------------------------------------ v4.5.1: connections changed in the app
from app import config  # noqa: E402
r = cl.post("/settings/connection/telegram", data={"TELEGRAM_BOT_TOKEN": "123456:SECRET-TOKEN-abcd"}, follow_redirects=False)
config.forget_cache()
raw = q("SELECT value FROM settings WHERE key = 'cfg:TELEGRAM_BOT_TOKEN'")[0]["value"]
check(r.status_code == 303 and config.TELEGRAM_BOT_TOKEN == "123456:SECRET-TOKEN-abcd" and raw.startswith("enc:") and "SECRET" not in raw,
      "Settings: the bot token is saved encrypted and used right away")
page = cl.get("/settings").text
check("SECRET-TOKEN" not in page and "•••• abcd saved" in page and 'id="cf-telegram"' in page, "the token is never shown again (last 4 only)")
cl.post("/settings/connection/telegram", data={"TELEGRAM_BOT_TOKEN": ""})
config.forget_cache()
check(config.TELEGRAM_BOT_TOKEN == "123456:SECRET-TOKEN-abcd", "saving with the box empty keeps the token")
os.environ["TELEGRAM_BOT_TOKEN"] = "999:FROM-ENV"
check(config.TELEGRAM_BOT_TOKEN == "999:FROM-ENV" and "from .env" in cl.get("/settings").text, "a value in .env wins (and says so)")
del os.environ["TELEGRAM_BOT_TOKEN"]
cl.post("/settings/connection/telegram", data={"TELEGRAM_BOT_TOKEN__clear": "on"})
config.forget_cache()
check(config.TELEGRAM_BOT_TOKEN == "", "remove the token")
cl.post("/settings/connection/email", data={"MAIL_USER": "me@example.com", "MAIL_PASSWORD": "abcd efgh ijkl mnop",
                                              "MAIL_FROM": "bol@example.com", "SMTP_PORT": "587", "MAIL_FROM_NAME": "Dispatch"})
config.forget_cache()
check(config.MAIL_USER == "me@example.com" and config.MAIL_PASSWORD == "abcdefghijklmnop" and config.MAIL_FROM == "bol@example.com",
      "Settings: mailbox + app password + alias")
r = cl.post("/settings/connection/email", data={"MAIL_USER": "not-an-email"}, follow_redirects=True)
check("not an email address" in r.text and config.MAIL_USER == "me@example.com", "a wrong address isn't saved")
cl.post("/settings/connection/routes", data={"MAPS_PROVIDER": "google", "GOOGLE_MAPS_API_KEY": "gk-1234"})
config.forget_cache()
from app import routing  # noqa: E402
check(config.MAPS_PROVIDER == "google" and routing.provider() == "google", "Settings: route miles provider + key")
import json as _json  # noqa: E402
sa = {"type": "service_account", "client_email": "freight@proj.iam.gserviceaccount.com", "private_key": "-----BEGIN PRIVATE KEY-----\nx\n-----END PRIVATE KEY-----\n",
      "private_key_id": "k1", "token_uri": "https://oauth2.googleapis.com/token"}
r = cl.post("/settings/connection/drive", files={"GOOGLE_SA_JSON": ("key.json", _json.dumps(sa).encode(), "application/json")},
            data={"UNASSIGNED_FOLDER_ID": ""}, follow_redirects=False)
config.forget_cache()
from app import drive as _drive  # noqa: E402
check(_drive._creds_source()[0] == "info" and _drive._creds_source()[1]["client_email"] == sa["client_email"],
      "Settings: upload the service account key (used when there's no key file on the server)")
r = cl.post("/settings/connection/drive", files={"GOOGLE_SA_JSON": ("x.json", b"{}", "application/json")}, follow_redirects=True)
check("a service account key file" in r.text, "a wrong .json is refused")
print("\nALL V4.5.1 SETTINGS TESTS PASSED")
r = cl.get("/reports")
check(r.status_code == 200 and 'value="week" selected' in r.text and "This week ·" in r.text and 'aria-label="Previous week"' in r.text,
      "Reports opens on this week, with ‹ › to step weeks")
r = cl.get("/reports?range=week&date=2026-10-14")
check("Week · 10/12/2026 – 10/18/2026" in r.text, "Reports: another week")
print("\nALL V4.5.1 REPORTS TESTS PASSED")
