"""
v5.4.6 tests (owner, 11/30):
- The "OTR: …" Needs review line only on loads picked up in the last 30 days; older ones lose it by themselves (the tag on
  the load page still shows OTR's answer).
- Needs review: the reasons sit in a Why column that wraps (the table fits the screen).
A FAKE OTR only - nothing real is called. All data made up.

    DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/t_v546 python -m tests.test_v546
"""
import html as _html
import os
import sys
import tempfile
from datetime import timedelta
from urllib.parse import urlparse

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols546-")
os.environ["RC_DIR"] = tempfile.mkdtemp(prefix="rc546-")
for _k in ("GEMINI_API_KEY", "MAPS_PROVIDER", "SMS_URL", "TEST_MODE", "BOL_WATCH_FOLDER_ID", "TELEGRAM_BOT_TOKEN", "MAIL_USER",
           "FMCSA_WEBKEY"):
    os.environ.pop(_k, None)
os.environ.update(OTR_USERNAME="carrier-test", OTR_PASSWORD="not-a-real-password", OTR_SUBSCRIPTION_KEY="not-a-real-key-1234",
                  OTR_ENV="stage")

import httpx  # noqa: E402

from app import db, driverapp, money, otr, otrwatch  # noqa: E402

_text = httpx.Response.text
httpx.Response.text = property(lambda self: _html.unescape(_text.fget(self)))
FAILS = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


def fake_otr(method, url, **kw):
    path = urlparse(url).path.split("/CarrierTmsV3", 1)[1]
    req = httpx.Request(method, url)
    if path == "/auth/token":
        return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600}, request=req)
    if path == "/broker-check":
        return httpx.Response(200, json={"message": "Not Approved"}, request=req)
    return httpx.Response(404, json={"message": "no such page"}, request=req)


otr._http = fake_otr

db.init_schema()
T = money.today()
with db.conn() as c:
    c.execute("TRUNCATE loads, files, drivers, bols, brokers, otr_log RESTART IDENTITY CASCADE")
    c.execute("INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
    bob = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Bob Sample', 'f-b') RETURNING id").fetchone()["id"]
    c.execute("INSERT INTO brokers (name, name_key, mc) VALUES ('Nope Freight', 'NOPE FREIGHT', '111111')")


def mk(bill, days_ago):
    with db.conn() as c:
        return c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, broker_name)
                            VALUES (%s, %s, %s, %s, 1500, 'Nope Freight') RETURNING id""",
                         (bob, bill, T - timedelta(days=days_ago), T - timedelta(days=days_ago - 2))).fetchone()["id"]


def reasons(lid):
    with db.conn() as c:
        return [r for r in (c.execute("SELECT review_reasons FROM loads WHERE id = %s", (lid,)).fetchone()["review_reasons"] or [])
                if r.startswith(otrwatch.PREFIX)]


NEW = mk("NW-1", 5)
EDGE = mk("ED-1", 30)
OLD = mk("OL-1", 50)
otrwatch.tick()                       # asks OTR (the broker has recent loads) -> refresh_broker sets the reasons
check(reasons(NEW) and reasons(EDGE), "picked up 5 / 30 days ago: the OTR line is there")
check(not reasons(OLD), "picked up 50 days ago: no OTR line")
check(otrwatch.for_loads([OLD])[OLD]["kind"] == "not", "…but its tag still shows OTR's answer")

# a load that had the line before 5.4.6 loses it by itself (tidy, every minute)
with db.conn() as c:
    c.execute("UPDATE loads SET review_reasons = ARRAY['OTR: broker Nope Freight (MC 111111) is Not Approved - OTR won''t buy this invoice'] WHERE id = %s", (OLD,))
otrwatch.tick()
check(not reasons(OLD), "an old load that still had the OTR line loses it within a minute")

# a load gets older than 30 days -> the line goes
with db.conn() as c:
    c.execute("UPDATE loads SET pickup_date = %s WHERE id = %s", (T - timedelta(days=31), EDGE))
otrwatch.tick()
check(not reasons(EDGE) and reasons(NEW), "a load that passes 30 days loses the line; newer ones keep it")

# ---------------------------------------------------------------- Needs review table
with db.conn() as c:
    c.execute("UPDATE loads SET review_reasons = review_reasons || ARRAY['Charges add up to $1,400.00 but the total is $1,500.00'] WHERE id = %s", (NEW,))
from fastapi.testclient import TestClient  # noqa: E402
from app.web import app  # noqa: E402
from tests._auth import login as _login  # noqa: E402
cl = TestClient(app, headers={"Origin": "http://testserver"})
_login(cl)
rv = cl.get("/loads", params={"tab": "review"}).text
check('<table class="review-t">' in rv and '<td class="why">' in rv and "Charges add up to" in rv and "NW-1" in rv and "OL-1" not in rv,
      "Needs review: the reasons in the wrapping Why column; the old load isn't listed")
css = open("app/static/style.css").read()
check(".review-t td.why .tag" in css and "white-space: normal" in css.split(".review-t td.why .tag", 1)[1][:300],
      "CSS: Why reasons wrap (no sideways scrolling)")

V = driverapp.VERSION
check(tuple(map(int, V.split("."))) >= (5, 4, 6) and f"?v={V}" in open("app/templates/base.html").read() and f"ft-static-{V}" in open("app/static/sw.js").read(), "version 5.4.6 or later")

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
