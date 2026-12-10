"""
v5.3.22 tests (owner, 11/14 - 11/18): our own load (we are the broker and the carrier). New load → "Our own load - we are
the broker" (customer, commodity, pieces, equipment, temperature, special instructions, PO / phone per stop) → the app makes
the Rate Confirmation, a BOL for each drop and the Invoice from the load (Settings → Company: MC / USDOT, payment terms,
remit to - the factoring company when factored -, RC terms, BOL wording). Our RC is the load's rate con (Send to driver,
the factoring zip); Send to driver can attach the BOLs to print; the factoring zip gets the invoice too. All data made up.

    DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/t_v5322 python -m tests.test_v5322
"""
import html as _html
import io
import os
import re
import sys
import tempfile
import zipfile
from datetime import timedelta

RC = tempfile.mkdtemp(prefix="rc5322-")
os.environ["RC_DIR"] = RC
os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols5322-")
for _k in ("GEMINI_API_KEY", "MAPS_PROVIDER", "SMS_URL", "TEST_MODE", "BOL_WATCH_FOLDER_ID", "TELEGRAM_BOT_TOKEN"):
    os.environ.pop(_k, None)
os.environ["MAIL_USER"] = "office@example.com"
os.environ["MAIL_PASSWORD"] = "not-a-real-password"

import httpx  # noqa: E402
from pypdf import PdfReader  # noqa: E402

from app import db, dispatch, driverapp, mailer, money, newload, owndocs  # noqa: E402

_text = httpx.Response.text
httpx.Response.text = property(lambda self: _html.unescape(_text.fget(self)))
FAILS = []
MAILS = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


def text_of(pdf: bytes) -> str:
    return " ".join((p.extract_text() or "") for p in PdfReader(io.BytesIO(pdf)).pages)


