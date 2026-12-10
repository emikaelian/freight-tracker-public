"""
v5.4.5 tests (owner, 11/30): "✓ Called OTR — OK" once per BROKER (5.4.4 was per load).
- One mark covers every load of the broker, also new ones; the broker's page shows it with Undo (+ mark from there).
- It lasts until OTR's answer changes (a re-check that says Call Office again keeps it); a changed MC clears it.
- A 5.4.4 mark on a load is carried over to its broker once.
A FAKE OTR only - nothing real is called. All data made up.

    DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/t_v545 python -m tests.test_v545
"""
import html as _html
import os
import sys
import tempfile
from datetime import timedelta
from urllib.parse import urlparse

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols545-")
os.environ["RC_DIR"] = tempfile.mkdtemp(prefix="rc545-")
os.environ["LOADDOCS_DIR"] = tempfile.mkdtemp(prefix="docs545-")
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


ANSWER = {"333333": "Call Office", "444444": "Call Office"}
CALLS = []


def fake_otr(method, url, **kw):
    path = urlparse(url).path.split("/CarrierTmsV3", 1)[1]
    req = httpx.Request(method, url)
    if path == "/auth/token":
        return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600}, request=req)
    if path == "/broker-check":
        CALLS.append(kw["params"]["brokerMc"])
        return httpx.Response(200, json={"message": ANSWER.get(kw["params"]["brokerMc"], "Not Approved")}, request=req)
    return httpx.Response(404, json={"message": "no such page"}, request=req)


otr._http = fake_otr

