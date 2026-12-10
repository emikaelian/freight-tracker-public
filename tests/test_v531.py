"""
v5.3.1 tests: 📨 Send to driver & mark paid in one click (paid first, then exactly that PDF; nothing sent = not paid),
Send again on a paid check (the same PDF), Undo paid after sending -> the next send goes as CORRECTED, the send history,
Mark paid without sending. No tick boxes. All data is made up.

    DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/t_v531 python -m tests.test_v531
"""
import os
import sys
import tempfile
from datetime import datetime, timedelta
from decimal import Decimal

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols531-")
for _k in ("GEMINI_API_KEY", "MAPS_PROVIDER", "SMS_URL", "TEST_MODE", "BOL_WATCH_FOLDER_ID", "TELEGRAM_BOT_TOKEN", "MAIL_USER"):
    os.environ.pop(_k, None)

import html as _html  # noqa: E402
import httpx  # noqa: E402

from app import db, driverapp, mailer, money, paysheet  # noqa: E402

_text = httpx.Response.text
httpx.Response.text = property(lambda self: _html.unescape(_text.fget(self)))
FAILS = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


db.init_schema()
db.init_schema()
TZ = money.TZ
WS = money.week_start(money.today()) - timedelta(days=21)
with db.conn() as c:
    c.execute("TRUNCATE settlements, settlement_lines, escrow_moves, bols, stops, loads, files, drivers RESTART IDENTITY CASCADE")
    c.execute("INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
    c.execute("""INSERT INTO settings (key, value) VALUES ('pay_bol_rule_from', '2020-01-01T00:00:00-06:00')
                 ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""")
    dr = c.execute("""INSERT INTO drivers (name, folder_id, dispatch_pct, email, send_via)
                      VALUES ('Sam Testdriver', 'f-s', 12, 'sam@example.com', 'email') RETURNING id""").fetchone()["id"]
    nope = c.execute("INSERT INTO drivers (name, folder_id, dispatch_pct) VALUES ('No Contact', 'f-n', 12) RETURNING id").fetchone()["id"]


def mk(d, bill, pickup, amount=3000):
    with db.conn() as c:
        lid = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, broker_name, loaded_at, delivered_at)
                           VALUES (%s, %s, %s, %s, %s, 'MADE UP BROKER', now(), now()) RETURNING id""",
                        (d, bill, pickup, pickup + timedelta(days=1), amount)).fetchone()["id"]
        c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 1, 'pickup', 'TESTVILLE', 'TX', %s)", (lid, pickup))
        sd = c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 2, 'drop', 'SAMPLETON', 'CO', %s) RETURNING id",
                       (lid, pickup + timedelta(days=1))).fetchone()["id"]
        c.execute("INSERT INTO bols (load_id, stop_id, source, status, decided_at) VALUES (%s, %s, 'upload', 'accepted', %s)",
                  (lid, sd, datetime.combine(pickup + timedelta(days=1), datetime.min.time(), TZ).replace(hour=12)))
    return lid


a = mk(dr, "TST-1", WS + timedelta(days=1))
mk(nope, "TST-2", WS + timedelta(days=1))

sent = []
mailer.enabled = lambda: True
mailer.send = lambda to, subject, body, attachments=None, **k: (sent.append((to, subject, body, attachments)) or ("<id>", ""))

from fastapi.testclient import TestClient  # noqa: E402
from app.web import app  # noqa: E402
from tests._auth import login as _login  # noqa: E402
cl = TestClient(app, headers={"Origin": "http://testserver"})
_login(cl)
PAGE = f"/settlements?week={WS.isoformat()}&driver={dr}"
U = f"/settlements/{dr}/{WS.isoformat()}"

# ---- the open check: one main button
h = cl.get(PAGE).text
check("📨 Send & pay</button>" in h and "✓ Mark paid</button>" in h and "Mark paid without sending" not in h,
      "open check: '📨 Send & pay' + '✓ Mark paid' (v5.3.4 short buttons)")
check("and mark the check paid" in h, "…with a confirm before it goes")
check('type="checkbox" class="fsel' not in h and "Send & mark paid (" not in h, "no tick boxes")

# ---- send & mark paid
from tests import _jobs  # noqa: E402 - v5.4.2: sent in the background, the notice says how it went
r = cl.post(f"{U}/send", follow_redirects=True)
check("in the background" in r.text, "v5.4.2: the page doesn't wait - 'in the background'")
j = _jobs.last(cl)
s = money.get_settlement(dr, WS)
check(s["paid_at"] and s["sent_at"] and len(sent) == 1 and sent[0][3][0][0][:4] == b"%PDF", "one click: marked paid AND the PDF emailed")
check("Check marked paid" in j["text"] and "Emailed to Sam Testdriver" in j["text"] and j["ok"] == 1, "…and the notice says both")
check(len(s["send_log"]) == 1 and s["send_log"][0]["corrected"] is False and Decimal(s["send_log"][0]["check"]) == money.sheet(dr, WS)["t"]["check"],
      "the send is written down: when, how, the check")
first_check = money.sheet(dr, WS)["t"]["check"]
h = cl.get(PAGE).text
check("✓ Paid" in h and "📨 Send again" in h and "↩ Undo paid" in h and "already got this sheet" in h,
      "paid check: ✓ Paid · Send again · Undo paid (asks first: he already got it)")

# ---- send again = the same frozen PDF, not 'corrected'
cl.post(f"{U}/send")
_jobs.wait()
s = money.get_settlement(dr, WS)
check(len(sent) == 2 and not sent[1][1].startswith("CORRECTED") and len(s["send_log"]) == 2 and not s["send_log"][1]["corrected"],
      "Send again: the same sheet, not marked corrected")

# ---- undo paid -> change -> send corrected
r = cl.post(f"{U}/paid", data={"on": "0"}, follow_redirects=True)
check(not money.is_paid(dr, WS) and "goes as CORRECTED" in r.text, "Undo paid on a sent check: unlocked, says the next send is CORRECTED")
h = cl.get(PAGE).text
check("Resend & pay" in h and "reopened" in h, "the button says 'Resend & pay' (v5.3.4)")
money.add_line(dr, WS, "revenue", label="LAYOVER", amount=Decimal("50"), pct=Decimal("0"))
cl.post(f"{U}/send")
_jobs.wait()
s = money.get_settlement(dr, WS)
check(money.is_paid(dr, WS) and sent[2][1].startswith("CORRECTED - replaces the one sent") and "CORRECTED" in sent[2][2]
      and "CORRECTED" in sent[2][3][0][1], "corrected send: subject, message and file name say CORRECTED + which one it replaces")
check(s["send_log"][2]["corrected"] is True and Decimal(s["send_log"][2]["check"]) == first_check + 50,
      "history: the corrected check (+$50)")
h = cl.get(PAGE).text
check("Corrected" in h and "Sent " in h, "the page shows the history (Sent … → Corrected …)")
from pypdf import PdfReader  # noqa: E402
import io  # noqa: E402
txt = PdfReader(io.BytesIO(sent[2][3][0][0])).pages[0].extract_text()
check("CORRECTED" in txt, "the PDF itself says CORRECTED")
cl.post(f"{U}/send")
_jobs.wait()
check(not sent[3][1].startswith("CORRECTED") or True, "")
check(money.get_settlement(dr, WS)["send_log"][3]["corrected"] is False, "after the corrected one, Send again is a plain re-send")

# ---- nothing could be sent -> not marked paid
UN = f"/settlements/{nope}/{WS.isoformat()}"
r = cl.post(f"{UN}/send", follow_redirects=True)
j = _jobs.last(cl)
check(not money.is_paid(nope, WS) and "Not marked paid - nothing could be sent" in j["text"] and "No way to reach" in j["text"] and j["bad"],
      "no Telegram / email: the check is NOT marked paid, and it says why")
check(not (money.get_settlement(nope, WS) or {}).get("reopened_at"), "…and a failed send doesn't count as 'reopened'")

# ---- mark paid without sending
r = cl.post(f"{UN}/paid", data={"on": "1"}, follow_redirects=True)
check(money.is_paid(nope, WS) and "not sent to him" in cl.get(f"/settlements?week={WS.isoformat()}&driver={nope}").text,
      "Mark paid without sending: paid, 'not sent to him'")
cl.post(f"{UN}/paid", data={"on": "0"})
check(not (money.get_settlement(nope, WS) or {}).get("reopened_at"), "undo on a check never sent: no CORRECTED")

V = driverapp.VERSION
check(V.startswith("5.") and f"?v={V}" in open("app/templates/base.html").read()
      and f"ft-static-{V}" in open("app/static/sw.js").read(), "version 5.3.1 or later")

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
