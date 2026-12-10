"""
v5.3.24 tests (owner, 11/24): a rate con's delivery printed "18:30" was saved as 9 AM - the reader copied a time that
isn't on the PDF, and the checks didn't see it (9 AM the next day was possible). Now every time the reader copies for a
stop must be in the PDF's own text; one that isn't = a time problem: the second look reads the stops again, and if it
stays the load gets "Check times: … is not printed on the rate con" in Needs review. Scans (no text) are checked as before.
Made-up rate cons only (built here with reportlab).

    DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/t_v5324 python -m tests.test_v5324
"""
import io
import os
import sys
import tempfile
from datetime import date

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols5324-")
for _k in ("MAPS_PROVIDER", "SMS_URL", "TEST_MODE", "BOL_WATCH_FOLDER_ID", "TELEGRAM_BOT_TOKEN", "MAIL_USER"):
    os.environ.pop(_k, None)
os.environ["GEMINI_API_KEY"] = "not-a-real-key"
os.environ["GEMINI_CHECK_MODEL"] = "check-model"

from reportlab.lib.pagesizes import letter  # noqa: E402
from reportlab.pdfgen import canvas  # noqa: E402

from app import apptimes, config, db, driverapp, extract, loadstore  # noqa: E402

FAILS = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


def made_up_pdf(pages: list[list[str]]) -> bytes:
    """A text PDF with made-up lines (one list of lines per page)."""
    buf = io.BytesIO()
    cv = canvas.Canvas(buf, pagesize=letter)
    for lines in pages:
        y = 740
        for ln in lines:
            cv.drawString(50, y, ln)
            y -= 16
        cv.showPage()
    cv.save()
    return buf.getvalue()


FILL = ["Carrier agrees to the terms of this made-up confirmation. Payment within 30 days of a signed proof of delivery."] * 3
PDF = made_up_pdf([
    ["SAMPLE BROKERAGE LLC - Load Confirmation   Shipment ID: 900001", "Stop #: 1  Stop type: Pickup",
     "Made Up Foods DC, 1200 Industrial Dr, Testville, IA 50001", "Scheduling Type: APPOINTMENT   Date: 11/23/2026 17:00",
     "Location Notes: Loading after 5PM call the office"] + FILL,
    ["Stop #: 2  Stop type: Receiver", "Sample Grocers DC, 45 Market St, Mockburg, CO 80001",
     "Scheduling Type: APPOINTMENT   Date: 11/24/2026 18:30"] + FILL,
])
SCAN = made_up_pdf([[], []])              # no text in it - like a scanned rate con

# ---------------------------------------------------------------- what's printed
pr = apptimes.pdf_times(PDF)
check(pr is not None and "17:00" in pr and "18:30" in pr and "09:00" not in pr, f"the PDF's own text: its times ({pr})")
check(apptimes.pdf_times(SCAN) is None and apptimes.pdf_times(b"not a pdf") is None, "a scan / a broken file: nothing to compare")
check(set(apptimes.text_times("Pickup 0800 hrs, window 8:00 AM - 4 pm, noon. " + "x" * 300) or []) >= {"08:00", "16:00", "12:00"},
      "times written any way: 0800 hrs, 8:00 AM, 4 pm, noon")
check("17:00" in (apptimes.text_times("Date: 11/23/2026 1 7:00 " + "x" * 300) or []), "a PDF that spaces its letters (1 7:00)")
check(apptimes.text_times("short") is None, "almost no text = a scan")


def stops(t2_text, t2):
    return {"miles": 700, "stops": [
        {"kind": "pickup", "location_name": "Made Up Foods DC", "city": "Testville", "state": "IA",
         "date_text": "11/23/2026 17:00", "date": "2026-11-23", "time": "17:00", "appt_type": "appointment"},
        {"kind": "drop", "location_name": "Sample Grocers DC", "city": "Mockburg", "state": "CO",
         "date_text": t2_text, "date": "2026-11-24", "time": t2, "appt_type": "appointment"}],
        "bill_number": "900001", "total_rate_usd": 2000, "weight_lbs": 40000, "broker_name": "SAMPLE BROKERAGE LLC"}


NOV = date(2026, 11, 23)
bad = {**stops("11/24/2026 9AM", "09:00"), "_printed": pr}
check(apptimes.result_issues(bad, NOV) == ["D1 Mockburg: 9:00 AM is not printed on the rate con"],
      "the owner's case: 9 AM copied, 18:30 printed → 'D1 …: 9:00 AM is not printed on the rate con'")
