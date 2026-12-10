"""
v5.3.4 tests: Settlements - tick boxes + a bar on the check (Move to another check / Mark paid outside the app / Remove
from settlements), the same under "Not on this check" (Pay N on this check), sort by clicking the column names, drag =
My order (kept for the check, frozen when paid), Put back, and the short check buttons (Send & pay / ✓ Mark paid with no
question / green ✓ Paid). All data is made up.

    DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/t_v534 python -m tests.test_v534
"""
import os
import re
import sys
import tempfile
from datetime import date, datetime, timedelta
from decimal import Decimal

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols534-")
for _k in ("GEMINI_API_KEY", "MAPS_PROVIDER", "SMS_URL", "TEST_MODE", "BOL_WATCH_FOLDER_ID", "TELEGRAM_BOT_TOKEN", "MAIL_USER"):
    os.environ.pop(_k, None)

import html as _html  # noqa: E402
import httpx  # noqa: E402

from app import auth, db, driverapp, money  # noqa: E402

_text = httpx.Response.text
httpx.Response.text = property(lambda self: _html.unescape(_text.fget(self)))
FAILS = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


db.init_schema()
db.init_schema()
TZ = money.TZ
WS = money.week_start(money.today()) - timedelta(days=21)
with db.conn() as c:
    c.execute("TRUNCATE settlements, settlement_lines, escrow_moves, bols, stops, loads, files, drivers, check_order RESTART IDENTITY CASCADE")
    c.execute("INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
    c.execute("""INSERT INTO settings (key, value) VALUES ('pay_bol_rule_from', '2020-01-01T00:00:00-06:00')
                 ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""")
    dr = c.execute("""INSERT INTO drivers (name, folder_id, dispatch_pct) VALUES ('Sam Testdriver', 'f-s', 10) RETURNING id""").fetchone()["id"]
    other = c.execute("INSERT INTO drivers (name, folder_id, dispatch_pct) VALUES ('Olga Other', 'f-o', 10) RETURNING id").fetchone()["id"]


def mk(d, bill, pickup, amount, bol=True):
    with db.conn() as c:
        lid = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, broker_name, loaded_at, delivered_at)
                           VALUES (%s, %s, %s, %s, %s, 'MADE UP BROKER', now(), %s) RETURNING id""",
                        (d, bill, pickup, pickup + timedelta(days=1), amount, datetime.now(TZ) if bol else None)).fetchone()["id"]
        c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 1, 'pickup', 'TESTVILLE', 'TX', %s)", (lid, pickup))
        sd = c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 2, 'drop', 'SAMPLETON', 'CO', %s) RETURNING id",
                       (lid, pickup + timedelta(days=1))).fetchone()["id"]
        if bol:
            c.execute("INSERT INTO bols (load_id, stop_id, source, status, decided_at) VALUES (%s, %s, 'upload', 'accepted', %s)",
                      (lid, sd, datetime.combine(pickup + timedelta(days=1), datetime.min.time(), TZ).replace(hour=12)))
    return lid


a = mk(dr, "TST-10", WS + timedelta(days=2), 2000)          # on this check
b = mk(dr, "TST-9", WS + timedelta(days=0), 1000)
c_ = mk(dr, "TST-11", WS + timedelta(days=1), 3000)
w = mk(dr, "TST-20", WS + timedelta(days=3), 1500, bol=False)  # this week, no BOL -> Not on this check
lt = mk(dr, "TST-30", WS + timedelta(days=9), 800, bol=False)   # next week, no BOL -> up front if paid here
x = mk(other, "TST-99", WS + timedelta(days=1), 900)            # another driver's load

from fastapi.testclient import TestClient  # noqa: E402
from app.web import app  # noqa: E402
from tests._auth import login as _login  # noqa: E402
cl = TestClient(app, headers={"Origin": "http://testserver"})
_login(cl)
PAGE = f"/settlements?week={WS.isoformat()}&driver={dr}"
U = f"/settlements/{dr}/{WS.isoformat()}"


def order():
    return [r["bill"] for r in money.sheet(dr, WS)["rev"] if r.get("load_id")]


# ---- the page of an open check (v5.3.5: no tick boxes on the loads - they're on the drivers list)
h = cl.get(PAGE).text
check('class="rsel"' not in h and "data-rev-bar" not in h, "v5.3.5: no tick boxes / bar on the check's loads")
check('data-show="outside"' in h and "🗑 Remove from settlements…" in h, "⋮ menu: Mark paid outside the app… / Remove from settlements…")
check('id="rev-sortf"' in h and 'name="col" value="amount"' in h and 'name="col" value="driver"' in h, "sort by clicking the column names")
check(h.count('class="fgrip"') == 3, "⋮⋮ to drag on every load")
check("📨 Send & pay</button>" in h and "✓ Mark paid</button>" in h, "short check buttons: 📨 Send & pay · ✓ Mark paid")
paid_form = re.search(r'<form[^>]*/paid"[^>]*>\s*<input type="hidden" name="on" value="1">', h)
check(paid_form and "onsubmit" not in paid_form.group(0), "✓ Mark paid asks nothing")
check("TST-20" in h and "Pay up front" in h and "+ Add a load to this check" in h, "Not on this check: as before 5.3.4 (Pay up front, + Add a load)")
check("TST-99" not in h, "another driver's loads never show")

# ---- order: Pick-up first by default, then the column names
check(order() == ["TST-9", "TST-11", "TST-10"], "default order: Pick-up, earliest first")
cl.post(f"{U}/sort", data={"col": "amount"})
check(order() == ["TST-11", "TST-10", "TST-9"], "Amount: biggest first")
cl.post(f"{U}/sort", data={"col": "amount"})
check(order() == ["TST-9", "TST-10", "TST-11"], "Amount again: the other way")
cl.post(f"{U}/sort", data={"col": "load"})
check(order() == ["TST-9", "TST-10", "TST-11"], "Load #: natural (TST-9 before TST-10)")
h = cl.get(PAGE).text
check('class="fsort  on"' in h or "fsort on" in h or 'aria-sort="ascending"' in h, "the column in use is marked")
r = cl.post(f"{U}/order", data={"items": f"l{a},l{c_},l{b}", "ajax": "1"})
check(r.json()["ok"] and order() == ["TST-10", "TST-11", "TST-9"] and money.rev_sort_get(dr, WS) == "mine", "drag: My order, kept")
check(not cl.post(f"{U}/order", data={"items": f"l{a},l{a}", "ajax": "1"}).json()["ok"], "a broken list changes nothing")
h = cl.get(PAGE).text
check("My order · " in h and "back to sorting by Pick-up" in h, "My order: a way back to sorting")
check(money.order_rev([{"load_id": 1, "bill": "A"}, {"extra_of": 1, "bill": "A Layover"}, {"load_id": 2, "bill": "B"}], "load:desc")
      == [{"load_id": 2, "bill": "B"}, {"load_id": 1, "bill": "A"}, {"extra_of": 1, "bill": "A Layover"}], "a layover stays under its load")

# ---- several loads at once: move, pay, back
cl.post(f"{U}/bulk", data={"ids": [b, c_], "action": "move", "to": "next"})
check(order() == ["TST-10"] and money.load_week(b)["week"] == WS + timedelta(days=7), "Move 2 ticked loads to the next check")
cl.post(f"{U}/bulk", data={"ids": [b], "action": "move", "to": "week", "week_to": (WS + timedelta(days=16)).isoformat()})
check(money.load_week(b)["week"] == WS + timedelta(days=14), "Pick a week: any day of it")
cl.post(f"{U}/bulk", data={"ids": [b, c_], "action": "move", "to": "back"})
check(sorted(order()) == ["TST-10", "TST-11", "TST-9"], "Back to their own week")
r = cl.post(f"{U}/bulk", data={"ids": [w, lt, x], "action": "pay", "note": "asked"}, follow_redirects=True)
check("2 loads on this check now" in r.text and "TST-20" in order() and "TST-30" in order() and money.load_week(x)["pay_week"] is None,
      "Pay 2 on this check (another driver's load in the list is ignored)")
check(money.load_week(lt)["up_front"], "the later one is paid up front")
r = cl.post(f"{U}/bulk", data={"action": "move"}, follow_redirects=True)
check("Tick at least one load" in r.text, "nothing ticked: says so")

# ---- paid outside the app / removed from settlements / put back
cl.post(f"{U}/bulk", data={"ids": [w], "action": "outside", "day": (WS + timedelta(days=4)).isoformat(), "method": "Zelle", "note": "cash day"})
lw = money.load_week(w)
check(lw["paid_outside_on"] == WS + timedelta(days=4) and lw["paid_outside_how"] == "Zelle" and "TST-20" not in order(),
      "Mark paid outside the app: when + how, off the check")
cl.post(f"{U}/bulk", data={"ids": [lt], "action": "remove"})
check(money.load_week(lt)["pay_skip_at"] and "TST-30" not in order(), "Remove from settlements: off the check")
h = cl.get(PAGE).text
check("Kept off the checks:" in h and "paid outside" in h and "removed" in h and h.count("Put back</button>") == 2,
      "under the check: kept off, with Put back")
check(all(w_["id"] not in (w, lt) for w_ in money.waiting_loads(WS, dr) + money.add_candidates(WS, dr)),
      "…and not in Not on this check any more")
with db.conn() as c:
    still = c.execute("SELECT count(*) AS n FROM loads WHERE id IN (%s, %s)", (w, lt)).fetchone()["n"]
check(still == 2, "the loads themselves are still there (Loads, Factoring, BOLs)")
h = cl.get(f"/loads/{w}").text
check("Paid outside · " in h and "Zelle" in h and "Put back" in h and "not on any check" in h, "load page: Paid outside · date how + Put back")
cl.post(f"/loads/{w}/pay-back")
check(money.load_week(w)["paid_outside_on"] is None, "Put back from the load page")
cl.post(f"{U}/put-back", data={"load_id": lt})
check(money.load_week(lt)["pay_skip_at"] is None, "Put back from the check")
cl.post(f"{U}/bulk", data={"ids": [lt], "action": "remove"})

# ---- mark paid: no question, green ✓ Paid, the order frozen, nothing can be moved or removed
cl.post(f"{U}/order", data={"items": ",".join(f"l{i}" for i in (c_, a, b)), "ajax": "1"})
before = order()
r = cl.post(f"{U}/paid", data={"on": "1"}, follow_redirects=True)
check(money.is_paid(dr, WS), "✓ Mark paid: paid")
h = cl.get(PAGE).text
check('chk-paid' in h and "✓ Paid</span>" in h and "📨 Send</button>" in h and "↩ Undo paid" in h and "not sent to him" in h,
      "paid check: [📨 Send] [✓ Paid (green)] [↩ Undo paid] · not sent")
check('id="rev-sortf"' not in h and 'class="fgrip"' not in h, "paid check: no sorting, no dragging")
with db.conn() as c:
    c.execute("DELETE FROM check_order WHERE driver_id = %s", (dr,))
check(order() == before, "the paid sheet keeps its order (frozen with the check)")
r = cl.post(f"{U}/bulk", data={"ids": [a], "action": "remove"}, follow_redirects=True)
check("already marked paid" in r.text and money.load_week(a)["pay_skip_at"] is None, "a load on a paid check can't be removed")
r = cl.post(f"{U}/bulk", data={"ids": [a], "action": "move", "to": "next"}, follow_redirects=True)
check("already marked paid" in r.text, "…or moved")
r = cl.post(f"{U}/sort", data={"col": "amount"}, follow_redirects=True)
check("its order stays as it was paid" in r.text, "…or re-sorted")
cl.post(f"{U}/paid", data={"on": "0"})
h = cl.get(PAGE).text
check("📨 Send & pay</button>" in h and 'class="fgrip"' in h, "Undo paid: open again, dragging back")
cl.post(f"{U}/paid", data={"on": "1"})
cl.post(f"{U}/paid", data={"on": "0"})

# ---- sizes: the check buttons keep their size, the CSS has them
css = open("app/static/style.css").read()
check(".sheet-btns .chk-b1 { min-width:" in css and ".sheet-btns .chk-b2 { min-width:" in css and ".sheet-btns .chk-paid { background: #166534" in css,
      "each check button keeps its size; ✓ Paid is dark green")

# ---- permissions + version
for p in (f"{U}/bulk", f"{U}/sort", f"{U}/order", f"{U}/put-back", f"/loads/{a}/pay-back"):
    check(auth.area_for(p) == "settlements", f"{p.split('/')[-1]} is in the settlements area")
V = driverapp.VERSION
check(V.startswith("5.") and f"?v={V}" in open("app/templates/base.html").read()
      and f"ft-static-{V}" in open("app/static/sw.js").read(), "version 5.3.4 or later")

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
