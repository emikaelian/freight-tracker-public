"""
v5.3.2 tests: Factoring - sort by clicking the column names (Load # / Driver / Broker / BOL in / Amount / Check; the same
name again = the other way), the Order buttons gone, a Sort list for the phone, dragging from any order -> My order.
All data is made up.

    DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/t_v532 python -m tests.test_v532
"""
import os
import sys
import tempfile
from datetime import datetime, timedelta

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols532-")
for _k in ("GEMINI_API_KEY", "MAPS_PROVIDER", "SMS_URL", "TEST_MODE", "BOL_WATCH_FOLDER_ID", "TELEGRAM_BOT_TOKEN", "MAIL_USER"):
    os.environ.pop(_k, None)

import html as _html  # noqa: E402
import httpx  # noqa: E402

from app import db, driverapp, money  # noqa: E402

_text = httpx.Response.text
httpx.Response.text = property(lambda self: _html.unescape(_text.fget(self)))
FAILS = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


db.init_schema()
TZ = money.TZ
pw = money.week_start(money.today()) - timedelta(days=7)
with db.conn() as c:
    c.execute("TRUNCATE settlements, settlement_lines, bols, stops, loads, files, drivers, fact_order RESTART IDENTITY CASCADE")
    c.execute("DELETE FROM settings WHERE key LIKE 'fact_sort:%%'")
    c.execute("INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
    c.execute("""INSERT INTO settings (key, value) VALUES ('pay_bol_rule_from', '2020-01-01T00:00:00-06:00')
                 ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""")
    zed = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Zed Testdriver', 'f-z') RETURNING id").fetchone()["id"]
    amy = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Amy Sample', 'f-a') RETURNING id").fetchone()["id"]


def mk(bill, drv, broker, amount, day):
    pickup = pw + timedelta(days=day)
    with db.conn() as c:
        lid = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, broker_name, loaded_at, delivered_at)
                           VALUES (%s, %s, %s, %s, %s, %s, now(), now()) RETURNING id""",
                        (drv, bill, pickup, pickup + timedelta(days=1), amount, broker)).fetchone()["id"]
        c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 1, 'pickup', 'TESTVILLE', 'TX', %s)", (lid, pickup))
        sd = c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 2, 'drop', 'SAMPLETON', 'CO', %s) RETURNING id",
                       (lid, pickup + timedelta(days=1))).fetchone()["id"]
        c.execute("INSERT INTO bols (load_id, stop_id, source, status, decided_at) VALUES (%s, %s, 'upload', 'accepted', %s)",
                  (lid, sd, datetime.combine(pickup + timedelta(days=1), datetime.min.time(), TZ).replace(hour=9)))
    return lid


a = mk("TST-9", zed, "Acme Freight", 1000, 0)
b = mk("TST-10", amy, "Blue Line", 3000, 1)
c_ = mk("TST-2", zed, "Cobalt Logistics", 2000, 2)

from fastapi.testclient import TestClient  # noqa: E402
from app.web import app  # noqa: E402
from tests._auth import login as _login  # noqa: E402
cl = TestClient(app, headers={"Origin": "http://testserver"})
_login(cl)


def order(text=None):
    h = text if text is not None else cl.get("/factoring").text
    pos = {bill: h.find(f">{bill}<") for bill in ("TST-9", "TST-10", "TST-2")}
    return [k for k, v in sorted(pos.items(), key=lambda kv: kv[1]) if v >= 0]


def click(col):
    return cl.post("/factoring/sort", data={"tab": "ready", "col": col, "next": "/factoring"}, follow_redirects=False)


h = cl.get("/factoring").text
check('class="seg"' not in h.split("<table")[0].split("fact-sortrow")[-1] and ">By day<" not in h and ">My order</button>" not in h,
      "the separate Order buttons are gone")
check(all(f'name="col" value="{k}"' in h for k in ("load", "driver", "broker", "day", "amount", "check")),
      "every column name you can sort by is a button")
check('aria-sort="descending"' in h and order(h) == ["TST-2", "TST-10", "TST-9"] and 'class="fact-day"' in h,
      "start: BOL in ▼ (newest first) with the day groups")

r = click("driver")
check(r.status_code == 303 and money.fact_sort_get("ready") == "driver" and order() == ["TST-10", "TST-2", "TST-9"],
      "click Driver: A → Z (Amy, then Zed's loads newest BOL first)")
click("driver")
check(money.fact_sort_get("ready") == "driver:desc" and order()[0] in ("TST-2", "TST-9") and order()[-1] == "TST-10",
      "click Driver again: Z → A")
h = cl.get("/factoring").text
check("▼" in h and 'aria-sort="descending"' in h and "By driver · Z → A" in h, "the column in use shows its way (▼)")
click("amount")
check(order() == ["TST-10", "TST-2", "TST-9"], "click Amount: biggest first")
click("amount")
check(order() == ["TST-9", "TST-2", "TST-10"], "again: smallest first")
click("load")
check(order() == ["TST-2", "TST-9", "TST-10"], "Load #: TST-2, TST-9, TST-10 (numbers in order, not 1, 10, 2)")
click("broker")
check(order() == ["TST-9", "TST-10", "TST-2"], "Broker A → Z")
click("day")
check(money.fact_sort_get("ready") == "day" and order() == ["TST-2", "TST-10", "TST-9"], "back to BOL in, newest first")
click("day")
check(order() == ["TST-9", "TST-10", "TST-2"], "BOL in again: oldest first")
check(money.fact_sort_get("wait") == "day" and money.fact_sort_get("up") == "day", "each tab keeps its own sort")
cl.post("/factoring/sort", data={"tab": "ready", "col": "nonsense", "next": "/factoring"})
check(money.fact_sort_get("ready") == "day:asc", "an unknown column changes nothing")

# the phone's Sort list
h = cl.get("/factoring").text
check('class="fact-sort-phone"' in h and '<option value="driver"' in h and '<option value="mine"' in h, "the phone gets a Sort list")
cl.post("/factoring/sort", data={"tab": "ready", "sort": "amount", "next": "/factoring"})
check(money.fact_sort_get("ready") == "amount" and order() == ["TST-10", "TST-2", "TST-9"], "…picking 'Amount' there works")

# dragging while sorted by a column -> My order
h = cl.get("/factoring").text
check(h.count('class="fgrip"') == 3 and "data-fmove" not in h, "⋮⋮ on every row (shows when you point at it)")
r = cl.post("/factoring/order", data={"tab": "ready", "was": f"{b},{c_},{a}", "ids": f"{a},{b},{c_}", "ajax": "1", "mine": "1"})
check(r.json()["ok"] and money.fact_sort_get("ready") == "mine" and order() == ["TST-9", "TST-10", "TST-2"],
      "drag while sorted by Amount -> that order is kept as My order")
h = cl.get("/factoring").text
check("My order · " in h and 'name="col" value="day"' in h and "back to sorting by BOL in" in h and "data-fmove" in h,
      "My order: a line with 'back to sorting by BOL in'; ▲▼ for the phone")
click("driver")
check(order() == ["TST-10", "TST-2", "TST-9"], "click a column: sorted again")
cl.post("/factoring/sort", data={"tab": "ready", "sort": "mine", "next": "/factoring"})
check(order() == ["TST-9", "TST-10", "TST-2"], "…and My order comes back as it was")

# Excel follows the sort
import io  # noqa: E402
from openpyxl import load_workbook  # noqa: E402
click("amount")
ws = load_workbook(io.BytesIO(cl.get("/factoring.xlsx").content)).active
check([r_[1] for r_ in ws.iter_rows(min_row=2, values_only=True)] == ["TST-10", "TST-2", "TST-9"], "Excel follows the sort")

V = driverapp.VERSION
check(V.startswith("5.") and f"?v={V}" in open("app/templates/base.html").read()
      and f"ft-static-{V}" in open("app/static/sw.js").read(), "version 5.3.2 or later")

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
