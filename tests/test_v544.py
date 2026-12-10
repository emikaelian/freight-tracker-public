"""
v5.4.4 tests (owner, 11/30): OTR said "Call Office" - after the phone call, "✓ Called OTR — OK to send" on the load.
- Only for Call Office (Not Approved is never covered); this load only; who / when / note saved; Undo.
- Marked: the load leaves Needs review, the tag says "OK by phone", Send to OTR works (box + send).
- The broker's answer changes to Not Approved later -> the mark doesn't count.
A FAKE OTR only - nothing real is called. All data made up.

    DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/t_v544 python -m tests.test_v544
"""
import html as _html
import io
import os
import sys
import tempfile
from datetime import timedelta
from urllib.parse import urlparse

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols544-")
os.environ["RC_DIR"] = tempfile.mkdtemp(prefix="rc544-")
os.environ["LOADDOCS_DIR"] = tempfile.mkdtemp(prefix="docs544-")
for _k in ("GEMINI_API_KEY", "MAPS_PROVIDER", "SMS_URL", "TEST_MODE", "BOL_WATCH_FOLDER_ID", "TELEGRAM_BOT_TOKEN", "MAIL_USER",
           "FMCSA_WEBKEY"):
    os.environ.pop(_k, None)
os.environ.update(OTR_USERNAME="carrier-test", OTR_PASSWORD="not-a-real-password", OTR_SUBSCRIPTION_KEY="not-a-real-key-1234",
                  OTR_ENV="stage", OTR_CHECK_FILES="1")

import httpx  # noqa: E402
from reportlab.pdfgen import canvas  # noqa: E402

from app import db, driverapp, money, newload, otr, otrsend, otrwatch  # noqa: E402

_text = httpx.Response.text
httpx.Response.text = property(lambda self: _html.unescape(_text.fget(self)))
FAILS = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


def pdf(text="made up rate con"):
    buf = io.BytesIO()
    cv = canvas.Canvas(buf)
    cv.drawString(50, 750, text)
    cv.save()
    return buf.getvalue()


# ---------------------------------------------------------------- a fake OTR
ANSWER = {"333333": "Call Office", "111111": "Not Approved"}
CALLS = []
NEXT = {"id": 80000}


def fake_otr(method, url, **kw):
    path = urlparse(url).path.split("/CarrierTmsV3", 1)[1]
    req = httpx.Request(method, url)
    CALLS.append((method, path))
    if path == "/auth/token":
        return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600}, request=req)
    if path == "/broker-check":
        return httpx.Response(200, json={"message": ANSWER.get(kw["params"]["brokerMc"], "Not Approved")}, request=req)
    if path == "/invoices" and method == "POST":
        NEXT["id"] += 1
        return httpx.Response(201, json={"invoiceId": NEXT["id"], "invoiceExists": False}, request=req)
    if path == "/documents/upload":
        return httpx.Response(200, json={}, request=req)
    return httpx.Response(404, json={"message": "no such page"}, request=req)


otr._http = fake_otr

