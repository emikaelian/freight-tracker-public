"""
v4.6.11 tests: the same load # on 2 loads of a driver (a revised rate con that became its own load): found, shown on
the load page and in Needs attention, merged without losing BOLs / sent messages / statuses, or kept apart; assigning
a load from Unassigned merges it when bill # + pickup date match even if the drop date moved; BOLs keep their drop
when a revised rate con replaces the stops.
Run:  DATABASE_URL=postgresql://... python -m tests.test_v4611
"""
import os
import tempfile
from datetime import timedelta

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols4611-")
os.environ["CHAT_DIR"] = tempfile.mkdtemp(prefix="chat4611-")
for _k in ("GEMINI_API_KEY", "MAPS_PROVIDER", "SMS_URL", "TEST_MODE", "BOL_WATCH_FOLDER_ID", "TELEGRAM_BOT_TOKEN", "MAIL_USER"):
    os.environ.pop(_k, None)

from app import board, db, loadstore  # noqa: E402


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        raise SystemExit(1)


def q(sql, *a):
    with db.conn() as c:
        return c.execute(sql, a).fetchall()


db.init_schema()
t = board.today()
with db.conn() as c:
    c.execute("TRUNCATE bols, driver_messages, stops, loads, files, drivers, load_twins_ok RESTART IDENTITY CASCADE")
    c.execute("""INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01')
                 ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""")
    au = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Artie Upton', 'f-au') RETURNING id").fetchone()["id"]


