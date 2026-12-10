"""
v5.3.5 tests: Settlements - tick drivers' open checks in the left list → 📨 Send & pay them all (each his own sheet; not
sent = not marked paid) or ✓ Mark paid them all; no tick boxes on the loads; ⋮ → Mark paid outside the app (a panel
under the load) / Remove from settlements. All data is made up.

    DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/t_v535 python -m tests.test_v535
"""
import os
import sys
import tempfile
from datetime import datetime, timedelta

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols535-")
for _k in ("GEMINI_API_KEY", "MAPS_PROVIDER", "SMS_URL", "TEST_MODE", "BOL_WATCH_FOLDER_ID", "TELEGRAM_BOT_TOKEN", "MAIL_USER"):
    os.environ.pop(_k, None)

import html as _html  # noqa: E402
import httpx  # noqa: E402

from app import auth, db, driverapp, mailer, money  # noqa: E402

_text = httpx.Response.text
httpx.Response.text = property(lambda self: _html.unescape(_text.fget(self)))
FAILS = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


db.init_schema()
TZ = money.TZ
WS = money.week_start(money.today()) - timedelta(days=21)
with db.conn() as c:
    c.execute("TRUNCATE settlements, settlement_lines, escrow_moves, bols, stops, loads, files, drivers, check_order RESTART IDENTITY CASCADE")
    c.execute("INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
    c.execute("""INSERT INTO settings (key, value) VALUES ('pay_bol_rule_from', '2020-01-01T00:00:00-06:00')
                 ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""")
    amy = c.execute("""INSERT INTO drivers (name, folder_id, dispatch_pct, email, send_via)
                       VALUES ('Amy Testdriver', 'f-a', 10, 'amy@example.com', 'email') RETURNING id""").fetchone()["id"]
    bob = c.execute("""INSERT INTO drivers (name, folder_id, dispatch_pct, email, send_via)
                       VALUES ('Bob Sample', 'f-b', 10, 'bob@example.com', 'email') RETURNING id""").fetchone()["id"]
    cal = c.execute("INSERT INTO drivers (name, folder_id, dispatch_pct) VALUES ('Cal Noreach', 'f-c', 10) RETURNING id").fetchone()["id"]
    dan = c.execute("INSERT INTO drivers (name, folder_id, dispatch_pct) VALUES ('Dan Empty', 'f-d', 10) RETURNING id").fetchone()["id"]


def mk(d, bill, pickup, amount):
    with db.conn() as c:
        lid = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, broker_name, loaded_at, delivered_at)
                           VALUES (%s, %s, %s, %s, %s, 'MADE UP BROKER', now(), now()) RETURNING id""",
                        (d, bill, pickup, pickup + timedelta(days=1), amount)).fetchone()["id"]
        c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 1, 'pickup', 'TESTVILLE', 'TX', %s)", (lid, pickup))
        sd = c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 2, 'drop', 'SAMPLETON', 'CO', %s) RETURNING id",
                       (lid, pickup + timedelta(days=1))).fetchone()["id"]
        c.execute("INSERT INTO bols (load_id, stop_id, source, status, decided_at) VALUES (%s, %s, 'upload', 'accepted', %s)",
                  (lid, sd, datetime.combine(pickup + timedelta(days=1), datetime.min.time(), TZ).replace(hour=12)))
    return lid


la = mk(amy, "TST-1", WS + timedelta(days=1), 1000)
mk(bob, "TST-2", WS + timedelta(days=2), 2000)
mk(cal, "TST-3", WS + timedelta(days=2), 3000)

sent = []
mailer.enabled = lambda: True
mailer.send = lambda to, subject, body, attachments=None, **k: (sent.append(to) or ("<id>", ""))

from fastapi.testclient import TestClient  # noqa: E402
from app.web import app  # noqa: E402
from tests._auth import login as _login  # noqa: E402
cl = TestClient(app, headers={"Origin": "http://testserver"})
_login(cl)
PAGE = f"/settlements?week={WS.isoformat()}&driver={amy}"

# ---- the drivers list
h = cl.get(PAGE).text
check(h.count('class="dsel"') == 3 and 'class="dsel-all"' in h and "Tick all open checks" in h,
      "a tick box on each open check (3) + Tick all; the driver with no loads has none")
check('id="drv-bulk"' in h and "data-drv-bar" in h and 'data-drv-go="send"' in h and 'data-drv-go="paid"' in h,
      "the bar: 📨 Send & pay N · ✓ Mark paid N")
check('data-reach="0"' in h and 'data-nofuel="1"' in h, "each box knows: no fuel / can't be reached (for the question before sending)")
check('class="rsel"' not in h and "data-rev-bar" not in h, "no tick boxes on the loads")
check('data-show="outside"' in h and "Mark " in h and "paid outside the app</strong>" in h, "⋮ → Mark paid outside the app opens under the load")
check(auth.area_for("/settlements/checks/bulk") == "settlements", "the new route is in the settlements area")

# ---- Send & pay three: two by email, one can't be reached (not paid)
r = cl.post("/settlements/checks/bulk", data={"week": WS.isoformat(), "drivers": [amy, bob, cal], "action": "send"}, follow_redirects=True)
from tests import _jobs  # noqa: E402 - v5.4.2: sent in the background
check("Sending 3 checks" in r.text and "in the background" in r.text, "v5.4.2: the page doesn't wait")
j = _jobs.last(cl)
check(money.is_paid(amy, WS) and money.is_paid(bob, WS) and not money.is_paid(cal, WS), "sent ones are paid; the one that couldn't be reached isn't")
check(sorted(sent) == ["amy@example.com", "bob@example.com"], "each driver got his own sheet")
check(j["ok"] == 2 and j["total"] == 3 and [x["name"] for x in j["bad"]] == ["Cal Noreach"]
      and "No way to reach Cal Noreach" in j["bad"][0]["text"] and "Amy Testdriver" in j["text"], "the notice: 2 of 3, and why Cal's wasn't")
h = cl.get(PAGE).text
check(h.count('class="dsel"') == 1, "paid checks lose their box")

# ---- paid ones are skipped; Mark paid N
r = cl.post("/settlements/checks/bulk", data={"week": WS.isoformat(), "drivers": [amy, cal], "action": "paid"}, follow_redirects=True)
check(money.is_paid(cal, WS) and "Already paid, left as they were: Amy Testdriver." in r.text and "✓ Cal Noreach: marked paid" in r.text,
      "Mark paid: Cal paid, Amy (already paid) left alone")
check(len(sent) == 2, "Mark paid sends nothing")
r = cl.post("/settlements/checks/bulk", data={"week": WS.isoformat(), "drivers": [dan], "action": "paid"}, follow_redirects=True)
check(not money.is_paid(dan, WS) and "nothing on this check" in r.text, "an empty check isn't marked paid")
r = cl.post("/settlements/checks/bulk", data={"week": WS.isoformat(), "action": "send"}, follow_redirects=True)
check("Tick at least one" in r.text, "nothing ticked: says so")

# ---- ⋮ → Mark paid outside / Remove for one load (the forms post ids + action)
cl.post(f"/settlements/{amy}/{WS.isoformat()}/paid", data={"on": "0"})
cl.post(f"/settlements/{amy}/{WS.isoformat()}/bulk", data={"ids": [la], "action": "outside", "day": WS.isoformat(), "method": "Cash"})
check(money.load_week(la)["paid_outside_how"] == "Cash", "⋮ → Mark paid outside the app (one load)")
cl.post(f"/loads/{la}/pay-back")
cl.post(f"/settlements/{amy}/{WS.isoformat()}/bulk", data={"ids": [la], "action": "remove"})
check(money.load_week(la)["pay_skip_at"] is not None, "⋮ → Remove from settlements (one load)")

V = driverapp.VERSION
check(V.startswith("5.") and f"?v={V}" in open("app/templates/base.html").read()
      and f"ft-static-{V}" in open("app/static/sw.js").read(), "version 5.3.5 or later")

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
