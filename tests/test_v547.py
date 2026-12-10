"""
v5.4.7 tests (owner, 12/01): "12:00 PM, 2:00 PM are not printed on the rate con" when they are - the PDF's text had the
time glued to the date ("12/01/20261200"; the page shows a space).
- The printed-times check splits a time off a date; a year (2026) is no longer a time (20:26).
- A time that really isn't printed still gets the warning.
- Once: loads of the last 30 days with that warning get their printed times read again from the rate con (a FAKE Drive).
All data made up.

    DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/t_v547 python -m tests.test_v547
"""
import io
import os
import sys
import tempfile
from datetime import timedelta

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["RC_DIR"] = tempfile.mkdtemp(prefix="rc547-")
for _k in ("GEMINI_API_KEY", "MAPS_PROVIDER", "SMS_URL", "TEST_MODE", "BOL_WATCH_FOLDER_ID", "TELEGRAM_BOT_TOKEN", "MAIL_USER"):
    os.environ.pop(_k, None)

from psycopg.types.json import Jsonb  # noqa: E402
from reportlab.pdfgen import canvas  # noqa: E402

from app import apptimes, db, driverapp, money  # noqa: E402

FAILS = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


FILL = "Carrier agrees to the terms of this made-up confirmation. Payment within 30 days of a signed proof of delivery."


def glued_pdf(rows: list[tuple[str, str]]) -> bytes:
    """Made-up rate con whose text layer has each time stuck to its date (drawn 1 pt apart - a tight table cell)."""
    buf = io.BytesIO()
    cv = canvas.Canvas(buf)
    y = 740
    for d, t in rows:
        tx = cv.beginText(50, y)
        tx.textOut(d)
        tx.setXPos(cv.stringWidth(d) + 1)
        tx.textOut(t)
        cv.drawText(tx)
        y -= 18
    for _ in range(3):
        cv.drawString(50, y, FILL)
        y -= 18
    cv.save()
    return buf.getvalue()


PDF = glued_pdf([("Pick up: 12/01/2026", "1200"), ("Pick up end: 12/02/2026", "1400"),
                 ("Deliver: 12/03/2026", "0700"), ("Deliver end: 12/04/2026", "1300")])

# ---------------------------------------------------------------- the reading
from pypdf import PdfReader  # noqa: E402
txt = PdfReader(io.BytesIO(PDF)).pages[0].extract_text()
check("12/01/20261200" in txt, "set up: the made-up PDF's text has the time glued to the date, like the owner's rate con")
check(apptimes.pdf_times(PDF) == ["07:00", "12:00", "13:00", "14:00"], f"glued times are found, no year as a time ({apptimes.pdf_times(PDF)})")
pad = FILL * 2 + " "
check(apptimes.text_times(pad + "12/01/261200") == ["12:00"], "short year with a glued time")
check(apptimes.text_times(pad + "12-01-20260700") == ["07:00"], "dashes with a glued time")
check(apptimes.text_times(pad + "Date 12/01/2026 Time 1200 - 1400") == ["12:00", "14:00"], "spaced as before: still found")
check(apptimes.text_times(pad + "2026-12-01 09:30") == ["09:30"], "2026-12-01: the year isn't a time")
check(apptimes.text_times(pad + "Ref 12345678 Shipment 900001") == [], "long numbers aren't times")

