"""
v5.3.19 tests (owner, 11/08):
 - money added to a load after it was paid: a revised rate con with the same load # adds detention to a load whose check is
   paid and that was sent to factoring -> the load stays at what it was paid on, the detention is its own line on the
   driver's next open check (all of it to him; Settlements ⋮ changes it: all / minus dispatch % / an amount) and its own
   item on Factoring (⤓ Papers, ✓ Mark sent). Load page ⋯ → ＋ Extra after paid… for one that came in before.
 - Needs review: "Same load # on 2 loads" (Merge into one / They're different loads), counted in the menu.
All data is made up.

    DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/t_v5319 python -m tests.test_v5319
"""
import html as _html
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from decimal import Decimal

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols5319-")
for _k in ("GEMINI_API_KEY", "MAPS_PROVIDER", "SMS_URL", "TEST_MODE", "BOL_WATCH_FOLDER_ID", "TELEGRAM_BOT_TOKEN", "MAIL_USER"):
    os.environ.pop(_k, None)

import httpx  # noqa: E402

from app import board, collector, db, driverapp, drive, lateextra, loadstore, money  # noqa: E402

_text = httpx.Response.text
httpx.Response.text = property(lambda self: _html.unescape(_text.fget(self)))
FAILS = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


db.init_schema()
T = money.today()
W1 = money.week_start(T) - timedelta(days=21)          # the load's week (3 weeks ago)
OPEN = lateextra.next_open_week(0, W1)                 # the check being made now
PU = W1 + timedelta(days=1)
with db.conn() as c:
    c.execute("""TRUNCATE settlements, settlement_lines, escrow_moves, bols, stops, loads, files, drivers, check_order, load_extras,
                 load_charges, load_twins_ok RESTART IDENTITY CASCADE""")
    c.execute("INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
    c.execute("""INSERT INTO settings (key, value) VALUES ('pay_bol_rule_from', '2020-01-01T00:00:00-06:00')
                 ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""")
    d = c.execute("""INSERT INTO drivers (name, folder_id, dispatch_pct, active) VALUES ('Aram Testman', 'f-a', 10, TRUE)
                     RETURNING id""").fetchone()["id"]

# ---- rate cons read through the collector (made-up results, no Gemini, no Drive)
RESULTS = {}
drive.download = lambda fid: fid.encode()
collector.extract = lambda pdf, uploaded=None: RESULTS[pdf.decode()]
UP0 = datetime(2026, 10, 1, 15, tzinfo=timezone.utc)


def rc(bill, total, charges, pu=PU, city2="TOPEKA"):
    return {"freight_bill_number": bill, "total_rate_usd": total, "broker_name": "Made Up Logistics",
            "customer_reference_number": "REF-" + bill,
            "stops": [{"kind": "pickup", "location_name": "Test Shipper", "address": "1 Test Rd, Center, CO", "city": "CENTER",
                       "state": "CO", "date": pu.isoformat()},
                      {"kind": "drop", "location_name": "Test Receiver", "address": "2 Sample St, Topeka, KS", "city": city2,
                       "state": "KS", "date": (pu + timedelta(days=1)).isoformat()}],
            "charges": [{"kind": k, "description": k, "amount": a} for k, a in charges]}


N = [0]


def read(fid, result):
    RESULTS[fid] = result
    N[0] += 1
    up = UP0 + timedelta(hours=N[0])
    with db.conn() as c:
        c.execute("INSERT INTO files (drive_file_id, driver_id, name, status, uploaded_at) VALUES (%s, %s, %s, 'pending', %s)",
                  (fid, d, fid + ".pdf", up))
    collector.process_file({"drive_file_id": fid, "driver_id": d, "name": fid + ".pdf", "uploaded_at": up, "load_id": None,
                            "driver": "Aram"})
    with db.conn() as c:
        return c.execute("SELECT load_id FROM files WHERE drive_file_id = %s", (fid,)).fetchone()["load_id"]


def load(lid):
    with db.conn() as c:
        return c.execute("SELECT * FROM loads_ext WHERE id = %s", (lid,)).fetchone()


def extras(lid):
    with db.conn() as c:
        return c.execute("SELECT * FROM load_extras WHERE load_id = %s ORDER BY id", (lid,)).fetchall()


# ---------------------------------------------------------------- 1. paid + factored, then a revised rate con with detention
L1 = read("rc-77001-a", rc("77001", 1000, [("linehaul", 1000)]))
with db.conn() as c:
    c.execute("UPDATE loads SET pay_week = %s, factored_at = now() - interval '5 days', delivered_at = now() - interval '6 days' WHERE id = %s", (W1, L1))
money.mark_paid(d, W1)
paid1 = money.sheet(d, W1)
check(money.is_paid(d, W1) and paid1["t"]["gross"] == Decimal("1000.00"), "load 77001 on the paid 3-weeks-ago check ($1,000)")

L1b = read("rc-77001-b", rc("77001", 1150, [("linehaul", 1000), ("detention", 150)]))
x = extras(L1)
ld = load(L1)
check(L1b == L1 and ld["total_usd"] == Decimal("1150.00"), "the revised rate con is the same load: total $1,150 on the load")
check(len(x) == 1 and x[0]["kind"] == "Detention" and x[0]["amount"] == Decimal("150.00") and x[0]["source"] == "ratecon"
      and x[0]["file_id"] == "rc-77001-b", f"the added $150 Detention is its own line ({[dict(k) for k in x]})")
check(x and x[0]["pay_week"] == OPEN and OPEN > W1 and not money.is_paid(d, OPEN), "…on the driver's next open check")
check(x and x[0]["factor"] and x[0]["factored_at"] is None, "…and to send to factoring by itself (the load was uploaded)")
check(ld["pay_amount"] == Decimal("1000.00") and "Detention 150.00 paid separately" in (ld["pay_edit_note"] or ""),
      "the load stays at $1,000 (what it was paid on) - never counted twice")
check(money.sheet(d, W1)["t"] == paid1["t"], "the paid check didn't change")

# the same rate con read again: no second line
with db.conn() as c:
    c.execute("UPDATE files SET status = 'pending' WHERE drive_file_id = 'rc-77001-b'")
collector.process_file({"drive_file_id": "rc-77001-b", "driver_id": d, "name": "rc-77001-b.pdf", "uploaded_at": UP0 + timedelta(hours=2),
                        "load_id": L1, "driver": "Aram"})
loadstore.rebuild_from_files(L1)
check(len(extras(L1)) == 1, "read again / rebuilt: still one Detention line")

# ---------------------------------------------------------------- 2. Settlements: the open check
sh = money.sheet(d, OPEN)
late = [r for r in sh["rev"] if r.get("late")]
check(len(late) == 1 and late[0]["driver"] == Decimal("150.00") and late[0]["fee"] == Decimal("0.00") and late[0]["bill"] == "77001",
      "the open check: 77001 Detention $150, the driver gets all of it")
check(sh["t"]["driver_rev"] == Decimal("150.00") and money.rev_key(late[0]) == f"x{late[0]['extra_id']}", "…counted in the check")
check(not any(r.get("extra_of") == L1 for r in money.sheet(d, W1)["rev"]), "…not under the load on its old check")
wd = [w for w in money.week_drivers(OPEN) if w["driver"]["id"] == d]
check(wd and wd[0]["status"] != "empty" and wd[0]["loads"] == 1, "the drivers list counts it (not an empty check)")

from fastapi.testclient import TestClient  # noqa: E402
from app.web import app  # noqa: E402
from tests._auth import login as _login  # noqa: E402
cl = TestClient(app, headers={"Origin": "http://testserver"})
_login(cl)

h = cl.get(f"/settlements?week={OPEN.isoformat()}&driver={d}").text
xid = x[0]["id"]
check('class="rev-row late-row"' in h and "77001</a> <strong>Detention</strong>" in h and f'data-key="x{xid}"' in h,
      "Settlements shows the line: 77001 Detention, load of …")
check(f'action="/settlements/extras/{xid}/share"' in h and "Minus dispatch % (10%)" in h and "What the driver gets" in h,
      "⋮ → What the driver gets: all / minus dispatch % / an amount")
cl.post(f"/settlements/extras/{xid}/share", data={"mode": "pct"})
check([r for r in money.sheet(d, OPEN)["rev"] if r.get("late")][0]["driver"] == Decimal("135.00"), "minus dispatch %: $135")
cl.post(f"/settlements/extras/{xid}/share", data={"mode": "typed", "amount": "100"})
r_ = [r for r in money.sheet(d, OPEN)["rev"] if r.get("late")][0]
check(r_["driver"] == Decimal("100.00") and r_["fee"] == Decimal("50.00"), "a typed amount: $100 (the rest is the company's)")
cl.post(f"/settlements/extras/{xid}/share", data={"mode": "all"})
check([r for r in money.sheet(d, OPEN)["rev"] if r.get("late")][0]["driver"] == Decimal("150.00"), "all of it again: $150")
nxt = OPEN + timedelta(days=7)
cl.post(f"/settlements/extras/{xid}/move", data={"to": nxt.isoformat()})
check(extras(L1)[0]["pay_week"] == nxt and not [r for r in money.sheet(d, OPEN)["rev"] if r.get("late")], "⋮ → Move to another check")
cl.post(f"/settlements/extras/{xid}/move", data={"to": OPEN.isoformat()})

# paid with the check, frozen; removing it then is refused
money.mark_paid(d, OPEN)
snap = money.sheet(d, OPEN)
check([r for r in snap["rev"] if r.get("late")] and snap["t"]["driver_rev"] == Decimal("150.00"), "marked paid: the line is on the paid check")
r = cl.post(f"/load-extras/{xid}/delete", data={"next": "/settlements"}, follow_redirects=True)
check(len(extras(L1)) == 1 and "marked paid" in r.text, "can't remove it from a paid check")
money.unmark_paid(d, OPEN, reopen=False)

# ---------------------------------------------------------------- 3. Factoring
h = cl.get("/factoring").text
check('id="fx"' in h and "Added after the load was uploaded" in h and f'href="/factoring/extras/{xid}.zip"' in h and "+$150.00" in h,
      "Factoring → Ready: 77001 Detention +$150 with ⤓ Papers")
check(">Ready to upload <span class=\"count\">1</span>" in h, "…counted in the Ready tab")
z = cl.get(f"/factoring/extras/{xid}.zip")
check(z.status_code == 200 and z.headers["content-type"] == "application/zip" and "77001 Detention.zip" in z.headers.get("content-disposition", ""),
      "⤓ Papers: a zip named '77001 Detention'")
cl.post(f"/factoring/extras/{xid}", data={"action": "sent", "next": "/factoring"})
check(extras(L1)[0]["factored_at"] is not None and 'id="fx"' not in cl.get("/factoring").text, "✓ Mark sent: off Ready")
h = cl.get("/factoring?view=up").text
check("Extras sent this week" in h and f'action="/factoring/extras/{xid}"' in h, "…on Uploaded this week, with Undo")
r = cl.post(f"/load-extras/{xid}/delete", data={"next": "/settlements"}, follow_redirects=True)
check(len(extras(L1)) == 1 and "sent to factoring" in r.text, "sent to factoring: can't be removed until Undo")

# ---------------------------------------------------------------- 4. the load page
h = cl.get(f"/loads/{L1}").text
check('id="late"' in h and "Added after it was paid" in h and "Detention +$150.00" in h and "Factoring: sent" in h,
      "load page: 'Added after it was paid' box")

# ---------------------------------------------------------------- 5. ＋ Extra after paid (a rate con from before 5.3.19)
L2 = read("rc-77002-a", rc("77002", 1200, [("linehaul", 1200)], pu=PU + timedelta(days=2)))
with db.conn() as c:
    c.execute("UPDATE loads SET pay_week = %s, factored_at = now() - interval '4 days' WHERE id = %s", (W1, L2))
money.unmark_paid(d, W1, reopen=False)
money.mark_paid(d, W1)
with db.conn() as c:            # the revised rate con came in before 5.3.19: total raised, nothing else
    c.execute("UPDATE loads SET rate_usd = 1300 WHERE id = %s", (L2,))
    c.execute("INSERT INTO load_charges (load_id, kind, description, amount, source) VALUES (%s, 'detention', 'DT', 100, 'pdf')", (L2,))
h = cl.get(f"/loads/{L2}").text
check("＋ Extra after paid…" in h and 'action="/loads/' + str(L2) + '/after-paid"' in h and 'value="100.00"' in h
      and "<option selected>Detention</option>" in h, "load page ⋯ → ＋ Extra after paid…: Detention $100 filled in (the total is $100 more than paid)")
r = cl.post(f"/loads/{L2}/after-paid", data={"kind": "Detention", "amount": "100", "note": "revised rate con", "factor": "1"},
            follow_redirects=True)
x2 = extras(L2)
check(len(x2) == 1 and x2[0]["pay_week"] == OPEN and x2[0]["factor"] and x2[0]["source"] == "after_paid", "added: on the open check + Factoring")
check(load(L2)["pay_amount"] == Decimal("1200.00"), "the load stays at $1,200 (its total already had the $100)")
r = cl.post(f"/loads/{L2}/after-paid", data={"kind": "Detention", "amount": "0"}, follow_redirects=True)
check("Type the amount" in r.text and len(extras(L2)) == 1, "no amount: says so")
L3 = read("rc-77003-a", rc("77003", 800, [("linehaul", 800)], pu=T))
r = cl.post(f"/loads/{L3}/after-paid", data={"kind": "Detention", "amount": "50"}, follow_redirects=True)
check(not extras(L3) and "isn't on a paid check" in r.text and "＋ Extra after paid…" not in cl.get(f"/loads/{L3}").text,
      "a load not paid / not factored: no ＋ Extra after paid (use Settlements)")

# ---------------------------------------------------------------- 6. factored only (its check isn't paid): under the load
L4 = read("rc-77004-a", rc("77004", 900, [("linehaul", 900)], pu=OPEN + timedelta(days=1)))
with db.conn() as c:
    c.execute("UPDATE loads SET pay_week = %s, factored_at = now() WHERE id = %s", (OPEN, L4))
read("rc-77004-b", rc("77004", 975, [("linehaul", 900), ("layover", 75)], pu=OPEN + timedelta(days=1)))
x4 = extras(L4)
sh = money.sheet(d, OPEN)
under = [r for r in sh["rev"] if r.get("extra_of") == L4]
row4 = [r for r in sh["rev"] if r.get("load_id") == L4]
check(len(x4) == 1 and x4[0]["kind"] == "Layover" and x4[0]["pay_week"] is None and x4[0]["factor"], "factored, check not paid: Layover $75 to factor")
check(under and under[0]["driver"] == Decimal("75.00") and row4 and row4[0]["amount"] == Decimal("900.00"),
      "…on the same check under the load (all to the driver), the load at $900")

# ---------------------------------------------------------------- 7. nothing paid or factored: as before
L5 = read("rc-77005-a", rc("77005", 700, [("linehaul", 700)], pu=T))
read("rc-77005-b", rc("77005", 760, [("linehaul", 700), ("detention", 60)], pu=T))
check(not extras(L5) and load(L5)["total_usd"] == Decimal("760.00") and load(L5)["pay_amount"] is None,
      "not paid, not factored: the revised total is just the load's total (as before)")

# ---------------------------------------------------------------- 8. a revised rate con that lowers a paid load
read("rc-77001-c", rc("77001", 900, [("linehaul", 900)]))
ld = load(L1)
check(any("lowers the total" in r for r in ld["review_reasons"]) and len(extras(L1)) == 1,
      f"lower than what was paid: in Needs review, nothing changed ({ld['review_reasons']})")

# ---------------------------------------------------------------- 9. Needs review: same load # on 2 loads
with db.conn() as c:
    a = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd) VALUES (%s, '88123', %s, %s, 500)
                     RETURNING id""", (d, T - timedelta(days=3), T - timedelta(days=2))).fetchone()["id"]
    b = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd) VALUES (%s, '88123', %s, %s, 650)
                     RETURNING id""", (d, T - timedelta(days=1), T)).fetchone()["id"]
    a2 = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd) VALUES (%s, '88456', %s, %s, 400)
                      RETURNING id""", (d, T - timedelta(days=5), T - timedelta(days=4))).fetchone()["id"]
    b2 = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd) VALUES (%s, '88456', %s, %s, 450)
                      RETURNING id""", (d, T - timedelta(days=2), T - timedelta(days=1))).fetchone()["id"]
