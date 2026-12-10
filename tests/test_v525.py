"""
v5.2.5 tests: Factoring - tick boxes + a bar for several loads at once (Mark uploaded / Undo / zip), and the order of
each tab (By day / Driver / Broker / Amount / My order, dragged by hand). Settlements untouched. All data is made up.

    DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/t_v525 python -m tests.test_v525
"""
import os
import sys
import tempfile
from datetime import datetime, timedelta

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols525-")
for _k in ("GEMINI_API_KEY", "MAPS_PROVIDER", "SMS_URL", "TEST_MODE", "BOL_WATCH_FOLDER_ID", "TELEGRAM_BOT_TOKEN", "MAIL_USER"):
    os.environ.pop(_k, None)

from app import db, driverapp, money  # noqa: E402

FAILS = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


db.init_schema()
db.init_schema()                       # runs on every start: twice is fine
TZ = money.TZ
now = datetime.now(TZ)
pw = money.week_start(now.date()) - timedelta(days=7)
with db.conn() as c:
    c.execute("TRUNCATE settlements, settlement_lines, bols, stops, loads, files, drivers, fact_order RESTART IDENTITY CASCADE")
    c.execute("DELETE FROM settings WHERE key LIKE 'fact_sort:%%'")
    c.execute("""INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""")
    c.execute("""INSERT INTO settings (key, value) VALUES ('pay_bol_rule_from', '2020-01-01T00:00:00-06:00')
                 ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""")
    zed = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Zed Testdriver', 'f-z') RETURNING id").fetchone()["id"]
    amy = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Amy Sample', 'f-a') RETURNING id").fetchone()["id"]


