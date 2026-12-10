"""
v5.2 tests: the scanner in the driver app - BOLs and other documents (lumper receipt, scale ticket, in/out times,
receipt, photos, other) sent from the phone, retries never saved twice, BOL status / rejected reason / Scan again on the
driver's load page, the office Documents card (open = seen, change, add to charges, remove, upload), "New documents"
on the BOLs page and in the menu count, who may do what. All data is made up.
(The camera / OpenCV part runs in the phone's browser: tests/scan_browser_check.py drives it with a fake camera.)

    DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/t_v52 python -m tests.test_v52
"""
import io
import json
import os
import re
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

DATA = tempfile.mkdtemp(prefix="ft-v52-")
os.environ["BOL_DIR"] = os.path.join(DATA, "bols")
os.environ["LOADDOCS_DIR"] = os.path.join(DATA, "load-docs")
os.environ["RC_DIR"] = os.path.join(DATA, "ratecons")
os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ.setdefault("ADMIN_USER", "admin")
for _k in ("TEST_MODE", "GEMINI_API_KEY", "MAPS_PROVIDER", "TELEGRAM_BOT_TOKEN", "MAIL_USER", "MAIL_PASSWORD"):
    os.environ.pop(_k, None)

import html as _html  # noqa: E402
import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from PIL import Image, ImageDraw  # noqa: E402

from app import auth, bols, config, db, driverapp, loaddocs, money  # noqa: E402
from tests import _auth  # noqa: E402

_text = httpx.Response.text
httpx.Response.text = property(lambda self: _html.unescape(_text.fget(self)))
from app.web import app  # noqa: E402

FAILS = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


def jpeg(text="BILL OF LADING", size=(850, 1100)):
    im = Image.new("RGB", size, "white")
    ImageDraw.Draw(im).text((40, 40), text, fill="black")
    out = io.BytesIO()
    im.save(out, "JPEG", quality=80)
    return out.getvalue()


def pages(n=1, text="page"):
    return [("pages", (f"p{i:02d}.jpg", jpeg(f"{text} {i}"), "image/jpeg")) for i in range(1, n + 1)]


def as_driver(driver_id):
    """A client signed in as that driver (the account is made the way an invite + Face ID makes it)."""
    uid = driverapp.ensure_user(driver_id)
    with db.conn() as c:
        c.execute("UPDATE users SET driver_ready_at = now(), app_off_at = NULL WHERE id = %s", (uid,))
    cl = TestClient(app, headers={"Origin": "http://testserver"})
    u = auth.get_user(uid)
    from itsdangerous import TimestampSigner
    import base64
    import time
    raw = TimestampSigner(config.SECRET_KEY).sign(base64.b64encode(json.dumps(
        {"uid": uid, "sv": u["session_version"], "last": int(time.time())}).encode())).decode()
    cl.cookies.set("freight_session", raw)
    return cl, uid


# ====================================================================== made-up data
db.init_schema()
with db.conn() as c:
    c.execute("TRUNCATE login_events, user_passkeys, user_trusted_devices, user_recovery_codes, users, role_permissions, roles "
              "RESTART IDENTITY CASCADE")
    c.execute("TRUNCATE loads, drivers, trucks, files RESTART IDENTITY CASCADE")
    c.execute("DELETE FROM settings WHERE key LIKE 'driver_%%'")
    c.execute("""INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""")