db.init_schema()
T = money.today()
with db.conn() as c:
    c.execute("TRUNCATE loads, files, drivers, bols, brokers, otr_log RESTART IDENTITY CASCADE")
    c.execute("INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
    bob = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Bob Sample', 'f-b') RETURNING id").fetchone()["id"]
    B = c.execute("""INSERT INTO brokers (name, name_key, mc) VALUES ('Callus Brokerage', 'CALLUS BROKERAGE', '333333')
                     RETURNING id""").fetchone()["id"]
    B2 = c.execute("""INSERT INTO brokers (name, name_key, mc) VALUES ('Second Call Freight', 'SECOND CALL FREIGHT', '444444')
                      RETURNING id""").fetchone()["id"]


def mk(bill, broker):
    with db.conn() as c:
        lid = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, broker_name)
                           VALUES (%s, %s, %s, %s, 1500, %s) RETURNING id""",
                        (bob, bill, T + timedelta(days=1), T + timedelta(days=2), broker)).fetchone()["id"]
        otrwatch.set_reasons(c, lid)
    return lid


def reasons(lid):
    with db.conn() as c:
        return [r for r in (c.execute("SELECT review_reasons FROM loads WHERE id = %s", (lid,)).fetchone()["review_reasons"] or [])
                if r.startswith(otrwatch.PREFIX)]


def bmark(bid):
    with db.conn() as c:
        return c.execute("SELECT otr_call_ok_at, otr_call_ok_note, otr_status FROM brokers WHERE id = %s", (bid,)).fetchone()


A1 = mk("CB-1", "Callus Brokerage")
A2 = mk("CB-2", "Callus Brokerage")
S1 = mk("SC-1", "Second Call Freight")
otrwatch.tick()
check(reasons(A1) and reasons(A2) and reasons(S1), "set up: Call Office loads of two brokers in Needs review")

# ---------------------------------------------------------------- a 5.4.4 mark on a load moves to its broker
with db.conn() as c:
    c.execute("UPDATE loads SET otr_call_ok_at = now(), otr_call_ok_note = 'from 5.4.4' WHERE id = %s", (S1,))
db.init_schema()                                   # what a restart after the update does
with db.conn() as c:
    left = c.execute("SELECT count(*) AS n FROM loads WHERE otr_call_ok_at IS NOT NULL").fetchone()["n"]
    otrwatch.refresh_broker(c, B2)
check(bmark(B2)["otr_call_ok_at"] and bmark(B2)["otr_call_ok_note"] == "from 5.4.4" and left == 0 and not reasons(S1),
      "update: a 5.4.4 load mark moved to its broker (and cleared on the load)")
otrwatch.unmark_broker_ok(B2)
db.init_schema()
check(not bmark(B2)["otr_call_ok_at"], "…and Undo stays undone after another restart (nothing moved twice)")

# ---------------------------------------------------------------- the broker's page
from fastapi.testclient import TestClient  # noqa: E402
from app.web import app  # noqa: E402
from tests._auth import login as _login  # noqa: E402
cl = TestClient(app, headers={"Origin": "http://testserver"})
_login(cl)

bp = cl.get(f"/brokers/{B}").text
check('id="otr-call"' in bp and f'action="/brokers/{B}/otr-ok"' in bp and "mark it once" in bp,
      "broker page: Call Office box with '✓ Called OTR — OK to send'")
r = cl.post(f"/brokers/{B}/otr-ok", data={"note": "Maria at OTR"})
check(bmark(B)["otr_call_ok_at"] and "until OTR's answer changes" in r.text, "marked from the broker page")
check(not reasons(A1) and not reasons(A2) and reasons(S1), "…all that broker's loads leave Needs review (not another broker's)")
bp = cl.get(f"/brokers/{B}").text
check("✓ OK by phone" in bp and "Maria at OTR" in bp and f"/brokers/{B}/otr-ok/undo" in bp, "broker page: '✓ OK by phone', note, Undo")
lp = cl.get(f"/loads/{A2}").text
check("✓ OTR: OK by phone" in lp and "Maria at OTR" in lp and "for all" in lp, "load page: OK by phone - for all the broker's loads")

A3 = mk("CB-3", "Callus Brokerage")
check(not reasons(A3) and otrwatch.for_loads([A3])[A3]["kind"] == "callok", "a NEW load of that broker is covered right away")

# a re-check that still says Call Office keeps the mark
with db.conn() as c:
    c.execute("UPDATE brokers SET otr_checked_at = now() - interval '13 hours' WHERE id = %s", (B,))
CALLS.clear()
otrwatch.tick()
check(CALLS == ["333333"] and bmark(B)["otr_call_ok_at"] and not reasons(A1), "12-hour re-check, still Call Office: the mark stays")

# OTR's answer changes -> cleared
ANSWER["333333"] = "Approved"
with db.conn() as c:
    c.execute("UPDATE brokers SET otr_checked_at = now() - interval '13 hours' WHERE id = %s", (B,))
otrwatch.tick()
check(not bmark(B)["otr_call_ok_at"] and bmark(B)["otr_status"] == "approved", "OTR changes to Approved: the mark is cleared")
ANSWER["333333"] = "Call Office"
cl.post(f"/brokers/{B}/check")
check(reasons(A1) and "Call Office" in reasons(A1)[0], "Call Office again later: a new call is needed")

# a changed MC clears it
cl.post(f"/brokers/{B}/otr-ok", data={"note": ""})
check(bmark(B)["otr_call_ok_at"], "marked again")
cl.post(f"/brokers/{B}", data={"mc": "555555", "dot": "", "address": "", "phone": "", "notes": ""})
check(not bmark(B)["otr_call_ok_at"], "the broker's MC changed: the mark is cleared")

# Not Approved broker can't be marked
with db.conn() as c:
    B3 = c.execute("""INSERT INTO brokers (name, name_key, mc, otr_status, otr_checked_at)
                      VALUES ('Nope Freight', 'NOPE FREIGHT', '111111', 'not', now()) RETURNING id""").fetchone()["id"]
r = cl.post(f"/brokers/{B3}/otr-ok", data={"note": "x"})
check(not bmark(B3)["otr_call_ok_at"] and "Not Approved" in r.text, "Not Approved broker: refused")

# undo from a load page
cl.post(f"/brokers/{B2}/otr-ok", data={"note": ""})
check(not reasons(S1), "second broker marked")
cl.post(f"/loads/{S1}/otr-ok/undo", data={"next": f"/loads/{S1}"})
check(not bmark(B2)["otr_call_ok_at"] and reasons(S1), "Undo from a load page clears the broker's mark")

V = driverapp.VERSION
check(tuple(map(int, V.split("."))) >= (5, 4, 5) and f"?v={V}" in open("app/templates/base.html").read() and f"ft-static-{V}" in open("app/static/sw.js").read(), "version 5.4.5 or later")

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
