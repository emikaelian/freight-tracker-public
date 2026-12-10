"""
v5.3.16 tests (owner, 11/05): a rate con whose stops print only "Expected Date" + "Shipping/Receiving Hours: 08:00-12:00"
+ "Appointment Required: No" had no times. Now: no appointment needed = first come first served, and those hours ARE the
stop's window (the reader's instructions + the second look say so); "Appointment Required: No" is never an appointment.
Made-up text in that layout only (no real rate con in the repo). No database needed.

    python -m tests.test_v5316
"""
import os
import sys
from datetime import date, time

from app import apptimes, driverapp, extract

FAILS = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


NEAR = date(2026, 11, 5)
PU = "Expected Date: 11/06/2026 | Shipping/Receiving Hours: 08:00-12:00 | Appointment Required: No"
DR = "Expected Date: 11/09/2026 | Shipping/Receiving Hours: 08:00-17:00 | Appointment Required: No"

# ---- "no appointment" = first come first served
for t, want in [(PU, "fcfs"), ("Appt Req: N | 11/06/2026 08:00-12:00", "fcfs"), ("No appointment needed 11/06 8-12", "fcfs"),
                ("11/06/2026 Appt: none", "fcfs"), ("APPT REQUIRED NO 11/06/2026 0800-1700", "fcfs"),
                ("Expected Date: 11/06/2026 | Appointment Required: Yes | 11/06/2026 0900", "appointment"),
                ("Appointment 11/06/2026 1400", "appointment"), ("Appointment Number: 123 11/06/2026 1400", "appointment"),
                ("Appt # N4512 11/06/2026 1400", "appointment"), ("Call for appointment", "call"), ("11/06/2026 FCFS 08:00-17:00", "fcfs")]:
    got = apptimes.points(t, NEAR)[1]
    check(got == want, f"{want:11} ← {t!r} ({got})")

# ---- the two stops are saved with their hours as an FCFS window (even when the reader said "appointment")
pts = apptimes.points(PU, NEAR)[0]
check(pts == [(date(2026, 11, 6), time(8)), (date(2026, 11, 6), time(12))], "pickup text → 11/06 08:00 and 12:00")
s = apptimes.stored({"date_text": PU, "appt_type": "appointment", "stop_date": date(2026, 11, 6)}, NEAR)
check(s == {"stop_date": date(2026, 11, 6), "appt_time": time(8), "appt_end": time(12), "appt_end_date": None, "appt_kind": "fcfs"},
      f"pickup saved: 11/06 08:00–12:00 FCFS ({s})")
s = apptimes.stored({"date_text": DR, "appt_type": None, "stop_date": date(2026, 11, 9)}, NEAR)
check(s["stop_date"] == date(2026, 11, 9) and s["appt_time"] == time(8) and s["appt_end"] == time(17) and s["appt_kind"] == "fcfs",
      "delivery saved: 11/09 08:00–17:00 FCFS")

# the whole reader's answer in this layout (made up): no time problems left for the second look
result = {"freight_bill_number": "TST-9001", "total_rate_usd": 1000, "miles": None, "stops": [
    {"kind": "pickup", "location_name": "Made Up Plant", "city": "Testville", "state": "CA", "date_text": PU, "appt_type": "fcfs",
     "date": "2026-11-06", "time": "08:00", "end_date": None, "end_time": "12:00"},
    {"kind": "drop", "location_name": "Sample Dock", "city": "Aurora", "state": "CO", "date_text": DR, "appt_type": "fcfs",
     "date": "2026-11-09", "time": "08:00", "end_date": None, "end_time": "17:00"}]}
st = apptimes.result_stops(result, NEAR)
check([(x["stop_date"], x["appt_time"], x["appt_end"], x["appt_kind"]) for x in st] ==
      [(date(2026, 11, 6), time(8), time(12), "fcfs"), (date(2026, 11, 9), time(8), time(17), "fcfs")], "the reader's answer → both stops with their hours")
check(apptimes.result_issues(result, NEAR) == [], f"…and nothing for 'Check times' ({apptimes.result_issues(result, NEAR)})")

# the reader copied only the date but gave the hours in its time fields: still saved
st = apptimes.result_stops({**result, "stops": [{**result["stops"][0], "date_text": "Expected Date: 11/06/2026"}, result["stops"][1]]}, NEAR)
check((st[0]["appt_time"], st[0]["appt_end"]) == (time(8), time(12)), "only the date copied, hours in the time fields: still 08:00–12:00")

# ---- the reader's instructions
check("NO APPOINTMENT = FCFS" in extract.PROMPT and "Shipping/Receiving Hours: 08:00-12:00" in extract.PROMPT
      and 'appt_type "fcfs", time = the first hour, end_time = the last.' in extract.PROMPT, "first reading: hours = the window when no appointment is needed")
check("Do NOT use the facility's regular opening hours" in extract.PROMPT, "…the old rule stays (opening hours aren't the appointment when one is printed)")
check('"Appointment Required:\nNo" - its Shipping/Receiving Hours ARE its window' in extract.SECOND_PROMPT, "second look: the same")

V = driverapp.VERSION
root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
check(tuple(map(int, V.split("."))) >= (5, 3, 16) and f"?v={V}" in open(os.path.join(root, "app/templates/base.html")).read(), "version 5.3.16 or later")

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
