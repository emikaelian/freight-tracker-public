"""
v5.4.3 tests (owner, 11/30): OTR's broker check as soon as a load comes in - not only at factoring time.
- The collector asks OTR about the broker of a new load (MC from the rate con); the answer is saved on the broker and
  reused for 12 hours; a failed call waits an hour.
- Not Approved / Call Office -> the load goes to Needs review ("OTR: …"); a new answer, factoring or sending to OTR takes it away.
- Tags: load page (next to the broker), Unassigned and Factoring (only problems / no MC).
- New load: a Broker MC # field, OTR's answer under it (GET /brokers/otr-mc), the MC remembered for the broker.
A FAKE OTR only - nothing real is called. All data made up.

    DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/t_v543 python -m tests.test_v543
"""
import html as _html
import os
import sys
import tempfile
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols543-")
os.environ["RC_DIR"] = tempfile.mkdtemp(prefix="rc543-")
os.environ["LOADDOCS_DIR"] = tempfile.mkdtemp(prefix="docs543-")
for _k in ("GEMINI_API_KEY", "MAPS_PROVIDER", "SMS_URL", "TEST_MODE", "BOL_WATCH_FOLDER_ID", "TELEGRAM_BOT_TOKEN", "MAIL_USER",
           "FMCSA_WEBKEY"):
    os.environ.pop(_k, None)
os.environ.update(OTR_USERNAME="carrier-test", OTR_PASSWORD="not-a-real-password", OTR_SUBSCRIPTION_KEY="not-a-real-key-1234",
                  OTR_ENV="stage")

import httpx  # noqa: E402
from psycopg.types.json import Jsonb  # noqa: E402

from app import brokers, db, driverapp, loadstore, money, otr, otrwatch  # noqa: E402

_text = httpx.Response.text
httpx.Response.text = property(lambda self: _html.unescape(_text.fget(self)))
FAILS = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


# ---------------------------------------------------------------- a fake OTR: the answer depends on the MC
ANSWER = {"111111": "Not Approved", "222222": "Approved", "333333": "Call Office", "444444": "Approved"}
CALLS = []
DOWN = {"on": False}


def fake_otr(method, url, **kw):
    path = urlparse(url).path.split("/CarrierTmsV3", 1)[1]
    req = httpx.Request(method, url)
    if path == "/auth/token":
        return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600}, request=req)
    if path == "/broker-check":
        mc = (kw.get("params") or {}).get("brokerMc") or parse_qs(urlparse(url).query).get("brokerMc", [""])[0]
        CALLS.append(mc)
        if DOWN["on"]:
            return httpx.Response(500, json={"message": "busy"}, request=req)
        return httpx.Response(200, json={"message": ANSWER.get(mc, "Not Approved")}, request=req)
    return httpx.Response(404, json={"message": "no such page"}, request=req)


otr._http = fake_otr

