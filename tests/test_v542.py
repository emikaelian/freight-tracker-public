"""
v5.4.2 tests (owner, 11/28): settlements are sent in the background - the page doesn't wait; a bar on every page while it
runs, a notice when it's done (what was sent, what wasn't and why); a check being sent can't be sent twice; a restart in the
middle shows "stopped". Plus the quick OTR broker check by MC on the Brokers page. All data made up; mail and OTR are fakes.

    DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/t_v542 python -m tests.test_v542
"""
import os
import json
import threading
import time
import httpx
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

from app import auth, bgjobs, db, driverapp, mailer, money, otr  # noqa: E402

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
GATE = threading.Event()
mailer.enabled = lambda: True


def slow_mail(to, subject, body, attachments=None, **k):
    GATE.wait(20)                       # held until the test lets it go - "a slow send"
    sent.append(to)
    return "<id>", ""


mailer.send = slow_mail
from fastapi.testclient import TestClient  # noqa: E402
from app.web import app  # noqa: E402
from tests import _jobs  # noqa: E402
from tests._auth import login as _login  # noqa: E402
cl = TestClient(app, headers={"Origin": "http://testserver"})
_login(cl)
PAGE = f"/settlements?week={WS.isoformat()}&driver={amy}"

# ---- the ticked checks go in the background: the page answers at once
t0 = time.time()
r = cl.post("/settlements/checks/bulk", data={"week": WS.isoformat(), "drivers": [amy, bob, cal], "action": "send"}, follow_redirects=True)
check(time.time() - t0 < 10 and "Sending 3 checks" in r.text and "in the background" in r.text and not sent,
      "Send & pay 3: the page answers at once ('in the background'), nothing waited for")
j = cl.get("/jobs/mine").json()
check(len(j["running"]) == 1 and j["running"][0]["total"] == 3, "/jobs/mine: one job running, 3 checks")
h = cl.get(PAGE).text
check("Sending…</span>" in h and "⏳ Sending…" in h and "please wait" in h,
      "Settlements: 'Sending…' on those drivers, the check's buttons off")
check(f'class="dsel" name="drivers" value="{amy}"' not in h and 'title="Being sent right now"' in h,
      "…no tick box on a check being sent")
r = cl.post(f"/settlements/{amy}/{WS.isoformat()}/send", follow_redirects=True)
check("Already being sent" in r.text and len(cl.get("/jobs/mine").json()["running"]) == 1, "a second click while it's sending: left alone (never sent twice)")
check('id="jobs"' in h and "ftJobs" in open("app/static/app.js").read(), "every page has the bar / notice box")
GATE.set()
fin = _jobs.last(cl)
check(fin["state"] == "done" and fin["ok"] == 2 and fin["total"] == 3 and [x["name"] for x in fin["bad"]] == ["Cal Noreach"]
      and "No way to reach" in fin["bad"][0]["text"], "done: the notice data - 2 of 3, and why Cal's wasn't")
check(money.is_paid(amy, WS) and money.is_paid(bob, WS) and not money.is_paid(cal, WS) and sorted(sent) == ["amy@example.com", "bob@example.com"],
      "the sends themselves: as before (not sent = not paid)")
h = cl.get(PAGE).text
check("Last send: 2 of 3 sent" in h and "✗ Cal Noreach" in h and "Sending…" not in h, "Settlements: 'Last send: 2 of 3 sent' with what wasn't")
cl.post(f"/jobs/{fin['id']}/seen")
check(not cl.get("/jobs/mine").json()["finished"], "✕ on the notice: it's gone (seen)")

# ---- one check (the button on the check) - background too
sent.clear()
with db.conn() as c:
    c.execute("UPDATE drivers SET email = 'cal@example.com', send_via = 'email' WHERE id = %s", (cal,))
r = cl.post(f"/settlements/{cal}/{WS.isoformat()}/send", follow_redirects=True)
check("Sending Cal Noreach's check" in r.text, "one check's 📨 Send & pay: in the background too")
fin = _jobs.last(cl)
check(fin["ok"] == 1 and money.is_paid(cal, WS) and sent == ["cal@example.com"], "…sent and paid; the notice says 1 of 1")

# ---- a restart in the middle: the job is "stopped", nothing is sent again
with db.conn() as c:
    c.execute("""INSERT INTO bg_jobs (id, kind, user_id, title, week, ids, total, n_done, results, state)
                 VALUES ('restart1', 'settlements', (SELECT min(id) FROM users), 'Sending 2 checks · test', %s, %s, 2, 1,
                         %s, 'running')""", (WS, [amy, dan], json.dumps([{"id": amy, "name": "Amy Testdriver", "ok": True, "text": "sent"}])))
n = bgjobs.stop_leftovers()
j = cl.get("/jobs/mine").json()
st = [x for x in j["finished"] if x["id"] == "restart1"]
check(n == 1 and st and st[0]["state"] == "stopped" and st[0]["left"] == [dan] and not j["running"],
      "after a restart: the cut-off job shows 'stopped' with what wasn't sent (nothing re-sent)")
check(auth.area_for("/jobs/mine") == "any" and auth.area_for("/jobs/x/seen") == "any", "/jobs/... for everyone signed in")

# ---- Mark paid stays as it was (quick, not in the background)
r = cl.post("/settlements/checks/bulk", data={"week": WS.isoformat(), "drivers": [dan], "action": "paid"}, follow_redirects=True)
check("nothing on this check" in r.text, "✓ Mark paid: answers right away, as before")

# ---- quick OTR broker check by MC (Brokers page)
os.environ.update(OTR_USERNAME="carrier-test", OTR_PASSWORD="not-real", OTR_SUBSCRIPTION_KEY="not-real-key", OTR_ENV="stage")
otr._http = lambda m, u, **k: httpx.Response(200, json=({"access_token": "t"} if u.endswith("/auth/token") else {"message": "Not Approved"}),
                                             request=httpx.Request(m, u))
check('action="/brokers/check-mc"' in cl.get("/brokers").text, "Brokers page: 'Check a broker with OTR' (MC #)")
r = cl.post("/brokers/check-mc", data={"mc": "MC 123456"})
check("MC 123456 - OTR broker check: Not Approved" in r.text, "…answers with OTR's decision")
r = cl.post("/brokers/check-mc", data={"mc": ""})
check("Type the broker's MC #" in r.text, "…empty MC: says so")

V = driverapp.VERSION
check(tuple(map(int, V.split("."))) >= (5, 4, 2) and f"?v={V}" in open("app/templates/base.html").read()
      and f"ft-static-{V}" in open("app/static/sw.js").read(), "version 5.4.2 or later")
print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
