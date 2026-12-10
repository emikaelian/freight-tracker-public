"""
v5.3.23 tests (owner, 11/18): Fleet → Trucks / Trailers.
- Saving a truck line said "check the connection": the line and its Save form had the same id, so the fields went nowhere
  (422). The Edit box has its own form id now, and the in-place buttons say "check the connection" only when the request
  never reached the server.
- One line per unit + ⋮ (Edit · History · Retire / Bring back · Delete), Active · Parked · Retired · All, a search box.
- Delete: a unit never used is deleted; a used one is retired (history stays); the super admin can "Delete anyway".
All data made up.

    DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/t_v5323 python -m tests.test_v5323
"""
import html as _html
import os
import re
import sys
import tempfile
from datetime import timedelta

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols5323-")
for _k in ("GEMINI_API_KEY", "MAPS_PROVIDER", "SMS_URL", "TEST_MODE", "BOL_WATCH_FOLDER_ID", "TELEGRAM_BOT_TOKEN", "MAIL_USER"):
    os.environ.pop(_k, None)

import httpx  # noqa: E402

from app import auth, db, driverapp, loadstore, money  # noqa: E402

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
    c.execute("TRUNCATE loads, drivers, trucks, trailers RESTART IDENTITY CASCADE")
    amy = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Amy Testdriver', 'f-a') RETURNING id").fetchone()["id"]
    bob = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Bob Sample', 'f-b') RETURNING id").fetchone()["id"]
    ids = {}
    for unit, extra in (("101", "2021, 'KENWORTH', 'T680'"), ("102", "NULL, NULL, NULL"), ("TYPO1", "NULL, NULL, NULL"), ("88", "2015, 'VOLVO', 'VNL'")):
        ids[unit] = c.execute(f"INSERT INTO trucks (unit_number, year, make, model, plate) VALUES (%s, {extra}, 'CO-{unit}') RETURNING id",
                              (unit,)).fetchone()["id"]
    c.execute("UPDATE trucks SET park_reason = 'In shop', park_since = %s WHERE id = %s", (T, ids["102"]))
    c.execute("INSERT INTO truck_assignments (driver_id, truck_id, start_date) VALUES (%s, %s, %s)", (amy, ids["101"], T - timedelta(days=30)))
    c.execute("INSERT INTO truck_assignments (driver_id, truck_id, start_date, end_date) VALUES (%s, %s, %s, %s)",
              (bob, ids["88"], T - timedelta(days=300), T - timedelta(days=200)))
    c.execute("INSERT INTO truck_assignments (driver_id, truck_id, start_date, end_date) VALUES (%s, %s, %s, %s)",
              (bob, ids["102"], T - timedelta(days=100), T - timedelta(days=50)))
    for i in range(2):
        c.execute("INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd) VALUES (%s, %s, %s, %s, 1000)",
                  (amy, f"V23-{i}", T - timedelta(days=i * 4), T - timedelta(days=i * 4 - 1)))
    tl = {}
    for n in ("T-500", "T-501", "T-TYPO"):
        tl[n] = c.execute("INSERT INTO trailers (trailer_number, kind) VALUES (%s, '53'' dry van') RETURNING id", (n,)).fetchone()["id"]
    c.execute("INSERT INTO trailer_assignments (driver_id, trailer_id, start_date) VALUES (%s, %s, %s)", (amy, tl["T-500"], T - timedelta(days=10)))

from fastapi.testclient import TestClient  # noqa: E402
from app.web import app  # noqa: E402
from tests._auth import login as _login  # noqa: E402
cl = TestClient(app, headers={"Origin": "http://testserver"})
_login(cl)

# ---------------------------------------------------------------- the Save bug
h = cl.get("/fleet/trucks").text
tid = ids["101"]
check(h.count(f'id="truck-{tid}"') == 1 and f'id="truck-form-{tid}"' in h and 'form="truck-' not in h,
      "each truck's Edit box has its own form (no id shared with the line - the fields reached nothing)")
check(re.search(rf'<form method="post" action="/trucks/{tid}" class="inline-form" data-part="edit" id="truck-form-{tid}">'
                rf'(?:(?!</form>).)*name="unit_number"(?:(?!</form>).)*name="mpg"', h, re.S) is not None,
      "…its fields are inside it")
r = cl.post(f"/trucks/{tid}", data={"unit_number": "101", "vin": "", "plate": "CO-101", "mpg": "6.4", "notes": "",
                                    "year": "2021", "make": "KENWORTH", "model": "T680 NEXT"})
with db.conn() as c:
    t = c.execute("SELECT * FROM trucks WHERE id = %s", (tid,)).fetchone()
check(r.status_code == 200 and float(t["mpg"]) == 6.4 and t["model"] == "T680 NEXT" and t["active"], "Edit → Save: saved (year / make / model typed too), still active")
js = open("app/static/app.js").read()
blk = js[js.index("function refused(status)"):js.index("window.ftSoft = {")]
check(".catch(function () { throw NET; })" in blk and "e === NET" in blk and "error ' + status" in blk,
      "in-place buttons: 'check the connection' only when the server wasn't reached; a refused save says so")

