"""
v5.1.1 tests: Loads -> + New load. A load typed in by hand (driver, truck / trailer, bill #, ref, broker, rate, weight,
stops with appointment windows, note), an optional rate con PDF kept on the server (not in Drive), "Fill in from the
PDF", copies refused, Create & send (the PDF goes along), the rate con on the load page / Edit load / driver app,
merges keep it. All data is made up.

    DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/t_v511 python -m tests.test_v511
"""
import os
import re
import sys
import tempfile
import time
from datetime import time as dtime, timedelta
from pathlib import Path

RC = tempfile.mkdtemp(prefix="ft-rc-")
os.environ["RC_DIR"] = RC
os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ.setdefault("ADMIN_USER", "admin")
for _k in ("TEST_MODE", "GEMINI_API_KEY", "MAPS_PROVIDER", "TELEGRAM_BOT_TOKEN"):
    os.environ.pop(_k, None)
os.environ["MAIL_USER"] = "office@example.com"
os.environ["MAIL_PASSWORD"] = "not-a-real-password"

import html as _html  # noqa: E402
import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import auth, config, db, driverapp, extract, loadstore, mailer, money, newload  # noqa: E402
from tests import _auth  # noqa: E402

_text = httpx.Response.text
httpx.Response.text = property(lambda self: _html.unescape(_text.fget(self)))
from app.web import app  # noqa: E402

FAILS = []
MAILS = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


mailer.send = lambda to, subject, body, attachments=None, **k: (MAILS.append((to, subject, attachments)) or ("<id>", ""))
PDF = b"%PDF-1.4\n% made-up rate con for tests\n%%EOF\n"
T = money.today()
D1, D2 = T + timedelta(days=3), T + timedelta(days=4)


def form(**over):
    f = {"driver_id": "", "truck_id": "", "trailer_id": "", "bill": "NL-1001", "ref": "PO-77", "broker": "Made Up Logistics",
         "rate": "2,350.00", "weight": "38000", "note": "Call 30 min before",
         "stop_kind_0": "pickup", "stop_name_0": "Shipper Inc", "stop_addr_0": "1 Test St, Denver, CO 80216",
         "stop_date_0": D1.isoformat(), "stop_from_0": "08:00", "stop_to_0": "11:00",
         "stop_kind_1": "drop", "stop_name_1": "Receiver LLC", "stop_addr_1": "2 Sample Ave, Dallas, TX 75201",
         "stop_date_1": D2.isoformat(), "stop_from_1": "14:00", "stop_to_1": "", "action": "create"}
    f.update(over)
    return {k: v for k, v in f.items() if v is not None}


def post(cl, data, pdf=None, name="RC 1001.pdf"):
    files = {"pdf": (name, pdf, "application/pdf")} if pdf is not None else None
    return cl.post("/loads/new", data=data, files=files)


def load_id_from(r):
    m = re.search(r"/loads/(\d+)$", str(r.url))
    return int(m.group(1)) if m else None


# ====================================================================== made-up data
db.init_schema()
with db.conn() as c:
    c.execute("TRUNCATE login_events, user_passkeys, user_trusted_devices, user_recovery_codes, users, role_permissions, roles "
              "RESTART IDENTITY CASCADE")
    c.execute("TRUNCATE loads, drivers, trucks, trailers, files RESTART IDENTITY CASCADE")
    c.execute("""INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""")
auth._READY["done"] = False      # noqa: SLF001
auth._IP_TRIES.clear()           # noqa: SLF001
auth.forget_roles()
with db.conn() as c:
    sam = c.execute("INSERT INTO drivers (name, folder_id, email, send_via) VALUES ('Sam Testdriver', 'f-s', 'sam@example.com', 'email') RETURNING id").fetchone()["id"]
    kim = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Kim Otherdriver', 'f-k') RETURNING id").fetchone()["id"]
    tr = c.execute("INSERT INTO trucks (unit_number) VALUES ('T-901') RETURNING id").fetchone()["id"]
    tl = c.execute("INSERT INTO trailers (trailer_number) VALUES ('TR-77') RETURNING id").fetchone()["id"]

