"""
v5.3.14 tests (owner, 11/05): Unassigned → ⋮ → 🗑 Delete the load… (asks first; its PDF stays in Drive, remembered as
ignored so it isn't read again); the driver box next to Assign keeps one width after a driver is picked (the text is cut
with "…", all of it on hover). The real clicks + measurements: tests/soft_browser_check.py. All data is made up.

    DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/t_v5314 python -m tests.test_v5314
"""
import html as _html
import os
import re
import sys
import tempfile

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols5314-")
for _k in ("GEMINI_API_KEY", "MAPS_PROVIDER", "SMS_URL", "TEST_MODE", "BOL_WATCH_FOLDER_ID", "TELEGRAM_BOT_TOKEN", "MAIL_USER"):
    os.environ.pop(_k, None)

import httpx  # noqa: E402

from app import collector, db, driverapp, money  # noqa: E402

_text = httpx.Response.text
httpx.Response.text = property(lambda self: _html.unescape(_text.fget(self)))
FAILS = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


def q(sql, *a):
    with db.conn() as c:
        return c.execute(sql, a).fetchall()


db.init_schema()
T = money.today()
with db.conn() as c:
    c.execute("TRUNCATE bols, stops, loads, files, drivers RESTART IDENTITY CASCADE")
    c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Perry Testford', 'f-p')")
    U = c.execute("INSERT INTO loads (bill_number, pickup_date, rate_usd) VALUES ('47480', %s, 0) RETURNING id", (T,)).fetchone()["id"]
    U2 = c.execute("INSERT INTO loads (bill_number, pickup_date, rate_usd) VALUES ('55120', %s, 0) RETURNING id", (T,)).fetchone()["id"]
    c.execute("""INSERT INTO files (drive_file_id, name, status, load_id, folder_id, uploaded_at)
                 VALUES ('F-1', 'rc 47480.pdf', 'done', %s, 'unassigned', now())""", (U,))

from fastapi.testclient import TestClient  # noqa: E402
from app.web import app  # noqa: E402
from tests._auth import login as _login  # noqa: E402
cl = TestClient(app, headers={"Origin": "http://testserver"})
_login(cl)

h = cl.get("/loads?tab=unassigned").text
i = h.index(f'action="/loads/{U}/delete"')
form = h[h.rindex("<form", 0, i):h.index("</form>", i)]
check("🗑 Delete the load…" in form and 'value="/loads?tab=unassigned"' in form and "return confirm(" in form
      and "Delete load 47480? Its PDF stays in the Unassigned folder in Drive" in form, "⋮ → 🗑 Delete the load… (asks first, says what happens to the PDF)")
check(h.index("Open the load", h.index(f'href="/loads/{U}/edit"')) < i, "…at the bottom of the menu")

r = cl.post(f"/loads/{U}/delete", data={"next": "/loads?tab=unassigned"})
check(r.url.path == "/loads" and "tab=unassigned" in str(r.url) and "Load 47480 deleted. Its PDF stays in Drive and won't be read again" in r.text,
      "deleted: back on Unassigned with the message")
check(not q("SELECT 1 FROM loads WHERE id = %s", U) and q("SELECT status, load_id FROM files WHERE drive_file_id = 'F-1'")[0] == {"status": "ignored", "load_id": None},
      "the load is gone; its PDF is remembered as ignored")
check("F-1" not in [x["drive_file_id"] for x in collector.pending_files()], "…so it isn't read again")
r = cl.post(f"/loads/{U}/delete", data={"next": "/loads?tab=unassigned"})
check("That load is gone already." in r.text, "deleting it twice (two tabs): says so")
check(q("SELECT 1 FROM loads WHERE id = %s", U2), "the other row is untouched")

css = open("app/static/style.css").read()
check(re.search(r"\.assign48 \.combo, form\.assign \.combo, \.lane-form \.combo, \.pp-field \.combo \{ width: 260px; min-width: 0; max-width: 100%; flex: none; \}", css),
      "the driver box next to Assign has one width (Unassigned, Today, the load page, Preloads)")
js = open("app/static/app.js").read()
check("c.querySelector('.combo-btn').title = (strong.textContent + sub.textContent).trim();" in js, "the whole name + grey line show on hover")
check("{% if current %} title=" in open("app/templates/_macros.html").read(), "…also for a driver already picked when the page opens")

V = driverapp.VERSION
check(tuple(map(int, V.split("."))) >= (5, 3, 14) and f"?v={V}" in open("app/templates/base.html").read()
      and f"ft-static-{V}" in open("app/static/sw.js").read(), "version 5.3.14 or later")

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