def mk(bill, drv, broker, amount, day, hour):
    pickup = pw + timedelta(days=day)
    with db.conn() as c:
        lid = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, broker_name, loaded_at, delivered_at)
                           VALUES (%s, %s, %s, %s, %s, %s, now(), now()) RETURNING id""",
                        (drv, bill, pickup, pickup + timedelta(days=1), amount, broker)).fetchone()["id"]
        c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 1, 'pickup', 'TESTVILLE', 'TX', %s)", (lid, pickup))
        sd = c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 2, 'drop', 'SAMPLETON', 'CO', %s) RETURNING id",
                       (lid, pickup + timedelta(days=1))).fetchone()["id"]
        c.execute("INSERT INTO bols (load_id, stop_id, source, status, decided_at) VALUES (%s, %s, 'upload', 'accepted', %s)",
                  (lid, sd, datetime.combine(pickup + timedelta(days=1), datetime.min.time(), TZ).replace(hour=hour)))
    return lid


a = mk("TST-100", zed, "Acme Freight", 1000, 0, 9)      # BOL first
b = mk("TST-200", amy, "Blue Line", 3000, 1, 9)
c_ = mk("TST-300", zed, "Cobalt Logistics", 2000, 2, 9)
d = mk("TST-400", amy, "Acme Freight", 500, 3, 9)       # BOL last -> first in By day (newest BOL first)

from fastapi.testclient import TestClient  # noqa: E402

from app.web import app  # noqa: E402
from tests._auth import login as _login  # noqa: E402

cl = TestClient(app)
_login(cl)
H = {"origin": "http://testserver"}


def order(view="", text=None):
    h = text if text is not None else cl.get("/factoring" + (f"?view={view}" if view else "")).text
    pos = {bill: h.find(bill) for bill in ("TST-100", "TST-200", "TST-300", "TST-400")}
    return [k for k, v in sorted(pos.items(), key=lambda kv: kv[1]) if v >= 0]


# ---- the page
h = cl.get("/factoring").text
check('class="fsel-all"' in h and h.count('class="fsel"') == 4 and 'form="fact-bulk"' in h, "a tick box on every load + one for all")
check("data-fact-bar" in h and "✓ Mark uploaded" in h and "RC + BOLs (zip)" in h, "the bar for the ticked loads (Mark uploaded, zip)")
check(all(f'value="{k}"' in h for k in money.FACT_SORTS) and "My order" in h, "Order: By day / Driver / Broker / Amount / My order")
check(order() == ["TST-400", "TST-300", "TST-200", "TST-100"] and 'class="fact-day"' in h, "By day as before: newest BOL first, day groups")
check("data-mine" not in h and "data-fmove" not in h, "not My order: no ▲▼ (v5.3.2: the ⋮⋮ shows when you point at a row)")

# ---- several loads at once
r = cl.post("/factoring/action", data={"ids": [a, b], "action": "uploaded", "next": "/factoring"}, headers=H, follow_redirects=False)
with db.conn() as c:
    up = {x["id"] for x in c.execute("SELECT id FROM loads WHERE factored_at IS NOT NULL").fetchall()}
check(r.status_code in (302, 303) and up == {a, b}, "Mark uploaded: both ticked loads, nothing else")
h = cl.get("/factoring?view=up").text
check("Undo &#34;uploaded&#34;" in h or 'Undo "uploaded"' in h, "Uploaded tab: the bar has Undo")
check(h.count('class="fsel"') == 2, "Uploaded tab: tick boxes there too")
cl.post("/factoring/action", data={"ids": [b], "action": "not_uploaded", "next": "/factoring?view=up"}, headers=H)
with db.conn() as c:
    up = {x["id"] for x in c.execute("SELECT id FROM loads WHERE factored_at IS NOT NULL").fetchall()}
check(up == {a}, "Undo for the ticked load only")

# ---- order
r = cl.post("/factoring/sort", data={"tab": "ready", "sort": "amount", "next": "/factoring"}, headers=H, follow_redirects=False)
h = cl.get("/factoring").text
check(r.status_code in (302, 303) and money.fact_sort_get("ready") == "amount" and order(text=h) == ["TST-200", "TST-300", "TST-400"],
      "Amount: biggest first, kept for the tab")
check('class="fact-day"' in h and "By amount" in h and h.count('class="fact-day"') == 1, "other orders: one list, no day groups")
check(money.fact_sort_get("wait") == "day" and money.fact_sort_get("up") == "day", "each tab keeps its own order")
cl.post("/factoring/sort", data={"tab": "ready", "sort": "driver", "next": "/factoring"}, headers=H)
check(order() == ["TST-400", "TST-200", "TST-300"], "Driver: A to Z (By day inside one driver)")
cl.post("/factoring/sort", data={"tab": "ready", "sort": "broker", "next": "/factoring"}, headers=H)
check(order() == ["TST-400", "TST-200", "TST-300"], "Broker: A to Z")
cl.post("/factoring/sort", data={"tab": "ready", "sort": "nonsense", "next": "/factoring"}, headers=H)
check(money.fact_sort_get("ready") == "broker", "an unknown order is ignored")

cl.post("/factoring/sort", data={"tab": "ready", "sort": "mine", "next": "/factoring"}, headers=H)
h = cl.get("/factoring").text
check("data-mine" in h and h.count('class="fgrip"') == 3 and h.count("data-fmove") == 6, "My order: ⋮⋮ to drag, ▲▼ for the phone")
check(order(text=h) == ["TST-400", "TST-300", "TST-200"], "My order with nothing dragged yet = By day")
r = cl.post("/factoring/order", data={"tab": "ready", "was": f"{d},{c_},{b}", "ids": f"{b},{d},{c_}", "ajax": "1"}, headers=H)
check(r.status_code == 200 and r.json()["ok"] and order() == ["TST-200", "TST-400", "TST-300"], "drag: the new order is saved")
bad = cl.post("/factoring/order", data={"tab": "ready", "was": f"{d},{c_},{b}", "ids": f"{b},{b},{c_}", "ajax": "1"}, headers=H).json()
check(not bad["ok"] and order() == ["TST-200", "TST-400", "TST-300"], "a broken list changes nothing")
check(cl.post("/factoring/order", data={"tab": "ready", "was": f"{d}", "ids": f"{d}", "ajax": "1"},
              headers={"origin": "https://evil.example"}).status_code in (403, 400),
      "the order can't be changed from another site (Origin check)")

# a filter hides some rows: only the rows on the screen swap places
h = cl.get(f"/factoring?driver={amy}").text
check(order(text=h) == ["TST-200", "TST-400"], "filtered (Amy): her loads in my order")
cl.post("/factoring/order", data={"tab": "ready", "was": f"{b},{d}", "ids": f"{d},{b}", "ajax": "1"}, headers=H)
check(order() == ["TST-400", "TST-200", "TST-300"], "filtered drag: her 2 loads swap, Zed's keeps its place")

# a new load ready: at the end
e = mk("TST-500", zed, "Delta Haul", 700, 4, 9)
check(order()[-1:] == ["TST-300"] and cl.get("/factoring").text.find("TST-500") > cl.get("/factoring").text.find("TST-300"),
      "a new load goes to the end of my order")

# Excel + zip in the same order
import io  # noqa: E402

from openpyxl import load_workbook  # noqa: E402
x = cl.get("/factoring.xlsx")
ws = load_workbook(io.BytesIO(x.content)).active
bills = [r[1] for r in ws.iter_rows(min_row=2, values_only=True)]
check(bills == ["TST-400", "TST-200", "TST-300", "TST-500"], "Excel: the same order as on the screen")
h = cl.get("/factoring").text
i_all = h.find("All ready BOLs (zip)")
form = h[h.rfind("<form", 0, i_all):i_all]
check(form.find(f'value="{d}"') < form.find(f'value="{b}"') < form.find(f'value="{c_}"') < form.find(f'value="{e}"'),
      "All ready BOLs (zip): loads in my order")
z = cl.post("/factoring/action", data={"ids": [c_, d], "action": "zip", "next": "/factoring"}, headers=H)
import zipfile  # noqa: E402
zf = zipfile.ZipFile(io.BytesIO(z.content))
note = zf.read("_READ ME - missing.txt").decode() if "_READ ME - missing.txt" in zf.namelist() else ""
check(z.status_code == 200 and 0 <= note.find("TST-300") < note.find("TST-400"), "zip of the ticked loads, in the order given")

# a deleted load leaves the order by itself
with db.conn() as c:
    c.execute("DELETE FROM bols WHERE load_id = %s", (e,))
    c.execute("DELETE FROM stops WHERE load_id = %s", (e,))
    c.execute("DELETE FROM loads WHERE id = %s", (e,))
    n = c.execute("SELECT count(*) AS n FROM fact_order WHERE load_id = %s", (e,)).fetchone()["n"]
check(n == 0, "deleting a load removes its place")

# settlements untouched; menu count unchanged; the routes have an area
h = cl.get(f"/settlements?week={pw.isoformat()}&driver={zed}").text
check('class="fsel"' not in h and "data-fact-bar" not in h, "Settlements: not Factoring's tick boxes (v5.3.4 has its own)")
from app import auth  # noqa: E402
check(auth.area_for("/factoring/sort") == "factoring" and auth.area_for("/factoring/order") == "factoring",
      "new routes are in the factoring area")
V = driverapp.VERSION
check(V.startswith("5.") and f"?v={V}" in open("app/templates/base.html").read()
      and f"ft-static-{V}" in open("app/static/sw.js").read(), "version 5.2.5 or later")

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