# ---------------------------------------------------------------- list, filter, history
check(all(f'data-show="{s}"' in h for s in ("edit", "hist", "retire", "del")) and 'class="row-menu"' in h,
      "Trucks: one line per truck with ⋮ (Edit · History · Retire · Delete)")
check('data-row-filter="#fl-trucks"' in h and 'data-q="101 ' in h and "kenworth" in h.split(f'id="truck-{tid}"')[1].split(">")[0],
      "…a search box (unit #, VIN, plate, driver, make)")
check(">Active <span class=\"count\">4</span>" in h and ">Parked <span class=\"count\">1</span>" in h
      and ">All <span class=\"count\">4</span>" in h, "…Active 4 · Parked 1 · Retired · All 4")
check("Parked · In shop" in h and f'id="tkh-{tid}"' in h and "Amy Testdriver" in h.split(f'id="tkh-{tid}"')[1].split("</table>")[0],
      "…parked tag, truck History (who drove it)")
row = h.split(f'id="truck-{tid}"')[1].split("</tr>")[0]
check(">2<" in row.replace(" ", "") or "2<div" in row, "…loads per truck")
p = cl.get("/fleet/trucks?show=parked").text
check(f'id="truck-{ids["102"]}"' in p and f'id="truck-{tid}"' not in p, "Parked shows only the parked truck")

# ---------------------------------------------------------------- delete a never-used one
typo = ids["TYPO1"]
blk = h.split(f'id="tp-{typo}"')[1].split("</td></tr>")[0]
check("was never used" in blk and 'data-part="retire"' not in blk, "never used: Delete (no Retire)")
r = cl.post(f"/trucks/{typo}/delete", data={"show": ""})
with db.conn() as c:
    gone = c.execute("SELECT 1 FROM trucks WHERE id = %s", (typo,)).fetchone() is None
check(gone and "Truck TYPO1 deleted." in r.text, "…deleted")

# ---------------------------------------------------------------- used: retire / bring back
r = cl.post(f"/trucks/{ids['102']}/delete", data={})
with db.conn() as c:
    still = c.execute("SELECT active FROM trucks WHERE id = %s", (ids["102"],)).fetchone()
check(still and "retire it instead" in r.text, "used truck: plain Delete refused (retire it instead)")
r = cl.post(f"/trucks/{ids['102']}/retire", data={"action": "retire"})
with db.conn() as c:
    t = c.execute("SELECT active, park_reason FROM trucks WHERE id = %s", (ids["102"],)).fetchone()
    n_hist = c.execute("SELECT count(*) AS n FROM truck_assignments WHERE truck_id = %s", (ids["102"],)).fetchone()["n"]
check(not t["active"] and t["park_reason"] is None and n_hist == 1 and "retired" in r.text, "Retire: off the list, history kept")
h = cl.get("/fleet/trucks").text
check(f'id="truck-{ids["102"]}"' not in h, "…not in Active")
pk = cl.get("/pickers.json").json()
check(str(ids["102"]) not in pk.get("trucks", {}), "…not in the truck dropdowns")
with db.conn() as c:
    c.execute("UPDATE trucks SET active = FALSE WHERE id = %s", (ids["88"],))
rt = cl.get("/fleet/trucks?show=retired").text
check(f'id="truck-{ids["102"]}"' in rt and f'id="truck-{ids["88"]}"' in rt and rt.count("↩ Bring back") == 2, "Retired: both retired trucks, each with ↩ Bring back")
r = cl.post(f"/trucks/{ids['102']}/retire", data={"action": "back", "show": "retired"})
with db.conn() as c:
    back_on = c.execute("SELECT active FROM trucks WHERE id = %s", (ids["102"],)).fetchone()["active"]
check(back_on and "back in the list" in r.text and str(r.url).endswith("/fleet/trucks?show=retired"), "Bring back: active again (stays on the Retired view)")
r = cl.post(f"/trucks/{tid}", data={"unit_number": "101", "plate": "CO-101", "mpg": "6.4", "year": "2021", "make": "KENWORTH",
                                    "model": "T680 NEXT", "show": "parked"})
check(str(r.url).endswith("/fleet/trucks?show=parked"), "a Save keeps the filter")

# ---------------------------------------------------------------- Delete anyway: super admin only
uid, temp = auth.create_user("Ann Admin", "ann@example.com", next(rr["id"] for rr in auth.roles() if rr["key"] == "admin"), None)
SEC = "KRSXG5CTMVRXEZLUKRSXG5CTMVRXEZLU"
with db.conn() as c:
    c.execute("UPDATE users SET password_hash = %s, must_change_password = FALSE, totp_secret = %s WHERE id = %s",
              (auth.hash_password("three trucks to omaha"), auth.seal(SEC), uid))