mailer.send = lambda to, subject, body, attachments=None, **k: (MAILS.append((to, subject, attachments)) or ("<id>", ""))
db.init_schema()
T = money.today()
D1, D2, D3 = T + timedelta(days=3), T + timedelta(days=4), T + timedelta(days=5)
with db.conn() as c:
    c.execute("TRUNCATE bols, stops, loads, files, drivers, driver_messages RESTART IDENTITY CASCADE")
    c.execute("INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
    c.execute("DELETE FROM settings WHERE key LIKE 'company_%%'")
    drv = c.execute("""INSERT INTO drivers (name, folder_id, phone, email, send_via, active)
                       VALUES ('Bob Sample', 'f-b', '(555) 010-2030', 'bob@example.com', 'email', TRUE) RETURNING id""").fetchone()["id"]

from fastapi.testclient import TestClient  # noqa: E402
from app.web import app  # noqa: E402
from tests._auth import login as _login  # noqa: E402
cl = TestClient(app, headers={"Origin": "http://testserver"})
_login(cl)

# ---------------------------------------------------------------- Settings → Company
h = cl.get("/settings").text
check('name="company_mc"' in h and 'name="company_dot"' in h and 'name="company_terms"' in h and 'name="company_factor_remit"' in h
      and 'name="company_rc_terms"' in h and "No re-brokering" in h and 'name="company_bol_text"' in h,
      "Settings → Company: MC, USDOT, payment terms, remit to, RC terms (the draft filled in), BOL wording")
cl.post("/settings/company", data={"company_name": "MADE UP TRUCKING LLC", "company_address": "1 Test Way\nAurora, CO 80010",
                                   "company_phone": "(555) 010-0000", "company_email": "dispatch@example.com",
                                   "company_mc": "MC 000001", "company_dot": "USDOT 0000001", "company_terms": "Net 30",
                                   "company_factor_remit": "Made Up Factoring Co\nPO Box 1, Testville, GA 30000",
                                   "company_factor_notice": "This invoice has been assigned to Made Up Factoring Co.",
                                   "company_rc_terms": "1. Test terms only.\n2. Second made-up term.",
                                   "company_bol_text": "Made-up BOL wording."})
co = money.company()
check(co["mc"] == "MC 000001" and co["terms"] == "Net 30" and co["rc_terms"].startswith("1. Test terms only.") and "\n" in co["factor_remit"],
      "…saved (long texts keep their lines)")
check(co["name"] == "MADE UP TRUCKING LLC", "…the company name is still saved with the rest")

# ---------------------------------------------------------------- New load: our own load
h = cl.get("/loads/new").text
check('name="own_load"' in h and "Our own load - we are the broker" in h and 'name="cust_name"' in h and 'name="stop_po_0"' in h
      and 'name="commodity"' in h, "New load: 'Our own load - we are the broker' with its fields")
base = {"driver_id": str(drv), "truck_id": "", "trailer_id": "", "bill": "OWN-1042", "ref": "", "broker": "", "rate": "1900",
        "weight": "38500", "note": "", "action": "create", "own_load": "1",
        "cust_name": "Made Up Foods Inc", "cust_addr": "100 Sample Way, Testville, TX 75001", "cust_phone": "(555) 010-9000",
        "commodity": "Packaged dry groceries", "pieces": "22 pallets", "equipment": "53' dry van", "temp_req": "",
        "doc_note": "Check in at the guard shack.",
        "stop_kind_0": "pickup", "stop_name_0": "Made Up Foods DC", "stop_addr_0": "1200 Industrial Dr, Testville, TX 75001",
        "stop_date_0": D1.isoformat(), "stop_from_0": "08:00", "stop_to_0": "12:00", "stop_po_0": "PO 778812", "stop_phone_0": "(555) 010-1111",
        "stop_kind_1": "drop", "stop_name_1": "Sample Grocers #14", "stop_addr_1": "45 Market St, Mockburg, KS 66101",
        "stop_date_1": D2.isoformat(), "stop_from_1": "07:00", "stop_to_1": "", "stop_po_1": "PO 778812", "stop_phone_1": "",
        "stop_kind_2": "drop", "stop_name_2": "Sample Grocers #20", "stop_addr_2": "9 Elm Rd, Testburg, MO 64101",
        "stop_date_2": D3.isoformat(), "stop_from_2": "", "stop_to_2": "", "stop_po_2": "PO 778813", "stop_phone_2": ""}
r = cl.post("/loads/new", data={**base, "cust_name": ""})
check(r.status_code == 400 and "type the customer" in r.text, "our own load without a customer: says so")
r = cl.post("/loads/new", data=base)
m = re.search(r"/loads/(\d+)$", str(r.url))
L = int(m.group(1)) if m else 0
with db.conn() as c:
    ld = c.execute("SELECT * FROM loads WHERE id = %s", (L,)).fetchone()
    st = c.execute("SELECT * FROM stops WHERE load_id = %s ORDER BY seq", (L,)).fetchall()
check(ld and ld["own_load"] and ld["cust_name"] == "Made Up Foods Inc" and ld["commodity"] == "Packaged dry groceries"
      and ld["pieces"] == "22 pallets" and ld["doc_note"] == "Check in at the guard shack.", "created: our own load with its fields")
check(ld and ld["broker_name"] == "MADE UP TRUCKING LLC", "…broker = our company (we are the broker)")
check(len(st) == 3 and st[0]["po_ref"] == "PO 778812" and st[0]["phone"] == "(555) 010-1111" and st[2]["po_ref"] == "PO 778813",
      "…each stop keeps its PO / phone")

h = r.text
drops = owndocs.drops(L)
check(f'href="/loads/{L}/own/rc.pdf"' in h and f'href="/loads/{L}/own/invoice.pdf"' in h
      and all(re.search(rf'/own/bol\.pdf\?stop={d["id"]}"[^>]*>📄 BOL {d["label"]}<', h) for d in drops) and len(drops) == 2,
      "load page: 📄 RC · 📄 BOL D1 · 📄 BOL D2 · 📄 Invoice")
check('name="attach_bol" checked' in h and "Attach our rate confirmation" in h, "…Send to driver: our RC + 'Attach the BOLs to print'")

# ---------------------------------------------------------------- the documents
rc = cl.get(f"/loads/{L}/own/rc.pdf")
t = text_of(rc.content)
check(rc.status_code == 200 and rc.headers["content-type"] == "application/pdf" and "RATE CONFIRMATION" in t and "OWN-1042" in t,
      "RC: a PDF, Rate Confirmation, load #")
check("MADE UP TRUCKING LLC" in t and "MC 000001" in t and "USDOT 0000001" in t and "Bob Sample" in t and "(555) 010-2030" in t,
      "…broker / carrier = our company with MC and USDOT, the driver and his phone")
check("Made Up Foods Inc" in t and "Made Up Foods DC" in t and "Sample Grocers #14" in t and "Sample Grocers #20" in t
      and "PO 778812" in t and "08:00" in t and "12:00" in t, "…customer, every stop with times and PO")
check("Packaged dry groceries" in t and "38,500 lbs" in t and "22 pallets" in t and "1,900.00" in t, "…commodity, weight, pieces, total")
check("Test terms only." in t and "Second made-up term." in t and "Check in at the guard shack." in t, "…the terms from Settings, the instructions")

b1 = cl.get(f"/loads/{L}/own/bol.pdf?stop={drops[0]['id']}")
t1 = text_of(b1.content)
b2 = text_of(cl.get(f"/loads/{L}/own/bol.pdf?stop={drops[1]['id']}").content)
check(b1.status_code == 200 and "BILL OF LADING" in t1 and "OWN-1042-D1" in t1 and "OWN-1042-D2" in b2, "BOL: one per drop (OWN-1042-D1, -D2)")
check("Made Up Foods DC" in t1 and "Sample Grocers #14" in t1 and "Sample Grocers #20" not in t1 and "Sample Grocers #20" in b2,
      "…ship from = the pickup, ship to = that drop")
check("Made-up BOL wording." in t1 and "SHIPPER" in t1 and "CONSIGNEE" in t1 and "Seal" in t1.title() and "22 pallets" in t1,
      "…the wording from Settings, signatures, seal #, pieces")
check(cl.get(f"/loads/{L}/own/bol.pdf?stop={st[0]['id']}").status_code == 404, "…a BOL only for a drop")

inv = text_of(cl.get(f"/loads/{L}/own/invoice.pdf").content)
check("INVOICE" in inv and "OWN-1042" in inv and "Made Up Foods Inc" in inv and "Net 30" in inv and "1,900.00" in inv,
      "Invoice: number, bill to the customer, terms, total")
check("1 Test Way" in inv and "Made Up Factoring" not in inv, "…not factored: remit to our address")
with db.conn() as c:
    c.execute("UPDATE loads SET factored_at = now() WHERE id = %s", (L,))
inv = text_of(cl.get(f"/loads/{L}/own/invoice.pdf").content)
check("Made Up Factoring Co" in inv and "has been assigned to Made Up Factoring Co" in inv, "…factored: remit to the factoring company + the notice")
with db.conn() as c:
    c.execute("UPDATE loads SET factored_at = NULL WHERE id = %s", (L,))

# ---------------------------------------------------------------- our RC is the load's rate con
mine = newload.ratecon(L)
check(mine and mine[1] == "OWN-1042 rate con.pdf" and "RATE CONFIRMATION" in text_of(mine[0]), "the load's rate con = our RC")
MAILS.clear()
res = dispatch.send_load(L, ["email"], True, attach_bol=True)
att = MAILS and MAILS[-1][2] or []
names = [a[1] for a in att]
check(res and res[0][0] and "OWN-1042 rate con.pdf" in names and "OWN-1042-D1 BOL.pdf" in names and "OWN-1042-D2 BOL.pdf" in names,
      f"Send to driver: our RC + a BOL per drop to print ({names})")
MAILS.clear()
dispatch.send_load(L, ["email"], True)
check([a[1] for a in (MAILS[-1][2] or [])] == ["OWN-1042 rate con.pdf"], "…without the box: just the RC")
data, problems = money.bol_zip([L])
zn = zipfile.ZipFile(io.BytesIO(data)).namelist()
check(any(n.endswith("OWN-1042 rate con.pdf") for n in zn) and any(n.endswith("OWN-1042 invoice.pdf") for n in zn)
      and not any("no rate con" in p for p in problems), f"factoring zip: our RC + the invoice ({zn})")

# ---------------------------------------------------------------- edit
h = cl.get(f"/loads/{L}/edit").text
check('name="own_load" value="1" checked' in h and 'value="Made Up Foods Inc"' in h and 'name="stop_po_0" value="PO 778812"' in h,
      "Edit load: our own load's fields")
r = cl.post(f"/loads/{L}/edit", data={"own_form": "1", "own_load": "1", "bill_number": "OWN-1042", "broker_name": "MADE UP TRUCKING LLC",
                                       "weight_lbs": "38500", "rate_usd": "2000", "driver_id": str(drv), "truck_id": "", "trailer_id": "",
                                       "cust_name": "Made Up Foods Inc", "cust_addr": "", "cust_phone": "", "commodity": "Frozen peas",
                                       "pieces": "20 pallets", "equipment": "53' reefer", "temp_req": "0 °F continuous", "doc_note": "",
                                       "stop_kind_0": "pickup", "stop_name_0": "Made Up Foods DC", "stop_address_0": "1200 Industrial Dr, Testville, TX 75001",
                                       "stop_date_0": D1.isoformat(), "stop_text_0": "", "stop_po_0": "PO 9", "stop_phone_0": "",
                                       "stop_kind_1": "drop", "stop_name_1": "Sample Grocers #14", "stop_address_1": "45 Market St, Mockburg, KS 66101",
                                       "stop_date_1": D2.isoformat(), "stop_text_1": "", "stop_po_1": "", "stop_phone_1": "", "next": f"/loads/{L}"})
t = " ".join(text_of(cl.get(f"/loads/{L}/own/rc.pdf").content).split())
check("Frozen peas" in t and "0 °F continuous" in t and "2,000.00" in t and "PO 9" in t and len(owndocs.drops(L)) == 1,
      "edited: the RC follows the load right away")

# ---------------------------------------------------------------- a normal load: nothing changes
r = cl.post("/loads/new", data={**base, "bill": "BRK-77", "own_load": "", "cust_name": ""})
m = re.search(r"/loads/(\d+)$", str(r.url))
L2 = int(m.group(1)) if m else 0
with db.conn() as c:
    ld2 = c.execute("SELECT own_load, cust_name, broker_name FROM loads WHERE id = %s", (L2,)).fetchone()
check(ld2 and not ld2["own_load"] and ld2["cust_name"] is None and ld2["broker_name"] is None, "a broker's load (box not ticked): no customer, no broker filled in")
check("/own/rc.pdf" not in r.text and cl.get(f"/loads/{L2}/own/rc.pdf").status_code == 404 and newload.ratecon(L2) is None,
      "…no RC / BOL / Invoice buttons, no own documents")

V = driverapp.VERSION
check(tuple(map(int, V.split("."))) >= (5, 3, 22) and f"?v={V}" in open("app/templates/base.html").read()
      and f"ft-static-{V}" in open("app/static/sw.js").read(), "version 5.3.22 or later")

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
