"""
v5.3.3 tests: rate con dates and times - the app reads the printed date/time text itself (two stacked lines = a window,
overnight and multi-day windows), checks that a load's times add up, a second look with the stronger model when they
don't, the "Check times" box with ✓ Times are right / ✎ Fix the times, the backfill, the log. All rate con text is made up.

    DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/t_v533 python -m tests.test_v533
"""
import json
import os
import sys
import tempfile
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols533-")
os.environ["GEMINI_API_KEY"] = "fake"
for _k in ("MAPS_PROVIDER", "SMS_URL", "TEST_MODE", "BOL_WATCH_FOLDER_ID", "TELEGRAM_BOT_TOKEN", "MAIL_USER", "GEMINI_CHECK_MODEL"):
    os.environ.pop(_k, None)

import html as _html  # noqa: E402
import httpx  # noqa: E402

from app import apptimes, auth, collector, config, db, driverapp, drive, eld, extract, loadstore, timezones  # noqa: E402

_text = httpx.Response.text
httpx.Response.text = property(lambda self: _html.unescape(_text.fget(self)))
FAILS = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


NOV2 = date(2026, 11, 2)
P = apptimes.points
W = lambda t, near=NOV2, **k: apptimes.window({"date_text": t, **k}, near)  # noqa: E731

# ---------------------------------------------------------------- reading the printed text
w = W("11/02/2026 1600 | 11/03/2026 0700")
check((w["start_date"], w["start_time"], w["end_date"], w["end_time"], w["kind"])
      == (NOV2, time(16), date(2026, 11, 3), time(7), "window"), "two stacked lines = a window that ends the next morning")
w = W("11/02/2026 1600 11/03/2026 0700")
check(w["end_date"] == date(2026, 11, 3) and w["end_time"] == time(7), "…also with nothing between the lines")
w = W("11/02/2026 0800 11/02/2026 1200")
check((w["start_time"], w["end_date"], w["end_time"]) == (time(8), NOV2, time(12)), "same day twice = a window that day")
w = W("10/13/2026 FCFS 10:00:00-17:00:00")
check((w["start_time"], w["end_time"], w["kind"]) == (time(10), time(17), "fcfs"), "FCFS 10:00:00-17:00:00: an FCFS window")
w = W("11/05/2026 - 11/07/2026 FCFS")
check((w["start_date"], w["start_time"], w["end_date"], w["kind"]) == (date(2026, 11, 5), None, date(2026, 11, 7), "fcfs"),
      "FCFS over three days, no hours")
w = W("Nov 3 22:00-06:00")
check((w["start_date"], w["end_date"], w["end_time"]) == (date(2026, 11, 3), date(2026, 11, 4), time(6)),
      "22:00-06:00 on one date = overnight (ends the next day)")
check(W("6:00-9:00 PM 11/05/26")["start_time"] == time(18) and W("6:00-9:00 PM 11/05/26")["end_time"] == time(21),
      "6:00-9:00 PM: the start is PM too; a time before the date belongs to it")
check(W("12/31 2300 - 01/01 0500", near=date(2026, 12, 30))["end_date"] == date(2027, 1, 1), "no year: the nearest date (over New Year)")
check(P("Delivery: 11/04/2026 | 11/4/26 @ 11 AM")[0] == [(date(2026, 11, 4), time(11))],
      "the same date printed twice (once with the time) = one point")
check(W("Call to schedule 11/05")["kind"] == "call" and W("Call to schedule 11/05")["start_time"] is None, "Call to schedule: no time")
check(W("Appt: 11/06/2026 @ 1:30 PM CST")["start_time"] == time(13, 30), "Appt 1:30 PM CST")
check(W("2-Nov-2026 0800")["start_date"] == NOV2 and W("Nov 2nd, 2026 8 AM")["start_time"] == time(8), "month names")
w = apptimes.window({"date_text": "11/02/2026 1600 | 11/03/2026 0700", "stop_date": date(2026, 11, 1), "time_text": "15:00"})
check(w["start_date"] == NOV2 and w["start_time"] == time(16), "the printed date and time win over the reader's own")
w = apptimes.window({"date_text": None, "stop_date": NOV2, "time_text": "16:00", "end_date_m": "2026-11-03", "end_time_m": "07:00"})
check(w["end_date"] == date(2026, 11, 3) and w["end_time"] == time(7), "no printed text: the reader's end of the window is used")
w = apptimes.window({"date_text": "10/09/2026 1500", "time_text": None})
check(w["start_time"] == time(15) and w["end_time"] is None and w["kind"] == "appointment", "one time = an appointment")
s = apptimes.stored({"date_text": "11/02/2026 0800 11/02/2026 1200"})
check(s["appt_end"] == time(12) and s["appt_end_date"] is None, "same-day window: no end date saved (as before)")
s = apptimes.stored({"manual": True, "stop_date": NOV2, "appt_time": time(22), "appt_end": time(6)})
check(s["appt_end_date"] == date(2026, 11, 3), "typed by hand 22:00 to 06:00 = ends the next day")

