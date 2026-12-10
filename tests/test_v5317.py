"""
v5.3.17 tests (owner, 11/05): ✉ Gmail - Settings → Company "Gmail for the ✉ Gmail button"; the load page (after BOL),
Today's opened load (to the left of Split - the status buttons don't move) and Loads ⋮ open that Gmail in a new tab,
searching "<load #>" OR "<Ref #>". Not set = no buttons. Made-up addresses only.

    DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/t_v5317 python -m tests.test_v5317
"""
import html as _html
import os
import re
import sys
import tempfile
from datetime import timedelta

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols5317-")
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
    L1 = c.execute("""INSERT INTO loads (driver_id, bill_number, customer_ref, pickup_date, drop_date, rate_usd, loaded_at)
                      VALUES (%s, '47480', 'IN-31903', %s, %s, 1350, now()) RETURNING id""", (d, T - timedelta(days=1), T + timedelta(days=1))).fetchone()["id"]
    L2 = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd)
                      VALUES (%s, '55120', %s, %s, 900) RETURNING id""", (d, T, T + timedelta(days=1))).fetchone()["id"]
    for lid in (L1, L2):
        c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 1, 'pickup', 'CENTER', 'CO', %s)", (lid, T - timedelta(days=1)))
        c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 2, 'drop', 'TOPEKA', 'KS', %s)", (lid, T))

from fastapi.testclient import TestClient  # noqa: E402
from app import web  # noqa: E402
from app.web import app  # noqa: E402
from tests._auth import login as _login  # noqa: E402
cl = TestClient(app, headers={"Origin": "http://testserver"})
_login(cl)

# ---- not set up: no buttons
check("✉ Gmail" not in cl.get(f"/loads/{L1}").text and "✉ Emails in Gmail" not in cl.get("/loads").text and 'class="ev-gm"' not in cl.get("/today").text,
      "no Gmail address in Settings: no buttons anywhere")
h = cl.get("/settings").text
check('name="gmail_account"' in h and "Gmail for the ✉ Gmail button" in h, "Settings → Company: the new field")

# ---- a wrong address isn't saved; a right one is (used at once)
r = cl.post("/settings/company", data={"company_name": "MADE UP LLC", "gmail_account": "not an address"})
check("doesn't look right" in r.text and web.gmail_account() == "", "a wrong address: says so, nothing saved")
r = cl.post("/settings/company", data={"company_name": "MADE UP LLC", "gmail_account": "office@example.com"})
check(web.gmail_account() == "office@example.com" and 'value="office@example.com"' in cl.get("/settings").text, "saved, and shown in Settings")

URL1 = "https://mail.google.com/mail/?authuser=office%40example.com#search/%2247480%22%20OR%20%22IN-31903%22"
URL2 = "https://mail.google.com/mail/?authuser=office%40example.com#search/%2255120%22"
check(web.gmail_url("47480", "IN-31903") == URL1 and web.gmail_url("55120", None) == URL2 and web.gmail_url("55120", "55120") == URL2
      and web.gmail_url(None) is None, "the search: \"load #\" OR \"Ref #\" (just the load # when there's no Ref #)")

# ---- the load page: after BOL, before Edit, a new tab
h = cl.get(f"/loads/{L1}").text
a = re.search(r'<a class="btn small" href="([^"]+)" target="_blank" rel="noopener" title="Emails about 47480 in Gmail">✉ Gmail</a>', h)
check(a and a.group(1) == URL1, "load page: ✉ Gmail opens the mailbox searching the load (new tab)")
heads = h[h.index('class="head-acts"'):h.index("✎ Edit")]
check(heads.index("✉ Gmail") > heads.index("#bol") and heads.index("✉ Gmail") > heads.index("head-steps"), "…after BOL - the status buttons stay where they were")

# ---- Loads ⋮
h = cl.get("/loads").text
check(f'<a href="{URL1}" target="_blank" rel="noopener">✉ Emails in Gmail</a>' in h and f'<a href="{URL2}" target="_blank" rel="noopener">✉ Emails in Gmail</a>' in h,
      "Loads ⋮ → ✉ Emails in Gmail on each load")

# ---- Today: v5.3.18 moved it from the opened load to the row (test_v5318)
h = cl.get("/today").text
check('class="ev-gm"' in h and "ev-gmail" not in h, "Today: ✉ is on the row (5.3.18), not in the opened load")

V = driverapp.VERSION
check(tuple(map(int, V.split("."))) >= (5, 3, 17) and f"?v={V}" in open("app/templates/base.html").read()
      and f"ft-static-{V}" in open("app/static/sw.js").read(), "version 5.3.17 or later")

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
