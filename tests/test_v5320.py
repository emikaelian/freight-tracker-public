"""
v5.3.20 tests (owner, 11/13):
 - live updates only for real changes: an UPDATE that changes nothing (the Drive sync rewrote every PDF name and every
   driver's "last checked" time) no longer reloads open pages; a real change still does. The page waits while a list /
   ⋮ menu / panel is open and refreshes at most every few seconds (app.js; the browser check clicks it).
 - a preloaded trailer swap held back by later trailer changes says exactly what's in the way, and the load page offers
   "Give <trailer> to <driver> from <day> anyway" (back to Booked puts the removed entries back).
All data is made up.

    DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/t_v5320 python -m tests.test_v5320
"""
import html as _html
import os
import sys
import tempfile
from datetime import timedelta

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols5320-")
for _k in ("GEMINI_API_KEY", "MAPS_PROVIDER", "SMS_URL", "TEST_MODE", "BOL_WATCH_FOLDER_ID", "TELEGRAM_BOT_TOKEN", "MAIL_USER"):
    os.environ.pop(_k, None)

import httpx  # noqa: E402
import psycopg  # noqa: E402

from app import config, db, driverapp, loadstore, money  # noqa: E402

_text = httpx.Response.text
httpx.Response.text = property(lambda self: _html.unescape(_text.fget(self)))
FAILS = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


