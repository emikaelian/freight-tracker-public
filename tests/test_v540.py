"""
v5.4.0 tests (owner, 11/24): Send to OTR (factoring API) + Brokers.
- Factoring → ⋮ → 📤 Send to OTR: a box with every field filled in from the load (PO # = broker's load # + space + the
  driver's short code), all editable; each file with 👁 Open; OTR's broker check; Send = create the invoice + upload each
  file by itself (rate con 3, BOL 1, receipts 7); a file is never sent twice; later documents go to the same invoice.
- Brokers: the list (MC #, OTR check, loads), the broker page with all its loads, Find MC (FMCSA), the reader fills MC.
A FAKE OTR and a FAKE FMCSA only - nothing real is called. All data made up.

    DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/t_v5325 python -m tests.test_v540
"""
import html as _html
import io
import json
import os
import re
import sys
import tempfile
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols5325-")
os.environ["RC_DIR"] = tempfile.mkdtemp(prefix="rc5325-")
os.environ["LOADDOCS_DIR"] = tempfile.mkdtemp(prefix="docs5325-")
for _k in ("GEMINI_API_KEY", "MAPS_PROVIDER", "SMS_URL", "TEST_MODE", "BOL_WATCH_FOLDER_ID", "TELEGRAM_BOT_TOKEN", "MAIL_USER"):
    os.environ.pop(_k, None)
os.environ.update(OTR_USERNAME="carrier-test", OTR_PASSWORD="not-a-real-password", OTR_SUBSCRIPTION_KEY="not-a-real-key-1234",
                  OTR_ENV="stage", OTR_CHECK_FILES="1", OTR_SEND_EMAIL="1", FMCSA_WEBKEY="not-a-real-webkey")

import httpx  # noqa: E402
from PIL import Image  # noqa: E402
from reportlab.pdfgen import canvas  # noqa: E402

from app import bols, brokers, config, db, driverapp, extract, fmcsa, loaddocs, loadstore, money, otr, otrsend  # noqa: E402

_text = httpx.Response.text
httpx.Response.text = property(lambda self: _html.unescape(_text.fget(self)))
FAILS = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


def pdf(text="made up"):
    buf = io.BytesIO()
    cv = canvas.Canvas(buf)
    cv.drawString(50, 750, text)
    cv.save()
    return buf.getvalue()


# ---------------------------------------------------------------- a fake OTR
CALLS = []
FAKE = {"broker": "Approved", "create": 201, "exists": False, "fail_upload": set(), "token_401_once": False, "next_id": 70001}


def resp(status, body, url):
    return httpx.Response(status, json=body, request=httpx.Request("GET", url))


def fake_otr(method, url, **kw):
    path = urlparse(url).path.split("/CarrierTmsV3", 1)[1]
    CALLS.append((method, path, kw))
    if path == "/auth/token":
        ok = kw["data"]["password"] == "not-a-real-password" and kw["headers"]["Ocp-Apim-Subscription-Key"] == "not-a-real-key-1234"
        return resp(200, {"access_token": f"tok-{len(CALLS)}", "expires_in": 3600}, url) if ok else resp(400, {"message": "Invalid Credentials"}, url)
    if FAKE["token_401_once"]:
        FAKE["token_401_once"] = False
        return resp(401, {"message": "expired"}, url)
    if path == "/broker-check":
        if FAKE["broker"] == 402:
            return resp(402, {"message": "BrokerMc Validation Issue"}, url)
        return resp(200, {"message": FAKE["broker"]}, url)
    if path == "/invoices" and method == "POST":
        if FAKE["create"] == 402:
            return resp(402, {"message": "Invalid Broker Mc"}, url)
        if FAKE["create"] == 409:
            return resp(409, {"message": "Duplicate Invoice/PONumber"}, url)
        if FAKE["exists"]:
            return resp(201, {"invoiceId": None, "invoiceExists": True, "clientName": None}, url)
        FAKE["next_id"] += 1
        return resp(201, {"invoiceId": FAKE["next_id"], "invoiceNo": kw["json"]["InvoiceNo"], "invoiceExists": False}, url)
    if path == "/invoices" and method == "GET":
        po = kw["params"]["poNumber"]
        return resp(200, {"poNumber": po, "count": 1, "invoices": [{"invoiceId": 69999}]}, url)
    if path == "/documents/upload":
        name = kw["files"]["file"][0]
        if any(x in name for x in FAKE["fail_upload"]):
            return resp(500, {"message": "storage busy"}, url)
        return resp(200, {}, url)
    return resp(404, {"message": "no such page"}, url)