# ---------------------------------------------------------------- data
db.init_schema()
T = money.today()
with db.conn() as c:
    c.execute("TRUNCATE loads, files, drivers, bols, load_docs, brokers, otr_docs, otr_log RESTART IDENTITY CASCADE")
    c.execute("INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
    bob = c.execute("INSERT INTO drivers (name, folder_id, short_code) VALUES ('Bob Sample', 'f-b', 'bob') RETURNING id").fetchone()["id"]
    c.execute("INSERT INTO brokers (name, name_key, mc) VALUES ('Callus Brokerage', 'CALLUS BROKERAGE', '333333')")
    c.execute("INSERT INTO brokers (name, name_key, mc) VALUES ('Nope Freight', 'NOPE FREIGHT', '111111')")


def mk_load(bill, broker):
    with db.conn() as c:
        lid = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, broker_name, loaded_at, delivered_at)
                           VALUES (%s, %s, %s, %s, 1850, %s, now(), now()) RETURNING id""",
                        (bob, bill, T - timedelta(days=2), T - timedelta(days=1), broker)).fetchone()["id"]
        c.execute("""INSERT INTO stops (load_id, seq, kind, location_name, address, city, state, stop_date)
                     VALUES (%s, 1, 'pickup', 'Made Up Foods DC', '1200 Industrial Dr, Testville, IA 50501', 'TESTVILLE', 'IA', %s)""",
                  (lid, T - timedelta(days=2)))
        sd = c.execute("""INSERT INTO stops (load_id, seq, kind, location_name, address, city, state, stop_date)
                          VALUES (%s, 2, 'drop', 'Sample Grocers', '45 Market St, Mockburg, CO 80538', 'MOCKBURG', 'CO', %s) RETURNING id""",
                       (lid, T - timedelta(days=1))).fetchone()["id"]
        c.execute("INSERT INTO bols (load_id, stop_id, source, status, decided_at) VALUES (%s, %s, 'upload', 'accepted', now())", (lid, sd))
    newload.save_ratecon(lid, pdf(), "ratecon.pdf")
    with db.conn() as c:
        otrwatch.set_reasons(c, lid)
    return lid


L = mk_load("CO-7001", "Callus Brokerage")
L2 = mk_load("CO-7002", "Callus Brokerage")
LN = mk_load("NA-7003", "Nope Freight")
otrwatch.tick()


def reasons(lid):
    with db.conn() as c:
        return [r for r in (c.execute("SELECT review_reasons FROM loads WHERE id = %s", (lid,)).fetchone()["review_reasons"] or [])
                if r.startswith(otrwatch.PREFIX)]


def mark(lid):
    """v5.4.5: the mark is on the load's broker."""
    with db.conn() as c:
        return c.execute("""SELECT b.otr_call_ok_at, b.otr_call_ok_by, b.otr_call_ok_note FROM loads l
                             JOIN brokers b ON b.name_key = broker_key(l.broker_name) WHERE l.id = %s""", (lid,)).fetchone()


check(reasons(L) and "Call Office" in reasons(L)[0] and reasons(LN) and "Not Approved" in reasons(LN)[0],
      "set up: Call Office + Not Approved loads in Needs review")

from fastapi.testclient import TestClient  # noqa: E402
from app.web import app  # noqa: E402
from tests._auth import login as _login  # noqa: E402
cl = TestClient(app, headers={"Origin": "http://testserver"})
_login(cl)

# ---------------------------------------------------------------- before the call
lp = cl.get(f"/loads/{L}").text
check('id="otr-call"' in lp and "OTR says Call Office for Callus Brokerage" in lp and "✓ Called OTR — OK to send" in lp
      and f'action="/loads/{L}/otr-ok"' in lp, "load page: the Call Office box with '✓ Called OTR — OK to send'")
check('id="otr-call"' not in cl.get(f"/loads/{LN}").text, "Not Approved: no such box (can't be cleared by a call)")
rv = cl.get("/loads", params={"tab": "review"}).text
check(f'action="/loads/{L}/otr-ok"' in rv and "✓ Called OTR — OK" in rv and f'action="/loads/{LN}/otr-ok"' not in rv,
      "Needs review: '✓ Called OTR — OK' on the Call Office loads only")
bx = cl.get(f"/factoring/otr/{L}/box").text
check("Broker check: Call Office" in bx and "Called OTR and it's OK?" in bx and "disabled data-hard=1" in bx,
      "Send box before the call: Call Office, Send off, points to the load page")
f = otrsend.box(L)["fields"]
msg, kind = otrsend.send(L, f, ["rc"])
check(kind == "error" and "Call Office" in msg, "send before the call: refused")

