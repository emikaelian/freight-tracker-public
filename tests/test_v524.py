"""
v5.2.4 tests: the app starts again when the database already holds BOLs scanned in the driver app.
(The schema runs on every start; an older line re-added the "where can a BOL come from" rule without 'app', so the first
restart after a driver scanned a BOL stopped with CheckViolation.) Also: every start-up rule accepts every value the app
itself writes. All data is made up.

    DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/t_v524 python -m tests.test_v524
"""
import os
import re
import sys

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ.setdefault("ADMIN_USER", "admin")

from app import db, driverapp  # noqa: E402

FAILS = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


db.init_schema()
with db.conn() as c:
    c.execute("TRUNCATE loads, drivers RESTART IDENTITY CASCADE")
    d = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Sam Testdriver', 'f-s') RETURNING id").fetchone()["id"]
    lid = c.execute("INSERT INTO loads (driver_id, bill_number) VALUES (%s, 'R-1') RETURNING id", (d,)).fetchone()["id"]
    for src in ("upload", "telegram", "email", "manual", "drive", "app"):
        c.execute("INSERT INTO bols (load_id, driver_id, source, status) VALUES (%s, %s, %s, 'review')", (lid, d, src))
    for ch in ("telegram", "email", "sms"):
        c.execute("INSERT INTO driver_messages (driver_id, load_id, channel, kind) VALUES (%s, %s, %s, 'load')", (d, lid, ch))
    c.execute("""INSERT INTO load_docs (load_id, kind, source) VALUES (%s, 'lumper', 'app'), (%s, 'scale', 'office')""", (lid, lid))
try:
    db.init_schema()
    db.init_schema()
    ok = True
except Exception as e:  # noqa: BLE001
    ok = False
    print("   ", e.__class__.__name__, str(e)[:200])
check(ok, "the app starts again (twice) with BOLs from the driver app, SMS messages and load documents in the database")
with db.conn() as c:
    n = c.execute("SELECT count(*) AS n FROM bols WHERE source = 'app'").fetchone()["n"]
check(n == 1, "nothing was changed or lost on the way")

# every rule that is dropped and re-added on start: the last version of it must be the same as every earlier one
sql = open("app/schema.sql").read()
adds = {}
for name, body in re.findall(r"ADD CONSTRAINT (\w+) (CHECK \([^;]+\));", sql):
    adds.setdefault(name, []).append(re.sub(r"\s+", " ", body))
for name, bodies in adds.items():
    check(len(set(bodies)) == 1, f"start-up rule {name}: every copy allows the same values ({len(bodies)} copies)")
check(driverapp.VERSION.startswith("5.") and f"?v={driverapp.VERSION}" in open("app/templates/base.html").read(), "version 5.2.4 or later")

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