# ---------------------------------------------------------------- the checks
MN = {"kind": "pickup", "city": "TESTBURG", "state": "MN"}
MO = {"kind": "drop", "city": "SAMPLEVILLE", "state": "MO"}
bad = [dict(MN, stop_date=NOV2, appt_time=time(8), appt_end=time(12)), dict(MO, stop_date=NOV2, appt_time=time(16))]
iss = apptimes.issues(bad, 598)
check(any(x.startswith("Only 8 h from P1 Testburg to D1 Sampleville for 598 mi") for x in iss), f"598 mi in 8 h is flagged: {iss}")
good = [bad[0], dict(MO, stop_date=NOV2, appt_time=time(16), appt_end=time(7), appt_end_date=date(2026, 11, 3))]
check(apptimes.issues(good, 598) == [], "the overnight window to 7:00 AM next day adds up")
check(apptimes.issues(bad) == [], "no miles known: no drive-time check")
iss = apptimes.issues([dict(MN, stop_date=date(2026, 11, 4), appt_time=time(8)), dict(MO, stop_date=date(2026, 11, 3), appt_time=time(9))])
check(any("D1 Sampleville is before P1 Testburg" in x for x in iss), "a delivery before its pickup")
iss = apptimes.issues([dict(MN, stop_date=NOV2, appt_time=time(14), appt_end=time(9), appt_end_date=NOV2 - timedelta(days=1))])
check(any("ends before it starts" in x for x in iss), "a window that ends before it starts")
iss = apptimes.issues([dict(MN, stop_date=NOV2, appt_time=time(8), appt_end_date=date(2026, 11, 12))])
check(any("10 days long" in x for x in iss), "a 10-day window looks wrong")
iss = apptimes.issues([dict(MN, stop_date=NOV2, appt_time=time(0), date_text="11/02/2026")])
check(any("00:00 but no time is printed" in x for x in iss), "00:00 with no printed time")
check(apptimes.issues([dict(MN, stop_date=NOV2, appt_time=time(0), date_text="11/02/2026 0000")]) == [], "00:00 printed: fine")
iss = apptimes.issues([{"kind": "pickup", "city": "TESTTOWN", "state": "CO", "stop_date": NOV2, "appt_time": time(9),
                        "date_text": "11/02/2026 09:00 EST"}])
check(any("printed EST but CO there is Mountain time" in x for x in iss), "a printed zone that isn't the stop's")
check(apptimes.fmt_window(good[1]) == "Mon 11/02 4:00 PM – Tue 11/03 7:00 AM" and
      apptimes.fmt_window(bad[0]) == "Mon 11/02 8:00 AM – 12:00 PM", "shown as Mon 11/02 4:00 PM – Tue 11/03 7:00 AM")
st = datetime(2026, 11, 2, 16, tzinfo=ZoneInfo("America/Chicago"))
check(timezones.window_end_dt(st, time(7), date(2026, 11, 3)) == datetime(2026, 11, 3, 7, tzinfo=ZoneInfo("America/Chicago"))
      and timezones.window_end_dt(st, time(7)) == datetime(2026, 11, 3, 7, tzinfo=ZoneInfo("America/Chicago")),
      "ETA: the window's end on its own day")

# ---------------------------------------------------------------- reading a rate con: extract_checked + second look
check("TWO date/time lines stacked" in extract.PROMPT and "end_date" in json.dumps(extract.SCHEMA)
      and "miles" in extract.SCHEMA["properties"] and "appt_type" in json.dumps(extract.SCHEMA), "the reader's new instructions + fields")


def rc(dates, miles=598, bill="TST-9001"):
    """A made-up rate con answer: (date_text, date, time, end_date, end_time) for the pickup and the drop."""
    stops = []
    for kind, city, st_, (dt, d, t, ed, et) in (("pickup", "Testburg", "MN", dates[0]), ("drop", "Sampleville", "MO", dates[1])):
        stops.append({"kind": kind, "location_name": f"{city} Made Up Co", "address": f"1 Test Rd, {city}, {st_} 55000",
                      "city": city, "state": st_, "date_text": dt, "appt_type": None, "date": d, "time": t,
                      "end_date": ed, "end_time": et, "timezone": None})
    return {"freight_bill_number": bill, "broker_name": "MADE UP BROKER", "customer_reference_number": None,
            "truck_number": None, "trailer_number": None, "stops": stops, "weight_lbs": 40000, "miles": miles,
            "total_rate_usd": 1900, "charges": [{"kind": "linehaul", "description": "Line haul", "amount": 1900}]}


