"""
v4.6.15 tests: SOLO BOL - one BOL for every stop of a multi-stop load (stop dropdown on BOLs to review and on the load's
upload, "SOLO" in a Drive file name); the load is complete / Delivered with it, Factoring and settlements count it.
Run:  DATABASE_URL=postgresql://... python -m tests.test_v4615
"""
import io
import os
import tempfile
from datetime import datetime, timedelta, timezone

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols4615-")
for _k in ("GEMINI_API_KEY", "MAPS_PROVIDER", "SMS_URL", "TEST_MODE", "BOL_WATCH_FOLDER_ID", "TELEGRAM_BOT_TOKEN", "MAIL_USER"):
    os.environ.pop(_k, None)

from pypdf import PdfWriter  # noqa: E402

from app import bol_watch, bols, config, db, drive, money  # noqa: E402


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        raise SystemExit(1)


def q(sql, *a):
    with db.conn() as c:
        return c.execute(sql, a).fetchall()


def pdf_bytes() -> bytes:
    w = PdfWriter()
    w.add_blank_page(width=200, height=200)
    b = io.BytesIO()
    w.write(b)
    return b.getvalue()


db.init_schema()
today = money.today()
with db.conn() as c:
    c.execute("TRUNCATE settlements, settlement_lines, load_extras, bols, stops, loads, files, drivers, drive_bol_files RESTART IDENTITY CASCADE")
    c.execute("DELETE FROM settings WHERE key LIKE 'bol_watch%' OR key LIKE 'cfg:BOL_WATCH%'")
    c.execute("INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
    c.execute("""INSERT INTO settings (key, value) VALUES ('pay_bol_rule_from', '2020-01-01T00:00:00-06:00')
                 ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""")
    eh = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Elliot Harlow', 'f-e') RETURNING id").fetchone()["id"]
config.forget_cache()


def mk(bill, n_drops=3):
    pu = today - timedelta(days=3)
    with db.conn() as c:
        lid = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, broker_name, loaded_at)
                           VALUES (%s, %s, %s, %s, 4800, 'LANDSTAR', now()) RETURNING id""", (eh, bill, pu, pu + timedelta(days=2))).fetchone()["id"]
        c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 1, 'pickup', 'MESQUITE', 'TX', %s)", (lid, pu))
        for i in range(n_drops):
            c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, %s, 'drop', %s, 'CO', %s)",
                      (lid, i + 2, ["COLORADO SPRINGS", "DENVER", "SILVERTHORNE", "VAIL"][i], pu + timedelta(days=1)))
    return lid


from fastapi.testclient import TestClient  # noqa: E402

from app.web import app  # noqa: E402
cl = TestClient(app)
from tests._auth import login as _login  # v5.0: email + password, then the authenticator code
_login(cl)

# ------------------------------------------------------------------ BOLs to review: pick "SOLO BOL" in the stop dropdown
a = mk("3101148")
bid = bols.create(load_id=a, stop_id=None, driver_id=eh, source="upload", status="review", files=[(pdf_bytes(), "x.pdf", "application/pdf")])
h = cl.get("/bols").text
check("SOLO BOL — one BOL for all stops" in h and "Which stop?" in h, "the stop dropdown has SOLO BOL")
cl.post(f"/bols/{bid}/target", data={"stop_id": "all", "next": "/bols"}, follow_redirects=False)
b = bols.get(bid)
d1 = bols.drops(a)[0]["id"]
check(b["all_stops"] and b["stop_id"] == d1, "SOLO: on the 1st drop, covers all stops")
check("All stops · SOLO BOL" in cl.get("/bols").text, "BOLs list says 'All stops · SOLO BOL'")
res = bols.accept(bid)
check(res["complete"] and res["delivered"] and res["accepted"] == 3 and res["total"] == 3, "accepted → every stop has its BOL, load Delivered")
lw = money.load_week(a)
check(lw["bol_ok"] and lw["bols_ok"] == 3 and lw["bol_at"] is not None, "settlements / factoring count it for all stops")
check(a in [r["id"] for r in money.fact_ready()], "Factoring: ready to upload")
check(bols.file_name(bols.get(bid)).endswith(" BOL.pdf"), "file name: '... BOL.pdf' (no stop number)")
check(a not in [r["id"] for r in bols.waiting()] if hasattr(bols, "waiting") else True, "not waiting for a BOL")

# ------------------------------------------------------------------ an accepted BOL on stop 1 switched to SOLO
b2 = mk("3210464", 2)
x = bols.create(load_id=b2, stop_id=bols.drops(b2)[0]["id"], driver_id=eh, source="upload", status="review",
                files=[(pdf_bytes(), "x.pdf", "application/pdf")])
bols.accept(x)
check(not bols.for_load(b2)["complete"], "BOL on stop 1 only: still waiting for stop 2")
h = cl.get("/bols?tab=accepted").text
check(f'action="/bols/{x}/target"' in h, "an accepted BOL of a multi-stop load can still change its stop")
r = cl.post(f"/bols/{x}/target", data={"stop_id": "all", "next": "/bols?tab=accepted"}, follow_redirects=False)
check(bols.for_load(b2)["complete"] and q("SELECT delivered_at FROM loads WHERE id = %s", b2)[0]["delivered_at"],
      "switched to SOLO → complete, Delivered")
cl.post(f"/bols/{x}/target", data={"stop_id": str(bols.drops(b2)[0]["id"]), "next": "/bols"}, follow_redirects=False)
check(not bols.get(x)["all_stops"] and not bols.for_load(b2)["complete"], "and back to one stop")

# ------------------------------------------------------------------ the load page upload
c3 = mk("4763304", 2)
h = cl.get(f"/loads/{c3}").text
check("SOLO BOL — one BOL for all stops" in h, "load page upload: SOLO BOL in the stop dropdown")
r = cl.post(f"/loads/{c3}/bols", data={"stop_id": "all"}, files={"files": ("b.pdf", pdf_bytes(), "application/pdf")}, follow_redirects=False)
check(bols.for_load(c3)["complete"] and q("SELECT delivered_at FROM loads WHERE id = %s", c3)[0]["delivered_at"], "uploaded as SOLO → Delivered")

# ------------------------------------------------------------------ "SOLO" in a Drive file name
d4 = mk("3449404", 2)
with db.conn() as c:
    c.execute("INSERT INTO settings (key, value) VALUES ('cfg:BOL_WATCH_FOLDER_ID', 'ROOT') ON CONFLICT (key) DO UPDATE SET value = 'ROOT'")
config.forget_cache()
drive.list_children = lambda fid, folders=False, since=None: [] if folders else [
    {"id": "s1", "name": "NORTH PLATTE NE-GRAND RAPIDS MI TRUCK 106 3449404 SOLO BOL.pdf", "mimeType": "application/pdf",
     "createdTime": (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat().replace("+00:00", "Z")}]
r = bol_watch.scan(force=True)
bd = q("SELECT * FROM bols WHERE load_id = %s", d4)
check(r["accepted"] == 1 and bd and bd[0]["all_stops"] and bols.for_load(d4)["complete"], "Drive: '… SOLO BOL.pdf' → one BOL for all stops, accepted")

# ------------------------------------------------------------------ not matched: take files off the list
with db.conn() as c:
    for i in range(3):
        c.execute("INSERT INTO drive_bol_files (drive_file_id, name, folder_name, result, note) VALUES (%s, %s, 'Vito', 'no_load', 'x')",
                  (f"u{i}", f"OLD 777000{i} BOL.pdf"))
check(len(bol_watch.unmatched()) == 3 and "Remove all from the list" in cl.get("/bols?tab=unmatched").text, "not matched list with Remove buttons")
cl.post("/bols/drive-files/hide", data={"file_id": "u0"}, follow_redirects=False)
check({u["drive_file_id"] for u in bol_watch.unmatched()} == {"u1", "u2"}, "✕ takes one off the list")
cl.post("/bols/drive-files/hide", data={"all": "1"}, follow_redirects=False)
check(bol_watch.unmatched() == [], "Remove all")
drive.list_children = lambda fid, folders=False, since=None: [] if folders else [
    {"id": "u1", "name": "OLD 7770001 BOL.pdf", "mimeType": "application/pdf"}]
bol_watch.scan(force=True, full=True)
check(bol_watch.unmatched() == [] and q("SELECT result FROM drive_bol_files WHERE drive_file_id = 'u1'")[0]["result"] == "hidden",
      "Look again doesn't bring them back")

# ------------------------------------------------------------------ the same load # on two loads (two brokers)
with db.conn() as c:
    vv = c.execute("INSERT INTO drivers (name, folder_id, bol_watch_folder) VALUES ('Vernon Turner', 'f-v', 'DRV-V') RETURNING id").fetchone()["id"]
x1 = mk("5550001", 1)                                   # Elliot's: Colorado Springs
with db.conn() as c:
    x2 = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, broker_name, loaded_at)
                      VALUES (%s, '5550001', %s, %s, 1000, 'TQL', now()) RETURNING id""", (vv, today - timedelta(days=2), today)).fetchone()["id"]
    c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 1, 'pickup', 'WICHITA', 'KS', %s)", (x2, today))
    c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 2, 'drop', 'ENGLEWOOD', 'CO', %s)", (x2, today))
check(bol_watch.match("5550001 BOL.pdf")[0] is None and "more than one load" in bol_watch.match("5550001 BOL.pdf")[2],
      "same # on two loads, nothing else to go by: not guessed")
check(bol_watch.match("5550001 BOL.pdf", vv)[0] == x2, "...in Vernon's BOL folder: his load")
check(bol_watch.match("WICHITA KS-ENGLEWOOD CO TRUCK 2020 5550001 BOL.pdf")[0] == x2, "...cities in the file name: that load")
print("ALL PASS")