# ---------------------------------------------------------------- loads: real-missing stays, glued ones clear
db.init_schema()
T = money.today()
with db.conn() as c:
    c.execute("TRUNCATE loads, files, drivers RESTART IDENTITY CASCADE")
    c.execute("DELETE FROM settings WHERE key = 'fix:printed547'")
    c.execute("INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
    drv = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Amy Testdriver', 'f-a') RETURNING id").fetchone()["id"]

OLD_READING = ["20:26"]          # what 5.4.6 found in the glued PDF: only the year


def mk(bill, days_ago, file_id, printed, drop_time="07:00"):
    p = T - timedelta(days=days_ago)
    with db.conn() as c:
        lid = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, broker_name)
                           VALUES (%s, %s, %s, %s, 2000, 'Sample Brokerage') RETURNING id""",
                        (drv, bill, p, p + timedelta(days=2))).fetchone()["id"]
        c.execute("""INSERT INTO stops (load_id, seq, kind, city, state, stop_date, appt_time, appt_end, appt_end_date, date_text)
                     VALUES (%s, 1, 'pickup', 'TESTVILLE', 'WI', %s, '12:00', '14:00', %s, %s)""",
                  (lid, p, p + timedelta(days=1), f"{p:%m/%d/%Y} 1200 | {p + timedelta(days=1):%m/%d/%Y} 1400"))
        c.execute("""INSERT INTO stops (load_id, seq, kind, city, state, stop_date, appt_time, appt_end, appt_end_date, date_text)
                     VALUES (%s, 2, 'drop', 'MOCKBURG', 'TX', %s, %s, '13:00', %s, %s)""",
                  (lid, p + timedelta(days=2), drop_time, p + timedelta(days=3),
                   f"{p + timedelta(days=2):%m/%d/%Y} {drop_time.replace(':', '')} | {p + timedelta(days=3):%m/%d/%Y} 1300"))
        c.execute("""INSERT INTO files (drive_file_id, name, status, load_id, raw_result, driver_id)
                     VALUES (%s, 'made up.pdf', 'done', %s, %s, %s)""", (file_id, lid, Jsonb({"_printed": printed}), drv))
        apptimes.set_reasons(c, lid)
    return lid


def times_reasons(lid):
    with db.conn() as c:
        return [r for r in (c.execute("SELECT review_reasons FROM loads WHERE id = %s", (lid,)).fetchone()["review_reasons"] or [])
                if r.startswith(apptimes.PREFIX)]


GLUED = mk("GL-1", 3, "f-glued", OLD_READING)
MISSING = mk("MS-1", 3, "f-missing", OLD_READING, drop_time="09:00")      # the rate con prints 07:00; 9:00 was made up
OLD = mk("OL-1", 45, "f-old", OLD_READING)
check(times_reasons(GLUED) and "not printed" in times_reasons(GLUED)[0], "set up: a 5.4.6 load with the false warning")

DOWNLOADS = []


def fake_download(fid):
    DOWNLOADS.append(fid)
    if fid == "f-broken":
        raise RuntimeError("made-up Drive error")
    return PDF


with db.conn() as c:
    c.execute("""INSERT INTO files (drive_file_id, name, status, load_id, raw_result, driver_id)
                 VALUES ('f-broken', 'made up 2.pdf', 'done', %s, %s, %s)""", (MISSING, Jsonb({"_printed": OLD_READING}), drv))
n = apptimes.reread_printed(download=fake_download)
check(sorted(DOWNLOADS) == ["f-broken", "f-glued", "f-missing"], f"only recent loads with the warning are read again ({DOWNLOADS})")
check(n == 2, "a PDF Drive can't give doesn't stop the others")
check(not times_reasons(GLUED), "glued times: the warning is gone")
mr = times_reasons(MISSING)
check(len(mr) == 1 and "9:00 AM is not printed" in mr[0] and "12:00" not in mr[0],
      f"a time that really isn't printed keeps its warning (only that one) ({mr})")
check(times_reasons(OLD), "a load older than 30 days is left as it was")
with db.conn() as c:
    pr = c.execute("SELECT raw_result->'_printed' AS p FROM files WHERE drive_file_id = 'f-glued'").fetchone()["p"]
check(pr == ["07:00", "12:00", "13:00", "14:00"], "the new reading is saved on the file")

# the collector does it once
from app import collector  # noqa: E402
calls = []
apptimes_reread = apptimes.reread_printed
apptimes.reread_printed = lambda *a, **k: calls.append(1) or 0
collector._EXTRA.pop("reread547", None)
collector._EXTRA.update(push=10**12, otr=10**12, backup=10**12)      # the other jobs aren't due
collector._extras_tick()
collector._EXTRA.pop("reread547", None)                               # like a restart
collector._extras_tick()
apptimes.reread_printed = apptimes_reread
with db.conn() as c:
    done = c.execute("SELECT value FROM settings WHERE key = 'fix:printed547'").fetchone()
check(calls == [1] and done, "collector: read again once, never after a restart")

V = driverapp.VERSION
check(tuple(map(int, V.split("."))) >= (5, 4, 7) and f"?v={V}" in open("app/templates/base.html").read() and f"ft-static-{V}" in open("app/static/sw.js").read(), "version 5.4.7 or later")

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