PU = ("11/02/2026 0800 | 11/02/2026 1200", "2026-11-02", "08:00", "2026-11-02", "12:00")
BAD_DR = ("11/02/2026 1600", "2026-11-02", "16:00", None, None)                  # the end line was missed
GOOD_DR = ("11/02/2026 1600 | 11/03/2026 0700", "2026-11-02", "16:00", "2026-11-03", "07:00")
asked = []


def fake_ask(pdf, prompt, schema, model):
    asked.append((model, prompt, schema))
    key = pdf.decode()
    if schema is extract.SCHEMA:
        return rc((PU, BAD_DR), bill=key) if key != "good" else rc((PU, GOOD_DR), bill=key)
    if key == "boom":
        raise extract.ExtractError("API 404: model not found")
    again = rc((PU, GOOD_DR if key != "same" else BAD_DR))
    return {"stops": [{k: s[k] for k in extract._TIME_KEYS} for s in again["stops"]]}


extract._ask = fake_ask
config.GEMINI_CHECK_MODEL = "check-model"                 # (module attribute = this setting for the test)
r = extract.extract_checked(b"bad1", NOV2)
check(len(asked) == 2 and asked[1][0] == "check-model" and asked[1][2] is extract.SCHEMA_TIMES
      and "Only 8 h" in asked[1][1] and "11/02/2026 1600" in asked[1][1], "times don't add up → second look, told what was wrong")
check(r["_times"]["used"] and r["_times"]["after"] == [] and r["stops"][1]["end_date"] == "2026-11-03",
      "the second look's times are used (they add up)")
asked.clear()
r = extract.extract_checked(b"same", NOV2)
check(not r["_times"]["used"] and r["_times"]["after"] and r["stops"][1]["end_date"] is None, "second look no better: the first reading stays")
r = extract.extract_checked(b"boom", NOV2)
check(not r["_times"]["used"] and "404" in (r["_times"]["error"] or ""), "second look fails: the rate con is still read, the error kept")
asked.clear()
r = extract.extract_checked(b"good", NOV2)
check(len(asked) == 1 and r["_times"]["first"] == [] and r["_times"]["model"] is None, "times add up: no second look (one call)")
config.GEMINI_CHECK_MODEL = ""
asked.clear()
r = extract.extract_checked(b"bad2", NOV2)
check(len(asked) == 1 and r["_times"]["first"] and r["_times"]["model"] is None, "second-look model empty = off")