ann = TestClient(app, headers={"Origin": "http://testserver"})
_login(ann, "ann@example.com", "three trucks to omaha", SEC)
ah = ann.get("/fleet/trucks").text
check("Delete anyway" not in ah and f'data-panel="tp-{tid}" data-show="del"' not in ah and f'data-panel="tp-{tid}" data-show="retire"' in ah,
      "an admin (not super): a used truck has Retire, no Delete")
r = ann.post(f"/trucks/{tid}/delete", data={"anyway": "1"})
with db.conn() as c:
    still = c.execute("SELECT 1 FROM trucks WHERE id = %s", (tid,)).fetchone()
check(still and "Only the super admin" in r.text, "…Delete anyway refused for him")
h = cl.get("/fleet/trucks").text
blk = h.split(f'id="tp-{tid}"')[1].split('class="fl-row')[0]
check("Delete anyway" in blk and 'name="anyway" value="1"' in blk and "Amy Testdriver is left without a truck" in blk
      and "return confirm(" in blk, "super admin: Delete anyway, says what goes (and asks once more)")
r = cl.post(f"/trucks/{tid}/delete", data={"anyway": "1"})
with db.conn() as c:
    gone = c.execute("SELECT 1 FROM trucks WHERE id = %s", (tid,)).fetchone() is None
    n_hist = c.execute("SELECT count(*) AS n FROM truck_assignments WHERE truck_id = %s", (tid,)).fetchone()["n"]
    n_loads = c.execute("SELECT count(*) AS n FROM loads").fetchone()["n"]
check(gone and n_hist == 0 and n_loads == 2 and "driver history went with it" in r.text, "…deleted with its history; the loads stay")

# ---------------------------------------------------------------- trailers
h = cl.get("/fleet/trailers").text
t5 = tl["T-500"]
check(f'id="trailer-form-{t5}"' in h and f'id="th-{t5}"' in h and f'id="ta-{t5}"' in h and "Give to driver" in h
      and 'data-row-filter="#fl-trailers"' in h, "Trailers: Give to driver…, ⋮ (Edit · History · Retire · Delete), search")
r = cl.post(f"/trailers/{tl['T-501']}", data={"trailer_number": "T-501", "kind": "53' reefer", "plate": "TR-9", "vin": "", "notes": ""})
with db.conn() as c:
    t = c.execute("SELECT kind, plate, active FROM trailers WHERE id = %s", (tl["T-501"],)).fetchone()
check(t["kind"] == "53' reefer" and t["plate"] == "TR-9" and t["active"], "trailer Edit → Save keeps it active")
r = cl.post(f"/trailers/{tl['T-TYPO']}/delete", data={})
with db.conn() as c:
    gone = c.execute("SELECT 1 FROM trailers WHERE id = %s", (tl["T-TYPO"],)).fetchone() is None
check(gone, "never-used trailer deleted")
cl.post(f"/trailers/{t5}/delete", data={})
cl.post(f"/trailers/{t5}/retire", data={"action": "retire"})
with db.conn() as c:
    t = c.execute("SELECT active FROM trailers WHERE id = %s", (t5,)).fetchone()
check(t and not t["active"], "used trailer: Delete refused, Retire works")
check(f'id="tl-{t5}"' not in cl.get("/fleet/trailers").text and f'id="tl-{t5}"' in cl.get("/fleet/trailers?show=retired").text,
      "…in Retired only")
r = cl.post("/trailers", data={"trailer_number": "T-NEW", "kind": "", "active": "on"})
with db.conn() as c:
    check(c.execute("SELECT active FROM trailers WHERE trailer_number = 'T-NEW'").fetchone()["active"], "Add trailer: active")
# a "Give anyway" undo that would put back a deleted trailer skips it
with db.conn() as c:
    c.execute("DELETE FROM trailers WHERE id = %s", (t5,))
    lid = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, trailer_swap)
                       VALUES (%s, 'V23-SW', %s, %s, 1, %s) RETURNING id""",
                    (bob, T, T, '{"start": "%s", "driver_id": %d, "trailer_id": %d, "created": 0, "ended": [], "left": [],'
                               ' "removed": [{"driver_id": %d, "trailer_id": %d, "start_date": "%s"}]}'
                     % (T.isoformat(), bob, tl["T-501"], amy, t5, T.isoformat()))).fetchone()["id"]
    try:
        loadstore.undo_trailer_swap(c, lid)
        ok = True
    except Exception as e:  # noqa: BLE001
        print(" ", e)
        ok = False
check(ok, "undo of a trailer swap skips a trailer deleted since")

check(cl.get("/fleet/trucks").status_code == 200 and cl.get("/fleet/trailers?show=all").status_code == 200, "pages open")
V = driverapp.VERSION
check(tuple(map(int, V.split("."))) >= (5, 3, 23) and f"?v={V}" in open("app/templates/base.html").read()
      and f"ft-static-{V}" in open("app/static/sw.js").read(), "version 5.3.23 or later")

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