with TestClient(app, headers={"Origin": "http://testserver"}) as cl:
    _auth.login(cl)

    # ------------------------------------------------------------------ the button and the form
    r = cl.get("/loads")
    check('href="/loads/new"' in r.text and "/files#upload" not in r.text, "Loads: ＋ New load opens the New load form")
    r = cl.get("/loads/new")
    check(r.status_code == 200 and 'name="bill"' in r.text and 'name="pdf"' in r.text and "＋ Add a stop" in r.text
          and 'name="stop_kind_0"' in r.text and 'name="stop_kind_1"' in r.text, "New load form: fields, PDF, 2 stops, Add a stop")
    check("Fill in from the PDF" not in r.text, "no Fill in button while the PDF reader isn't set up")
    check(auth.area_for("/loads/new") == "loads" and auth.area_for("/loads/5/ratecon") == "loads", "new routes are in the Loads area")
    check(f'value="{sam}"' in cl.get(f"/loads/new?driver={sam}").text, "?driver= picks the driver")

    # ------------------------------------------------------------------ what's required
    r = post(cl, {"action": "create", "bill": "", "rate": "", "stop_kind_0": "pickup"})
    check(r.status_code == 400 and all(x in r.text for x in ("freight bill #", "Type the rate", "Add a pickup", "Add a drop")),
          "empty form: bill #, rate, a pickup and a drop are asked for")
    r = post(cl, form(stop_date_1=""))
    check(r.status_code == 400 and "Stop 2: the date is missing" in r.text and 'value="Receiver LLC"' in r.text,
          "a stop without a date is refused and what was typed stays in the form")
    r = post(cl, form(stop_date_1=(D1 - timedelta(days=2)).isoformat()))
    check(r.status_code == 400 and "before the first pickup" in r.text, "a drop before the pickup is refused")
    r = post(cl, form(), pdf=b"not a pdf at all", name="x.pdf")
    check(r.status_code == 400 and "isn't a PDF" in r.text, "a file that isn't a PDF is refused")
    with db.conn() as c:
        n0 = c.execute("SELECT count(*) AS n FROM loads").fetchone()["n"]
    check(n0 == 0, "nothing was saved by the refused forms")

    # ------------------------------------------------------------------ create with a PDF
    r = post(cl, form(driver_id=str(sam), truck_id=str(tr), trailer_id=str(tl), stop_kind_130="drop",
                      stop_name_130="Second Drop Co", stop_addr_130="9 Made Up Rd, Fort Worth, TX 76102",
                      stop_date_130=D2.isoformat()), pdf=PDF)
    lid = load_id_from(r)
    check(r.status_code == 200 and lid and "Load NL-1001 created" in r.text, "Create load opens the new load")
    with db.conn() as c:
        L = c.execute("SELECT * FROM loads_ext WHERE id = %s", (lid,)).fetchone()
        S = c.execute("SELECT * FROM stops WHERE load_id = %s ORDER BY seq", (lid,)).fetchall()
    check(L["driver_id"] == sam and L["truck_id"] == tr and L["trailer_id"] == tl and L["bill_number"] == "NL-1001"
          and L["customer_ref"] == "PO-77" and L["broker_name"] == "Made Up Logistics" and float(L["rate_usd"]) == 2350
          and float(L["weight_lbs"]) == 38000 and L["driver_note"] == "Call 30 min before", "every field is saved")
    check(L["edited"] and L["created_by"] and L["assigned_by"] and not L["review_reasons"] and L["status"] == "booked",
          "marked typed in by hand (edited - a rate con read later won't change it), who made it, Booked")
    check([s["kind"] for s in S] == ["pickup", "drop", "drop"] and S[2]["location_name"] == "Second Drop Co",
          "stops in order, the added stop last")
    check(S[0]["city"] == "Denver" and S[0]["state"] == "CO" and S[0]["appt_time"] == dtime(8, 0) and S[0]["appt_end"] == dtime(11, 0)
          and S[0]["tz"] == "America/Denver", "pickup: city/state from the address, appointment 08:00-11:00, Denver time")
    check(S[1]["appt_time"] == dtime(14, 0) and S[1]["appt_end"] is None and S[1]["tz"] == "America/Chicago",
          "drop: one appointment time, Dallas time")
    check(L["pickup_date"] == D1 and L["drop_date"] == D2 and L["pickup_location"] == "Shipper Inc"
          and L["drop_location"] == "Second Drop Co", "pickup / drop of the load = first pickup / last drop")
    check(L["ratecon_file"] and L["ratecon_file"].startswith(RC) and Path(L["ratecon_file"]).read_bytes() == PDF
          and L["ratecon_name"] == "RC 1001.pdf", "the PDF is kept on the server under RC_DIR")
    check(not list((Path(RC) / "pending").glob("*.pdf")), "nothing left waiting in pending")
    p = cl.get(f"/loads/{lid}")
    check(f'href="/loads/{lid}/ratecon"' in p.text and "typed in by hand" in p.text and "kept in the app" in p.text,
          "load page: RC button, 'typed in by hand', the PDF row")
    r = cl.get(f"/loads/{lid}/ratecon")
    check(r.status_code == 200 and r.headers["content-type"] == "application/pdf" and r.content == PDF, "📄 RC opens the PDF")
    check(cl.get(f"/loads/{lid}/edit").status_code == 200 and "RC 1001.pdf" in cl.get(f"/loads/{lid}/edit").text,
          "Edit load shows the rate con kept in the app")

    # ------------------------------------------------------------------ copies
    r = post(cl, form(driver_id=str(sam)))
    check(r.status_code == 400 and "already in the app" in r.text and f'href="/loads/{lid}"' in r.text,
          "the same driver + bill # + pickup day again: refused, with a link to the load")
    r = post(cl, form(driver_id=str(kim)))
    k_id = load_id_from(r)
    check(bool(k_id) and k_id != lid, "the same bill # for another driver is another load")

    # ------------------------------------------------------------------ Fill in from the PDF
    os.environ["GEMINI_API_KEY"] = "made-up-key"
    seen = []
    extract.extract = lambda pdf, uploaded: (seen.append(pdf) or {
        "freight_bill_number": "RC-55", "broker_name": "Pdf Broker Inc", "customer_reference_number": "REF-9",
        "total_rate_usd": 1999.5, "weight_lbs": 41000,
        "stops": [{"kind": "pickup", "location_name": "Pdf Shipper", "address": "5 Pdf Way", "city": "Aurora", "state": "CO",
                   "date": D1.isoformat(), "date_text": f"{D1:%m/%d/%Y}", "time": "07:00-09:30", "timezone": ""},
                  {"kind": "delivery", "location_name": "Pdf Receiver", "address": "6 Pdf Blvd, Omaha, NE 68102",
                   "date": D2.isoformat(), "date_text": "", "time": "FCFS", "timezone": ""}]})
    r = cl.get("/loads/new")
    check("Fill in from the PDF" in r.text, "PDF reader set up: Fill in button shows")
    r = post(cl, {"action": "fill", "driver_id": str(sam), "note": "keep me", "stop_kind_0": "pickup", "stop_kind_1": "drop"}, pdf=PDF,
             name="Pdf RC.pdf")
    tok = re.search(r'name="pdf_token" value="([a-f0-9]{32})"', r.text)
    check(r.status_code == 200 and seen == [PDF] and "check every field" in r.text, "Fill in reads the attached PDF")
    check('value="RC-55"' in r.text and 'value="Pdf Broker Inc"' in r.text and 'value="REF-9"' in r.text
          and 'value="1999.50"' in r.text and 'value="41000"' in r.text, "bill #, broker, ref, rate, weight filled in")
    check('value="Pdf Shipper"' in r.text and 'value="5 Pdf Way, Aurora, CO"' in r.text and 'value="07:00"' in r.text
          and 'value="09:30"' in r.text and 'value="Pdf Receiver"' in r.text, "stops filled in (address gets city/state, window)")
    check(f'value="{sam}"' in r.text and "keep me" in r.text, "the driver and note picked before stay")
    check(bool(tok) and "Pdf RC.pdf" in r.text, "the PDF stays attached (no need to pick it again)")
    data = {k: v for k, v in [("action", "create"), ("driver_id", str(sam)), ("bill", "RC-55"), ("rate", "1999.50"),
                              ("broker", "Pdf Broker Inc"), ("pdf_token", tok.group(1) if tok else ""), ("pdf_name", "Pdf RC.pdf"),
                              ("stop_kind_0", "pickup"), ("stop_name_0", "Pdf Shipper"), ("stop_addr_0", "5 Pdf Way, Aurora, CO"),
                              ("stop_date_0", D1.isoformat()), ("stop_from_0", "07:00"), ("stop_to_0", "09:30"),
                              ("stop_kind_1", "drop"), ("stop_name_1", "Pdf Receiver"), ("stop_addr_1", "6 Pdf Blvd, Omaha, NE 68102"),
                              ("stop_date_1", D2.isoformat())]}
    r = cl.post("/loads/new", data=data)
    p_id = load_id_from(r)
    check(bool(p_id) and newload.ratecon(p_id) == (PDF, "Pdf RC.pdf"), "Create after Fill in keeps the attached PDF")
    check(not list((Path(RC) / "pending").glob("*")), "the waiting copy is cleaned up")
    r = cl.post("/loads/new", data=dict(data, bill="RC-56", pdf_token="0" * 32))
    check(r.status_code == 400 and "expired" in r.text, "a PDF that's no longer waiting: attach it again")
    r = cl.post("/loads/new", data=dict(data, bill="RC-57", pdf_token="../../etc/passwd"))
    check(r.status_code == 400 and not load_id_from(r) and "expired" in r.text, "a made-up token is refused (no file read)")
    extract.extract = lambda pdf, uploaded: (_ for _ in ()).throw(extract.ExtractError("API 500: busy"))
    r = post(cl, {"action": "fill", "stop_kind_0": "pickup"}, pdf=PDF)
    check(r.status_code == 400 and "couldn't be read" in r.text and "API 500" in r.text, "reader fails: says so, type it in")
    old = newload._pending_dir() / "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.pdf"    # noqa: SLF001
    old.write_bytes(PDF)
    os.utime(old, (time.time() - 2 * 86400, time.time() - 2 * 86400))
    newload.keep_pending(PDF, "x.pdf")
    check(not old.exists(), "waiting PDFs older than a day are cleaned up")
    os.environ.pop("GEMINI_API_KEY", None)

    # ------------------------------------------------------------------ Create & send: the PDF goes along
    MAILS.clear()
    r = post(cl, form(driver_id=str(sam), bill="NL-SEND", action="send"), pdf=PDF, name="Send RC.pdf")
    s_id = load_id_from(r)
    att = MAILS[-1][2] if MAILS else None
    check(bool(s_id) and MAILS and MAILS[-1][0] == "sam@example.com" and att and att[0][1] == "Send RC.pdf" and att[0][0] == PDF,
          "Create & send: emailed to the driver with the rate con attached")
    with db.conn() as c:
        sent = c.execute("SELECT count(*) AS n FROM driver_messages WHERE load_id = %s AND kind = 'load' AND ok", (s_id,)).fetchone()["n"]
    check(sent == 1, "recorded as sent (the driver app shows loads once sent)")
    MAILS.clear()
    r = post(cl, form(bill="NL-NODRV", action="send"))
    check(load_id_from(r) and not MAILS and "pick a driver first" in r.text, "Create & send without a driver: created, not sent")

    # ------------------------------------------------------------------ driver app: his Rate con button opens it
    r = cl.get(f"/d/today?driver={sam}")
    check(f"/d/loads/{s_id}/rc" in r.text or f"/d/loads/{lid}/rc" in r.text, "driver app: Rate con button for a typed-in load")
    r = cl.get(f"/d/loads/{s_id}/rc?driver={sam}")
    check(r.headers["content-type"] == "application/pdf" and r.content == PDF, "driver app: Rate con opens the PDF kept in the app")
    check("2,350" not in cl.get(f"/d/loads/{s_id}?driver={sam}").text, "driver app still shows no money")

    # ------------------------------------------------------------------ attach / replace on an existing load
    nid = load_id_from(post(cl, form(bill="NL-LATER")))
    check(newload.ratecon(nid) is None, "a load made without a PDF has none")
    r = cl.post(f"/loads/{nid}/ratecon", files={"pdf": ("Later.pdf", PDF, "application/pdf")})
    check(newload.ratecon(nid) == (PDF, "Later.pdf"), "Edit load: attach a rate con later")
    r = cl.post(f"/loads/{nid}/ratecon", files={"pdf": ("Fixed.pdf", PDF + b"2", "application/pdf")})
    check(newload.ratecon(nid) == (PDF + b"2", "Fixed.pdf"), "attaching again replaces it")
    r = cl.post(f"/loads/{nid}/ratecon", files={"pdf": ("bad.pdf", b"nope", "application/pdf")})
    check("isn't a PDF" in r.text and newload.ratecon(nid)[1] == "Fixed.pdf", "a non-PDF doesn't replace it")
    with db.conn() as c:
        c.execute("UPDATE loads SET ratecon_file = '/etc/hostname' WHERE id = %s", (nid,))
    check(newload.ratecon(nid) is None and cl.get(f"/loads/{nid}/ratecon").status_code == 404,
          "only files inside RC_DIR are ever opened")

    # ------------------------------------------------------------------ assigning onto the same load keeps the PDF
    u_id = load_id_from(post(cl, form(bill="NL-MRG"), pdf=PDF, name="Merge RC.pdf"))
    with db.conn() as c:
        o_id = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd)
                            VALUES (%s, 'NL-MRG', %s, %s, 100) RETURNING id""", (kim, D1, D2)).fetchone()["id"]
    tgt = loadstore.assign_load(u_id, kim)
    check(tgt == o_id and newload.ratecon(o_id) == (PDF, "Merge RC.pdf"), "assigning to a driver who has the load: merged, PDF kept")

    # ------------------------------------------------------------------ a role that can only look
    with db.conn() as c:
        rid = c.execute("SELECT id FROM roles WHERE key = 'dispatcher'").fetchone()["id"]
    auth.set_permissions(rid, {"loads": "view"}, None)
    uid, _ = auth.create_user("Vic Viewer", "vic@example.com", rid, None)
    with db.conn() as c:
        c.execute("UPDATE users SET password_hash = %s, totp_secret = %s, must_change_password = FALSE WHERE id = %s",
                  (auth.hash_password("vic long password 1"), auth.seal(_auth.SECRET), uid))
    vc = TestClient(app, headers={"Origin": "http://testserver"})
    _auth.login(vc, "vic@example.com", "vic long password 1")
    with db.conn() as c:
        before = c.execute("SELECT count(*) AS n FROM loads").fetchone()["n"]
    r = vc.post("/loads/new", data=form(bill="NL-VIEW"))
    with db.conn() as c:
        after = c.execute("SELECT count(*) AS n FROM loads").fetchone()["n"]
    check(before == after and "don't have access" in r.text, "view-only Loads: can't create a load")
    check('href="/loads/new"' not in vc.get("/loads").text, "view-only Loads: no ＋ New load button")

    # ------------------------------------------------------------------ version
    base = open("app/templates/base.html").read()
    V = driverapp.VERSION     # later versions keep this test
    check(f"?v={V}" in base and f"ft-static-{V}'" in open("app/static/sw.js").read(),
          "version bumped (5.1.1 or later)")

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