db.init_schema()
db.init_schema()          # twice: the triggers are made again on every start
T = money.today()
with db.conn() as c:
    c.execute("""TRUNCATE trailer_assignments, trailers, bols, stops, loads, files, drivers, yards RESTART IDENTITY CASCADE""")
    c.execute("INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
    vito = c.execute("INSERT INTO drivers (name, folder_id, active) VALUES ('Vito Testman', 'f-v', TRUE) RETURNING id").fetchone()["id"]
    bob = c.execute("INSERT INTO drivers (name, folder_id, active) VALUES ('Bob Sample', 'f-b', TRUE) RETURNING id").fetchone()["id"]
    c.execute("INSERT INTO files (drive_file_id, name, status, driver_id) VALUES ('x1', 'a.pdf', 'done', %s)", (vito,))
    c.execute("INSERT INTO yards (name) VALUES ('Test Yard')")

# ---------------------------------------------------------------- 1. live updates: only real changes
L = psycopg.connect(config.DATABASE_URL, autocommit=True)
L.execute("LISTEN freight_changes")


def said(sql, args=()):
    with db.conn() as c:
        c.execute(sql, args)
    return sorted({n.payload for n in L.notifies(timeout=0.6)})


check(said("UPDATE drivers SET last_sync = now() WHERE false") == [], "an UPDATE of no rows: pages aren't told")
check(said("UPDATE files SET name = 'a.pdf', web_link = NULL WHERE drive_file_id = 'x1'") == [], "the Drive sync writing the same PDF name: not told")
check(said("UPDATE drivers SET last_error = NULL, last_sync = now()") == [], "every driver's 'last checked' time: not told")
check(said("UPDATE yards SET name = name") == [], "a table with nothing to skip, nothing changed: not told")
check(said("UPDATE files SET name = 'b.pdf' WHERE drive_file_id = 'x1'") == ["files"], "a PDF renamed: told")
check(said("UPDATE drivers SET name = 'Vito Testman' WHERE id = %s", (vito,)) == [] and
      said("UPDATE drivers SET last_error = 'Drive: no access' WHERE id = %s", (vito,)) == ["drivers"], "a real driver change: told")
check(said("UPDATE yards SET name = 'Other Yard'") == ["yards"], "a real yard change: told")
with db.conn() as c:
    lid0 = c.execute("INSERT INTO loads (driver_id, bill_number, rate_usd) VALUES (%s, 'LV-1', 500) RETURNING id", (vito,)).fetchone()["id"]
for _ in L.notifies(timeout=0.4):
    pass
check(said("UPDATE loads SET updated_at = now() WHERE id = %s", (lid0,)) == [], "a load's updated_at alone: not told")
check(said("UPDATE loads SET rate_usd = 600 WHERE id = %s", (lid0,)) == ["loads"], "a load's rate: told")
check(said("DELETE FROM loads WHERE id = %s", (lid0,)) == ["loads"], "a load deleted: told")
with db.conn() as c:
    trig = c.execute("""SELECT count(*) FILTER (WHERE (tgtype & 1) = 1) AS per_row, count(*) AS n FROM pg_trigger
                         WHERE tgname LIKE '%%_notify' AND NOT tgisinternal""").fetchone()
check(trig["n"] >= 15 and trig["per_row"] == trig["n"], f"all {trig['n']} live-update triggers are per row")

js = open("app/static/app.js").read()
check("GAP = 2500" in js and "lastRefresh + GAP" in js, "the page refreshes at most every 2.5 s")
check("document.addEventListener('htmx:beforeSwap'" in js and "d.shouldSwap = false; held = true;" in js,
      "a refresh already on its way doesn't land on an open list - it waits")

# ---------------------------------------------------------------- 2. the trailer swap held back
with db.conn() as c:
    t1 = c.execute("INSERT INTO trailers (trailer_number) VALUES ('A4501') RETURNING id").fetchone()["id"]
    t2 = c.execute("INSERT INTO trailers (trailer_number) VALUES ('A4515') RETURNING id").fetchone()["id"]
    c.execute("INSERT INTO trailer_assignments (driver_id, trailer_id, start_date) VALUES (%s, %s, %s)", (vito, t1, T - timedelta(days=30)))
    c.execute("INSERT INTO trailer_assignments (driver_id, trailer_id, start_date) VALUES (%s, %s, %s)", (bob, t2, T + timedelta(days=2)))
    ld = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, preloaded_trailer_id)
                      VALUES (%s, '4455470', %s, %s, 1900, %s) RETURNING id""", (vito, T, T + timedelta(days=2), t2)).fetchone()["id"]
    c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 1, 'pickup', 'TESTVILLE', 'NE', %s)", (ld, T))
    c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 2, 'drop', 'SAMPLETON', 'MO', %s)", (ld, T + timedelta(days=2)))


def held(day=T):
    with db.conn() as c:
        return c.execute("""SELECT d.name, t.trailer_number, a.start_date, a.end_date FROM trailer_assignments a
                              JOIN drivers d ON d.id = a.driver_id JOIN trailers t ON t.id = a.trailer_id
                             ORDER BY a.start_date, a.id""").fetchall()


before = [dict(r) for r in held()]
notes = loadstore.set_status(ld, "loaded")
with db.conn() as c:
    row = c.execute("SELECT trailer_note, trailer_clash, trailer_swap, loaded_at FROM loads WHERE id = %s", (ld,)).fetchone()
want = f"A4515 is with Bob Sample from {T + timedelta(days=2):%m/%d}"
check(row["loaded_at"] and row["trailer_swap"] is None and [dict(r) for r in held()] == before, "marked Loaded; the trailers weren't changed")
check(row["trailer_clash"] and row["trailer_clash"]["lines"] == [want] and row["trailer_clash"]["start"] == T.isoformat(),
      f"…it says what's in the way: '{want}'")
check(any(want in n for n in notes) and f"from {T:%m/%d}" in row["trailer_note"], f"…the message names it ({notes})")

from fastapi.testclient import TestClient  # noqa: E402
from app.web import app  # noqa: E402
from tests._auth import login as _login  # noqa: E402
cl = TestClient(app, headers={"Origin": "http://testserver"})
_login(cl)
h = cl.get(f"/loads/{ld}").text
check('id="trailer-clash"' in h and f"<li>{want}</li>" in h and f'action="/loads/{ld}/trailer-anyway"' in h
      and f"Give A4515 to Vito Testman from {T:%m/%d} anyway" in h and f'href="/drivers/{vito}"' in h,
      "load page: the list + Give A4515 to Vito from <day> anyway + Open Vito's page")

r = cl.post(f"/loads/{ld}/trailer-anyway", follow_redirects=True)
now = [(x["name"], x["trailer_number"], x["start_date"], x["end_date"]) for x in held()]
check(("Vito Testman", "A4515", T, None) in now and ("Vito Testman", "A4501", T - timedelta(days=30), T - timedelta(days=1)) in now
      and not any(n[0] == "Bob Sample" for n in now), f"anyway: Vito has A4515 from today, A4501 ended yesterday, Bob's later entry removed ({now})")
h = r.text
with db.conn() as c:
    row = c.execute("SELECT trailer_note, trailer_clash, trailer_swap FROM loads WHERE id = %s", (ld,)).fetchone()
check(row["trailer_clash"] is None and row["trailer_note"] is None and row["trailer_swap"]["removed"]
      and 'id="trailer-clash"' not in h and "picked up trailer A4515" in h, "…the message is gone; what was removed is kept with the load")
r = cl.post(f"/loads/{ld}/trailer-anyway", follow_redirects=True)
check("Nothing to do" in r.text, "pressed again: nothing to do")

loadstore.set_status(ld, "booked")
check(sorted((x["name"], x["trailer_number"], x["start_date"], x["end_date"]) for x in held()) ==
      sorted((x["name"], x["trailer_number"], x["start_date"], x["end_date"]) for x in before),
      "set back to Booked: everything is as it was (Bob's entry back, Vito keeps A4501)")

# back to Booked while held back: the message goes
loadstore.set_status(ld, "loaded")
with db.conn() as c:
    assert c.execute("SELECT trailer_clash FROM loads WHERE id = %s", (ld,)).fetchone()["trailer_clash"]
loadstore.set_status(ld, "booked")
with db.conn() as c:
    row = c.execute("SELECT trailer_note, trailer_clash FROM loads WHERE id = %s", (ld,)).fetchone()
check(row["trailer_clash"] is None and row["trailer_note"] is None, "Booked again while held back: the message goes")

# Vito's own later change is named the same way
with db.conn() as c:
    c.execute("DELETE FROM trailer_assignments WHERE driver_id = %s", (bob,))
    c.execute("INSERT INTO trailer_assignments (driver_id, trailer_id, start_date) VALUES (%s, %s, %s)", (bob, t1, T + timedelta(days=5)))
    t3 = c.execute("INSERT INTO trailers (trailer_number) VALUES ('A4600') RETURNING id").fetchone()["id"]
    c.execute("UPDATE trailer_assignments SET end_date = %s WHERE driver_id = %s AND trailer_id = %s", (T + timedelta(days=2), vito, t1))
    c.execute("INSERT INTO trailer_assignments (driver_id, trailer_id, start_date) VALUES (%s, %s, %s)", (vito, t3, T + timedelta(days=3)))
loadstore.set_status(ld, "loaded")
with db.conn() as c:
    cl_ = c.execute("SELECT trailer_clash FROM loads WHERE id = %s", (ld,)).fetchone()["trailer_clash"]
check(cl_ and cl_["lines"] == [f"Vito Testman has trailer A4600 from {T + timedelta(days=3):%m/%d}"],
      f"his own later change: 'Vito Testman has trailer A4600 from …' ({cl_ and cl_['lines']})")

V = driverapp.VERSION
check(tuple(map(int, V.split("."))) >= (5, 3, 20) and f"?v={V}" in open("app/templates/base.html").read()
      and f"ft-static-{V}" in open("app/static/sw.js").read(), "version 5.3.20 or later")

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