# ---------------------------------------------------------------- the mark
r = cl.post(f"/loads/{L}/otr-ok", data={"note": "Maria at OTR, approved up to $2,500", "next": f"/loads/{L}"})
m = mark(L)
check(m["otr_call_ok_at"] and m["otr_call_ok_by"] and m["otr_call_ok_note"] == "Maria at OTR, approved up to $2,500"
      and "called OTR - OK" in r.text, "✓ Called OTR — OK: saved with who, when and the note")
check(not reasons(L), "…the load leaves Needs review")
check(not reasons(L2) and mark(L2)["otr_call_ok_at"], "…v5.4.5: the broker's other load is covered too (one call per broker)")
lp = cl.get(f"/loads/{L}").text
check("✓ OK by phone" in lp and "✓ OTR: OK by phone" in lp and "Maria at OTR" in lp and f'/loads/{L}/otr-ok/undo' in lp,
      "load page: '✓ OK by phone' tag, who / note, Undo")
bx = cl.get(f"/factoring/otr/{L}/box").text
check("Call Office — ✓ OK by phone" in bx and "Maria at OTR" in bx and "disabled data-hard=1" not in bx,
      "Send box: 'Call Office — ✓ OK by phone', Send works")
msg, kind = otrsend.send(L, f, ["rc"])
with db.conn() as c:
    inv = c.execute("SELECT otr_invoice_id FROM loads WHERE id = %s", (L,)).fetchone()["otr_invoice_id"]
check(inv and "sent to OTR stage (test)" in msg and ("POST", "/invoices") in CALLS, "send after the call: the invoice goes to OTR")

# Not Approved can't be marked
r = cl.post(f"/loads/{LN}/otr-ok", data={"note": "tried", "next": f"/loads/{LN}"})
check(not mark(LN)["otr_call_ok_at"] and "Not Approved" in r.text and reasons(LN), "Not Approved: refused, nothing saved")

# ---------------------------------------------------------------- the answer changes / undo
cl.post(f"/loads/{L2}/otr-ok", data={"note": "", "next": "/loads?tab=review"})
check(mark(L2)["otr_call_ok_at"] and not reasons(L2), "Needs review button: marked without a note")
ANSWER["333333"] = "Not Approved"
with db.conn() as c:
    c.execute("UPDATE brokers SET otr_checked_at = now() - interval '13 hours' WHERE mc = '333333'")
otrwatch.tick()
check(reasons(L2) and "Not Approved" in reasons(L2)[0] and otrwatch.for_loads([L2])[L2]["kind"] == "not",
      "OTR changes to Not Approved: the mark doesn't count any more")
msg, kind = otrsend.send(L2, otrsend.box(L2)["fields"], ["rc"])
check(kind == "error" and "Not Approved" in msg, "…and Send is refused")
ANSWER["333333"] = "Call Office"
with db.conn() as c:
    c.execute("UPDATE brokers SET otr_checked_at = now() - interval '13 hours' WHERE mc = '333333'")
otrwatch.tick()
check(reasons(L2) and "Call Office" in reasons(L2)[0] and not mark(L2)["otr_call_ok_at"],
      "v5.4.5: back to Call Office after a change = a new situation - needs a new call")
cl.post(f"/loads/{L2}/otr-ok", data={"note": "called again", "next": f"/loads/{L2}"})
check(not reasons(L2) and otrwatch.for_loads([L2])[L2]["kind"] == "callok", "marked again")
cl.post(f"/loads/{L2}/otr-ok/undo", data={"next": f"/loads/{L2}"})
check(not mark(L2)["otr_call_ok_at"] and reasons(L2) and "Call Office" in reasons(L2)[0], "Undo: Call Office counts again")

# ---------------------------------------------------------------- version
V = driverapp.VERSION
check(tuple(map(int, V.split("."))) >= (5, 4, 4) and f"?v={V}" in open("app/templates/base.html").read() and f"ft-static-{V}" in open("app/static/sw.js").read(), "version 5.4.4 or later")

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