tw = loadstore.review_twins()
check({g["bill_number"] for g in tw} == {"88123", "88456"} and board.counts()["twins"] == 2, "2 load #s on 2 loads each: counted for Needs review")
h = cl.get("/loads?tab=review").text
check('id="twins"' in h and "Same load # on 2 loads" in h and f'action="/loads/{a}/merge-twin"' in h and f'action="/loads/{a}/not-twin"' in h,
      "Needs review: the section with Merge into one / They're different loads")
nav = cl.get("/nav").text
check("Needs review" in nav, "the menu has Needs review")
r = cl.post(f"/loads/{a}/not-twin", data={"other": b, "next": "/loads?tab=review"}, follow_redirects=True)
check(len(loadstore.review_twins()) == 1 and "88123" not in cl.get("/loads?tab=review").text.split("Loads to check")[0],
      "They're different loads: gone from the list")
r = cl.post(f"/loads/{a2}/merge-twin", data={"other": b2, "next": "/loads?tab=review"}, follow_redirects=False)
check(r.status_code in (302, 303) and r.headers["location"].endswith("/loads?tab=review") and load(b2) is None and load(a2),
      "Merge into one: one load left, back to Needs review")
check(not loadstore.review_twins() and board.counts()["twins"] == 0, "nothing left to decide")
check("/loads?tab=review#twins" in open("app/templates/today.html").read(), "the Today chip opens Needs review")

V = driverapp.VERSION
check(tuple(map(int, V.split("."))) >= (5, 3, 19) and f"?v={V}" in open("app/templates/base.html").read()
      and f"ft-static-{V}" in open("app/static/sw.js").read(), "version 5.3.19 or later")

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