# ---------------------------------------------------------------- saving: the collector, Check times
db.init_schema()
db.init_schema()
with db.conn() as c:
    c.execute("TRUNCATE time_checks, stops, loads, files, drivers RESTART IDENTITY CASCADE")
    c.execute("INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
    drv = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Tess Testdriver', 'f-t') RETURNING id").fetchone()["id"]

drive.download = lambda fid: fid.encode()
UP = datetime(2026, 11, 2, 15, tzinfo=timezone.utc)


def read(fid, check_model=""):
    config.GEMINI_CHECK_MODEL = check_model
    with db.conn() as c:
        c.execute("INSERT INTO files (drive_file_id, driver_id, name, status, uploaded_at) VALUES (%s, %s, %s, 'pending', %s)",
                  (fid, drv, fid + ".pdf", UP))
    out = collector.process_file({"drive_file_id": fid, "driver_id": drv, "name": fid + ".pdf", "uploaded_at": UP,
                                  "load_id": None, "driver": "Tess"})
    with db.conn() as c:
        lid = c.execute("SELECT load_id FROM files WHERE drive_file_id = %s", (fid,)).fetchone()["load_id"]
        return lid, c.execute("SELECT * FROM loads WHERE id = %s", (lid,)).fetchone(), \
            c.execute("SELECT * FROM stops WHERE load_id = %s ORDER BY seq", (lid,)).fetchall(), out


lid, ld, stops, out = read("good")
check(stops[1]["stop_date"] == NOV2 and stops[1]["appt_time"] == time(16) and stops[1]["appt_end"] == time(7)
      and stops[1]["appt_end_date"] == date(2026, 11, 3) and stops[1]["appt_kind"] == "window",
      "saved: delivery Mon 4:00 PM to Tue 7:00 AM (end date kept)")
check(stops[0]["appt_end"] == time(12) and stops[0]["appt_end_date"] is None, "pickup window 8-12 the same day")
check(not any(r.startswith("Check times") for r in ld["review_reasons"]), "times add up: no Check times")

lid_b, ld, stops, out = read("bad3")
check(any(r == "Check times: Only 8 h from P1 Testburg to D1 Sampleville for 598 mi" for r in ld["review_reasons"]),
      f"times don't add up: the load gets Check times ({ld['review_reasons']})")
with db.conn() as c:
    tc = c.execute("SELECT * FROM time_checks WHERE file_id = 'bad3'").fetchone()
check(tc and tc["load_id"] == lid_b and tc["model"] is None and tc["issues_first"], "…and it's in the log")

lid_f, ld, stops, out = read("bad4", "check-model")
check(stops[1]["appt_end_date"] == date(2026, 11, 3) and not any(r.startswith("Check times") for r in ld["review_reasons"]),
      "second look fixed it: saved right, no warning")
with db.conn() as c:
    tc = c.execute("SELECT * FROM time_checks WHERE file_id = 'bad4'").fetchone()
check(tc["used"] and tc["issues_after"] == [] and tc["model"] == "check-model", "log: second look used, fixed")
check(apptimes.stats(30) == {"n": 2, "looked": 1, "used": 1, "fixed": 1}, "stats: 2 didn't add up, 1 looked at, 1 fixed")

# leg miles from the route replace the printed miles
with db.conn() as c:
    c.execute("UPDATE stops SET leg_miles = 1200 WHERE load_id = %s AND seq = 2", (lid,))
    found = apptimes.set_reasons(c, lid)
check(found == [] and True, "1,200 mi with 23 h to get there: fine")
with db.conn() as c:
    c.execute("UPDATE stops SET leg_miles = 1500 WHERE load_id = %s AND seq = 2", (lid,))
    found = apptimes.set_reasons(c, lid)
    rr = c.execute("SELECT review_reasons FROM loads WHERE id = %s", (lid,)).fetchone()["review_reasons"]
check(found and "1,500 mi" in found[0] and rr == ["Check times: " + found[0]], "1,500 mi from the route in 23 h: flagged")
with db.conn() as c:
    c.execute("UPDATE stops SET leg_miles = NULL WHERE load_id = %s", (lid,))
    apptimes.set_reasons(c, lid)

# ---------------------------------------------------------------- the load page
from fastapi.testclient import TestClient  # noqa: E402
from app.web import app  # noqa: E402
from tests._auth import login as _login  # noqa: E402

cl = TestClient(app, headers={"Origin": "http://testserver"})
_login(cl)
h = cl.get(f"/loads/{lid_b}").text
check('id="times"' in h and "⏱ Check times" in h and 'href="#times">Check times</a>' in h, "load page: the Check times box + tag")
check("11/02/2026 1600" in h and "Mon 11/02 4:00 PM" in h and "Only 8 h from P1 Testburg" in h,
      "the box: printed next to saved, and what's wrong")
check("✓ Times are right" in h and f'/loads/{lid_b}/edit#stops' in h, "buttons: ✓ Times are right / ✎ Fix the times")
check("Check times: Only" not in h.split('id="times"')[0].split("<h1")[1].split("</h1>")[0], "the header shows one short tag, not the sentence")
rv = cl.get("/loads?tab=review")
check(rv.status_code == 200 and "BAD3" in rv.text, "To review lists it")
check(auth.area_for(f"/loads/{lid_b}/times-ok") == "loads", "the new route is in the loads area")

r = cl.post(f"/loads/{lid_b}/times-ok", follow_redirects=True)
with db.conn() as c:
    ld = c.execute("SELECT * FROM loads WHERE id = %s", (lid_b,)).fetchone()
check("Times marked as right" in r.text and not any(x.startswith("Check times") for x in ld["review_reasons"])
      and ld["times_ok_sig"] and not ld["edited"], "✓ Times are right: the warning goes, the load is not frozen")
with db.conn() as c:
    loadstore.refresh_reasons(c, lid_b, NOV2)
    ld = c.execute("SELECT * FROM loads WHERE id = %s", (lid_b,)).fetchone()
check(not any(x.startswith("Check times") for x in ld["review_reasons"]), "…stays gone while the times are the same")
with db.conn() as c:
    c.execute("UPDATE stops SET appt_time = '17:00' WHERE load_id = %s AND seq = 2", (lid_b,))
    loadstore.refresh_reasons(c, lid_b, NOV2)
    ld = c.execute("SELECT * FROM loads WHERE id = %s", (lid_b,)).fetchone()
check(any(x.startswith("Check times") for x in ld["review_reasons"]), "…and comes back when the times change")

# the edit page: times by hand
h = cl.get(f"/loads/{lid_b}/edit").text
check('name="stop_time_1"' in h and 'name="stop_end_date_1"' in h and 'name="stop_end_1"' in h and 'id="stops"' in h
      and "Printed: 11/02/2026 1600" in h, "edit page: start time, window end (date + time), the printed text")
import re  # noqa: E402
form = {}
for name, val in re.findall(r'<input[^>]*name="([^"]+)"[^>]*value="([^"]*)"', h):
    form[name] = val
for m in re.finditer(r'<select[^>]*name="([^"]+)"[^>]*>(.*?)</select>', h, re.S):
    sel = re.search(r'<option value="([^"]*)"[^>]*selected', m.group(2))
    form[m.group(1)] = sel.group(1) if sel else ""
form.update({"stop_end_date_1": "2026-11-03", "stop_end_1": "07:00", "stop_time_1": "16:00"})
form = {k: v for k, v in form.items() if not k.startswith("stop_remove")}
r = cl.post(f"/loads/{lid_b}/edit", data=form, follow_redirects=True)
with db.conn() as c:
    s2 = c.execute("SELECT * FROM stops WHERE load_id = %s ORDER BY seq", (lid_b,)).fetchall()
    ld = c.execute("SELECT * FROM loads WHERE id = %s", (lid_b,)).fetchone()
check(r.status_code == 200 and s2[1]["appt_time"] == time(16) and s2[1]["appt_end"] == time(7)
      and s2[1]["appt_end_date"] == date(2026, 11, 3) and s2[1]["appt_kind"] == "window", "✎ Fix the times: saved as typed")
check(s2[0]["appt_time"] == time(8) and s2[0]["appt_end"] == time(12) and s2[0]["appt_end_date"] is None,
      "the other stop's times kept as they were")
check(ld["edited"] and not any(x.startswith("Check times") for x in ld["review_reasons"]), "fixed by hand: reviewed, no warning")

# the ETA table text
now_ = datetime(2026, 11, 2, 18, tzinfo=timezone.utc)
s_a = dict(s2[0]) | {"lat": 44.8, "lng": -93.5, "leg_miles": None}
s_b = dict(s2[1]) | {"lat": 37.2, "lng": -93.3, "leg_miles": 598}
ev = eld.eta({"eff_truck_id": 1, "status": "loaded", "loaded_at": now_, "delivered_at": None, "route_geometry": None},
             [s_a, s_b], None, now=now_, pos={"at": now_, "lat": 44.0, "lng": -93.4, "speed_mph": 60, "place": "x"},
             opts={"mph": 55.0, "dwell_h": 1.0})
txt = ev["rows"][1]["appt_text"]
check(txt == "Mon 4:00 PM–Tue 7:00 AM CT" and ev["rows"][1]["appt_end"].day == 3, f"ETA list: the end on its own day ({txt})")

# ---------------------------------------------------------------- backfill (once)
with db.conn() as c:
    c.execute("UPDATE stops SET appt_end = NULL, appt_end_date = NULL, appt_kind = NULL WHERE load_id = %s AND seq = 2", (lid,))
    c.execute("DELETE FROM settings WHERE key = 'windows_backfill_533'")
    c.execute("UPDATE stops SET stop_date = current_date, date_text = to_char(current_date, 'MM/DD/YYYY') || ' 1600 ' || "
              "to_char(current_date + 1, 'MM/DD/YYYY') || ' 0700' WHERE load_id = %s AND seq = 2", (lid,))
n = loadstore.backfill_windows_533()
with db.conn() as c:
    s_ = c.execute("SELECT * FROM stops WHERE load_id = %s AND seq = 2", (lid,)).fetchone()
check(n >= 1 and s_["appt_end"] == time(7) and s_["appt_end_date"] == s_["stop_date"] + timedelta(days=1),
      "backfill: a stacked window saved before gets its end")
check(loadstore.backfill_windows_533() == 0, "…once")

# ---------------------------------------------------------------- settings
h = cl.get("/settings").text
check("GEMINI_CHECK_MODEL" in h and "second look" in h, "Settings: the second-look model can be changed")
check(apptimes.PREFIX == "Check times: ", "")

V = driverapp.VERSION
check(V.startswith("5.") and f"?v={V}" in open("app/templates/base.html").read()
      and f"ft-static-{V}" in open("app/static/sw.js").read(), "version 5.3.3 or later")

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
