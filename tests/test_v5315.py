"""
v5.3.15 tests (owner, 11/05): a load's page → ⋯ → 🔀 Combine with another load… (a row that was assigned by mistake).
"A document of another load" → its PDF becomes a document (BOL PU…) of the other load, its BOLs / documents / chat move
along, it goes away, the other load doesn't change; "the same load — a newer rate con" → the usual merge. Blocked on a
paid check / uploaded to factoring; "it was sent to <driver>" is shown. All data is made up.

    DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/t_v5315 python -m tests.test_v5315
"""
import html as _html
import io
import os
import re
import sys
import tempfile
from datetime import timedelta

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols5315-")
os.environ["LOADDOCS_DIR"] = tempfile.mkdtemp(prefix="docs5315-")
for _k in ("GEMINI_API_KEY", "MAPS_PROVIDER", "SMS_URL", "TEST_MODE", "BOL_WATCH_FOLDER_ID", "TELEGRAM_BOT_TOKEN", "MAIL_USER"):
    os.environ.pop(_k, None)

import httpx  # noqa: E402

from app import bols, db, driverapp, drive, loaddocs, money  # noqa: E402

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


def pdf() -> bytes:
    from pypdf import PdfWriter
    w = PdfWriter()
    w.add_blank_page(612, 792)
    b = io.BytesIO()
    w.write(b)
    return b.getvalue()


