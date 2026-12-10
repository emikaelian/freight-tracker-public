"""
v4.6.14 tests: BOLs from the Drive folders stay in Drive (no copy on the server) and open there, each folder has its own first look (a driver folder added later looks
back 120 days), "Look again" retries files that matched no load, a BOL found in Drive counts as in when it was saved,
and an old (pre-BOL-rule) load stays on the check of its delivery when its BOL turns up late.
Run:  DATABASE_URL=postgresql://... python -m tests.test_v4614
"""
import io
import os
import tempfile
from datetime import datetime, timedelta, timezone

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols4614-")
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
TZ = money.TZ
today = money.today()
with db.conn() as c:
    c.execute("TRUNCATE settlements, settlement_lines, load_extras, bols, stops, loads, files, drivers, drive_bol_files RESTART IDENTITY CASCADE")
    c.execute("DELETE FROM settings WHERE key LIKE 'bol_watch%' OR key LIKE 'cfg:BOL_WATCH%'")
    c.execute("INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
    c.execute("INSERT INTO settings (key, value) VALUES ('cfg:BOL_WATCH_FOLDER_ID', 'ROOT') ON CONFLICT (key) DO UPDATE SET value = 'ROOT'")
    rule = datetime.now(TZ) - timedelta(days=3)
    c.execute("""INSERT INTO settings (key, value) VALUES ('pay_bol_rule_from', %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""",
              (rule.isoformat(),))
    al = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Alfred Chandler', 'f-a') RETURNING id").fetchone()["id"]
config.forget_cache()


def mk(bill, pickup, delivered_at=None):
    with db.conn() as c:
        lid = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, broker_name, loaded_at, delivered_at)
                           VALUES (%s, %s, %s, %s, 1500, 'TQL', now(), %s) RETURNING id""",
                        (al, bill, pickup, pickup + timedelta(days=1), delivered_at)).fetchone()["id"]
        c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 1, 'pickup', 'DENVER', 'CO', %s)", (lid, pickup))
        c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 2, 'drop', 'OMAHA', 'NE', %s)", (lid, pickup + timedelta(days=1)))
    return lid


TREE = {"ROOT": [], "DRV-AL": []}
FILES = {"ROOT": [], "DRV-AL": []}
CALLS = []


def _lc(fid, folders=False, since=None):
    CALLS.append((fid, folders, since))
    return list(TREE.get(fid, [])) if folders else list(FILES.get(fid, []))


drive.list_children = _lc
DOWNLOADS = []
drive.download = lambda fid: (DOWNLOADS.append(fid), pdf_bytes())[1]

# ------------------------------------------------------------------ the main folder's first look, then a driver folder added later
now_load = mk("8800001", today - timedelta(days=2))
saved = (datetime.now(timezone.utc) - timedelta(days=1)).replace(microsecond=0)
FILES["ROOT"] = [{"id": "m1", "name": "8800001 BOL.pdf", "mimeType": "application/pdf", "createdTime": saved.isoformat().replace("+00:00", "Z")}]
r = bol_watch.scan(force=True)
b1 = q("SELECT * FROM bols WHERE load_id = %s", now_load)
check(r["accepted"] == 1 and b1 and b1[0]["status"] == "accepted", "main folder: BOL accepted")
check(abs((b1[0]["decided_at"] - saved).total_seconds()) < 2, "a BOL found in Drive is 'in' when it was saved to Drive")
check(not bols.pdf_path(b1[0]["id"]).exists() and not bols.folder(b1[0]["id"]).exists() and DOWNLOADS == [],
      "nothing is copied to the server (it stays in Drive)")

old_load = mk("8800002", today - timedelta(days=60))
with db.conn() as c:
    c.execute("UPDATE drivers SET bol_watch_folder = 'DRV-AL' WHERE id = %s", (al,))
FILES["DRV-AL"] = [{"id": "a1", "name": "8800002 BOL.pdf", "mimeType": "application/pdf",
                    "createdTime": (datetime.now(timezone.utc) - timedelta(days=50)).isoformat().replace("+00:00", "Z")}]
CALLS.clear()
r = bol_watch.scan(force=True)
since = {f: s for f, fo, s in CALLS if not fo}
check(since["DRV-AL"][:10] in {str(today - timedelta(days=120 + k)) for k in (-1, 0, 1)} and since["ROOT"][:10] >= str(today - timedelta(days=1)),
      "a driver folder added later gets its own full look (120 days); the main folder only new files")
check(q("SELECT status FROM bols WHERE load_id = %s", old_load)[0]["status"] == "accepted", "...so an older BOL in his folder is picked up")

# ------------------------------------------------------------------ Look again: a file that matched no load before
FILES["DRV-AL"].append({"id": "a2", "name": "8800003 BOL.pdf", "mimeType": "application/pdf",
                        "createdTime": (datetime.now(timezone.utc) - timedelta(days=5)).isoformat().replace("+00:00", "Z")})
r = bol_watch.scan(force=True)
check(r["no_load"] == 1 and q("SELECT result FROM drive_bol_files WHERE drive_file_id = 'a2'")[0]["result"] == "no_load", "no load with that # yet")
late = mk("8800003", today - timedelta(days=7))
r = bol_watch.scan(force=True)
check(not q("SELECT 1 FROM bols WHERE load_id = %s", late), "a normal look doesn't take it again")
from fastapi.testclient import TestClient  # noqa: E402

from app.web import app  # noqa: E402
cl = TestClient(app)
from tests._auth import login as _login  # v5.0: email + password, then the authenticator code
_login(cl)
r = cl.post("/bols/drive-rescan", follow_redirects=True)
check(q("SELECT status FROM bols WHERE load_id = %s", late)[0]["status"] == "accepted"
      and q("SELECT result FROM drive_bol_files WHERE drive_file_id = 'a2'")[0]["result"] == "accepted" and "Looked again" in r.text,
      "Look again: tries it again - now matched and accepted")
check("Look again in the Drive BOL folders" in cl.get("/bols").text, "BOLs page: the Look again button")
check(len(q("SELECT * FROM bols")) == 3, "Look again doesn't take the same file twice")

# ------------------------------------------------------------------ opening it = Google Drive
bid = q("SELECT id FROM bols WHERE load_id = %s", old_load)[0]["id"]
r = cl.get(f"/bols/{bid}/file", follow_redirects=False)
check(r.status_code == 302 and r.headers["location"] == "https://drive.google.com/file/d/a1/view", "Open → the file in Google Drive")
r = cl.get(f"/bols/{bid}/file?download=1", follow_redirects=False)
check("export=download" in r.headers["location"] and "a1" in r.headers["location"], "⬇ → Drive download")
h = cl.get("/bols?tab=all").text + cl.get(f"/loads/{old_load}").text
check("in Drive ↗" in h or "opens in Google Drive" in h, "pages say it opens in Drive")
data, problems = money.bol_zip([old_load])
import zipfile  # noqa: E402
names = zipfile.ZipFile(io.BytesIO(data)).namelist()
check(any(n.endswith(".pdf") and "8800002" in n for n in names) and DOWNLOADS == ["a1"], "Factoring BOLs zip takes it from Drive")

# ------------------------------------------------------------------ an old load (before the BOL rule) whose BOL is found today
ws_old = money.week_start(today - timedelta(days=21))
legacy = mk("8800009", ws_old + timedelta(days=1), delivered_at=datetime.combine(ws_old + timedelta(days=2), datetime.min.time(), TZ) + timedelta(hours=12))   # 5.3.19: any day of the week
lw = money.load_week(legacy)
check(lw["week"] == ws_old and lw["bol_legacy"], "old load without a BOL: on the check of its week (by delivery)")
with db.conn() as c:
    sd = c.execute("SELECT id FROM stops WHERE load_id = %s AND kind = 'drop'", (legacy,)).fetchone()["id"]
    c.execute("INSERT INTO bols (load_id, stop_id, source, status, decided_at) VALUES (%s, %s, 'drive', 'accepted', now())", (legacy, sd))
lw = money.load_week(legacy)
check(lw["week"] == ws_old and not lw["bol_legacy"] and lw["bol_at"] is not None,
      "its BOL found today doesn't push it onto this week's check")
check(legacy not in [x["id"] for x in money.waiting_loads(ws_old, al)], "not listed as waiting for a BOL either")
check(legacy not in [x["id"] for x in money.fact_ready()], "delivered long before the BOL rule: not on Factoring's Ready list")
recent = mk("8800010", today - timedelta(days=5), delivered_at=datetime.now(TZ) - timedelta(days=4))
with db.conn() as c:
    sd = c.execute("SELECT id FROM stops WHERE load_id = %s AND kind = 'drop'", (recent,)).fetchone()["id"]
    c.execute("INSERT INTO bols (load_id, stop_id, source, status, decided_at) VALUES (%s, %s, 'drive', 'accepted', now())", (recent, sd))
check(recent in [x["id"] for x in money.fact_ready()], "delivered just before the rule: on Ready to upload once its BOL is in")
# ------------------------------------------------------------------ v4.6.15: a Drive BOL taken before 4.6.12 (no Drive file on it)
with db.conn() as c:
    c.execute("UPDATE bols SET drive_file_id = NULL WHERE id = %s", (bid,))
r = cl.get(f"/bols/{bid}/file", follow_redirects=False)
check(r.status_code == 302 and r.headers["location"].endswith("/d/a1/view")
      and q("SELECT drive_file_id FROM bols WHERE id = %s", bid)[0]["drive_file_id"] == "a1", "old Drive BOL: its file found again, opens in Drive")
with db.conn() as c:
    c.execute("UPDATE bols SET drive_file_id = NULL WHERE source = 'drive'")
db.init_schema()
check(not q("""SELECT 1 FROM bols b JOIN drive_bol_files f ON f.bol_id = b.id WHERE b.source = 'drive' AND b.drive_file_id IS NULL"""),
      "the update fills them all in once (every one the app saw in Drive)")
print("ALL PASS")