good = {**stops("11/24/2026 18:30", "18:30"), "_printed": pr}
check(apptimes.result_issues(good, NOV) == [], "the right time: no problem")
check(apptimes.result_issues(stops("11/24/2026 9AM", "09:00"), NOV) == [], "no printed list (a scan / read before 5.3.24): checked as before")
both = {**stops("11/24/2026 06:00-07:00", "06:00"), "_printed": pr}
check(any("6:00 AM, 7:00 AM are not printed" in x for x in apptimes.result_issues(both, NOV)), "a window: both ends named")
hidden = {**stops("11/24/2026", "09:00"), "_printed": pr}
check(apptimes.result_issues(hidden, NOV) == ["D1 Mockburg: 9:00 AM is not printed on the rate con"],
      "a time saved from the reader's time field (not in its copied text) is checked too")

# ---------------------------------------------------------------- reading: the second look fixes it
CALLS = []


def fake_ask(pdf, prompt, schema, model):
    CALLS.append((model, prompt))
    if model == config.GEMINI_MODEL:
        return stops("11/24/2026 9AM", "09:00")
    return {"stops": stops("11/24/2026 18:30", "18:30")["stops"]}


extract._ask = fake_ask
config.GEMINI_CHECK_MODEL = "check-model"
r = extract.extract_checked(PDF, NOV)
check(r["_printed"] == pr and r["stops"][1]["time"] == "18:30" and r["_times"]["used"]
      and r["_times"]["first"] == ["D1 Mockburg: 9:00 AM is not printed on the rate con"] and r["_times"]["after"] == [],
      "reading: the copied 9 AM isn't printed → the second look reads it again → 18:30 used")
check(len(CALLS) == 2 and "9:00 AM is not printed on the rate con" in CALLS[1][1] and "look at\nevery page" in CALLS[1][1],
      "…the second look is told what's wrong (and to look at every page)")

CALLS.clear()
extract._ask = lambda pdf, prompt, schema, model: (CALLS.append(model) or stops("11/24/2026 9AM", "09:00"))
r = extract.extract_checked(PDF, NOV)
check(r["stops"][1]["time"] == "09:00" and not r["_times"]["used"] and r["_times"]["after"], "the second look says 9 AM too: kept, the problem stays")
r_scan = extract.extract_checked(SCAN, NOV)
check("_printed" not in r_scan and not r_scan["_times"]["first"], "a scan: no printed list, no problem (as before)")

# ---------------------------------------------------------------- saved: Needs review "Check times"
db.init_schema()
with db.conn() as c:
    c.execute("TRUNCATE loads, files, drivers RESTART IDENTITY CASCADE")
    c.execute("INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
    drv = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Amy Testdriver', 'f-a') RETURNING id").fetchone()["id"]
lid, _ = loadstore.save_extracted(drv, r, NOV)
from psycopg.types.json import Jsonb  # noqa: E402
with db.conn() as c:
    c.execute("""INSERT INTO files (drive_file_id, name, status, load_id, raw_result, driver_id)
                 VALUES ('f-5324', 'made up.pdf', 'done', %s, %s, %s)""", (lid, Jsonb(r), drv))
loadstore.rebuild_from_files(lid)
with db.conn() as c:
    found = apptimes.set_reasons(c, lid)
    rr = c.execute("SELECT review_reasons FROM loads WHERE id = %s", (lid,)).fetchone()["review_reasons"]
check("Check times: D1 Mockburg: 9:00 AM is not printed on the rate con" in rr, f"saved load: in Needs review with 'Check times: …' ({rr})")
with db.conn() as c:
    c.execute("UPDATE stops SET appt_time = '18:30', date_text = '11/24/2026 18:30' WHERE load_id = %s AND kind = 'drop'", (lid,))
    apptimes.set_reasons(c, lid)
    rr = c.execute("SELECT review_reasons FROM loads WHERE id = %s", (lid,)).fetchone()["review_reasons"]
check(not any(x.startswith("Check times") for x in rr), "…fixed to 18:30: the warning goes away")
with db.conn() as c:
    c.execute("UPDATE stops SET appt_time = '09:00' WHERE load_id = %s AND kind = 'drop'", (lid,))
    apptimes.times_ok(c, lid)
    rr = c.execute("SELECT review_reasons FROM loads WHERE id = %s", (lid,)).fetchone()["review_reasons"]
check(not any(x.startswith("Check times") for x in rr), "…'✓ Times are right' still clears it (e.g. the broker changed it by phone)")
with db.conn() as c:
    c.execute("UPDATE files SET raw_result = raw_result - '_printed'")
    check(apptimes._printed_times(c, lid) is None, "a load read before 5.3.24 (no printed list): not checked")

V = driverapp.VERSION
check(tuple(map(int, V.split("."))) >= (5, 3, 24) and f"?v={V}" in open("app/templates/base.html").read()
      and f"ft-static-{V}" in open("app/static/sw.js").read(), "version 5.3.24 or later")

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
