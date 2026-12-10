"""
v5.4.1 tests (owner, 11/28): Send to OTR - the Invoice # is the driver's short code + space + the broker's load #
("BOB 4412873"); the PO # stays load # + space + short code ("4412873 BOB"). Numbers saved while testing on stage are
not reused on live (live builds them again). A FAKE OTR only; all data made up.

    DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/t_v541 python -m tests.test_v541
"""
import html as _html
import io
import os
import sys
import tempfile
from datetime import timedelta

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols541-")
os.environ["RC_DIR"] = tempfile.mkdtemp(prefix="rc541-")
os.environ["LOADDOCS_DIR"] = tempfile.mkdtemp(prefix="docs541-")
for _k in ("GEMINI_API_KEY", "MAPS_PROVIDER", "SMS_URL", "TEST_MODE", "BOL_WATCH_FOLDER_ID", "TELEGRAM_BOT_TOKEN", "MAIL_USER", "FMCSA_WEBKEY"):
    os.environ.pop(_k, None)
os.environ.update(OTR_USERNAME="carrier-test", OTR_PASSWORD="not-a-real-password", OTR_SUBSCRIPTION_KEY="not-a-real-key",
                  OTR_ENV="stage", OTR_CHECK_FILES="1", OTR_SEND_EMAIL="0")

import httpx  # noqa: E402
from reportlab.pdfgen import canvas  # noqa: E402

from app import bols, config, db, driverapp, money, otr, otrsend  # noqa: E402

_text = httpx.Response.text
httpx.Response.text = property(lambda self: _html.unescape(_text.fget(self)))
FAILS = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


def pdf(t="made up"):
    b = io.BytesIO()
    cv = canvas.Canvas(b)
    cv.drawString(50, 750, t)
    cv.save()
    return b.getvalue()


CREATES = []


def fake(method, url, **kw):
    path = url.split("/CarrierTmsV3", 1)[1]
    r = lambda st, j: httpx.Response(st, json=j, request=httpx.Request(method, url))  # noqa: E731
    if path == "/auth/token":
        return r(200, {"access_token": "t", "expires_in": 3600})
    if path == "/broker-check":
        return r(200, {"message": "Approved"})
    if path == "/invoices" and method == "POST":
        CREATES.append((url, kw["json"]))
        return r(201, {"invoiceId": 80000 + len(CREATES)})
    return r(200, {})


otr._http = fake
db.init_schema()
T = money.today()
with db.conn() as c:
    c.execute("TRUNCATE loads, files, drivers, bols, load_docs, brokers, otr_docs, otr_log RESTART IDENTITY CASCADE")
    c.execute("INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
    bob = c.execute("INSERT INTO drivers (name, folder_id, short_code) VALUES ('Bob Sample', 'f-b', 'bob') RETURNING id").fetchone()["id"]
    c.execute("INSERT INTO brokers (name, name_key, mc) VALUES ('Sample Brokerage LLC', 'SAMPLE BROKERAGE', '554433')")
    lid = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, broker_name, loaded_at, delivered_at)
                       VALUES (%s, '4412873', %s, %s, 2000, 'Sample Brokerage LLC', now(), now()) RETURNING id""",
                    (bob, T - timedelta(days=1), T)).fetchone()["id"]
    c.execute("""INSERT INTO stops (load_id, seq, kind, address, city, state, stop_date)
                 VALUES (%s, 1, 'pickup', '1 Test Rd, Testville, IA 50501', 'TESTVILLE', 'IA', %s)""", (lid, T - timedelta(days=1)))
    sd = c.execute("""INSERT INTO stops (load_id, seq, kind, address, city, state, stop_date)
                      VALUES (%s, 2, 'drop', '2 Mock St, Mockburg, CO 80538', 'MOCKBURG', 'CO', %s) RETURNING id""", (lid, T)).fetchone()["id"]
    d = os.path.join(config.RC_DIR, str(lid))
    os.makedirs(d)
    open(d + "/ratecon.pdf", "wb").write(pdf())
    c.execute("UPDATE loads SET ratecon_file = %s WHERE id = %s", (d + "/ratecon.pdf", lid))
    bid = c.execute("INSERT INTO bols (load_id, stop_id, source, status, decided_at) VALUES (%s, %s, 'upload', 'accepted', now()) RETURNING id",
                    (lid, sd)).fetchone()["id"]
p = bols.pdf_path(bid)
p.parent.mkdir(parents=True, exist_ok=True)
p.write_bytes(pdf("bol"))

from fastapi.testclient import TestClient  # noqa: E402
from app.web import app  # noqa: E402
from tests._auth import login as _login  # noqa: E402
cl = TestClient(app, headers={"Origin": "http://testserver"})
_login(cl)

check(otrsend.invoice_number("4412873", "bob") == "BOB 4412873" and otrsend.po_number("4412873", "bob") == "4412873 BOB",
      "Invoice # = short code + load # ('BOB 4412873'); PO # = load # + short code ('4412873 BOB')")
check(otrsend.invoice_number("4412873", None) == "4412873", "no short code: just the load # (the box also says to add one)")
bx = cl.get(f"/factoring/otr/{lid}/box").text
check('name="InvoiceNo" value="BOB 4412873"' in bx and 'name="PoNumber" value="4412873 BOB"' in bx, "box (stage): filled in that way")
f, _ = otrsend.validate({"InvoiceNo": "BOB 4412873", "PoNumber": "4412873 BOB", "BrokerMC": "554433", "InvoiceAmount": "2000",
                         "InvoiceDate": T.isoformat(), "FromCity": "Testville", "FromState": "IA", "FromZip": "50501",
                         "ToCity": "Mockburg", "ToState": "CO", "ToZip": "80538"})
r = cl.post(f"/factoring/otr/{lid}/send", data={**{k: str(v) for k, v in f.items()}, "next": "/factoring", "file": ["rc", f"bol:{bid}"]})
check(CREATES and CREATES[-1][1]["InvoiceNo"] == "BOB 4412873" and CREATES[-1][1]["PoNumber"] == "4412873 BOB" and "servicesstg" in CREATES[-1][0],
      "sent to stage with Invoice # 'BOB 4412873'")
with db.conn() as c:
    c.execute("UPDATE loads SET otr_invoice_no = 'OLD TEST 1', otr_po = 'OLD PO 1' WHERE id = %s", (lid,))   # e.g. typed while testing
os.environ.update(OTR_ENV="live", OTR_LIVE_URL="https://live.example.invalid/CarrierTmsV3")
bx = cl.get(f"/factoring/otr/{lid}/box").text
check("LIVE" in bx and 'name="InvoiceNo" value="BOB 4412873"' in bx and 'name="PoNumber" value="4412873 BOB"' in bx and "OLD" not in bx,
      "live: the load counts as not sent, and the numbers from stage aren't reused")
os.environ.update(OTR_ENV="stage")
bx = cl.get(f"/factoring/otr/{lid}/box?mode=docs").text
check("Invoice #80001 is at OTR" in bx, "back on stage: the stage invoice is still known")

V = driverapp.VERSION
check(tuple(map(int, V.split("."))) >= (5, 4, 1) and f"?v={V}" in open("app/templates/base.html").read()
      and f"ft-static-{V}" in open("app/static/sw.js").read(), "version 5.4.1 or later")
print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
