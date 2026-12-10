"""
v5.4.8 tests (owner, 12/09): the load page's top BOL button opens the BOL (it only jumped to the BOLs box).
One file -> opens in a new tab; several -> a list; none / no file / rejected -> the BOLs box. All data made up.

    DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/t_v548 python -m tests.test_v548
"""
import io
import os
import re
import sys
import tempfile

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
for _k in ("BOL_DIR", "RC_DIR", "LOADDOCS_DIR"):
    os.environ[_k] = tempfile.mkdtemp(prefix="t548-")
for _k in ("GEMINI_API_KEY", "MAPS_PROVIDER", "SMS_URL", "TEST_MODE", "BOL_WATCH_FOLDER_ID", "TELEGRAM_BOT_TOKEN", "MAIL_USER"):
    os.environ.pop(_k, None)

from fastapi.testclient import TestClient  # noqa: E402
from reportlab.pdfgen import canvas  # noqa: E402

from app import bols, db, driverapp, money  # noqa: E402
from app.web import app  # noqa: E402
from tests._auth import login  # noqa: E402

FAILS = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


buf = io.BytesIO()
cv = canvas.Canvas(buf)
cv.drawString(50, 700, "made up BOL")
cv.save()
PAGE = [(buf.getvalue(), "bol.pdf", "application/pdf")]

db.init_schema()
T = money.today()
with db.conn() as c:
    c.execute("TRUNCATE loads, files, drivers, bols RESTART IDENTITY CASCADE")
    DRV = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Bob Sample', 'f-b') RETURNING id").fetchone()["id"]


def mk(bill, cities):
    with db.conn() as c:
        lid = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, loaded_at)
                           VALUES (%s, %s, %s, %s, 1000, now()) RETURNING id""", (DRV, bill, T, T)).fetchone()["id"]
        c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 1, 'pickup', 'TESTVILLE', 'IA', %s)", (lid, T))
        ids = [c.execute("""INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, %s, 'drop', %s, 'CO', %s)
                            RETURNING id""", (lid, i, x, T)).fetchone()["id"] for i, x in enumerate(cities, 2)]
    return lid, ids


def bol(lid, stop, **k):
    return bols.create(load_id=lid, stop_id=stop, driver_id=DRV, source=k.pop("source", "app"), files=PAGE, **k)


cl = TestClient(app, headers={"Origin": "http://testserver"})
login(cl)


def head(lid):
    r = cl.get(f"/loads/{lid}")
    assert r.status_code == 200
    t = r.text
    return t[t.index('class="head-acts"'):t.index("✎ Edit")]


def links(lid):
    return [int(x) for x in re.findall(r'href="/bols/(\d+)/file" target="_blank"', head(lid))]


A, (a1,) = mk("AA-1001", ["MOCKBURG"])
check('href="#bol"' in head(A) and not links(A), "no BOL: the button goes to the BOLs box")
b1 = bol(A, a1)
check(links(A) == [b1] and "bol-menu" not in head(A) and 'href="#bol"' not in head(A) and "not reviewed yet" in head(A),
      "one BOL, still to review: the button opens it in a new tab")
cl.post(f"/bols/{b1}/accept", data={"next": "/bols"})
h = head(A)
check(links(A) == [b1] and "BOL ✓" in h and "not reviewed yet" not in h, "accepted: opens it, with the ✓")
r = cl.get(f"/bols/{b1}/file")
check(r.status_code == 200 and r.headers["content-type"] == "application/pdf" and r.headers["content-disposition"].startswith("inline"),
      "…and the PDF shows in the browser")

R, (r1,) = mk("RR-1002", ["MOCKBURG"])
bols.reject(bol(R, r1), "dark")
check('href="#bol"' in head(R) and not links(R), "only a rejected BOL: the BOLs box")
b2 = bol(R, r1)
check(links(R) == [b2], "rejected + a new one: opens the new one")

M, (m1,) = mk("MM-1003", ["MOCKBURG"])
bols.mark_received(M, m1, "paper")
check('href="#bol"' in head(M) and not links(M), "received without a file: the BOLs box")

D, (d1, d2) = mk("DD-1004", ["MOCKBURG", "SAMPLETON"])
x1, x2 = bol(D, d1), bol(D, d2)
h = head(D)
check(links(D) == [x1, x2] and "bol-menu" in h and "D1 Mockburg, CO" in h and "D2 Sampleton, CO" in h and "to review" in h,
      "two stops, two BOLs: a list to pick from")

S, _ = mk("SS-1005", ["MOCKBURG", "SAMPLETON"])
s1 = bol(S, None, all_stops=True)
check(links(S) == [s1] and "bol-menu" not in head(S), "one BOL for all stops: opens right away (not listed twice)")

N, _ = mk("NN-1006", ["MOCKBURG", "SAMPLETON"])
n1 = bol(N, None)
check(links(N) == [n1], "a BOL with no stop picked yet opens too")

V = driverapp.VERSION
check(tuple(map(int, V.split("."))) >= (5, 4, 8) and f"?v={V}" in open("app/templates/base.html").read() and f"ft-static-{V}" in open("app/static/sw.js").read(), "version 5.4.8 or later")

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