# ---------------------------------------------------------------- data
db.init_schema()
T = money.today()
with db.conn() as c:
    c.execute("TRUNCATE loads, files, drivers, bols, load_docs, brokers, otr_docs, otr_log RESTART IDENTITY CASCADE")
    c.execute("INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
    bob = c.execute("INSERT INTO drivers (name, folder_id, short_code) VALUES ('Bob Sample', 'f-b', 'bob') RETURNING id").fetchone()["id"]


def rc(bill, broker, mc=None, driver=None):
    """A made-up rate con read by the reader -> the load (Unassigned when no driver)."""
    r = {"freight_bill_number": bill, "broker_name": broker, "total_rate_usd": 1500,
         "stops": [{"kind": "pickup", "city": "Testville", "state": "IA", "date": (T + timedelta(days=2)).isoformat()},
                   {"kind": "drop", "city": "Mockburg", "state": "CO", "date": (T + timedelta(days=3)).isoformat()}]}
    if mc:
        r["broker_mc"] = mc
    lid, _ = loadstore.save_extracted(driver, r, T)
    with db.conn() as c:                 # as the collector does: the PDF's answer stored, then the load built from it
        c.execute("""INSERT INTO files (drive_file_id, name, status, load_id, raw_result, driver_id)
                     VALUES (%s, 'made up.pdf', 'done', %s, %s, %s)""", (f"f-{bill}", lid, Jsonb(r), driver))
    loadstore.rebuild_from_files(lid)
    return lid


def reasons(lid):
    with db.conn() as c:
        return c.execute("SELECT review_reasons FROM loads WHERE id = %s", (lid,)).fetchone()["review_reasons"] or []


def broker(key):
    with db.conn() as c:
        return c.execute("SELECT * FROM brokers WHERE name_key = %s", (key,)).fetchone()


def otr_reason(lid):
    return [r for r in reasons(lid) if r.startswith(otrwatch.PREFIX)]


L_NOT = rc("NA-1001", "Nope Freight LLC", "MC 111111")
L_OK = rc("OK-2002", "Goodpay Logistics Inc", "222222")
L_CALL = rc("CO-3003", "Callus Brokerage", "MC#333333", driver=bob)
L_NOMC = rc("NM-4004", "Mystery Loads Co")

b = broker("NOPE FREIGHT")
check(b and b["mc"] == "111111" and b["otr_status"] is None and not otr_reason(L_NOT),
      "a new rate con: broker saved with its MC, not asked yet, no reason yet")
check(otrwatch.for_loads([L_NOT])[L_NOT]["kind"] == "wait" and otrwatch.for_loads([L_NOMC])[L_NOMC]["kind"] == "nomc",
      "tags before the check: 'OTR not checked yet' / 'No broker MC'")

# ---------------------------------------------------------------- the collector asks OTR
with db.conn() as c:
    due = {x["mc"] for x in otrwatch.due(c, 50)}
check(due == {"111111", "222222", "333333"}, "due: brokers with an MC and an open load (not the one without MC)")
n = otrwatch.tick()
check(n == 3 and sorted(CALLS) == ["111111", "222222", "333333"], "tick: each broker asked once")
check(broker("NOPE FREIGHT")["otr_status"] == "not" and broker("GOODPAY LOGISTICS")["otr_status"] == "approved"
      and broker("CALLUS BROKERAGE")["otr_status"] == "call", "answers saved on the brokers")
check(len(otr_reason(L_NOT)) == 1 and "Not Approved" in otr_reason(L_NOT)[0] and "Nope Freight LLC" in otr_reason(L_NOT)[0],
      "Not Approved -> Needs review: 'OTR: broker … is Not Approved'")
check(len(otr_reason(L_CALL)) == 1 and "Call Office" in otr_reason(L_CALL)[0], "Call Office -> Needs review")
check(not otr_reason(L_OK) and not otr_reason(L_NOMC), "Approved / no MC: no reason")
CALLS.clear()
check(otrwatch.tick() == 0 and not CALLS, "next minute: nothing asked again (an answer is reused for 12 hours)")

# a second load of the same broker gets the reason right away (no new call)
L_NOT2 = rc("NA-1002", "NOPE FREIGHT", "111111")
check(otr_reason(L_NOT2) and not CALLS, "another load of a Not Approved broker: reason at once, OTR not asked again")

# an old answer is asked again
with db.conn() as c:
    c.execute("UPDATE brokers SET otr_checked_at = now() - interval '13 hours' WHERE mc = '222222'")
otrwatch.tick()
check(CALLS == ["222222"], "an answer older than 12 hours is asked again")

# OTR down: tried, not asked again for an hour
CALLS.clear()
DOWN["on"] = True
with db.conn() as c:
    c.execute("UPDATE brokers SET otr_checked_at = now() - interval '13 hours' WHERE mc = '333333'")
otrwatch.tick()
otrwatch.tick()
check(CALLS == ["333333"] and broker("CALLUS BROKERAGE")["otr_status"] == "call" and broker("CALLUS BROKERAGE")["otr_failed_at"],
      "OTR down: tried once, the old answer kept, no retry within the hour")
DOWN["on"] = False

# OTR not set up: nothing asked
CALLS.clear()
real_enabled = otr.enabled
otr.enabled = lambda: False
with db.conn() as c:
    c.execute("UPDATE brokers SET otr_checked_at = NULL, otr_failed_at = NULL WHERE mc = '222222'")
check(otrwatch.tick() == 0 and not CALLS, "OTR not set up: the collector asks nothing")
otr.enabled = real_enabled
otrwatch.tick()

# ---------------------------------------------------------------- pages
from fastapi.testclient import TestClient  # noqa: E402
from app.web import app  # noqa: E402
from tests._auth import login as _login  # noqa: E402
cl = TestClient(app, headers={"Origin": "http://testserver"})
_login(cl)

lp = cl.get(f"/loads/{L_NOT}").text
check("✕ Not approved by OTR" in lp and "MC 111111" in lp, "load page: '✕ Not approved by OTR' next to the broker (MC in the hover)")
check('<span class="tag warn">OTR: ' not in lp, "load page: the reason isn't shown twice in the title")
check("✓ OTR approved" in cl.get(f"/loads/{L_OK}").text, "load page: '✓ OTR approved'")
check("No broker MC" in cl.get(f"/loads/{L_NOMC}").text, "load page: 'No broker MC'")
check("⚠ Call OTR" in cl.get(f"/loads/{L_CALL}").text, "load page: '⚠ Call OTR'")

un = cl.get("/loads", params={"tab": "unassigned"}).text
row = lambda h, bill: h.split(bill, 1)[1].split("</tr>", 1)[0] if bill in h else ""   # noqa: E731
check("Not approved by OTR" in row(un, "NA-1001") and "No broker MC" in row(un, "NM-4004"), "Unassigned: problem tags on the rows")
check("OTR approved" not in row(un, "OK-2002") and "check</span>" not in row(un, "NA-1001"),
      "Unassigned: Approved stays quiet; the OTR reason isn't an extra 'check' tag")
rv = cl.get("/loads", params={"tab": "review"}).text
check("NA-1001" in rv and "CO-3003" in rv and "OK-2002" not in rv, "Needs review lists the Not Approved / Call Office loads")

# a new answer from the broker page takes the reason away
ANSWER["333333"] = "Approved"
cb = broker("CALLUS BROKERAGE")
cl.post(f"/brokers/{cb['id']}/check")
check(broker("CALLUS BROKERAGE")["otr_status"] == "approved" and not otr_reason(L_CALL), "Check with OTR now -> Approved: the reason goes away")
ANSWER["333333"] = "Call Office"

# a changed MC clears the answer (and the reason) until it's checked again
nb = broker("NOPE FREIGHT")
cl.post(f"/brokers/{nb['id']}", data={"mc": "444444", "dot": "", "address": "", "phone": "", "notes": ""})
check(broker("NOPE FREIGHT")["otr_status"] is None and not otr_reason(L_NOT), "MC changed on the broker page: old answer + reason cleared")
otrwatch.tick()
check(broker("NOPE FREIGHT")["otr_status"] == "approved", "…and the collector checks the new MC")
with db.conn() as c:
    c.execute("UPDATE brokers SET mc = '111111', otr_checked_at = NULL, otr_failed_at = NULL, otr_status = NULL WHERE id = %s", (nb["id"],))
otrwatch.tick()
check(otr_reason(L_NOT) and otr_reason(L_NOT2), "back to the Not Approved MC: both loads flagged again")

# factored / sent to OTR -> not open any more
with db.conn() as c:
    c.execute("UPDATE loads SET factored_at = now() WHERE id = %s", (L_NOT2,))
otrwatch.tick()
check(not otr_reason(L_NOT2) and otr_reason(L_NOT), "a factored load loses the OTR reason (tidy every minute)")

# a load edited by hand: no reason (like the times check)
with db.conn() as c:
    c.execute("UPDATE loads SET edited = TRUE WHERE id = %s", (L_NOT,))
    otrwatch.set_reasons(c, L_NOT)
check(not otr_reason(L_NOT) and "Not approved by OTR" in cl.get(f"/loads/{L_NOT}").text,
      "edited by hand: no Needs review reason, the tag still shows")

# Factoring: the tag on a ready row of a Not Approved broker
with db.conn() as c:
    L_F = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, broker_name, loaded_at, delivered_at)
                       VALUES (%s, 'FA-5005', %s, %s, 1200, 'Nope Freight', now(), now()) RETURNING id""",
                    (bob, T - timedelta(days=2), T - timedelta(days=1))).fetchone()["id"]
    sd = c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 1, 'drop', 'MOCKBURG', 'CO', %s) RETURNING id",
                   (L_F, T - timedelta(days=1))).fetchone()["id"]
    c.execute("INSERT INTO bols (load_id, stop_id, source, status, decided_at) VALUES (%s, %s, 'upload', 'accepted', now())", (L_F, sd))
fac = cl.get("/factoring").text
check("FA-5005" in fac and "Not approved by OTR" in row(fac, "FA-5005"), "Factoring: '✕ Not approved by OTR' next to the broker")

# ---------------------------------------------------------------- New load form
nf = cl.get("/loads/new").text
check('name="broker_mc"' in nf and "data-otr-mc" in nf and "data-otr-mc-ans" in nf, "New load: Broker MC # field with a place for OTR's answer")
CALLS.clear()
j = cl.get("/brokers/otr-mc", params={"mc": "MC 111111"}).json()
check(j["status"] == "not" and j["word"] == "Not approved by OTR" and j["broker"] == "Nope Freight LLC" and not CALLS,
      "MC typed: a fresh saved answer is reused (no call)")
j = cl.get("/brokers/otr-mc", params={"mc": "999999"}).json()
check(j["status"] == "not" and CALLS == ["999999"], "an MC the app doesn't know: OTR is asked")
check(cl.get("/brokers/otr-mc", params={"mc": ""}).json()["status"] is None, "empty MC: nothing asked")
r = cl.post("/loads/new", data={"bill": "NL-6006", "rate": "1800", "broker": "Fresh Broker Inc", "broker_mc": "MC-555555",
                                "stop_kind_0": "pickup", "stop_name_0": "Made Up Foods DC", "stop_city_0": "Testville", "stop_state_0": "IA",
                                "stop_date_0": (T + timedelta(days=5)).isoformat(),
                                "stop_kind_1": "drop", "stop_name_1": "Sample Grocers", "stop_city_1": "Mockburg", "stop_state_1": "CO",
                                "stop_date_1": (T + timedelta(days=6)).isoformat(), "action": "create"})
fb = broker("FRESH BROKER")
check(r.status_code == 200 and fb is not None and fb["mc"] == "555555", "New load: the typed MC is remembered for the broker")
CALLS.clear()
otrwatch.tick()
check("555555" in CALLS, "…and the collector checks it with OTR")

# ---------------------------------------------------------------- version
V = driverapp.VERSION
check(tuple(map(int, V.split("."))) >= (5, 4, 3) and f"?v={V}" in open("app/templates/base.html").read() and f"ft-static-{V}" in open("app/static/sw.js").read(), "version 5.4.3 or later")

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
