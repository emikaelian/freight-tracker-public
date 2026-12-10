"""
v5.3.13 tests (owner, 11/05): BOL PU.
- Unassigned → ⋮ → "It's not a new load…": a PDF read as a load that is really a document of another load (a BOL from
  the pickup…) → that load's Documents (kind BOL PU); the load's rate / dates / stops don't change; the row is gone; the PDF
  is never read again and isn't a rate con anywhere; the collector moves it to the driver's folder as "<load #> BOL PU.pdf".
  Or "the same load — a newer rate con" → the usual merge.
- BOLs page (📎 BOL PU…) and the load page (accepted BOL → "Not the delivery BOL → BOL PU"): a driver's BOL → Documents;
  the stop waits for its BOL again; a load Delivered because of it goes back to Loaded. The driver isn't told.
All data is made up.

    DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/t_v5313 python -m tests.test_v5313
"""
import io
import os
import sys
import tempfile
from datetime import timedelta

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols5313-")
os.environ["LOADDOCS_DIR"] = tempfile.mkdtemp(prefix="docs5313-")
os.environ["CHAT_DIR"] = tempfile.mkdtemp(prefix="chat5313-")
for _k in ("GEMINI_API_KEY", "MAPS_PROVIDER", "SMS_URL", "TEST_MODE", "BOL_WATCH_FOLDER_ID", "TELEGRAM_BOT_TOKEN", "MAIL_USER"):
    os.environ.pop(_k, None)

from app import bols, collector, db, driverapp, drive, loaddocs, loadstore, money, telegram  # noqa: E402

FAILS = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


def q(sql, *a):
    with db.conn() as c:
        return c.execute(sql, a).fetchall()


def pdf(pages=1) -> bytes:
    from pypdf import PdfWriter
    w = PdfWriter()
    for _ in range(pages):
        w.add_blank_page(612, 792)
    b = io.BytesIO()
    w.write(b)
    return b.getvalue()


DL = []
drive.download = lambda fid: (DL.append(fid) or pdf(2))
MOVES = []
drive.update_file = lambda fid, folder_id=None, name=None: (MOVES.append((fid, folder_id, name)) or {"webViewLink": f"https://drive/{fid}"})