otr._http = fake_otr


def fmcsa_fake(url, params):
    CALLS.append(("FMCSA", url, params))
    if "/carriers/name/" in url:
        return resp(200, {"content": [
            {"carrier": {"legalName": "SAMPLE BROKERAGE LLC", "dotNumber": 7654321, "phyStreet": "10 Example Blvd", "phyCity": "TESTVILLE",
                         "phyState": "OH", "phyZip": "45000", "allowToOperate": "Y", "telephone": "(555) 010-7777"}},
            {"carrier": {"legalName": "SAMPLE BROKERAGE OF TEXAS INC", "dotNumber": 1111111, "mcNumber": "222333", "phyCity": "MOCKTOWN",
                         "phyState": "TX", "allowToOperate": "N"}}]}, url)
    if url.endswith("/docket-numbers"):
        return resp(200, {"content": [{"docketNumber": 554433, "prefix": "MC"}]}, url)
    return resp(404, {}, url)


fmcsa._http = fmcsa_fake

# ---------------------------------------------------------------- data
db.init_schema()
T = money.today()
with db.conn() as c:
    c.execute("TRUNCATE loads, files, drivers, bols, load_docs, brokers, otr_docs, otr_log RESTART IDENTITY CASCADE")
    c.execute("INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
    bob = c.execute("INSERT INTO drivers (name, folder_id, short_code) VALUES ('Bob Sample', 'f-b', 'bob') RETURNING id").fetchone()["id"]
    amy = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Amy Testdriver', 'f-a') RETURNING id").fetchone()["id"]


def mk_load(bill, driver, broker="Sample Brokerage, LLC", rate=2000):
    with db.conn() as c:
        lid = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, broker_name, loaded_at, delivered_at)
                           VALUES (%s, %s, %s, %s, %s, %s, now(), now()) RETURNING id""",
                        (driver, bill, T - timedelta(days=1), T, rate, broker)).fetchone()["id"]
        c.execute("""INSERT INTO stops (load_id, seq, kind, location_name, address, city, state, stop_date)
                     VALUES (%s, 1, 'pickup', 'Made Up Foods DC', '1200 Industrial Dr, Testville, IA 50501', 'TESTVILLE', 'IA', %s)""",
                  (lid, T - timedelta(days=1)))
        sd = c.execute("""INSERT INTO stops (load_id, seq, kind, location_name, address, city, state, stop_date)
                          VALUES (%s, 2, 'drop', 'Sample Grocers', '45 Market St, Mockburg, CO 80538-1234', 'MOCKBURG', 'CO', %s)
                          RETURNING id""", (lid, T)).fetchone()["id"]
        d = os.path.join(config.RC_DIR, str(lid))
        os.makedirs(d, exist_ok=True)
        open(os.path.join(d, "ratecon.pdf"), "wb").write(pdf(f"rate con {bill}"))
        c.execute("UPDATE loads SET ratecon_file = %s, ratecon_name = %s WHERE id = %s", (os.path.join(d, "ratecon.pdf"), f"{bill} rc.pdf", lid))
        bid = c.execute("""INSERT INTO bols (load_id, stop_id, source, status, decided_at) VALUES (%s, %s, 'upload', 'accepted', now())
                           RETURNING id""", (lid, sd)).fetchone()["id"]
    p = bols.pdf_path(bid)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(pdf(f"bol {bill}"))
    return lid, bid


L, B = mk_load("4412873", bob)
doc = loaddocs.create(load_id=L, kind="lumper", stop_id=None, title=None, amount=150, driver_id=bob, user_id=None, source="office",
                      files=[(pdf("lumper receipt"), "lumper.pdf", "application/pdf")])
L2, _ = mk_load("TQ-55120", amy, broker="Made Up Logistics Inc")            # Amy has no short code

from fastapi.testclient import TestClient  # noqa: E402
from app.web import app  # noqa: E402
from tests._auth import login as _login  # noqa: E402
cl = TestClient(app, headers={"Origin": "http://testserver"})
_login(cl)

# ---------------------------------------------------------------- helpers
check(otrsend.zip_of("45 Market St, Mockburg, CO 80538-1234") == "80538" and otrsend.zip_of("no zip") == "", "ZIP from an address")
png = io.BytesIO()
Image.new("RGB", (200, 260), "white").save(png, "PNG")
data, name = otrsend.to_pdf(png.getvalue(), "bol photo.png")
check(data[:5] == b"%PDF-" and name == "bol photo.pdf", "a photo becomes a PDF (OTR takes PDF only)")
check(otrsend.to_pdf(pdf(), "x.pdf")[0][:5] == b"%PDF-", "a PDF stays a PDF")
check(otrsend.po_number("4412873", "bob") == "4412873 BOB", "PO # = load # + space + short code")

# ---------------------------------------------------------------- brokers
h = cl.get("/brokers").text
with db.conn() as c:
    b = c.execute("SELECT * FROM brokers WHERE name_key = 'SAMPLE BROKERAGE'").fetchone()
check(b is not None and "Sample Brokerage, LLC" in h and "Made Up Logistics Inc" in h and "no MC" in h, "Brokers list: every broker from the loads, 'no MC' tag")
check('href="/brokers"' in cl.get("/loads").text, "Loads page → Brokers")
bp = cl.get(f"/brokers/{b['id']}").text
check("4412873" in bp and "Bob Sample" in bp and "$2,000.00" in bp and "Loads with Sample Brokerage" in bp, "broker page: all its loads")
r = cl.get("/brokers/open", params={"name": "SAMPLE BROKERAGE LLC"})
check(str(r.url).endswith(f"/brokers/{b['id']}"), "a broker name on a load opens its page (LLC / commas don't matter)")
check(f'/brokers/open?name=' in cl.get(f"/loads/{L}").text, "load page: the broker name links to the broker page")
bp = cl.get(f"/brokers/{b['id']}", params={"q": "Sample Brokerage"}).text
check("SAMPLE BROKERAGE LLC" in bp and "554433" in bp and "10 Example Blvd" in bp and "222333" in bp and "not allowed to operate" in bp,
      "Find MC (FMCSA): name, address, MC (looked up by DOT when missing), not-allowed flag")
cl.post(f"/brokers/{b['id']}/use", data={"mc": "554433", "dot": "7654321", "legal_name": "SAMPLE BROKERAGE LLC", "address": "10 Example Blvd, Testville, OH 45000"})
with db.conn() as c:
    b = brokers.get(c, b["id"])
check(b["mc"] == "554433" and b["dot"] == "7654321" and b["address"].startswith("10 Example"), "Use this: MC / DOT / address saved for the broker")
r = cl.post(f"/brokers/{b['id']}/check")
with db.conn() as c:
    b = brokers.get(c, b["id"])
check(b["otr_status"] == "approved" and "Approved" in r.text, "Check with OTR now: Approved saved on the broker")
cl.post(f"/brokers/{b['id']}", data={"mc": "MC-554433", "dot": "7654321", "address": b["address"], "phone": "", "notes": "pays fast"})
with db.conn() as c:
    b = brokers.get(c, b["id"])
check(b["mc"] == "554433" and b["notes"] == "pays fast" and b["otr_status"] == "approved", "edit the broker (MC typed with 'MC-' → digits)")

# reader → broker MC / address
check("broker_mc" in extract.SCHEMA["properties"] and "broker_address" in extract.SCHEMA["properties"], "the reader copies the broker's MC / DOT / address / phone")
with db.conn() as c:
    c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Carl Example', 'f-c')")
loadstore.save_extracted(bob, {"freight_bill_number": "RD-1", "broker_name": "Example Freight Co", "broker_mc": "MC# 778899",
                               "broker_address": "1 Sample Way, Testburg, MO 64000", "stops": [], "total_rate_usd": 900}, T)
with db.conn() as c:
    eb = c.execute("SELECT * FROM brokers WHERE name_key = 'EXAMPLE FREIGHT'").fetchone()
check(eb and eb["mc"] == "778899" and eb["address"].startswith("1 Sample Way"), "a rate con with the broker's MC fills the broker")

# ---------------------------------------------------------------- the box
fac = cl.get("/factoring").text
check(f'data-otr-box="/factoring/otr/{L}/box"' in fac and "📤 Send to OTR" in fac, "Factoring ⋮ → 📤 Send to OTR…")
CALLS.clear()
bx = cl.get(f"/factoring/otr/{L}/box").text
check('name="InvoiceNo" value="BOB 4412873"' in bx and 'name="PoNumber" value="4412873 BOB"' in bx and 'name="BrokerMC" value="554433"' in bx
      and 'name="InvoiceAmount" value="2000.00"' in bx, "box: Invoice # 'BOB 4412873' (5.4.1) / PO # '4412873 BOB', broker MC from the broker, amount")
check('name="FromZip" value="50501"' in bx and 'name="ToZip" value="80538"' in bx and 'name="FromState" value="IA"' in bx
      and 'name="ToCity" value="Mockburg"' in bx and f'name="ShipDate" value="{(T - timedelta(days=1)).isoformat()}"' in bx, "box: lane with ZIPs, dates")
check(f'data-otr-open="rc"' in bx and f'data-otr-open="bol:{B}"' in bx and f'data-otr-open="doc:{doc}"' in bx
      and f'href="/bols/{B}/file"' in bx and "Rate Confirmation" in bx and "Proof of Delivery" in bx and "Lumper receipt" in bx,
      "box: each file with 👁 Open and its OTR type")
check("Broker check: ✓ Approved" in bx and "STAGE (test)" in bx and 'data-otr-check="1"' in bx and not any(p == "/broker-check" for _, p, _ in CALLS),
      "box: broker check (saved one reused), STAGE, check-files on")
bx2 = cl.get(f"/factoring/otr/{L2}/box").text
check("Amy Testdriver has no short code" in bx2 and "Broker MC is empty" in bx2, "a driver without a short code / a broker without MC: said in the box")

# ---------------------------------------------------------------- send
FORM = {"InvoiceNo": "BOB 4412873", "PoNumber": "4412873 BOB", "BrokerMC": "554433", "InvoiceAmount": "2,000.00",
        "InvoiceDate": T.isoformat(), "ShipDate": (T - timedelta(days=1)).isoformat(), "DeliveryDate": T.isoformat(),
        "FromCity": "Testville", "FromState": "IA", "FromZip": "50501", "ToCity": "Mockburg", "ToState": "CO", "ToZip": "80538",
        "next": "/factoring"}
r = cl.post(f"/factoring/otr/{L}/send", data={**FORM, "FromZip": "5050", "file": ["rc"]})
check("Pickup ZIP must be 5 digits" in r.text and not any(p == "/invoices" for _, p, _ in CALLS), "a wrong ZIP: not sent, says why")
CALLS.clear()
otr._TOKEN.clear()
r = cl.post(f"/factoring/otr/{L}/send", data={**FORM, "file": ["rc", f"bol:{B}", f"doc:{doc}"]})
creates = [k for m, p, k in CALLS if p == "/invoices" and m == "POST"]
ups = [k for m, p, k in CALLS if p == "/documents/upload"]
check(len(creates) == 1 and creates[0]["json"]["InvoiceAmount"] == 2000.0 and creates[0]["json"]["PoNumber"] == "4412873 BOB"
      and creates[0]["json"]["FromZip"] == "50501" and creates[0]["json"]["BrokerMC"] == "554433" and creates[0]["json"]["ShipDate"]
      and isinstance(creates[0]["json"]["InvoiceAmount"], float), "create invoice: the fields as OTR wants them (amount a number)")
check([u["data"]["InvoiceDocTypes"] for u in ups] == ["3", "1", "7"] and all(u["data"]["itemPkey"] == "70002" and u["data"]["SendEmail"] == "True"
      and u["data"]["DocumentType"] == "invoice-file-upload" and u["files"]["file"][2] == "application/pdf" for u in ups),
      "3 uploads, each file by itself: rate con 3, BOL 1, lumper 7 · itemPkey = OTR's invoice id · SendEmail on")
check(all(c_[2]["headers"]["Authorization"].startswith("Bearer tok-") and c_[2]["headers"]["Ocp-Apim-Subscription-Key"] for c_ in CALLS if c_[1] != "/auth/token")
      and sum(1 for _, p, _ in CALLS if p == "/auth/token") == 1, "one login; token + subscription key on every call")
with db.conn() as c:
    ld = c.execute("SELECT * FROM loads WHERE id = %s", (L,)).fetchone()
    nd = c.execute("SELECT count(*) AS n FROM otr_docs WHERE load_id = %s", (L,)).fetchone()["n"]
    logs = c.execute("SELECT sent::text || coalesce(answer, '') AS t FROM otr_log").fetchall()
check(ld["otr_invoice_id"] == "70002" and ld["otr_po"] == "4412873 BOB" and ld["otr_env"] == "stage" and ld["factored_at"] and nd == 3
      and "sent to OTR stage (test)" in r.text and "Marked uploaded" in r.text, "sent: OTR invoice saved, load marked uploaded")
check(not any("not-a-real-password" in x["t"] or "not-a-real-key-1234" in x["t"] or "tok-" in x["t"] for x in logs) and len(logs) >= 5,
      "every call is logged - never the password, the key or the token")
fac = cl.get("/factoring?view=up").text
check("OTR ✓" in fac and f'/factoring/otr/{L}/box?mode=docs' in fac, "Uploaded: 'OTR ✓' tag, ⋮ → 📎 Send more files to OTR")
CALLS.clear()
r = cl.post(f"/factoring/otr/{L}/send", data={**FORM, "file": ["rc", f"bol:{B}"]})
check(not any(p == "/invoices" for _, p, _ in CALLS) and not any(p == "/documents/upload" for _, p, _ in CALLS) and "nothing new to send" in r.text,
      "sent again: no second invoice, no file sent twice")

# a receipt that came a week later
doc2 = loaddocs.create(load_id=L, kind="receipt", stop_id=None, title="Scale", amount=12.5, driver_id=bob, user_id=None, source="office",
                       files=[(pdf("receipt"), "r.pdf", "application/pdf")])
st = otrsend.state([L])[L]
dbx = cl.get(f"/factoring/otr/{L}/box?mode=docs").text
check(st["new_docs"] == 1 and "Invoice #70002 is at OTR" in dbx and 'name="InvoiceNo"' not in dbx and "✓ sent" in dbx
      and f'name="file" value="doc:{doc2}" checked' in dbx, "a later receipt: the box shows only the files (sent ones ✓), the new one ticked")
CALLS.clear()
r = cl.post(f"/factoring/otr/{L}/send", data={"next": "/factoring", "file": [f"doc:{doc2}"]})
ups = [k for m, p, k in CALLS if p == "/documents/upload"]
check(len(ups) == 1 and ups[0]["data"]["itemPkey"] == "70002" and ups[0]["data"]["InvoiceDocTypes"] == "7", "…sent to the same OTR invoice as Other")

# ---------------------------------------------------------------- problems
L3, B3 = mk_load("880341", bob, broker="Sample Brokerage LLC")
FAKE["fail_upload"] = {"Lumper"}
doc3 = loaddocs.create(load_id=L3, kind="lumper", stop_id=None, title=None, amount=90, driver_id=bob, user_id=None, source="office",
                       files=[(pdf("l3"), "l.pdf", "application/pdf")])
F3 = {**FORM, "InvoiceNo": "BOB 880341", "PoNumber": "880341 BOB"}
r = cl.post(f"/factoring/otr/{L3}/send", data={**F3, "file": ["rc", f"bol:{B3}", f"doc:{doc3}"]})
with db.conn() as c:
    ld3 = c.execute("SELECT otr_invoice_id, factored_at FROM loads WHERE id = %s", (L3,)).fetchone()
check(ld3["otr_invoice_id"] and not ld3["factored_at"] and "Not sent: Lumper receipt" in r.text and "send only what's missing" in r.text,
      "one file fails: the invoice stays, it says what's missing, not marked uploaded")
FAKE["fail_upload"] = set()
CALLS.clear()
r = cl.post(f"/factoring/otr/{L3}/send", data={**F3, "file": ["rc", f"bol:{B3}", f"doc:{doc3}"]})
ups = [k for m, p, k in CALLS if p == "/documents/upload"]
with db.conn() as c:
    ld3 = c.execute("SELECT factored_at FROM loads WHERE id = %s", (L3,)).fetchone()
check(len(ups) == 1 and not any(p == "/invoices" for _, p, _ in CALLS) and ld3["factored_at"], "press again: only the missing file, then marked uploaded")

L4, B4 = mk_load("990001", bob, broker="Sample Brokerage LLC")
F4 = {**FORM, "InvoiceNo": "BOB 990001", "PoNumber": "990001 BOB"}
FAKE["create"] = 402
r = cl.post(f"/factoring/otr/{L4}/send", data={**F4, "file": ["rc"]})
with db.conn() as c:
    inv4 = c.execute("SELECT otr_invoice_id FROM loads WHERE id = %s", (L4,)).fetchone()["otr_invoice_id"]
check(inv4 is None and "doesn't accept broker MC 554433" in r.text, "402: OTR doesn't accept the broker MC - said, nothing saved")
FAKE["create"] = 409
r = cl.post(f"/factoring/otr/{L4}/send", data={**F4, "file": ["rc"]})
with db.conn() as c:
    inv4 = c.execute("SELECT otr_invoice_id FROM loads WHERE id = %s", (L4,)).fetchone()["otr_invoice_id"]
check(inv4 == "69999", "409 duplicate: the invoice OTR already has is found by PO # and linked (nothing new made)")
FAKE["create"] = 201

L5, B5 = mk_load("990002", bob, broker="Shady Freight Inc")
with db.conn() as c:
    sb = brokers.ensure(c, "Shady Freight Inc")
FAKE["broker"] = "Not Approved"
r = cl.post(f"/factoring/otr/{L5}/send", data={**FORM, "InvoiceNo": "BOB 990002", "PoNumber": "990002 BOB", "BrokerMC": "123123", "file": ["rc"]})
with db.conn() as c:
    sb = brokers.get(c, sb["id"])
check("broker check: Not Approved" in r.text and not any(p == "/invoices" and m == "POST" for m, p, _ in CALLS[-3:]) and sb["mc"] == "123123"
      and sb["otr_status"] == "not", "broker Not Approved: stopped before the invoice; the typed MC remembered for the broker")
bx5 = cl.get(f"/factoring/otr/{L5}/box").text
check("Broker check: Not Approved" in bx5 and "data-hard" in bx5, "…the box shows it and Send stays off")
FAKE["broker"] = "Approved"

FAKE["token_401_once"] = True
with db.conn() as c:
    res = otr.broker_check(mc="554433")
check(res["status"] == "approved", "a token OTR says ran out: a new one and the call again")
os.environ["OTR_PASSWORD"] = "wrong"
otr._TOKEN.clear()
r = cl.post("/settings/connection/otr/test")
check("didn't accept the login" in r.text, "Test connection with a wrong password: says so")
os.environ["OTR_PASSWORD"] = "not-a-real-password"
otr._TOKEN.clear()
r = cl.post("/settings/connection/otr/test")
check("Signed in to OTR (stage" in r.text, "Test connection: signed in (stage)")
sp = cl.get("/settings").text
check("OTR (factoring)" in sp and 'action="/settings/connection/otr"' in sp and "Check the files before sending" in sp
      and "OTR email after each upload" in sp and 'action="/settings/connection/fmcsa"' in sp and "FMCSA (find a broker's MC #)" in sp
      and "carrier-test" in sp and 'formaction="/settings/connection/otr/test"' in sp and "not-a-real-password" not in sp and "not-a-real-key-1234" not in sp, "Settings → Connections: OTR (credentials, stage/live, check files, email) + FMCSA key")

# ---------------------------------------------------------------- Find MC from the box, bulk
fr = cl.get(f"/factoring/otr/{L2}/find-mc", params={"q": "Sample Brokerage"}).text
check('data-otr-use="/factoring/otr/' in fr and 'data-mc="554433"' in fr, "box: 🔎 Find MC lists FMCSA entries with Use this")
cl.post(f"/factoring/otr/{L2}/use-mc", data={"mc": "556677", "legal_name": "MADE UP LOGISTICS INC"})
check('name="BrokerMC" value="556677"' in cl.get(f"/factoring/otr/{L2}/box").text, "…Use this: the MC is saved and the box fills it")
os.environ.pop("FMCSA_WEBKEY")
fr = cl.get(f"/factoring/otr/{L2}/find-mc", params={"q": "x y"}).text
check("FMCSA key isn't set yet" in fr, "no FMCSA key yet: says where to add it (MC can be typed by hand)")
os.environ["FMCSA_WEBKEY"] = "not-a-real-webkey"

L6, B6 = mk_load("990003", bob, broker="Sample Brokerage LLC")
r = cl.post("/factoring/action", data={"action": "otr", "ids": [str(L6)], "next": "/factoring"})
check("Open each load's files first" in r.text, "bulk Send to OTR refused while 'check the files first' is on")
os.environ["OTR_CHECK_FILES"] = "0"
check('value="otr"' in cl.get("/factoring").text, "check-files off: the bar gets 📤 Send to OTR")
r = cl.post("/factoring/action", data={"action": "otr", "ids": [str(L6), str(L2)], "next": "/factoring"})
with db.conn() as c:
    i6 = c.execute("SELECT otr_invoice_id, factored_at FROM loads WHERE id = %s", (L6,)).fetchone()
check(i6["otr_invoice_id"] and i6["factored_at"] and "Sent to OTR: 990003" in r.text and "TQ-55120" in r.text and "short code" in r.text,
      "bulk: complete loads sent, the others listed with the reason")
os.environ["OTR_CHECK_FILES"] = "1"

check(cl.get("/brokers").status_code == 200 and cl.get(f"/factoring/otr/{L}/box").status_code == 200, "pages open")
V = driverapp.VERSION
check(tuple(map(int, V.split("."))) >= (5, 4, 0) and f"?v={V}" in open("app/templates/base.html").read()
      and f"ft-static-{V}" in open("app/static/sw.js").read(), "version 5.4.0 or later")

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
