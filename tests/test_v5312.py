"""
v5.3.12 tests: with live updates on, the menu numbers (Unassigned, Needs review, BOLs…) update on every page - not only
Today / Loads (owner, 11/05: "not getting the new unassigned load"). /nav = the menu with fresh numbers; app.js puts only
the numbers in place. The change listener no longer drops its connection every 30 s / after every change.

    DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/t_v5312 python -m tests.test_v5312
"""
import asyncio
import logging
import os
import re
import sys
import tempfile
import time

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols5312-")
for _k in ("GEMINI_API_KEY", "MAPS_PROVIDER", "SMS_URL", "TEST_MODE", "BOL_WATCH_FOLDER_ID", "TELEGRAM_BOT_TOKEN", "MAIL_USER"):
    os.environ.pop(_k, None)

import psycopg  # noqa: E402

from app import auth, config, db, driverapp, live, money  # noqa: E402

FAILS = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


db.init_schema()
with db.conn() as c:
    c.execute("TRUNCATE bols, stops, loads, files, drivers RESTART IDENTITY CASCADE")

from fastapi.testclient import TestClient  # noqa: E402
from app.web import app  # noqa: E402
from tests._auth import login as _login  # noqa: E402
cl = TestClient(app, headers={"Origin": "http://testserver"})
_login(cl)


def pill(h):
    m = re.search(r'href="/loads\?tab=unassigned"[^>]*>.*?(?:<span class="pill[^"]*"[^>]*>(\d+)</span>)?</a>', h, re.S)
    return m.group(1) if m else "?"


# ---- /nav: the menu with fresh numbers
check(auth.area_for("/nav") == "any", "/nav: any signed-in office user")
check(pill(cl.get("/nav").text) is None, "no unassigned loads: no number")
with db.conn() as c:
    for i in range(2):
        c.execute("INSERT INTO loads (bill_number, pickup_date, rate_usd) VALUES (%s, %s, 1000)", (f"NEW-{i}", money.today()))
r = cl.get("/nav")
check(pill(r.text) == "2" and 'id="side-badges"' in r.text and 'id="nav-badges"' in r.text and r.headers.get("cache-control") == "no-store",
      "two new unassigned loads: the menu says 2")

# a message waiting for the next page is not eaten by /nav (it can run between a button and the page after it)
r = cl.post("/settlements/checks/bulk", data={"week": money.week_start(money.today()).isoformat(), "action": "send"}, follow_redirects=False)
cl.get("/nav")
check("Tick at least one" in cl.get(r.headers["location"]).text, "a message waiting for the next page still shows after /nav ran")

# ---- app.js
js = open("app/static/app.js").read()
check("function refreshNav()" in js and "fetch('/nav'" in js and ("if (!document.getElementById('live') || !window.ftIdle()) refreshNav();" in js or "if (!live || !window.ftIdle()) refreshNav();" in js),   # 5.3.20 wording
      "a change on a page without a live part (or while you type) fetches the menu numbers")
nav = js[js.index("function refreshNav()"):js.index("window.ftRefreshNav")]
check("a.querySelector('.pill')" in nav and "innerHTML" not in nav, "…only the numbers are put in place (the highlighted item stays)")

# ---- the listener stays connected (quiet longer than the keep-alive check, then a change)
logs = []


class H(logging.Handler):
    def emit(self, rec):
        logs.append((rec.levelname, rec.getMessage()))


logging.getLogger("live").addHandler(H())
logging.getLogger("live").setLevel(logging.INFO)
got = []
live._broadcast = lambda what: got.append(what)
live.KEEPALIVE = 2


async def run():
    live.start()
    await asyncio.sleep(1.5)

    async def notify(tag):
        async with await psycopg.AsyncConnection.connect(config.DATABASE_URL, autocommit=True) as c:
            await c.execute("SELECT pg_notify('freight_changes', %s)", (tag,))
    await notify("one")
    await asyncio.sleep(2.5)
    await asyncio.sleep(4)                     # quiet: the keep-alive check runs
    await notify("two")
    await asyncio.sleep(2.5)
    await notify("three")
    await asyncio.sleep(2.5)
    await live.stop()


asyncio.run(run())
check(got == ["one", "two", "three"], f"every change arrives, also after a quiet spell ({got})")
check(sum(1 for lv, m in logs if m == "Listening for changes") == 1 and not any(lv == "WARNING" for lv, m in logs),
      f"connected once, no reconnects ({logs})")

V = driverapp.VERSION
check(tuple(map(int, V.split("."))) >= (5, 3, 12) and f"?v={V}" in open("app/templates/base.html").read()
      and f"ft-static-{V}" in open("app/static/sw.js").read(), "version 5.3.12 or later")

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