auth._READY["done"] = False      # noqa: SLF001
auth._IP_TRIES.clear()           # noqa: SLF001
auth.forget_roles()
driverapp._CACHE["at"] = 0.0     # noqa: SLF001
T = money.today()
with db.conn() as c:
    sam = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Sam Testdriver', 'f-s') RETURNING id").fetchone()["id"]
    kim = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Kim Otherdriver', 'f-k') RETURNING id").fetchone()["id"]

    def load(d, bill, drops=1):
        lid = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, loaded_at)
                           VALUES (%s, %s, %s, %s, 1777, now()) RETURNING id""", (d, bill, T - timedelta(days=1), T)).fetchone()["id"]
        c.execute("""INSERT INTO stops (load_id, seq, kind, location_name, address, city, state, stop_date)
                     VALUES (%s, 1, 'pickup', 'Shipper Inc', '1 Test St, Denver, CO', 'Denver', 'CO', %s)""", (lid, T - timedelta(days=1)))
        for i in range(drops):
            c.execute("""INSERT INTO stops (load_id, seq, kind, location_name, address, city, state, stop_date)
                         VALUES (%s, %s, 'drop', %s, '2 Sample Ave, Dallas, TX', 'Dallas', 'TX', %s)""",
                      (lid, i + 2, f"Receiver {i + 1}", T))
        c.execute("INSERT INTO driver_messages (driver_id, load_id, channel, kind, ok) VALUES (%s, %s, 'email', 'load', TRUE)", (d, lid))
        return lid
    one = load(sam, "SAM-ONE")
    two = load(sam, "SAM-TWO", drops=2)
    kims = load(kim, "KIM-ONE")
    st = {r["kind"] + str(r["seq"]): r["id"] for r in c.execute("SELECT id, kind, seq FROM stops WHERE load_id = %s", (two,)).fetchall()}
    one_drop = c.execute("SELECT id FROM stops WHERE load_id = %s AND kind = 'drop'", (one,)).fetchone()["id"]

with TestClient(app, headers={"Origin": "http://testserver"}) as oc:
    _auth.login(oc)
    dc, duid = as_driver(sam)
    kc, _ = as_driver(kim)

    # ------------------------------------------------------------------ the driver's load page
    r = dc.get(f"/d/loads/{two}")
    check(r.status_code == 200 and r.text.count("Scan BOL") == 2 and f"/d/loads/{two}/scan?what=bol&stop={st['drop2']}" in r.text,
          "load page: Scan BOL on each drop")
    check("One BOL for all stops" in r.text and "/scan?what=bol&stop=all" in r.text, "2 drops: One BOL for all stops")
    check("Other documents" in r.text and f"/d/loads/{two}/scan?what=doc" in r.text, "Other documents with ＋ Add")
    check("One BOL for all stops" not in dc.get(f"/d/loads/{one}").text, "1 drop: no 'all stops' button")

    # ------------------------------------------------------------------ the scanner page
    r = dc.get(f"/d/loads/{two}/scan?what=bol&stop={st['drop3']}")
    cfg = json.loads(_html.unescape(re.search(r"data-cfg='([^']+)'", r.text).group(1)))
    check(r.status_code == 200 and cfg["stop"] == str(st["drop3"]) and cfg["post"] == f"/d/loads/{two}/bols"
          and cfg["cv"].startswith("/static/vendor/opencv/") and "Drop 2" in r.text, "scanner page for one drop")
    check("scan.js?v=" in r.text and 'data-start="photos"' in r.text and "data-step=\"camera\"" in r.text,
          "camera, Pick from photos, the scanner script")
    cfg = json.loads(_html.unescape(re.search(r"data-cfg='([^']+)'", dc.get(f"/d/loads/{two}/scan?what=bol").text).group(1)))
    check(cfg["stop"] == str(st["drop2"]), "no stop given: the first drop without a BOL")
    cfg = json.loads(_html.unescape(re.search(r"data-cfg='([^']+)'", dc.get(f"/d/loads/{two}/scan?what=bol&stop=all").text).group(1)))
    check(cfg["stop"] == "all", "stop=all: one BOL for every stop")
    r = dc.get(f"/d/loads/{two}/scan?what=doc")
    check(all(x in r.text for x in ("Lumper receipt", "Scale ticket", "In / out times", "Receipt", "Photos", "Other",
                                    "For which stop?", "Whole load", 'name="amount"')), "document setup: types, stop, amount")
    check("isn't in your app" in dc.get(f"/d/loads/{kims}/scan").text, "another driver's load: no scanner")
    for path in ("/static/scan.js", "/static/outbox.js", "/static/vendor/opencv/opencv-4.12.0.js", "/static/vendor/opencv/LICENSE"):
        check(dc.get(path).status_code == 200, f"{path} is served by the app (no outside site)")

    # ------------------------------------------------------------------ sending a BOL
    r = dc.post(f"/d/loads/{two}/bols", data={"stop": str(st["drop2"]), "ref": "ref-bol-0001"}, files=pages(2, "BOL"))
    j = r.json()
    check(r.status_code == 200 and j["ok"] and not j["dup"], "BOL sent from the app")
    b = bols.get(j["id"])
    check(b["source"] == "app" and b["status"] == "review" and b["driver_id"] == sam and b["stop_id"] == st["drop2"]
          and b["pages"] == 2 and b["user_id"] == duid and b["client_ref"] == "ref-bol-0001",
          "saved for review: from the app, his, that stop, 2 pages in one PDF")
    check(bols.pdf_path(j["id"]).read_bytes()[:5] == b"%PDF-", "the pages became one PDF on the server")
    r = dc.post(f"/d/loads/{two}/bols", data={"stop": str(st["drop2"]), "ref": "ref-bol-0001"}, files=pages(2, "BOL"))
    with db.conn() as c:
        n = c.execute("SELECT count(*) AS n FROM bols WHERE load_id = %s", (two,)).fetchone()["n"]
    check(r.json()["dup"] and r.json()["id"] == j["id"] and n == 1, "the same send again (no signal, retried): saved once")
    r = dc.get(f"/d/loads/{two}")
    check("BOL sent" in r.text and r.text.count("Scan BOL") == 1, "load page: BOL sent on that drop, Scan BOL left on the other")
    check("BOL sent" in dc.get(f"/d/loads/{two}?sent=bol").text and "dispatch will check it" in dc.get(f"/d/loads/{two}?sent=bol").text,
          "after sending: 'BOL sent - dispatch will check it'")
    check("sends by itself" in dc.get(f"/d/loads/{two}?queued=1").text, "no signal: 'saved on your phone, sends by itself'")
    r = dc.post(f"/d/loads/{two}/bols", data={"stop": "", "ref": "ref-bol-0002"}, files=pages(1))
    check(r.status_code == 400 and "which stop" in r.json()["error"], "2 drops, no stop: refused")
    r = dc.post(f"/d/loads/{one}/bols", data={"stop": "", "ref": "ref-bol-0003"}, files=pages(1))
    check(r.status_code == 200 and bols.get(r.json()["id"])["stop_id"] == one_drop, "1 drop: the stop is that drop")
    r = dc.post(f"/d/loads/{two}/bols", data={"stop": str(st["drop3"]), "ref": "ref-bol-0004"}, files=[("pages", ("x.jpg", b"", "image/jpeg"))])
    check(r.status_code == 400, "no pages: refused")
    r = dc.post(f"/d/loads/{two}/bols", data={"stop": str(st["drop3"])}, files=[("pages", ("x.txt", b"hello", "text/plain"))])
    check(r.status_code == 400, "not a picture: refused")
    r = kc.post(f"/d/loads/{two}/bols", data={"stop": str(st["drop3"])}, files=pages(1))
    check(r.status_code == 404, "another driver can't send to Sam's load")
    r = oc.post(f"/d/loads/{two}/bols?driver={sam}", data={"stop": str(st["drop3"])}, files=pages(1))
    with db.conn() as c:
        nb = c.execute("SELECT count(*) AS n FROM bols WHERE load_id = %s", (two,)).fetchone()["n"]
    check((r.status_code == 403 or "don't have access" in r.text) and nb == 1, "View as driver is read only (can't send)")
    r = TestClient(app, headers={"Origin": "http://testserver"}).post(f"/d/loads/{two}/bols", data={"stop": "all"}, files=pages(1),
                                                                   follow_redirects=False)
    check(r.status_code in (303, 401), "signed out: not saved")

    # ------------------------------------------------------------------ office decides: the driver sees it
    bols.reject(j["id"], "Page 2 is cut off - please scan again")
    r = dc.get(f"/d/loads/{two}")
    check("BOL rejected" in r.text and "Page 2 is cut off" in r.text and "Scan again" in r.text,
          "rejected: the reason and Scan again on that drop")
    r = dc.post(f"/d/loads/{two}/bols", data={"stop": "all", "ref": "ref-bol-solo"}, files=pages(1))
    sb = bols.get(r.json()["id"])
    check(sb["all_stops"] and sb["stop_id"] == st["drop2"], "One BOL for all stops: saved as a SOLO BOL")
    r = dc.get(f"/d/loads/{two}")
    stops_part = r.text.split("Other documents")[0]
    check(stops_part.count('dapp-bol rv') == 2 and "Scan BOL" not in stops_part and "Scan again" not in stops_part,
          "SOLO BOL waiting: every drop shows BOL sent, no Scan buttons")
    bols.accept(sb["id"])
    r = dc.get(f"/d/loads/{two}")
    check(r.text.count("BOL ✓") == 2, "SOLO BOL accepted: both drops ✓")
    check("Driver app" in oc.get(f"/loads/{two}").text, "office load page: the BOL chip says 'Driver app'")

    # ------------------------------------------------------------------ other documents from the app
    r = dc.post(f"/d/loads/{two}/docs", data={"kind": "lumper", "stop": str(st["drop2"]), "amount": "$85.00", "ref": "ref-doc-0001"},
                files=pages(1, "LUMPER"))
    lump = r.json()["id"]
    d = loaddocs.get(lump)
    check(r.status_code == 200 and d["kind"] == "lumper" and float(d["amount"]) == 85 and d["stop_id"] == st["drop2"]
          and d["stop_text"].startswith("Drop 1") and d["driver_id"] == sam and d["source"] == "app" and d["pages"] == 1
          and not d["seen_at"], "lumper receipt: amount, stop, his, New")
    check(loaddocs.pdf_path(lump).read_bytes()[:5] == b"%PDF-" and str(loaddocs.folder(lump)).startswith(config.LOADDOCS_DIR),
          "kept on the server (LOADDOCS_DIR), not in Drive")
    r = dc.post(f"/d/loads/{two}/docs", data={"kind": "lumper", "stop": str(st["drop2"]), "amount": "85", "ref": "ref-doc-0001"},
                files=pages(1, "LUMPER"))
    with db.conn() as c:
        nd = c.execute("SELECT count(*) AS n FROM load_docs").fetchone()["n"]
    check(r.json()["id"] == lump and nd == 1, "retried send of a document: saved once")
    r = dc.post(f"/d/loads/{two}/docs", data={"kind": "photos", "stop": str(st["pickup1"]), "amount": "99", "ref": "ref-doc-0002"},
                files=pages(3, "SEAL"))
    ph = loaddocs.get(r.json()["id"])
    check(ph["kind"] == "photos" and ph["pages"] == 3 and ph["amount"] is None, "photos: 3 photos, no amount kept")
    r = dc.post(f"/d/loads/{two}/docs", data={"kind": "other", "stop": "", "title": "Washout receipt", "ref": "ref-doc-0003"},
                files=pages(1))
    ot = loaddocs.get(r.json()["id"])
    check(ot["title"] == "Washout receipt" and ot["stop_id"] is None and ot["stop_text"] == "Whole load", "other: its own name, whole load")
    r = dc.post(f"/d/loads/{two}/docs", data={"kind": "selfie", "stop": ""}, files=pages(1))
    check(r.status_code == 400, "an unknown type: refused")
    r = dc.post(f"/d/loads/{two}/docs", data={"kind": "lumper", "stop": str(st["drop2"]), "amount": "-5"}, files=pages(1))
    check(r.status_code == 400 and "amount" in r.json()["error"], "a wrong amount: refused")
    r = dc.get(f"/d/loads/{two}")
    check("Lumper receipt" in r.text and "$85.00" in r.text and "Washout receipt" in r.text and "3 photos" in r.text,
          "load page: his documents listed")
    r = dc.get(f"/d/loads/{two}/docs/{lump}")
    check(r.status_code == 200 and r.headers["content-type"] == "application/pdf", "he opens his document")
    check("isn't in your app" in kc.get(f"/d/loads/{two}/docs/{lump}").text, "another driver can't open it")
    check("1777" not in dc.get(f"/d/loads/{two}").text, "still no money from the load on driver pages")

    # ------------------------------------------------------------------ office: Documents card, New, BOLs page, menu count
    r = oc.get(f"/loads/{two}")
    card = r.text.split('id="docs"')[1].split("</section>")[0]
    check("Lumper receipt" in card and "$85.00" in card and card.count(">New<") == 3 and "Sam (app)" in card
          and "Washout receipt" in card, "load page: Documents card with the 3 documents, New")
    check(loaddocs.new_count() == 3, "3 new documents")
    r = oc.get("/bols")
    check("New documents from drivers · 3" in r.text and f"/loads/{two}/docs/{lump}" in r.text, "BOLs page: New documents from drivers")
    base_n = re.search(r'data-bols-all="(\d+)"', r.text)
    r = oc.get(f"/loads/{two}/docs/{lump}")
    check(r.status_code == 200 and r.headers["content-type"] == "application/pdf", "Open shows the PDF")
    d = loaddocs.get(lump)
    check(d["seen_at"] and d["seen_by"] and loaddocs.new_count() == 2, "opened = not New any more")
    base_n2 = re.search(r'data-bols-all="(\d+)"', oc.get("/bols").text)
    check(base_n and base_n2 and int(base_n.group(1)) - int(base_n2.group(1)) == 1, "the BOLs menu count includes new documents")
    check(oc.get("/bols/count").json()["all"] == int(base_n2.group(1)), "the live menu count too")
    r = oc.get(f"/loads/{two}/docs/{lump}?download=1")
    check("attachment" in r.headers.get("content-disposition", ""), "Download")
    r = oc.post(f"/loads/{two}/docs/{lump}/charge")
    with db.conn() as c:
        ch = c.execute("SELECT * FROM load_charges WHERE load_id = %s", (two,)).fetchall()
    check(len(ch) == 1 and ch[0]["kind"] == "lumper" and float(ch[0]["amount"]) == 85 and ch[0]["counts"] and loaddocs.get(lump)["charge_id"] == ch[0]["id"],
          "Add $85.00 to the load's charges: a lumper charge")
    r = oc.post(f"/loads/{two}/docs/{lump}/charge")
    with db.conn() as c:
        n = c.execute("SELECT count(*) AS n FROM load_charges WHERE load_id = %s", (two,)).fetchone()["n"]
    check(n == 1 and "Already" in r.text, "not added twice")
    oc.post(f"/loads/{two}/docs/{ot['id']}/edit", data={"kind": "receipt", "stop_id": str(st["drop3"]), "amount": "40", "title": ""})
    ot2 = loaddocs.get(ot["id"])
    check(ot2["kind"] == "receipt" and ot2["stop_id"] == st["drop3"] and float(ot2["amount"]) == 40 and ot2["title"] is None,
          "Change type / stop / amount")
    oc.post(f"/loads/{two}/docs/{ph['id']}/remove")
    check(loaddocs.get(ph["id"]) is None and not loaddocs.folder(ph["id"]).exists(), "Remove deletes it (server copy)")
    r = oc.post(f"/loads/{two}/docs", data={"kind": "scale", "stop_id": str(st["pickup1"]), "amount": "", "title": ""},
                files=[("files", ("ticket.jpg", jpeg("SCALE"), "image/jpeg")), ("files", ("ticket2.pdf", bols.build_pdf([jpeg()])[0], "application/pdf"))])
    with db.conn() as c:
        up = c.execute("SELECT * FROM load_docs WHERE source = 'office'").fetchone()
    check(up and up["kind"] == "scale" and up["pages"] == 2 and up["user_id"] and up["driver_id"] is None and up["seen_at"] is None,
          "office upload: a scale ticket (photo + PDF -> one document)")
    check(loaddocs.new_count() == 1, "office uploads are never 'New' (only what drivers send)")
    check("Scale ticket" not in dc.get(f"/d/loads/{two}").text.split("Other documents")[1], "the driver doesn't see office uploads")

    # ------------------------------------------------------------------ who may
    check(auth.area_for(f"/loads/{two}/docs") == "bols" and auth.area_for(f"/loads/{two}/docs/5/remove") == "bols",
          "load documents are in the BOLs area")
    with db.conn() as c:
        rid = c.execute("SELECT id FROM roles WHERE key = 'dispatcher'").fetchone()["id"]
    auth.set_permissions(rid, {"bols": "view", "loads": "view"}, None)
    uid, _ = auth.create_user("Vic Viewer", "vic@example.com", rid, None)
    with db.conn() as c:
        c.execute("UPDATE users SET password_hash = %s, totp_secret = %s, must_change_password = FALSE WHERE id = %s",
                  (auth.hash_password("vic long password 1"), auth.seal(_auth.SECRET), uid))
    vc = TestClient(app, headers={"Origin": "http://testserver"})
    _auth.login(vc, "vic@example.com", "vic long password 1")
    r = vc.get(f"/loads/{two}")
    card = r.text.split('id="docs"')[1].split("</section>")[0]
    check("＋ Upload" not in card and "/remove" not in card and "Lumper receipt" in card, "view only: sees documents, no Upload / Remove")
    vc.post(f"/loads/{two}/docs/{ot['id']}/remove")
    check(loaddocs.get(ot["id"]) is not None, "view only: can't remove")
    check(dc.get(f"/loads/{two}", follow_redirects=False).headers.get("location") == "/d/today", "drivers never reach the office page")

    # ------------------------------------------------------------------ version + service worker
    sw = open("app/static/sw.js").read()
    check(f"ft-static-{driverapp.VERSION}'" in sw and "ft-vendor" in sw and "k !== VENDOR" in sw,
          "service worker keeps the scanner (OpenCV) across app versions")
    check(driverapp.VERSION.startswith("5.") and "?v=5." in open("app/templates/base.html").read(),
          "version 5.2")

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
