"""
v5.3.18 tests (owner, 11/05): Today - a round ✉ on each load's line (before the status; the status sits in an even
slot so the ✉ buttons line up; phone: status then ✉), opening Gmail in a new tab without opening the row. No ✉ Gmail
inside the opened load any more; the load page and Loads ⋮ keep theirs. Made-up addresses only.

    DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/t_v5318 python -m tests.test_v5318
"""
import html as _html
import os
import re
import sys
import tempfile
from datetime import timedelta

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols5318-")
for _k in ("GEMINI_API_KEY", "MAPS_PROVIDER", "SMS_URL", "TEST_MODE", "BOL_WATCH_FOLDER_ID", "TELEGRAM_BOT_TOKEN", "MAIL_USER"):
    os.environ.pop(_k, None)

import httpx  # noqa: E402

from app import db, driverapp, money  # noqa: E402

_text = httpx.Response.text
httpx.Response.text = property(lambda self: _html.unescape(_text.fget(self)))
FAILS = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


db.init_schema()
T = money.today()
with db.conn() as c:
    c.execute("TRUNCATE bols, stops, loads, files, drivers RESTART IDENTITY CASCADE")
    c.execute("DELETE FROM settings WHERE key = 'gmail_account'")
    c.execute("INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
    d = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Aram Testman', 'f-a') RETURNING id").fetchone()["id"]
    L1 = c.execute("""INSERT INTO loads (driver_id, bill_number, customer_ref, pickup_date, drop_date, rate_usd)
                      VALUES (%s, '47480', 'IN-31903', %s, %s, 1350) RETURNING id""", (d, T, T + timedelta(days=1))).fetchone()["id"]
    c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 1, 'pickup', 'CENTER', 'CO', %s)", (L1, T))
    c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 2, 'drop', 'TOPEKA', 'KS', %s)", (L1, T + timedelta(days=1)))

from fastapi.testclient import TestClient  # noqa: E402
from app import web  # noqa: E402
from app.web import app  # noqa: E402
from tests._auth import login as _login  # noqa: E402
cl = TestClient(app, headers={"Origin": "http://testserver"})
_login(cl)

URL1 = "https://mail.google.com/mail/?authuser=office%40example.com#search/%2247480%22%20OR%20%22IN-31903%22"

h = cl.get("/today").text
check("ev-gm" not in h and 'class="ev-st"' in h, "no Gmail address: no ✉ on the rows (the status still in its slot)")

cl.post("/settings/company", data={"company_name": "MADE UP LLC", "gmail_account": "office@example.com"})
h = cl.get("/today").text
summ = re.search(r'<details class="ev [^"]*" id="ev-[^"]*"[^>]*>\s*<summary>(.*?)</summary>', h, re.S)
check(summ is not None, "Today shows the load")
s = summ.group(1) if summ else ""
tags = s[s.find('<span class="tags">'):] if summ else ""
a = re.search(r'<a class="ev-gm" href="([^"]+)" target="_blank" rel="noopener" title="Emails about 47480 in Gmail" aria-label="Emails about 47480 in Gmail">✉</a>', tags)
check(a and a.group(1) == URL1, "the row: round ✉ opens Gmail searching the load, in a new tab")
check(a and 0 < tags.index("ev-gm") < tags.index('class="ev-st"') and '<span class="st ' in tags[tags.index('class="ev-st"'):],
      "…right before the status (in its slot)")
panel = h[summ.end():h.find("</details>", summ.end())] if summ else ""
check("Gmail" not in panel and "ev-gmail" not in h, "the opened load has no ✉ Gmail any more")
check("split-btn" in panel or "Split" not in panel, "Split is still there on its own")

check("✉ Gmail" in cl.get(f"/loads/{L1}").text and "✉ Emails in Gmail" in cl.get("/loads").text, "the load page and Loads ⋮ keep theirs")

css = open("app/static/style.css").read()
check("details.ev .tags .ev-gm {" in css and "border-radius: 999px" in css[css.index("details.ev .tags .ev-gm {"):][:300], "the ✉ is round")
check("details.ev .tags .ev-st { display: inline-flex; min-width: 84px; }" in css, "the status sits in an even slot (the ✉ buttons line up)")
check("@media (max-width: 760px) { details.ev .tags .ev-gm { order: 2; } }" in css, "phone: the status first, then ✉")
check(".ev-btns .ev-gmail" not in css, "the old in-panel button's style is gone")

V = driverapp.VERSION
check(tuple(map(int, V.split("."))) >= (5, 3, 18) and f"?v={V}" in open("app/templates/base.html").read()
      and f"ft-static-{V}" in open("app/static/sw.js").read(), "version 5.3.18 or later")

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