def mk(driver, bill, pu, dr, rate, delivered=False, drops=1):
    with db.conn() as c:
        lid = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, broker_name, loaded_at, delivered_at)
                           VALUES (%s, %s, %s, %s, %s, 'CH Robinson', CASE WHEN %s THEN now() END, CASE WHEN %s THEN now() END)
                           RETURNING id""", (driver, bill, pu, dr, rate, delivered, delivered)).fetchone()["id"]
        c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 1, 'pickup', 'HASTINGS', 'MN', %s)", (lid, pu))
        for i in range(drops):
            c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, %s, 'drop', %s, 'CO', %s)",
                      (lid, 2 + i, ["HENDERSON", "DENVER"][i], dr))
    return lid


pu = t - timedelta(days=4)
a1 = mk(au, "3049764", pu, pu + timedelta(days=2), 4000, delivered=True, drops=2)
a2 = mk(au, "3049764", pu, pu + timedelta(days=3), 4300, delivered=True)
with db.conn() as c:
    d2 = c.execute("SELECT id FROM stops WHERE load_id = %s AND kind = 'drop' ORDER BY seq DESC LIMIT 1", (a1,)).fetchone()["id"]
    b1 = c.execute("INSERT INTO bols (load_id, stop_id, source, status) VALUES (%s, %s, 'upload', 'accepted') RETURNING id", (a1, d2)).fetchone()["id"]
    sd = c.execute("SELECT id FROM stops WHERE load_id = %s AND kind = 'drop'", (a2,)).fetchone()["id"]
    b2 = c.execute("INSERT INTO bols (load_id, stop_id, source, status) VALUES (%s, %s, 'telegram', 'accepted') RETURNING id", (a2, sd)).fetchone()["id"]
    c.execute("INSERT INTO driver_messages (driver_id, load_id, channel, kind, ok) VALUES (%s, %s, 'email', 'load', TRUE)", (au, a2))
    c.execute("UPDATE loads SET factored_at = now(), customer_ref = 'R-77' WHERE id = %s", (a2,))

check([x["id"] for x in loadstore.twins(a1)] == [a2] and [x["id"] for x in loadstore.twins(a2)] == [a1], "both loads see each other")
g = loadstore.twin_groups()
check(len(g) == 1 and g[0]["bill_number"] == "3049764" and sorted(g[0]["ids"]) == [a1, a2], "one load # on 2 loads (for Needs attention)")

from fastapi.testclient import TestClient  # noqa: E402

from app.web import app  # noqa: E402

cl = TestClient(app)
from tests._auth import login as _login  # v5.0: email + password, then the authenticator code
_login(cl)
h = cl.get(f"/loads/{a2}").text
check("is on 2 loads" in h and f'name="other" value="{a1}"' in h and "Merge into one load" in h, "load page: banner with Merge / different loads")
h = cl.get("/today?view=today").text
check("on 2 loads" in h and "3049764" in h, "Needs attention: load # on 2 loads")

r = cl.post(f"/loads/{a2}/merge-twin", data={"other": a1}, follow_redirects=False)
check(r.status_code in (302, 303) and r.headers["location"] == f"/loads/{a1}", "merged into the older load")
check(not q("SELECT 1 FROM loads WHERE id = %s", a2), "the other load is gone")
bl = {b["id"]: b for b in q("SELECT * FROM bols WHERE load_id = %s", a1)}
check(set(bl) == {b1, b2}, "both BOLs kept on the merged load")
drops = [s["id"] for s in q("SELECT id FROM stops WHERE load_id = %s AND kind = 'drop' ORDER BY seq", a1)]
check(bl[b2]["stop_id"] == drops[0] and bl[b1]["stop_id"] in drops, "each BOL is on a drop of the merged load")
check(q("SELECT count(*) AS n FROM driver_messages WHERE load_id = %s", a1)[0]["n"] == 1, "what was sent is kept")
m = q("SELECT factored_at, customer_ref, delivered_at FROM loads WHERE id = %s", a1)[0]
check(m["factored_at"] and m["customer_ref"] == "R-77" and m["delivered_at"], "statuses kept (factoring, Ref #, delivered)")
check(not loadstore.twins(a1) and not loadstore.twin_groups(), "no more twins")

# different loads: kept apart, not asked again
c1 = mk(au, "5550001", t, t + timedelta(days=1), 1000)
c2 = mk(au, "5550001", t + timedelta(days=5), t + timedelta(days=6), 1200)
check(len(loadstore.twins(c1)) == 1, "same load # 5 days apart is asked about")
cl.post(f"/loads/{c1}/not-twin", data={"other": c2}, follow_redirects=False)
check(not loadstore.twins(c1) and not loadstore.twins(c2) and not loadstore.twin_groups(), "They're different loads: not asked again")
check(cl.post(f"/loads/{c1}/merge-twin", data={"other": c2}, follow_redirects=False).status_code in (302, 303)
      and q("SELECT 1 FROM loads WHERE id = %s", c2), "merge refused after 'different loads'")

# assign from Unassigned: bill # + pickup date match, drop date moved -> merged
e1 = mk(au, "6060606", t, t + timedelta(days=1), 2000)
u1 = mk(None, "6060606", t, t + timedelta(days=2), 2100)
dst = loadstore.assign_load(u1, au)
check(dst == e1 and not q("SELECT 1 FROM loads WHERE id = %s", u1), "assigning a revised rate con (drop date moved) merges it")

# a revised rate con replaces the stops: the BOL stays on its drop
with db.conn() as c:
    d_second = c.execute("SELECT id FROM stops WHERE load_id = %s AND kind = 'drop' ORDER BY seq DESC LIMIT 1", (a1,)).fetchone()["id"]
    c.execute("UPDATE bols SET stop_id = %s WHERE id = %s", (d_second, b1))
    loadstore.replace_stops(c, a1, [{"kind": "pickup", "city": "HASTINGS", "state": "MN", "address": "1 A St"},
                                    {"kind": "drop", "city": "HENDERSON", "state": "CO", "address": "2 B St"},
                                    {"kind": "drop", "city": "AURORA", "state": "CO", "address": "3 C St"}])
    nd = [s["id"] for s in c.execute("SELECT id FROM stops WHERE load_id = %s AND kind = 'drop' ORDER BY seq", (a1,)).fetchall()]
    b = c.execute("SELECT stop_id FROM bols WHERE id = %s", (b1,)).fetchone()
check(b["stop_id"] == nd[1], "BOL of the 2nd drop is still on the 2nd drop after the stops were replaced")
print("ALL PASS")