db.init_schema()
T = money.today()
with db.conn() as c:
    c.execute("TRUNCATE load_docs, bols, chat_messages, stops, loads, files, drivers RESTART IDENTITY CASCADE")
    c.execute("INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
    aram = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Aram Testman', 'folder-aram') RETURNING id").fetchone()["id"]

    def load(drv, bill, rate, puc="NORTH PLATTE", drc="SCHILLER PARK"):
        lid = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, broker_name)
                           VALUES (%s, %s, %s, %s, %s, 'MADE UP LOGISTICS') RETURNING id""",
                        (drv, bill, T, T + timedelta(days=1), rate)).fetchone()["id"]
        c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 1, 'pickup', %s, 'NE', %s)", (lid, puc, T))
        c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 2, 'drop', %s, 'IL', %s)", (lid, drc, T + timedelta(days=1)))
        return lid
    L1 = load(aram, "4815162", 1350)
    U = load(None, "4815162", 0, drc="")                       # the pickup BOL, read as a load
    U2 = load(None, "9900111", 1400)                            # a revised rate con with another number
    for fid, lid in (("F-U", U), ("F-U2", U2)):
        c.execute("""INSERT INTO files (drive_file_id, driver_id, name, status, load_id, folder_id, uploaded_at)
                     VALUES (%s, NULL, %s, 'done', %s, 'folder-unassigned', now())""", (fid, f"scan {fid}.pdf", lid))
before = q("SELECT rate_usd, pickup_date, drop_date FROM loads WHERE id = %s", L1)[0]

import html as _html  # noqa: E402
import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from app.web import app  # noqa: E402
_text = httpx.Response.text
httpx.Response.text = property(lambda self: _html.unescape(_text.fget(self)))
from tests._auth import login as _login  # noqa: E402
cl = TestClient(app, headers={"Origin": "http://testserver"})
_login(cl)

# ---- the Unassigned page
h = cl.get("/loads?tab=unassigned").text
check("📎 It's not a new load…" in h and f'action="/loads/{U}/attach"' in h and "data-what-form" in h, "Unassigned ⋮ → It's not a new load… (a panel under the row)")
i = h.index(f'action="/loads/{U}/attach"')
part = h[i:h.index("</form>", i)]
import re as _re  # noqa: E402
opt = _re.search(r'<option value="%d"[^>]*>([^<]*)</option>' % L1, part)
check(opt is not None and 'data-tag="same load #"' in opt.group(0) and " selected" in opt.group(0)
      and opt.group(1) == "4815162 · Aram Testman · North Platte NE → Schiller Park IL",
      f"the load with the same load # is picked already, with its driver and route ({opt and opt.group(1)})")
check('<option value="pu_bol" selected>BOL PU</option>' in part, "What is it: BOL PU first and picked")

# ---- errors
r = cl.post(f"/loads/{U}/attach", data={"what": "doc", "target": "", "kind": "pu_bol"})
check("Pick the load it belongs to." in r.text and q("SELECT 1 FROM loads WHERE id = %s", U), "no load picked: says so, nothing changes")
r = cl.post(f"/loads/{L1}/attach", data={"what": "doc", "target": U, "kind": "pu_bol"})
check("Only a row without a driver" in r.text, "a load with a driver can't be attached somewhere else")

# ---- attach as a document
r = cl.post(f"/loads/{U}/attach", data={"what": "doc", "target": L1, "kind": "pu_bol"})
check(f"Attached to load 4815162 as BOL PU" in r.text and "4815162 BOL PU.pdf" in r.text, "attached: the message names the load and the Drive name")
check(not q("SELECT 1 FROM loads WHERE id = %s", U), "the wrong row left Unassigned (deleted)")
d = q("SELECT * FROM load_docs WHERE load_id = %s", L1)
check(len(d) == 1 and d[0]["kind"] == "pu_bol" and d[0]["pages"] == 2 and d[0]["source"] == "office" and loaddocs.pdf_path(d[0]["id"]).exists(),
      "the PDF is in the load's Documents as BOL PU (2 pages)")
after = q("SELECT rate_usd, pickup_date, drop_date FROM loads WHERE id = %s", L1)[0]
check(after == before and len(q("SELECT 1 FROM stops WHERE load_id = %s", L1)) == 2, "the load's rate, dates and stops didn't change")
f = q("SELECT * FROM files WHERE drive_file_id = 'F-U'")[0]
check(f["status"] == "ignored" and f["load_id"] is None and f["doc_load_id"] == L1 and f["doc_name"] == "4815162 BOL PU.pdf"
      and f["target_folder_id"] == "folder-aram" and f["rename_wanted"], "the PDF: not a rate con anymore, waiting to move + be renamed")
check("F-U" not in [x["drive_file_id"] for x in collector.pending_files()], "it is never read again")
check("F-U" not in [x["drive_file_id"] for x in loadstore.desired_file_names([L1])], "it isn't the load's rate con (name, send, factoring)")
h = cl.get(f"/loads/{L1}").text
check("BOL PU" in h and "BOL PU, lumper, scale ticket" in h, "the load page shows it in Documents")

# ---- the collector moves + renames it in Drive (once)
MOVES.clear()
collector.apply_drive_changes()
check(("F-U", "folder-aram", "4815162 BOL PU.pdf") in MOVES, f"Drive: moved to the driver's folder as \"4815162 BOL PU.pdf\" ({MOVES})")
f = q("SELECT * FROM files WHERE drive_file_id = 'F-U'")[0]
check(f["folder_id"] == "folder-aram" and f["name"] == "4815162 BOL PU.pdf" and not f["rename_wanted"], "…and the app knows it")
MOVES.clear()
collector.apply_drive_changes()
check(not [m for m in MOVES if m[0] == "F-U"], "nothing more to do next time")

# ---- the same load (a newer rate con) → the usual merge
r = cl.post(f"/loads/{U2}/attach", data={"what": "same", "target": L1})
check("Merged into load 4815162" in r.text and not q("SELECT 1 FROM loads WHERE id = %s", U2)
      and q("SELECT load_id FROM files WHERE drive_file_id = 'F-U2'")[0]["load_id"] == L1, "the same load: merged (its PDF is the load's newest rate con)")

# ---- BOLs from the driver
with db.conn() as c:
    drop = c.execute("SELECT id FROM stops WHERE load_id = %s AND kind = 'drop'", (L1,)).fetchone()["id"]
b1 = bols.create(load_id=L1, stop_id=drop, driver_id=aram, source="telegram", sender="@aram", files=[(pdf(), "bol.pdf", "application/pdf")])
h = cl.get("/bols").text
check(f'data-reveal="pu-{b1}"' in h and f'action="/bols/{b1}/to-docs"' in h and "📎 BOL PU…" in h, "BOLs page: 📎 BOL PU… on a driver's BOL")
r = cl.post(f"/bols/{b1}/to-docs", data={"kind": "pu_bol", "next": "/bols"})
d = q("SELECT * FROM load_docs WHERE load_id = %s AND source = 'telegram'", L1)
check(not bols.get(b1) and len(d) == 1 and d[0]["kind"] == "pu_bol" and d[0]["driver_id"] == aram,
      "moved: gone from BOLs, in Documents as BOL PU from the driver (Telegram)")
check("Moved to load 4815162's Documents as BOL PU" in r.text and "The stop waits for its BOL" in r.text, "the message says so")
check(q("SELECT delivered_at FROM loads WHERE id = %s", L1)[0]["delivered_at"] is None, "a BOL that was waiting: the load's status doesn't change")

# accepted by mistake → the load page button → back to Loaded
b2 = bols.create(load_id=L1, stop_id=drop, driver_id=aram, source="telegram", sender="@aram", files=[(pdf(), "bol.pdf", "application/pdf")])
with db.conn() as c:
    c.execute("""INSERT INTO chat_messages (driver_id, load_id, direction, kind, bol_id) VALUES (%s, %s, 'in', 'bol', %s)""", (aram, L1, b2))
bols.accept(b2)
check(q("SELECT delivered_at FROM loads WHERE id = %s", L1)[0]["delivered_at"] is not None, "(accepted: the load became Delivered)")
h = cl.get(f"/loads/{L1}").text
check(f'action="/bols/{b2}/to-docs"' in h and "Not the delivery BOL → BOL PU" in h, "load page: an accepted BOL has 📎 Not the delivery BOL → BOL PU")
r = cl.post(f"/bols/{b2}/to-docs", data={"kind": "pu_bol", "next": f"/loads/{L1}#bol"})
st = q("SELECT loaded_at, delivered_at FROM loads WHERE id = %s", L1)[0]
check(st["delivered_at"] is None and st["loaded_at"] is not None and "The load is back to Loaded." in r.text, "…moved: the load is back to Loaded, waiting for its BOL")
m = q("SELECT * FROM chat_messages WHERE id = (SELECT max(id) FROM chat_messages)")[0]
check(m["kind"] == "file" and m["bol_id"] is None and m["file_name"] == "BOL PU.pdf", "its line in the chat stays, as a file")

# a BOL found in a Drive BOL folder has no file in the app: no button, refused
with db.conn() as c:
    b3 = c.execute("""INSERT INTO bols (load_id, stop_id, driver_id, source, status, drive_file_id) VALUES (%s, %s, %s, 'drive', 'review', 'DRV-1')
                      RETURNING id""", (L1, drop, aram)).fetchone()["id"]
h = cl.get("/bols").text
check(f'data-reveal="pu-{b3}"' not in h, "a Drive-folder BOL: no BOL PU button")
r = cl.post(f"/bols/{b3}/to-docs", data={"kind": "pu_bol"})
check(bols.get(b3) is not None and "no file in the app" in r.text, "…and refused if asked anyway")

# ---- the driver can send a BOL PU himself (Telegram 📎 Other document / driver app)
check(list(loaddocs.KINDS)[0] == "pu_bol" and loaddocs.KINDS["pu_bol"] == "BOL PU", "BOL PU is a document kind (first in the lists)")
src = open("app/schema.sql").read()
check(src.count("CHECK (kind IN ('pu_bol', 'lumper', 'scale', 'times', 'receipt', 'photos', 'other'))") == 2, "both copies of the kind rule allow it")

V = driverapp.VERSION
check(tuple(map(int, V.split("."))) >= (5, 3, 13) and f"?v={V}" in open("app/templates/base.html").read()
      and f"ft-static-{V}" in open("app/static/sw.js").read(), "version 5.3.13 or later")

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