drive.download = lambda fid: pdf()
db.init_schema()
T = money.today()
with db.conn() as c:
    c.execute("TRUNCATE load_docs, bols, chat_messages, driver_messages, stops, loads, files, drivers, settlements RESTART IDENTITY CASCADE")
    c.execute("INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
    aram = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Aram Testman', 'f-a') RETURNING id").fetchone()["id"]

    def load(bill, rate, drop=True):
        lid = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, broker_name)
                           VALUES (%s, %s, %s, %s, %s, 'MADE UP LOGISTICS') RETURNING id""", (aram, bill, T, T + timedelta(days=1), rate)).fetchone()["id"]
        c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 1, 'pickup', 'CENTER', 'CO', %s)", (lid, T))
        if drop:
            c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 2, 'drop', 'TOPEKA', 'KS', %s)", (lid, T + timedelta(days=1)))
        return lid
    L1 = load("47480", 1350)
    W = load("47480-BOL", 0)                    # the pickup BOL, assigned to the driver by mistake
    S = load("47480-REV", 1400)                 # a revised rate con read as its own load
    F = load("51000", 900)                      # uploaded to factoring
    P = load("52000", 800)                      # on a paid check
    for fid, lid in (("F-W", W), ("F-S", S)):
        c.execute("""INSERT INTO files (drive_file_id, driver_id, name, status, load_id, folder_id, uploaded_at)
                     VALUES (%s, %s, %s, 'done', %s, 'f-a', now())""", (fid, aram, f"CENTER CO-TOPEKA KS {fid}.pdf", lid))
    c.execute("INSERT INTO driver_messages (driver_id, load_id, channel, kind, ok) VALUES (%s, %s, 'telegram', 'load', TRUE)", (aram, W))
    c.execute("INSERT INTO chat_messages (driver_id, load_id, direction, kind, body) VALUES (%s, %s, 'in', 'text', 'loaded, BOL attached')", (aram, W))
    c.execute("UPDATE loads SET factored_at = now(), delivered_at = now(), loaded_at = now() WHERE id = %s", (F,))
wdrop = q("SELECT id FROM stops WHERE load_id = %s AND kind = 'drop'", W)[0]["id"]
bW = bols.create(load_id=W, stop_id=wdrop, driver_id=aram, source="telegram", sender="@aram", files=[(pdf(), "bol.pdf", "application/pdf")])
dW = loaddocs.create(load_id=W, kind="lumper", stop_id=None, title=None, amount="80", driver_id=aram, user_id=None, source="telegram",
                     files=[(pdf(), "l.pdf", "application/pdf")])
with db.conn() as c:            # P has its BOL, so it's on a check
    c.execute("""INSERT INTO settings (key, value) VALUES ('pay_bol_rule_from', '2020-01-01T00:00:00-06:00')
                 ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""")
    pd = c.execute("SELECT id FROM stops WHERE load_id = %s AND kind = 'drop'", (P,)).fetchone()["id"]
    c.execute("INSERT INTO bols (load_id, stop_id, source, status, decided_at) VALUES (%s, %s, 'upload', 'accepted', now())", (P, pd))
    c.execute("UPDATE loads SET loaded_at = now(), delivered_at = now() WHERE id = %s", (P,))
wk = money.load_week(P)["week"]
assert wk, "P should be on a check"
money.get_settlement(aram, wk, create=True)
with db.conn() as c:
    c.execute("UPDATE settlements SET paid_at = now() WHERE driver_id = %s AND week_start = %s", (aram, wk))
before = q("SELECT rate_usd, pickup_date, drop_date FROM loads WHERE id = %s", L1)[0]

from fastapi.testclient import TestClient  # noqa: E402
from app.web import app  # noqa: E402
from tests._auth import login as _login  # noqa: E402
cl = TestClient(app, headers={"Origin": "http://testserver"})
_login(cl)

# ---- the box on the load page
h = cl.get(f"/loads/{W}").text
check('data-reveal="combine"' in h and "🔀 Combine with another load…" in h and 'id="combine" hidden' in h, "⋯ → 🔀 Combine with another load… (a box under the title)")
box = h[h.index('id="combine"'):h.index("</section>", h.index('id="combine"'))]
opt = re.search(r'<option value="%d"[^>]*>([^<]*)</option>' % L1, box)
check(opt and 'data-tag="same load #"' in opt.group(0) and " selected" in opt.group(0) and opt.group(1) == "47480 · Aram Testman · Center CO → Topeka KS",
      f"the load with the same load # is picked already ({opt and opt.group(1)})")
check('name="page" value="1"' in box and '<option value="pu_bol" selected>BOL PU</option>' in box, "What is it: BOL PU")
check(re.search(r"It was sent to Aram Testman on \w{3} \d\d/\d\d</strong> — he still has it", box), "it says it was sent to the driver")
check(f'<option value="{W}"' not in box, "the load itself isn't in the list")

# ---- the Unassigned route still refuses a load with a driver (only the page may)
r = cl.post(f"/loads/{W}/attach", data={"what": "doc", "target": L1, "kind": "pu_bol"})
check("Only a row without a driver" in r.text and q("SELECT 1 FROM loads WHERE id = %s", W), "without page=1: refused as before")

# ---- combine as a document
r = cl.post(f"/loads/{W}/attach", data={"what": "doc", "target": L1, "kind": "pu_bol", "page": "1", "next": f"/loads/{W}"})
check(r.url.path == f"/loads/{L1}" and "Combined into load 47480 as BOL PU" in r.text and "Its BOLs, documents and chat moved along." in r.text,
      "combined: the other load's page opens with the message")
check(not q("SELECT 1 FROM loads WHERE id = %s", W), "the wrong load is gone")
docs = {d["kind"]: d for d in q("SELECT * FROM load_docs WHERE load_id = %s", L1)}
check(set(docs) == {"pu_bol", "lumper"} and docs["lumper"]["id"] == dW and float(docs["lumper"]["amount"]) == 80,
      "its PDF is the other load's BOL PU, and its lumper receipt moved along")
b = bols.get(bW)
l1drop = q("SELECT id FROM stops WHERE load_id = %s AND kind = 'drop'", L1)[0]["id"]
check(b and b["load_id"] == L1 and b["stop_id"] == l1drop, "its BOL moved along (on the other load's drop)")
check(q("SELECT load_id FROM chat_messages WHERE body = 'loaded, BOL attached'")[0]["load_id"] == L1, "its chat line moved along")
f = q("SELECT * FROM files WHERE drive_file_id = 'F-W'")[0]
check(f["status"] == "ignored" and f["load_id"] is None and f["doc_load_id"] == L1 and f["doc_name"] == "47480 BOL PU.pdf" and f["rename_wanted"],
      "its PDF: not a rate con anymore; renamed \"47480 BOL PU.pdf\" in Drive")
check(q("SELECT rate_usd, pickup_date, drop_date FROM loads WHERE id = %s", L1)[0] == before, "the other load didn't change")

# ---- blocked
h = cl.get(f"/loads/{F}").text
check('Can\'t combine it: It was uploaded to factoring - undo "uploaded to factoring" (⋯ menu) first.' in h, "uploaded to factoring: the box says what to undo")
r = cl.post(f"/loads/{F}/attach", data={"what": "doc", "target": L1, "kind": "pu_bol", "page": "1"})
check(q("SELECT 1 FROM loads WHERE id = %s", F) and "uploaded to factoring" in r.text, "…and it's refused")
h = cl.get(f"/loads/{P}").text
check("already marked paid - Undo paid on Settlements first." in h, "on a paid check: the box says so")
r = cl.post(f"/loads/{P}/attach", data={"what": "same", "target": L1, "page": "1"})
check(q("SELECT 1 FROM loads WHERE id = %s", P) and "already marked paid" in r.text, "…merging is refused too")

# ---- the same load (a newer rate con)
r = cl.post(f"/loads/{S}/attach", data={"what": "same", "target": L1, "page": "1", "next": f"/loads/{S}"})
check(r.url.path == f"/loads/{L1}" and "Merged into load 47480" in r.text and not q("SELECT 1 FROM loads WHERE id = %s", S)
      and q("SELECT load_id FROM files WHERE drive_file_id = 'F-S'")[0]["load_id"] == L1, "the same load: merged, the other load's page opens")

js = open("app/static/app.js").read()
check("'.row-menu-pop [data-reveal], .more-pop [data-reveal]'" in js, "the ⋯ menu closes when the box opens")
V = driverapp.VERSION
check(tuple(map(int, V.split("."))) >= (5, 3, 15) and f"?v={V}" in open("app/templates/base.html").read()
      and f"ft-static-{V}" in open("app/static/sw.js").read(), "version 5.3.15 or later")

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
