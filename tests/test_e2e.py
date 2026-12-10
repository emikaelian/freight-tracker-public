"""
End-to-end test against a real PostgreSQL. Google Drive and Gemini are replaced with fakes.
Run:  DATABASE_URL=postgresql://... python -m tests.test_e2e
"""
import json
from zoneinfo import ZoneInfo
import os
from datetime import date, datetime, timezone

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["GEMINI_API_KEY"] = "fake"

from app import collector, db, drive, extract, shipper  # noqa: E402

# ------------------------------------------------------------------ fake Drive + Gemini
UP = datetime(2026, 9, 20, 15, 0, tzinfo=timezone.utc)
FOLDERS = {
    "fold-A": [("a1", "LOAD 111.pdf"), ("a2", "LOAD 111 DRIVER.pdf"), ("a3", "LOAD 222.pdf"),
               ("a4", "LOAD 111 other trip.pdf"), ("a5", "nobill 1.pdf"), ("a6", "nobill 2.pdf")],
    "fold-B": [("b1", "scan.pdf"), ("b2", "LOAD 333.pdf")],
}
R = {  # what "Gemini" returns per file
    "a1": dict(freight_bill_number="111", pickup_date="2026-09-21", drop_date="2026-09-23",
               pickup_location="Acme", pickup_address="1 Main St, Denver, CO", drop_location="Beta",
               drop_address="2 Oak Ave, Omaha, NE", weight_lbs=40000, total_rate_usd=None,
               pickup_date_text="09/21/2026 08:00", drop_date_text="09/23/2026"),
    "a2": dict(freight_bill_number=" 111 ", pickup_date="09/21/2026", drop_date="2026-09-23",
               pickup_location="Acme", total_rate_usd=2500.5, weight_lbs=None),
    "a3": dict(freight_bill_number="222", pickup_date="2026-09-24", drop_date="2026-09-22",
               total_rate_usd="$1,800.00", pickup_location="Gamma", drop_location="Delta"),
    "a4": dict(freight_bill_number="111", pickup_date="2026-09-25", drop_date="2026-09-26", total_rate_usd=900),
    "a5": dict(freight_bill_number="N/A", pickup_date="2026-09-22", drop_date="2026-09-23", total_rate_usd=700),
    "a6": dict(freight_bill_number=None, pickup_date="2026-09-22", drop_date="2026-09-23", total_rate_usd=700),
    "b2": dict(freight_bill_number="333", pickup_date="2026-02-31", drop_date="2026-09-23", total_rate_usd=1200,
               pickup_location="Loveland", drop_location="Aurora"),
}
calls = []
FILE_TIMES = {}   # per-file Drive upload time (default UP)


def fake_list(folder_id, limit=0):
    if folder_id not in FOLDERS:
        raise Exception("<HttpError 404 when requesting ... File not found>")
    files = [{"id": i, "name": n, "webViewLink": f"https://drive/{i}", "createdTime": FILE_TIMES.get(i, UP).isoformat()}
             for i, n in reversed(FOLDERS[folder_id])]   # newest (last added) first, like Drive
    return files[:limit] if limit > 0 else files


def fake_extract(pdf, uploaded):
    fid = pdf.decode()
    calls.append(fid)
    if fid == "b1":
        raise extract.ExtractError("Empty response (finishReason: OTHER)")
    return dict(R[fid])


drive.list_pdfs = fake_list
drive.download = lambda fid: fid.encode()
drive.check_folder = lambda fid: "Test folder" if fid in FOLDERS else (_ for _ in ()).throw(Exception("404"))
drive.service_account_email = lambda: "freight@proj.iam.gserviceaccount.com"
collector.extract = fake_extract


def q(sql, *a):
    with db.conn() as c:
        return c.execute(sql, a).fetchall()


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        raise SystemExit(1)


# ------------------------------------------------------------------ collector
db.init_schema()
with db.conn() as c:
    c.execute("TRUNCATE stops, truck_assignments, trailer_assignments, trucks, trailers, loads, files, drivers, settings RESTART IDENTITY CASCADE")
    c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Alfred', 'fold-A'), ('Ezra', 'fold-B'), "
              "('Ghost', 'missing-folder')")

collector.run_once()

loads = q("SELECT l.*, d.name FROM loads l JOIN drivers d ON d.id = l.driver_id ORDER BY l.id")
by_bill = {}
for l in loads:
    by_bill.setdefault(l["bill_number"], []).append(l)

check(len(q("SELECT 1 FROM files")) == 8, "8 PDFs registered")
l111 = [l for l in by_bill["111"] if l["pickup_date"] == date(2026, 9, 21)]
check(len(l111) == 1, "two copies of load 111 merged into one row")
check(l111[0]["rate_usd"] == 2500.5 and l111[0]["weight_lbs"] == 40000,
      "merged row took rate from copy 2 and weight from copy 1")
check(len(q("SELECT 1 FROM files WHERE load_id = %s", l111[0]["id"])) == 2, "both PDFs linked to that load")
check(l111[0]["review_reasons"] == [], "merged load no longer flagged 'Rate missing'")
check(len(by_bill["111"]) == 2, "same bill # with different dates stays a separate load")
check("Drop date is before pickup date" in by_bill["222"][0]["review_reasons"], "drop-before-pickup flagged")
check(by_bill["222"][0]["rate_usd"] == 1800, "'$1,800.00' parsed as 1800")
check(len(by_bill[None]) == 2, "loads without a bill # are never merged")
check(all(any("bill # missing" in r for r in l["review_reasons"]) for l in by_bill[None]), "missing bill # flagged")
check(by_bill["333"][0]["pickup_date"] is None, "impossible date 2026-02-31 rejected")
f_b1 = q("SELECT * FROM files WHERE drive_file_id = 'b1'")[0]
check(f_b1["status"] == "failed" and f_b1["attempts"] == 1, "unreadable PDF recorded as failed (1 attempt)")
ghost = q("SELECT * FROM drivers WHERE name = 'Ghost'")[0]
check(ghost["last_error"] and "shared" in ghost["last_error"], f"bad folder reported: {ghost['last_error']}")
check(q("SELECT pickup_date_text FROM files WHERE drive_file_id='a1'")[0]["pickup_date_text"] == "09/21/2026 08:00",
      "date as printed is stored")

first = len(calls)
collector.run_once(); collector.run_once(); collector.run_once()
check(calls[first:] == ["b1", "b1"], f"re-runs only retry the failed PDF, up to MAX_ATTEMPTS (got {calls[first:]})")
check(q("SELECT attempts FROM files WHERE drive_file_id='b1'")[0]["attempts"] == 3, "gave up after 3 attempts")

# ------------------------------------------------------------------ web
from fastapi.testclient import TestClient  # noqa: E402
from app.web import app  # noqa: E402

with TestClient(app) as cl:
    check(cl.get("/", follow_redirects=False).status_code == 303, "dashboard requires login")
    check(cl.post("/login", data={"email": "admin", "password": "bad"}).status_code == 401, "wrong password rejected")
    from tests._auth import login as _login  # v5.0: email + password, then the authenticator code
    r = _login(cl)
    check(r.status_code == 200 and "Freight Tracker" in r.text, "login works")

    r = cl.get("/loads", params={"period": "week", "date": "2026-09-22"})
    check(r.status_code == 200 and "09/21/2026 – 09/27/2026" in r.text, "week filter Mon–Sun label")
    check("$2,500.50" in r.text, "rate formatting")  # v4.8: the stop addresses (Maps links) moved to the load page / the side view
    r = cl.get("/loads", params={"period": "all", "q": "omaha"})
    check(r.text.count('data-key="load-') == 1, "location search finds the Omaha load only")
    alfred = q("SELECT id FROM drivers WHERE name='Alfred'")[0]["id"]
    r = cl.get("/loads", params={"period": "all", "driver": alfred})
    check("Ezra" not in r.text.split("<table class=\"loads48")[1], "driver filter")
    r = cl.get("/export.csv", params={"period": "all"})
    check(r.status_code == 200 and r.text.count("\n") == 1 + len(loads), "CSV export has every load")

    r = cl.get("/review")
    check("Drop date is before pickup date" in r.text and "scan.pdf" in r.text and "gave up" in r.text,
          "Needs Review lists flagged loads and failed PDFs")

    lid = by_bill["222"][0]["id"]
    def stops_form(rows):
        d = {}
        for i, (kind, name, addr, dt) in enumerate(rows):
            d.update({f"stop_kind_{i}": kind, f"stop_name_{i}": name, f"stop_address_{i}": addr, f"stop_date_{i}": dt})
        return d
    r = cl.post(f"/loads/{lid}/edit", data={"driver_id": alfred, "bill_number": "222", "rate_usd": "1800",
                                            "next": "/review", **stops_form([
                                                ("pickup", "Gamma", "", "2026-09-21"), ("drop", "Delta", "", "2026-09-22")])})
    row = q("SELECT * FROM loads WHERE id=%s", lid)[0]
    check(row["pickup_date"] == date(2026, 9, 21) and row["edited"] and row["review_reasons"] == [],
          "editing a load fixes the date and clears the flag")
    r = cl.post(f"/loads/{lid}/edit", data={"driver_id": alfred, "bill_number": "111", **stops_form([
                    ("pickup", "", "", "2026-09-21"), ("drop", "", "", "2026-09-23")])}, follow_redirects=True)
    check("already has this driver" in r.text, "edit that would duplicate another load is refused")

    cl.post("/files/b1/retry")
    check(q("SELECT status, attempts FROM files WHERE drive_file_id='b1'")[0] == {"status": "pending", "attempts": 0},
          "Retry re-queues a failed PDF")
    cl.post("/files/b1/ignore")
    check(q("SELECT status FROM files WHERE drive_file_id='b1'")[0]["status"] == "ignored", "Ignore works")

    r = cl.post("/drivers", data={"name": "Dexter", "folder": "https://drive.google.com/drive/folders/fold-B?usp=sharing"},
                follow_redirects=True)
    check("already exists" in r.text, "duplicate folder rejected")
    FOLDERS["1ExampleFolderId-0000000000000000_"] = []
    r = cl.post("/drivers", data={"name": "Dexter",
                                  "folder": "https://drive.google.com/drive/folders/1ExampleFolderId-0000000000000000_?usp=sharing"},
                follow_redirects=True)
    check(q("SELECT folder_id FROM drivers WHERE name='Dexter'")[0]["folder_id"] == "1ExampleFolderId-0000000000000000_",
          "driver added from a pasted folder URL")
    check("freight@proj.iam.gserviceaccount.com" in r.text, "drivers page shows service account email")
    check(cl.get("/files").status_code == 200 and cl.get(f"/loads/{lid}").status_code == 200, "files + load pages render")

    cl.post("/sync")
    check(q("SELECT 1 FROM settings WHERE key='sync_requested'") != [], "Sync now sets the flag for the collector")

    r = cl.post(f"/loads/{lid}/delete", data={"next": "/"}, follow_redirects=True)
    check(q("SELECT 1 FROM loads WHERE id=%s", lid) == [] and
          q("SELECT status FROM files WHERE drive_file_id='a3'")[0]["status"] == "ignored",
          "deleting a load marks its PDF ignored (not re-read)")
    before = len(calls)
    collector.run_once()
    check(len(calls) == before, "after delete, nothing is re-read")

# ------------------------------------------------------------------ FILES_PER_FOLDER
from app import config  # noqa: E402
FOLDERS["fold-C"] = [(f"c{i}", f"old {i}.pdf") for i in range(15)]
for i in range(15):
    R[f"c{i}"] = dict(freight_bill_number=f"C{i}", pickup_date="2026-09-21", drop_date="2026-09-22",
                      total_rate_usd=500)
with db.conn() as c:
    c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Carl', 'fold-C')")
config.FILES_PER_FOLDER = 10
collector.run_once()
check(len(q("SELECT 1 FROM files f JOIN drivers d ON d.id=f.driver_id WHERE d.name='Carl'")) == 10,
      "only the 10 newest PDFs of a folder are picked up")

# ================================================================== v2: multi-stop, routes, equipment, sorting
from app import loadstore, routing  # noqa: E402

# A multi-stop rate con in the NEW result format (stops list, broker, truck/trailer on the rate con)
FOLDERS["fold-A"].append(("m1", "GARDENA CA-AURORA CO TRUCK 777 12345678.pdf"))
R["m1"] = {
    "freight_bill_number": "12345678", "broker_name": "Acme Logistics", "truck_number": "777", "trailer_number": "5301",
    "stops": [
        {"kind": "pickup", "location_name": "Home Depot RDC", "address": "1 A St, Gardena, CA", "date_text": "09/22/2026 08:00", "date": "2026-09-22"},
        {"kind": "pickup", "location_name": "Home Depot RDC", "address": "2 B St, Ontario, CA", "date_text": "09/22/2026 13:30", "date": "2026-09-22"},
        {"kind": "drop", "location_name": "Lowe's DC", "address": "3 C Dr, Aurora, CO", "date_text": "09/24/2026", "date": "2026-09-24"},
    ],
    "weight_lbs": 41200, "total_rate_usd": 3150,
}

# Fake routing provider (no network): 100 mi per leg
routing.provider = lambda: "ors"
ROUTE_CALLS = []
QUOTA = {"hit": False}
def fake_compute(addresses):
    if len(addresses) < 2:          # the real compute() refuses this before any API call
        raise routing.RoutingError("Need at least two stops with an address")
    ROUTE_CALLS.append(addresses)
    if QUOTA["hit"]:
        routing._paused_until = __import__("time").time() + 3600
        raise routing.QuotaError("Route limit reached (HTTP 429) - it continues automatically later")
    n = len(addresses)
    return {"miles": 100.0 * (n - 1), "legs": [0.0] + [100.0] * (n - 1),
            "points": [(39.0 + i, -105.0 - i) for i in range(n)], "geometry": [[39.0 + i, -105.0 - i] for i in range(n)]}
routing.compute = fake_compute

collector.run_once()
m = q("SELECT * FROM loads_ext WHERE bill_number='12345678'")
check(len(m) == 1, "multi-stop load added")
m = m[0]
st = q("SELECT kind, location_name, address, leg_miles FROM stops WHERE load_id=%s ORDER BY seq", m["id"])
check([s_["kind"] for s_ in st] == ["pickup", "pickup", "drop"], "all 3 stops stored in order (P, P, D)")
check(m["pickup_location"] == "Home Depot RDC" and m["pickup_address"] == "1 A St, Gardena, CA"
      and m["drop_address"] == "3 C Dr, Aurora, CO", "load keeps first pickup and last drop")
check(m["broker_name"] == "Acme Logistics", "broker from the rate con")
check(m["ratecon_truck"] is None and m["ratecon_trailer"] is None and m["truck_number"] is None and m["trailer_number"] is None,
      "v4.2.1: truck / trailer printed on the rate con are not used")
check(m["route_miles"] == 200 and m["route_status"] == "ok" and st[2]["leg_miles"] == 100, "route miles calculated per leg")
check(m["mpg"] == 6.5 and float(m["est_fuel"]) == round(200 / 6.5 * 3.75, 2) and float(m["rate_per_mile"]) == 15.75,
      "fuel estimate and rate per mile")

# Re-reading the PDF updates the SAME load (no duplicate), e.g. after the stops changed
R["m1"]["stops"].append({"kind": "drop", "location_name": "Extra DC", "address": "4 D Rd, Denver, CO",
                         "date_text": "09/25/2026", "date": "2026-09-25"})
with db.conn() as c:
    c.execute("UPDATE files SET status='pending' WHERE drive_file_id='m1'")
collector.run_once()
check(len(q("SELECT 1 FROM loads WHERE bill_number='12345678'")) == 1, "re-read updates the same load in place")
m2 = q("SELECT * FROM loads_ext WHERE id=%s", m["id"])[0]
check(m2["drop_date"] == date(2026, 9, 25) and m2["route_miles"] == 300,
      "re-read picked up the new last stop and recalculated the route")

# Older loads (old result format) were backfilled with 2 stops each
check(all(r_["n"] >= 1 for r_ in q("SELECT count(s.id) AS n FROM loads l LEFT JOIN stops s ON s.load_id=l.id GROUP BY l.id")),
      "every load has stops")

from fastapi.testclient import TestClient  # noqa: E402
from app.web import app  # noqa: E402
with TestClient(app) as cl:
    from tests._auth import login as _login  # v5.0: email + password, then the authenticator code
    _login(cl)
    alfred = q("SELECT id FROM drivers WHERE name='Alfred'")[0]["id"]

    # sorting
    def bills(**params):
        html = cl.get("/loads", params={"period": "all", "driver": alfred, **params}).text
        import re
        return re.findall(r'<td class="mono nowrap"><a [^>]*>([^<]+)</a>', html)
    asc, desc = bills(sort="rate", dir="asc"), bills(sort="rate", dir="desc")
    check(asc and asc != desc and asc[-1] == desc[0], f"sort by rate asc/desc ({asc} / {desc})")
    r = cl.get("/loads", params={"period": "all", "sort": "drop_loc"})
    check(r.status_code == 200 and "▲" in r.text, "sort by drop location shows an arrow")
    check(cl.get("/loads", params={"sort": "evil; DROP TABLE loads", "period": "all"}).status_code == 200,
          "unknown sort key is ignored safely")
    r = cl.get("/loads", params={"period": "all", "q": "ontario"})
    check("12345678" in r.text, "search finds a load by its 2nd pickup")
    check(" stops</span>" in r.text, "v4.8: a load with more stops says how many (the stops are on the side view / load page)")

    # load detail page
    r = cl.get(f"/loads/{m['id']}")
    check(r.status_code == 200 and "300" in r.text and "Est. fuel" in r.text and "leaflet" in r.text,
          "load page shows miles, fuel and the map")
    check("Lowe&#39;s DC" in r.text or "Lowe's DC" in r.text, "load page lists the stops")

    # edit stops: remove the extra stop -> route recalculated
    form = {"driver_id": alfred, "bill_number": "12345678", "rate_usd": "3150", "broker_name": "Acme Logistics", "weight_lbs": "41200"}
    for i, s_ in enumerate(q("SELECT * FROM stops WHERE load_id=%s ORDER BY seq", m["id"])):
        form.update({f"stop_kind_{i}": s_["kind"], f"stop_name_{i}": s_["location_name"] or "",
                     f"stop_address_{i}": s_["address"] or "", f"stop_date_{i}": str(s_["stop_date"] or "")})
        if i == 3:
            form[f"stop_remove_{i}"] = "on"
    cl.post(f"/loads/{m['id']}/edit", data=form)
    m3 = q("SELECT * FROM loads_ext WHERE id=%s", m["id"])[0]
    check(m3["edited"] and m3["route_miles"] == 200 and m3["drop_date"] == date(2026, 9, 24),
          "editing stops updates last drop and recalculates route")

    # equipment + VIN + settings
    import app.web as web
    web._decode_vin = lambda vin: {"make": "KENWORTH", "model": "T680", "year": 2021}
    r = cl.post("/trucks", data={"unit_number": "106", "vin": "1TESTTRUCK0000106", "mpg": "7", "active": "on"},
                follow_redirects=True)
    t106 = q("SELECT * FROM trucks WHERE unit_number='106'")[0]
    check(t106["make"] == "KENWORTH" and t106["year"] == 2021 and t106["mpg"] == 7, "add truck + VIN decoded")
    cl.post("/trailers", data={"trailer_number": "5301", "kind": "53' dry van", "active": "on"})
    cl.post("/trailers", data={"trailer_number": "4410", "active": "on"})
    check(cl.post("/equipment/import").status_code in (404, 405) and "Import trucks from rate cons" not in cl.get("/fleet/trucks").text,
          "v4.2.1: no 'import trucks from rate cons' any more")
    with db.conn() as c:
        t777 = c.execute("INSERT INTO trucks (unit_number) VALUES ('777') RETURNING id").fetchone()["id"]
        c.execute("INSERT INTO truck_assignments (driver_id, truck_id, start_date) VALUES (%s, %s, '2026-01-01')", (alfred, t777))
    t5301 = q("SELECT id FROM trailers WHERE trailer_number='5301'")[0]["id"]
    t4410 = q("SELECT id FROM trailers WHERE trailer_number='4410'")[0]["id"]
    check(q("SELECT trailer_number FROM loads_ext WHERE id=%s", m["id"])[0]["trailer_number"] is None,
          "no trailer before any assignment (the rate con number is not used)")

    # trailer assignments: 4410 from 9/01, swap to 5301 on 9/23 -> load picked up 9/22 uses 4410
    cl.post(f"/drivers/{alfred}/assign", data={"kind": "trailer", "equipment_id": t4410, "start_date": "2026-09-01"})
    cl.post(f"/drivers/{alfred}/assign", data={"kind": "trailer", "equipment_id": t5301, "start_date": "2026-09-23"})
    hist = q("SELECT trailer_id, start_date, end_date FROM trailer_assignments WHERE driver_id=%s ORDER BY start_date", alfred)
    check(hist[0]["end_date"] == date(2026, 9, 22) and hist[1]["end_date"] is None, "swap closes the previous trailer period")
    check(q("SELECT trailer_number FROM loads_ext WHERE id=%s", m["id"])[0]["trailer_number"] == "4410",
          "load uses the trailer the driver had on its pickup date")
    r = cl.post(f"/drivers/{alfred}/assign", data={"kind": "trailer", "equipment_id": t4410, "start_date": "2026-09-10"},
                follow_redirects=True)
    check("already has trailer 5301 from 09/23/2026" in r.text, "can't insert a period before an existing later one (says which)")
    # same trailer moving to another driver closes the first driver's period
    ezra = q("SELECT id FROM drivers WHERE name='Ezra'")[0]["id"]
    cl.post(f"/drivers/{ezra}/assign", data={"kind": "trailer", "equipment_id": t5301, "start_date": "2026-10-01"})
    check(q("SELECT end_date FROM trailer_assignments WHERE driver_id=%s AND trailer_id=%s", alfred, t5301)[0]["end_date"]
          == date(2026, 9, 30), "trailer moved to another driver ends the old holder's period")

    # per-truck MPG feeds the fuel estimate; override on the load
    cl.post(f"/loads/{m['id']}/edit", data={**{k: v for k, v in form.items() if not k.startswith("stop_remove")},
                                             "stop_remove_3": "on", "truck_id": t106["id"]})
    m4 = q("SELECT * FROM loads_ext WHERE id=%s", m["id"])[0]
    check(m4["truck_number"] == "106" and m4["mpg"] == 7 and float(m4["est_fuel"]) == round(200 / 7 * 3.75, 2),
          "manual truck override uses that truck's MPG")

    r = cl.post("/settings", data={"diesel_price": "4.10", "default_mpg": "6.8"}, follow_redirects=True)
    check(q("SELECT value FROM settings WHERE key='diesel_price'")[0]["value"] == "4.10", "diesel price saved")
    r = cl.post("/settings", data={"diesel_price": "abc", "default_mpg": "6.8"}, follow_redirects=True)
    check("must be between" in r.text, "bad settings rejected")

    # pages render
    for path in ["/", "/equipment", "/drivers", f"/drivers/{alfred}", f"/loads/{m['id']}", f"/loads/{m['id']}/edit",
                 "/files", "/review", "/export.csv?period=all"]:
        rr = cl.get(path)
        check(rr.status_code == 200, f"{path} renders")
    r = cl.get(f"/drivers/{alfred}")
    check("5301" in r.text and "4410" in r.text and "Trailer history" in r.text, "driver profile shows trailer history")
    cl.post(f"/drivers/{alfred}", data={"name": "Alfred", "folder": "fold-A", "active": "on", "phone": "(720) 555-0142",
                                        "email": "", "notes": "", "next": f"/drivers/{alfred}"})
    check(q("SELECT phone FROM drivers WHERE id=%s", alfred)[0]["phone"] == "(720) 555-0142", "driver phone saved")
    csv_txt = cl.get("/export.csv?period=all").text
    check("Acme Logistics" in csv_txt and "P: Home Depot RDC" in csv_txt, "CSV has broker and stops")

    # re-read all
    r = cl.post("/files/reread", data={"driver": ""}, follow_redirects=True)
    check("queued to be read again" in r.text, "re-read all queues done PDFs")
    n_before = q("SELECT count(*) AS n FROM loads")[0]["n"]
    collector.run_once()
    check(q("SELECT count(*) AS n FROM loads")[0]["n"] == n_before, "re-reading everything creates no duplicates")
    check(q("SELECT edited FROM loads WHERE id=%s", m["id"])[0]["edited"] and
          q("SELECT truck_id FROM loads WHERE id=%s", m["id"])[0]["truck_id"] == t106["id"],
          "hand-edited load untouched by re-read")

# ================================================================== v3: Unassigned folder, moves, renames
config.UNASSIGNED_FOLDER_ID = "fold-U"
config.FILES_PER_FOLDER = 50
drive_calls = []
FAIL_ON = set()


def fake_update(file_id, folder_id=None, name=None):
    if file_id in FAIL_ON:
        raise Exception("<HttpError 403 insufficientFilePermissions>")
    drive_calls.append((file_id, folder_id, name))
    for fo, lst in FOLDERS.items():
        for i, (fid, fname) in enumerate(lst):
            if fid == file_id:
                new_name = name or fname
                if folder_id and fo != folder_id:
                    lst.pop(i)
                    FOLDERS.setdefault(folder_id, []).append((fid, new_name))
                else:
                    lst[i] = (fid, new_name)
                return {"id": fid, "name": new_name, "webViewLink": f"https://drive/{fid}"}
    return {}


drive.update_file = fake_update


def fname(fid):
    return next(n for lst in FOLDERS.values() for i, n in lst if i == fid)


def where(fid):
    return next(fo for fo, lst in FOLDERS.items() for i, _ in lst if i == fid)


def u_stop(kind, name, addr, city, st, d):
    return {"kind": kind, "location_name": name, "address": addr, "city": city, "state": st, "date_text": d, "date": d}


FOLDERS["fold-U"] = [("u1", "scan_0001.pdf"), ("u2", "scan_0002.pdf"), ("u3", "RC 99.pdf")]
R["u1"] = {"freight_bill_number": "5550001", "broker_name": "TQL", "truck_number": None, "trailer_number": None,
           "stops": [u_stop("pickup", "ADM", "1 Main St, Denver, CO 80202", "Denver", "CO", "2026-10-02"),
                     u_stop("drop", "Target DC", "2 Oak St, Joplin, MO 64801", "Joplin", "MO", "2026-10-03")],
           "weight_lbs": 40000, "total_rate_usd": 2000}
R["u2"] = {**R["u1"], "total_rate_usd": None}        # second copy of the same load (driver copy)
R["u3"] = {"freight_bill_number": "5550003", "broker_name": "CHR", "truck_number": None, "trailer_number": None,
           "stops": [{"kind": "pickup", "location_name": "Tyson", "address": "12 X St, Omaha, NE 68102",
                      "date_text": "10/02/2026", "date": "2026-10-02"},                 # no city/state -> from address
                     {"kind": "drop", "location_name": "Sysco", "address": "5 Y Rd, Aurora, CO 80011",
                      "date_text": "10/03/2026", "date": "2026-10-03"}],
           "weight_lbs": 30000, "total_rate_usd": 1500}
names_before = {fid: n for fid, n in FOLDERS["fold-A"]}
collector.run_once()
un = q("SELECT * FROM loads WHERE driver_id IS NULL ORDER BY bill_number")
check([l_["bill_number"] for l_ in un] == ["5550001", "5550003"], "PDFs in the Unassigned folder become unassigned loads")
check(len(q("SELECT 1 FROM files WHERE load_id=%s", un[0]["id"])) == 2 and un[0]["rate_usd"] == 2000,
      "two copies in Unassigned are one load")
check(drive_calls == [], "nothing is moved or renamed before assignment")
u3_stops = q("SELECT city, state FROM stops WHERE load_id=%s ORDER BY seq", un[1]["id"])
check(u3_stops == [{"city": "Omaha", "state": "NE"}, {"city": "Aurora", "state": "CO"}], "city/state taken from the address")

with TestClient(app) as cl:
    from tests._auth import login as _login  # v5.0: email + password, then the authenticator code
    _login(cl)
    alfred = q("SELECT id FROM drivers WHERE name='Alfred'")[0]["id"]
    ezra = q("SELECT id FROM drivers WHERE name='Ezra'")[0]["id"]
    r = cl.get("/unassigned")
    check(r.status_code == 200 and "5550001" in r.text and "5550003" in r.text, "Unassigned page lists them")
    check('/loads?tab=unassigned' in cl.get("/today").text, "Unassigned appears on Today")

    cl.post("/unassigned/assign", data={"driver_id": str(alfred), "load_id": [str(un[0]["id"])]})
    cl.post(f"/loads/{un[1]['id']}/assign", data={"driver_id": str(ezra), "next": "/unassigned"})
    collector.run_once()
    check(where("u1") == "fold-A" and where("u2") == "fold-A" and where("u3") == "fold-B",
          "assigned PDFs moved into the drivers' folders")
    check(fname("u1") == "DENVER CO-JOPLIN MO TRUCK 777 5550001.pdf" and fname("u2") == "DENVER CO-JOPLIN MO TRUCK 777 5550001 - 2.pdf",
          f"renamed PICKUP-DROP TRUCK BILL, 2nd copy '- 2' ({fname('u1')} / {fname('u2')})")
    check(fname("u3") == "RC 99.pdf" and q("SELECT rename_note FROM files WHERE drive_file_id='u3'")[0]["rename_note"]
          == "waiting for: truck", "rename waits while the driver has no truck")
    check(all(fname(fid) == n for fid, n in names_before.items()), "PDFs put straight into driver folders keep their names")
    check(q("SELECT original_name FROM files WHERE drive_file_id='u1'")[0]["original_name"] == "scan_0001.pdf",
          "original name kept in the app")

    t106 = q("SELECT id FROM trucks WHERE unit_number='106'")[0]["id"]
    cl.post(f"/drivers/{ezra}/assign", data={"kind": "truck", "equipment_id": t106, "start_date": "2026-09-01"})
    collector.run_once()
    check(fname("u3") == "OMAHA NE-AURORA CO TRUCK 106 5550003.pdf", f"renamed once the truck is known ({fname('u3')})")

    # correcting the stops renames again
    lid1 = q("SELECT load_id FROM files WHERE drive_file_id='u1'")[0]["load_id"]
    form = {"driver_id": str(alfred), "bill_number": "5550001", "rate_usd": "2000", "broker_name": "TQL",
            **stops_form([("pickup", "ADM", "1 Main St, Denver, CO 80202", "2026-10-02"),
                          ("drop", "Bass Pro", "9 Z St, Springfield, MO 65801", "2026-10-03")])}
    cl.post(f"/loads/{lid1}/edit", data=form)
    collector.run_once()
    check(fname("u1") == "DENVER CO-SPRINGFIELD MO TRUCK 777 5550001.pdf", f"edited stop renames the PDF ({fname('u1')})")

    # PDF moved by hand in Drive from Ezra's to Alfred's folder: the (unedited) load follows it
    lid3 = q("SELECT load_id FROM files WHERE drive_file_id='u3'")[0]["load_id"]
    FOLDERS["fold-B"] = [x for x in FOLDERS["fold-B"] if x[0] != "u3"]
    FOLDERS["fold-A"].append(("u3", fname_u3 := "OMAHA NE-AURORA CO TRUCK 106 5550003.pdf"))
    calls_before = len(drive_calls)
    collector.run_once()
    check(q("SELECT driver_id FROM loads WHERE id=%s", lid3)[0]["driver_id"] == alfred, "manual move in Drive reassigns the load")
    check(fname("u3") == "OMAHA NE-AURORA CO TRUCK 777 5550003.pdf" and where("u3") == "fold-A"
          and not any(c_[1] for c_ in drive_calls[calls_before:]), "…renamed with the new truck, not moved back")

    # manual move of an EDITED load's PDF only flags it
    FOLDERS["fold-A"] = [x for x in FOLDERS["fold-A"] if x[0] != "u2"]
    FOLDERS["fold-B"].append(("u2", "DENVER CO-SPRINGFIELD MO TRUCK 777 5550001 - 2.pdf"))
    collector.run_once()
    l1 = q("SELECT driver_id, review_reasons FROM loads WHERE id=%s", lid1)[0]
    check(l1["driver_id"] == alfred and any("moved in Drive" in r_ for r_ in l1["review_reasons"]),
          "hand-edited load is flagged instead of reassigned")

    # reassign in the app -> moved to the other driver's folder and renamed with that truck
    form["driver_id"] = str(ezra)
    cl.post(f"/loads/{lid1}/edit", data=form)
    collector.run_once()
    check(where("u1") == "fold-B" and fname("u1") == "DENVER CO-SPRINGFIELD MO TRUCK 106 5550001.pdf",
          f"reassigning moves + renames ({where('u1')}, {fname('u1')})")

    # Drive refuses -> error shown in Needs Review, retried later
    FOLDERS["fold-U"].append(("u4", "scan_0004.pdf"))
    R["u4"] = {**R["u3"], "freight_bill_number": "5550004"}
    collector.run_once()
    lid4 = q("SELECT load_id FROM files WHERE drive_file_id='u4'")[0]["load_id"]
    FAIL_ON.add("u4")
    cl.post(f"/loads/{lid4}/assign", data={"driver_id": str(alfred)})
    collector.run_once()
    check(q("SELECT drive_error FROM files WHERE drive_file_id='u4'")[0]["drive_error"] is not None
          and "Editor" in cl.get("/review").text, "Drive refusal shown in Needs Review")
    FAIL_ON.clear()
    collector.run_once()
    check(where("u4") == "fold-A" and q("SELECT drive_error FROM files WHERE drive_file_id='u4'")[0]["drive_error"] is None,
          "retried and done once access is fixed")

    # assigning a copy of a load the driver already has merges it
    FOLDERS["fold-U"].append(("u5", "scan_0005.pdf"))
    R["u5"] = {**R["u4"], "total_rate_usd": None}
    collector.run_once()
    lid5 = q("SELECT load_id FROM files WHERE drive_file_id='u5'")[0]["load_id"]
    check(lid5 != lid4, "copy waits in Unassigned as its own load")
    cl.post(f"/loads/{lid5}/assign", data={"driver_id": str(alfred)})
    check(q("SELECT load_id FROM files WHERE drive_file_id='u5'")[0]["load_id"] == lid4
          and q("SELECT 1 FROM loads WHERE id=%s", lid5) == [], "assigning a duplicate merges it into the driver's load")
    # re-reading a PDF whose stops did not change must NOT call the routing API again
    check(q("SELECT route_status FROM loads l JOIN files f ON f.load_id = l.id WHERE f.drive_file_id='u3'")[0]["route_status"] == "ok",
          "u3 load already routed")
    n_calls = len(ROUTE_CALLS)
    cl.post("/files/u3/retry", follow_redirects=True)
    collector.run_once()
    check(q("SELECT status FROM files WHERE drive_file_id='u3'")[0]["status"] == "done", "u3 re-read")
    check(len(ROUTE_CALLS) == n_calls, f"re-read with same addresses costs no route requests ({ROUTE_CALLS[n_calls:]})")

    # hitting the daily limit: load stays 'not calculated' and is retried later, not marked error
    QUOTA["hit"] = True
    with db.conn() as c:
        c.execute("UPDATE loads SET route_status = NULL WHERE id = %s", (lid4,))
    collector.run_once()
    row = q("SELECT route_status, route_error FROM loads WHERE id=%s", lid4)[0]
    check(row["route_status"] is None and "limit" in (row["route_error"] or ""), "limit hit -> waits, not error")
    n_calls = len(ROUTE_CALLS)
    collector.run_once()
    check(len(ROUTE_CALLS) == n_calls, "while paused, no more route requests are sent")
    check("continues automatically" in cl.get(f"/loads/{lid4}").text, "load page explains the wait")
    QUOTA["hit"] = False
    routing._paused_until = 0
    collector.run_once()
    check(q("SELECT route_status FROM loads WHERE id=%s", lid4)[0]["route_status"] == "ok", "retried after the pause")

    import re as _re
    for path in ["/unassigned", f"/loads/{lid4}", "/files?driver=none", "/files", "/loads?driver=none&period=all", "/review",
                 "/drivers", f"/drivers/{alfred}", "/equipment", f"/loads/{lid4}/edit"]:
        rr = cl.get(path)
        title = _re.search(r"<title>(.*?)</title>", rr.text, _re.S).group(1).strip()
        check(rr.status_code == 200 and len(title) < 80 and "<" not in title, f"{path} renders (title: {title})")

# ================================================================== v3.2: preloaded trailers
def ta(driver_id):
    return [(r["trailer_number"], str(r["start_date"]), str(r["end_date"]) if r["end_date"] else None)
            for r in q("""SELECT t.trailer_number, a.start_date, a.end_date FROM trailer_assignments a
                           JOIN trailers t ON t.id = a.trailer_id WHERE a.driver_id = %s ORDER BY a.start_date""", driver_id)]


with db.conn() as c:
    for n, fo in (("Cody", "fold-C9"), ("Dana", "fold-D9"), ("Evan", "fold-E9")):
        c.execute("INSERT INTO drivers (name, folder_id) VALUES (%s, %s)", (n, fo))
        FOLDERS.setdefault(fo, [])
    for t in ("P1", "COLD", "DOLD", "X9"):
        c.execute("INSERT INTO trailers (trailer_number) VALUES (%s)", (t,))
carl, dana, eve = (q("SELECT id FROM drivers WHERE name=%s", n)[0]["id"] for n in ("Cody", "Dana", "Evan"))
tid = {t: q("SELECT id FROM trailers WHERE trailer_number=%s", t)[0]["id"] for t in ("P1", "COLD", "DOLD", "X9")}
with db.conn() as c:
    c.execute("INSERT INTO trailer_assignments (driver_id, trailer_id, start_date) VALUES (%s, %s, '2026-09-01')", (carl, tid["COLD"]))
    c.execute("INSERT INTO trailer_assignments (driver_id, trailer_id, start_date) VALUES (%s, %s, '2026-09-01')", (dana, tid["DOLD"]))
    # Carl's previous load drops 10/05; a later one (10/20) must not count as "previous"
    for bill, pu, dr in (("C-PREV", "2026-10-03", "2026-10-05"), ("C-LATER", "2026-10-18", "2026-10-20")):
        lid_ = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date) VALUES (%s, %s, %s, %s)
                            RETURNING id""", (carl, bill, pu, dr)).fetchone()["id"]
        c.execute("""INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES
                     (%s, 1, 'pickup', 'Omaha', 'NE', %s), (%s, 2, 'drop', 'Aurora', 'CO', %s)""", (lid_, pu, lid_, dr))

FOLDERS["fold-U"].append(("p1", "preload.pdf"))
R["p1"] = {"freight_bill_number": "7770001", "broker_name": "TQL", "truck_number": None, "trailer_number": None,
           "stops": [u_stop("pickup", "Plant", "1 P St, Greeley, CO 80631", "Greeley", "CO", "2026-10-04"),
                     u_stop("drop", "DC", "2 D St, Boise, ID 83702", "Boise", "ID", "2026-10-09")],
           "weight_lbs": 42000, "total_rate_usd": 2500}
collector.run_once()
pl = q("SELECT id FROM loads WHERE bill_number='7770001'")[0]["id"]

with TestClient(app) as cl:
    from tests._auth import login as _login  # v5.0: email + password, then the authenticator code
    _login(cl)
    r = cl.post(f"/loads/{pl}/preload", data={"trailer_id": str(tid["P1"]), "next": "/unassigned"}, follow_redirects=True)
    check("preloaded on trailer P1" in r.text and q("SELECT preloaded_trailer_id FROM loads WHERE id=%s", pl)[0]["preloaded_trailer_id"] == tid["P1"],
          "mark an unassigned load as preloaded")
    check(q("SELECT trailer_number FROM loads_ext WHERE id=%s", pl)[0]["trailer_number"] == "P1", "load shows the preloaded trailer")
    ut = cl.get("/loads?tab=unassigned").text
    check('data-autosubmit="1"' in ut and '<strong>P1</strong>' in ut and 'value="%d"' % tid["P1"] in ut,
          "Preloaded on: a search picker showing the chosen trailer, saves when picked")
    check("Preloaded · load 7770001" in cl.get("/fleet/trailers").text, "Fleet → Trailers shows the trailer is preloaded")
    # v4.1.9: assigning does NOT swap trailers any more - the swap happens when the load is picked up
    r = cl.post(f"/loads/{pl}/assign", data={"driver_id": str(carl), "next": f"/loads/{pl}"}, follow_redirects=True)
    check(ta(carl) == [("COLD", "2026-09-01", None)] and "load(s) assigned to Cody" in r.text,
          f"assigning a preloaded load keeps the driver's trailer ({ta(carl)})")
    check("Becomes the driver's trailer when you mark the load Loaded" in r.text, "load page explains when the swap happens")
    check("Preloaded · load 7770001" in cl.get("/fleet/trailers").text, "still preloaded (waiting) in Fleet → Trailers")

    # picked up on 10/05 -> Carl gets P1 from 10/05, COLD left at the pickup (Greeley, CO)
    r = cl.post(f"/loads/{pl}/status", data={"status": "loaded", "picked_up": "2026-10-05", "next": f"/loads/{pl}"},
                follow_redirects=True)
    check(ta(carl) == [("COLD", "2026-09-01", "2026-10-04"), ("P1", "2026-10-05", None)],
          f"picked up: Carl gets P1 from 10/05, COLD ends 10/04 ({ta(carl)})")
    check("Cody picked up trailer P1 on 10/05/2026; trailer COLD left at Greeley, CO" in r.text, "user told about the swap")
    check(q("SELECT parked_at, parked_since FROM trailers WHERE id=%s", tid["COLD"])[0]
          == {"parked_at": "Greeley, CO", "parked_since": date(2026, 10, 5)}, "old trailer is left at the pickup")
    ft = cl.get("/fleet/trailers").text
    check("at <strong>Greeley, CO</strong>" in ft and "Preloaded · load 7770001" not in ft, "Fleet → Trailers: COLD free at Greeley, P1 no longer waiting")
    check("left at Greeley, CO" in cl.get(f"/drivers/{carl}").text, "driver page history: where COLD was left")
    lx = {r_["bill_number"]: r_["trailer_number"] for r_ in q("SELECT bill_number, trailer_number FROM loads_ext WHERE driver_id=%s", carl)}
    check(lx == {"C-PREV": "COLD", "C-LATER": "P1", "7770001": "P1"}, f"loads before the pickup keep the old trailer ({lx})")
    check("picked it up on" in r.text and "left trailer COLD at Greeley, CO" in r.text, "load page shows the swap")

    # wrong click: back to Booked undoes everything
    cl.post(f"/loads/{pl}/status", data={"status": "booked"})
    check(ta(carl) == [("COLD", "2026-09-01", None)]
          and q("SELECT parked_at FROM trailers WHERE id=%s", tid["COLD"])[0]["parked_at"] is None, "back to Booked: Carl has COLD again")

    # picked up again, then the pickup date is changed on the load page
    cl.post(f"/loads/{pl}/status", data={"status": "loaded", "picked_up": "2026-10-05"})
    cl.post(f"/loads/{pl}/hook-date", data={"hook_date": "2026-10-06"})
    check(ta(carl) == [("COLD", "2026-09-01", "2026-10-05"), ("P1", "2026-10-06", None)]
          and q("SELECT parked_since FROM trailers WHERE id=%s", tid["COLD"])[0]["parked_since"] == date(2026, 10, 6),
          f"pickup date moved ({ta(carl)})")

    # someone changes Carl's trailers by hand -> Booked does not undo blindly, says so
    cl.post(f"/drivers/{carl}/assign", data={"kind": "trailer", "equipment_id": str(tid["X9"]), "start_date": "2026-10-12"})
    r = cl.post(f"/loads/{pl}/status", data={"status": "booked", "next": f"/loads/{pl}"}, follow_redirects=True)
    check("changed by hand" in r.text and ta(carl)[-1] == ("X9", "2026-10-12", None), "hand change after the swap is left alone")

    # another driver takes the parked trailer -> it is no longer "left" anywhere
    cl.post(f"/drivers/{dana}/assign", data={"kind": "trailer", "equipment_id": str(tid["COLD"]), "start_date": "2026-10-15"})
    check(q("SELECT parked_at FROM trailers WHERE id=%s", tid["COLD"])[0]["parked_at"] is None, "taking a parked trailer clears its place")

    # deleting a picked-up preloaded load undoes the swap
    loadstore.assign_load(pl, eve)
    check(ta(eve) == [], "assigning to Evan: no swap yet")
    cl.post(f"/loads/{pl}/status", data={"status": "loaded", "picked_up": "2026-10-25"})
    check(ta(eve) == [("P1", "2026-10-25", None)], f"Evan picks up P1 on 10/25 ({ta(eve)})")
    cl.post(f"/loads/{pl}/delete", data={"next": "/"})
    check(ta(eve) == [], f"deleting the load undoes the swap ({ta(eve)})")

    for path in ["/unassigned", "/equipment", f"/drivers/{carl}"]:
        check(cl.get(path).status_code == 200, f"{path} renders")

# ================================================================== v3.3: charges & revised rate cons
from datetime import timedelta  # noqa: E402


def ch(kind, amount, desc=None):
    return {"kind": kind, "description": desc, "amount": amount}


def rc(bill, total, charges, pu="2026-10-10", dr="2026-10-12", pu_city=("Denver", "CO"), dr_city=("Joplin", "MO")):
    return {"freight_bill_number": bill, "broker_name": "TQL", "truck_number": None, "trailer_number": None,
            "stops": [u_stop("pickup", "ADM", f"1 Main St, {pu_city[0]}, {pu_city[1]}", pu_city[0], pu_city[1], pu),
                      u_stop("drop", "Target", f"2 Oak St, {dr_city[0]}, {dr_city[1]}", dr_city[0], dr_city[1], dr)],
            "weight_lbs": 40000, "total_rate_usd": total, "charges": charges}


def money(load_id):
    return q("SELECT rate_usd, total_usd, linehaul_usd, extras_usd, lumper_usd, net_usd, drop_date, review_reasons "
             "FROM loads_ext WHERE id = %s", load_id)[0]


with db.conn() as c:
    c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Rita', 'fold-R9')")
    c.execute("INSERT INTO trucks (unit_number) VALUES ('T55')")
rita = q("SELECT id FROM drivers WHERE name='Rita'")[0]["id"]
with db.conn() as c:
    c.execute("INSERT INTO truck_assignments (driver_id, truck_id, start_date) "
              "SELECT %s, id, '2026-09-01' FROM trucks WHERE unit_number = 'T55'", (rita,))
FOLDERS["fold-R9"] = []
T0 = datetime(2026, 10, 9, 15, 0, tzinfo=timezone.utc)

# 1. original rate con through the Unassigned folder
FOLDERS["fold-U"].append(("r1", "TQL RC 9990001.pdf")); FILE_TIMES["r1"] = T0
R["r1"] = rc("9990001", 2300, [ch("linehaul", 2000, "Line Haul"), ch("fuel", 300, "Fuel Surcharge")])
collector.run_once()
L = q("SELECT load_id FROM files WHERE drive_file_id='r1'")[0]["load_id"]
m = money(L)
check(float(m["total_usd"]) == 2300 and float(m["linehaul_usd"]) == 2300 and float(m["extras_usd"]) == 0
      and m["review_reasons"] == [], f"charges read from the rate con ({m})")
check(q("SELECT count(*) AS n FROM load_charges WHERE load_id=%s AND source='pdf'", L)[0]["n"] == 2, "two charge lines stored")

with TestClient(app) as cl:
    from tests._auth import login as _login  # v5.0: email + password, then the authenticator code
    _login(cl)
    cl.post(f"/loads/{L}/assign", data={"driver_id": str(rita)})
    collector.run_once()
    check(fname("r1") == "DENVER CO-JOPLIN MO TRUCK T55 9990001.pdf", f"renamed after assignment ({fname('r1')})")

    # 2. revised rate con after a layover: new total, drop date moved, dropped into the driver's folder
    FOLDERS["fold-R9"].append(("r2", "TQL RC 9990001 REVISED.pdf")); FILE_TIMES["r2"] = T0 + timedelta(days=2)
    R["r2"] = rc("9990001", 2550, [ch("linehaul", 2000), ch("fuel", 300), ch("layover", 250, "Layover 10/12")],
                 dr="2026-10-13")
    collector.run_once()
    check(q("SELECT load_id FROM files WHERE drive_file_id='r2'")[0]["load_id"] == L
          and len(q("SELECT 1 FROM loads WHERE bill_number='9990001'")) == 1,
          "revised rate con with a moved drop date joins the same load")
    m = money(L)
    check(float(m["total_usd"]) == 2550 and float(m["extras_usd"]) == 250 and str(m["drop_date"]) == "2026-10-13",
          f"newest PDF wins: total, layover and drop date ({m})")
    collector.run_once()
    check(fname("r2") == "DENVER CO-JOPLIN MO TRUCK T55 9990001.pdf" and fname("r1") == "DENVER CO-JOPLIN MO TRUCK T55 9990001.pdf",
          f"revised PDF takes the standard name, no '- 2' ({fname('r2')})")
    page = cl.get(f"/loads/{L}").text
    check("1 earlier version" in page and "Rate con history" in page and "Layover" in page,
          "load page shows charges and rate con history")

    # 3. charges added by hand
    cl.post(f"/loads/{L}/charges", data={"kind": "detention", "amount": "100", "description": "2h", "counts": "on"})
    cl.post(f"/loads/{L}/charges", data={"kind": "lumper", "amount": "185", "description": "paid by broker"})
    m = money(L)
    check(float(m["total_usd"]) == 2650 and float(m["lumper_usd"]) == 0,
          f"added detention counts; broker-paid lumper is only a note ({m['total_usd']})")
    det = q("SELECT id FROM load_charges WHERE load_id=%s AND kind='detention'", L)[0]["id"]
    cl.post(f"/charges/{det}/delete", data={"load_id": str(L)})
    check(float(money(L)["total_usd"]) == 2550, "removing an added charge")

    # 4. lumper added on a revised rate con: counted, but pass-through
    FOLDERS["fold-R9"].append(("r3", "rev2.pdf")); FILE_TIMES["r3"] = T0 + timedelta(days=3)
    R["r3"] = rc("9990001", 2735, [ch("linehaul", 2000), ch("fuel", 300), ch("layover", 250), ch("lumper", 185)],
                 dr="2026-10-13")
    collector.run_once()
    m = money(L)
    lx = q("SELECT route_miles, rate_per_mile FROM loads_ext WHERE id=%s", L)[0]
    check(float(m["total_usd"]) == 2735 and float(m["lumper_usd"]) == 185 and float(m["net_usd"]) == 2550
          and float(lx["rate_per_mile"]) == round(2550 / float(lx["route_miles"]), 2),
          f"lumper counted in total, left out of rate per mile ({m['total_usd']}, {lx})")
    check(q("SELECT count(*) AS n FROM load_charges WHERE load_id=%s AND source='manual'", L)[0]["n"] == 1,
          "added notes survive a revised rate con")

    # 5. re-reading the OLD PDF does not bring the old total back; 6. a newer copy without a rate keeps it
    cl.post("/files/r1/retry")
    FOLDERS["fold-R9"].append(("r4", "driver copy.pdf")); FILE_TIMES["r4"] = T0 + timedelta(days=4)
    R["r4"] = {**rc("9990001", None, [], dr="2026-10-13")}
    collector.run_once()
    check(float(money(L)["total_usd"]) == 2735, "re-read of an older PDF / newer copy without rate keep the newest total")

    # 7. hand-edited load: a revision is flagged, not applied, until you choose
    cl.post(f"/loads/{L}/approve")
    with db.conn() as c:
        c.execute("DELETE FROM load_charges WHERE load_id = %s AND source = 'pdf'", (L,))
    cl.post("/files/r3/retry")
    collector.run_once()
    check(q("SELECT count(*) AS n FROM load_charges WHERE load_id=%s AND source='pdf'", L)[0]["n"] == 4
          and float(money(L)["total_usd"]) == 2735, "approved load with the same total still gets its charge lines")
    FOLDERS["fold-R9"].append(("r5", "rev3.pdf")); FILE_TIMES["r5"] = T0 + timedelta(days=5)
    R["r5"] = rc("9990001", 2800, [ch("linehaul", 2000), ch("fuel", 300), ch("layover", 250), ch("lumper", 250)],
                 dr="2026-10-13")
    collector.run_once()
    m = money(L)
    check(float(m["total_usd"]) == 2735 and any(r.startswith("Revised rate con: total $2,800.00") for r in m["review_reasons"]),
          f"edited load: revision flagged, not applied ({m['review_reasons']})")
    check("Use revised" in cl.get("/review").text, "Needs Review offers 'Use revised'")
    cl.post(f"/loads/{L}/apply-ratecon", data={"next": "/review"})
    m = money(L)
    check(float(m["total_usd"]) == 2800 and m["review_reasons"] == [], "Use revised applies it")
    collector.run_once()
    check(money(L)["review_reasons"] == [], "…and it is not flagged again")

    # 8. pickup date moved too: suggested merge, not automatic
    FOLDERS["fold-R9"].append(("r6", "rev4.pdf")); FILE_TIMES["r6"] = T0 + timedelta(days=6)
    R["r6"] = rc("9990001", 2900, [ch("linehaul", 2100), ch("fuel", 300), ch("layover", 250), ch("lumper", 250)],
                 pu="2026-10-11", dr="2026-10-14")
    collector.run_once()
    L6 = q("SELECT load_id FROM files WHERE drive_file_id='r6'")[0]["load_id"]
    check(L6 != L and any("revised rate con of load 9990001" in r for r in money(L6)["review_reasons"]),
          "moved pickup date: separate load with a merge suggestion")
    check("Merge" in cl.get("/review").text and "Merge into load 9990001" in cl.get(f"/loads/{L6}").text, "Merge buttons shown")
    cl.post(f"/loads/{L6}/merge")
    check(q("SELECT 1 FROM loads WHERE id=%s", L6) == [] and q("SELECT load_id FROM files WHERE drive_file_id='r6'")[0]["load_id"] == L,
          "merged into the earlier load")
    # L was hand-edited (approved) - so the merged revision is flagged for a decision, then applied
    cl.post(f"/loads/{L}/apply-ratecon")
    m = money(L)
    check(float(m["total_usd"]) == 2900 and str(m["drop_date"]) == "2026-10-14", f"after merge the newest rate con wins ({m})")

    # 9. charges that don't add up are flagged; a different trip with the same bill # is not a revision
    FOLDERS["fold-R9"].append(("r7", "bad math.pdf")); FILE_TIMES["r7"] = T0 + timedelta(days=7)
    R["r7"] = rc("9990007", 1000, [ch("linehaul", 900)])
    FOLDERS["fold-R9"].append(("r8", "other trip.pdf")); FILE_TIMES["r8"] = T0 + timedelta(days=8)
    R["r8"] = rc("9990001", 1500, [ch("linehaul", 1500)], pu="2026-10-16", dr="2026-10-17",
                 pu_city=("Omaha", "NE"), dr_city=("Boise", "ID"))
    collector.run_once()
    L7 = q("SELECT load_id FROM files WHERE drive_file_id='r7'")[0]["load_id"]
    L8 = q("SELECT load_id FROM files WHERE drive_file_id='r8'")[0]["load_id"]
    check(any(r.startswith("Charges add up to $900.00 but the total is $1,000.00") for r in money(L7)["review_reasons"]),
          "charges that don't add up are flagged")
    check(money(L8)["review_reasons"] == [], "same bill #, different cities: not suggested as a revision")

    # 10. dashboard and CSV
    r = cl.get(f"/loads?period=all&driver={rita}&extras=1")
    check("9990001" in r.text and "9990007" not in r.text and "extras" in r.text, "'Only with extras' filter")
    csv_text = cl.get(f"/export.csv?period=all&driver={rita}").text
    check("Lumpers (USD)" in csv_text and "Layover 250.00" in csv_text, "CSV has linehaul / extras / lumpers and charges")
    for path in [f"/loads/{L}", "/review", f"/drivers/{rita}", "/loads?period=all", "/unassigned"]:
        check(cl.get(path).status_code == 200, f"{path} renders")

# ================================================================== v4.0: Today, statuses, time zones, live updates
import threading  # noqa: E402
from datetime import time as dtime  # noqa: E402
from app import board, live, timezones  # noqa: E402

check(timezones.parse_time("09/21/2026 08:00") == dtime(8, 0) and timezones.parse_time("Appt 1:30pm") == dtime(13, 30)
      and timezones.parse_time("8 AM - 2 PM") == dtime(8, 0) and timezones.parse_time("09/21/2026") is None,
      "appointment times parsed from printed text")
check(timezones.zone_for("TX", "El Paso") == "America/Denver" and timezones.zone_for("NE", "North Platte") == "America/Chicago"
      and timezones.zone_for("CO", "Denver", "08:00 CST") == "America/Chicago", "stop time zones (split states, printed zone)")

T = board.today()
with db.conn() as c:
    c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Tara', 'fold-T4'), ('Ivan', 'fold-I4')")
    FOLDERS["fold-T4"], FOLDERS["fold-I4"] = [], []
tara, ivan = (q("SELECT id FROM drivers WHERE name=%s", n)[0]["id"] for n in ("Tara", "Ivan"))


def mk_load(driver, bill, pu_day, pu_time, pu_tz, dr_day, dr_time, dr_tz, pu=("Omaha", "NE"), dr=("Denver", "CO")):
    with db.conn() as c:
        lid = c.execute("INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd) VALUES (%s,%s,%s,%s,1500) RETURNING id",
                        (driver, bill, pu_day, dr_day)).fetchone()["id"]
        c.execute("""INSERT INTO stops (load_id, seq, kind, location_name, address, city, state, stop_date, appt_time, tz) VALUES
                     (%s,1,'pickup','Shipper',%s,%s,%s,%s,%s,%s), (%s,2,'drop','Receiver',%s,%s,%s,%s,%s,%s)""",
                  (lid, f"1 A St, {pu[0]}, {pu[1]}", pu[0], pu[1], pu_day, pu_time, pu_tz,
                   lid, f"2 B St, {dr[0]}, {dr[1]}", dr[0], dr[1], dr_day, dr_time, dr_tz))
    return lid


late = mk_load(tara, "V4-LATE", T, dtime(0, 1), "America/Chicago", T + timedelta(days=1), dtime(9, 0), "America/Denver")
later = mk_load(ivan, "V4-LATER", T, dtime(23, 58), "America/Los_Angeles", T + timedelta(days=2), dtime(10, 0), "America/Denver",
                pu=("Fresno", "CA"), dr=("Boise", "ID"))
evs = {(e["bill_number"], e["kind"]): e for e in board.events(T, T + timedelta(days=3))}
check(evs[("V4-LATE", "pickup")]["problem"] and evs[("V4-LATE", "pickup")]["time_label"].endswith("CT"),
      f"pickup in the past (12:01 AM CT) is late ({evs[('V4-LATE', 'pickup')]['time_label']})")
check(not evs[("V4-LATER", "pickup")]["problem"] and evs[("V4-LATER", "pickup")]["time_label"].endswith("PT"),
      "pickup later today (11:58 PM PT) is not late, shown in Pacific time")

with TestClient(app) as cl:
    from tests._auth import login as _login  # v5.0: email + password, then the authenticator code
    _login(cl)
    check(cl.get("/", follow_redirects=False).headers["location"] == "/today", "home is Today")
    r = cl.get("/today")
    check(r.status_code == 200 and "V4-LATE" in r.text and "Pickup time passed, not loaded" in r.text
          and " late</strong>" in r.text and 'id="live"' in r.text, "Today shows the late pickup with an alert")
    check("Who needs a load" not in r.text and "Tara" in r.text, "v4.3: Today has no 'Who needs a load' list (the driver pickers show who is empty when)")
    check('class="pill bad"' in r.text, "menu shows the late badge")

    # Mark loaded with a live (htmx) button: 204 + refresh + toast, no reload
    r = cl.post(f"/loads/{late}/status", data={"status": "loaded", "next": "/today"}, headers={"HX-Request": "true"})
    trig = json.loads(r.headers.get("HX-Trigger", "{}"))
    check(r.status_code == 204 and trig.get("refresh") and "set to Loaded" in trig["toast"]["value"],
          "htmx status button answers 204 + refresh + toast")
    check(q("SELECT loaded_at IS NOT NULL AS l FROM loads WHERE id=%s", late)[0]["l"]
          and q("SELECT status FROM loads_ext WHERE id=%s", late)[0]["status"] == "loaded", "load marked Loaded")
    evs_late = [e for e in board.events(T, T + timedelta(days=3)) if e["bill_number"] == "V4-LATE"]
    check(all(e["id"] != late for e in board.problems() if e["kind"] == "pickup")
          and [e["kind"] for e in evs_late] == ["drop"], "late alert gone after Mark loaded; load moved to its drop")
    # without JavaScript: normal redirect
    r = cl.post(f"/loads/{late}/status", data={"status": "delivered", "next": "/today"}, follow_redirects=False)
    check(r.status_code == 303 and q("SELECT status FROM loads_ext WHERE id=%s", late)[0]["status"] == "delivered",
          "plain form also works (Delivered)")
    cl.post(f"/loads/{late}/status", data={"status": "booked"})
    check(q("SELECT status FROM loads_ext WHERE id=%s", late)[0]["status"] == "booked", "Undo sets it back to Booked")

    r = cl.get("/today?view=week")
    check(r.status_code == 200 and "V4-LATER" in r.text and "TODAY" in r.text, "week by day")
    r = cl.get("/today?view=drivers")
    check(r.status_code == 200 and "Tara" in r.text and "Omaha → Denver" in r.text, "week by driver lanes")
    # same-day reload: drop Wed morning, next pickup Wed -> same line; "empty" tag right after the Thu drop
    with db.conn() as c:
        c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Alex', 'fold-A4')")
        FOLDERS["fold-A4"] = []
    alex = q("SELECT id FROM drivers WHERE name='Alex'")[0]["id"]
    W = board.week_days(T + timedelta(days=7))
    la = mk_load(alex, "V4-CH1", W[0], None, "America/Chicago", W[2], None, "America/Chicago")
    lb = mk_load(alex, "V4-CH2", W[2], None, "America/Chicago", W[3], None, "America/Chicago")
    ln = [x for x in board.lanes(W) if x["driver_id"] == alex][0]
    bars = {x["id"]: x for x in ln["bars"]}
    check(ln["rows"] == 1 and bars[la]["row"] == bars[lb]["row"] == 1, "same-day reload stays on one line")
    check(bars[la]["col"] == 2 + 2 and bars[lb]["col"] == bars[la]["col"] + bars[la]["span"],
          f"drop counts as morning, next pickup right after it ({bars[la]['col']},{bars[la]['span']},{bars[lb]['col']})")
    e = ln["empty"]
    check(e is None, f"v4.5: a driver booked ahead gets no green 'Booked thru' tag ({e})")
    na = next(n for n in board.needs() if n["driver_id"] == alex)
    tp = cl.get("/today").text
    check(na["level"] == "ok" and f'data-key="need-{alex}"' not in tp, "Today: no need rows")
    with db.conn() as c:
        c.execute("DELETE FROM loads WHERE driver_id=%s", (alex,))
        c.execute("DELETE FROM drivers WHERE id=%s", (alex,))

    # loads picked up before the board started are history: not on Today / the week boards
    bs = q("SELECT value FROM settings WHERE key='board_start'")[0]["value"]
    check(bs == T.isoformat(), f"board start set on first v4 start ({bs})")
    old = mk_load(tara, "V4-OLD-HIST", T - timedelta(days=3), dtime(8, 0), "America/Denver", T - timedelta(days=1), dtime(9, 0), "America/Denver")
    check(q("SELECT status FROM loads_ext WHERE id=%s", old)[0]["status"] == "old", "load before the board start: status 'old'")
    W0 = board.week_days(T)
    check(all(e["id"] != old for e in board.events(T - timedelta(days=7), T + timedelta(days=7)))
          and all(e["id"] != old for e in board.problems())
          and all(b["id"] != old for ln in board.lanes(W0) for b in ln["bars"]), "old load not on Today, problems or week board")
    check("V4-OLD-HIST" not in cl.get("/today").text and "V4-OLD-HIST" in cl.get("/loads", params={"period": "all", "status": "old"}).text,
          "old load still in Loads (status Not tracked)")
    check("needs no marking" in cl.get(f"/loads/{old}").text, "load page explains why an old load isn't tracked")
    cl.post("/settings/board", data={"board_start": (T - timedelta(days=5)).isoformat()})
    check(q("SELECT status FROM loads_ext WHERE id=%s", old)[0]["status"] == "booked"
          and any(e["id"] == old for e in board.problems()), "moving the board start back brings it onto the board")
    cl.post("/settings/board", data={"board_start": T.isoformat()})
    check("Track loads picked up from" in cl.get("/settings").text, "Settings shows the board start")

    # ---- v4.1.5
    # old loads stay off the board even after someone marks them
    loadstore.set_status(old, "loaded")
    check(all(e["id"] != old for e in board.events(T - timedelta(days=7), T + timedelta(days=7))),
          "old load marked Loaded still stays off the board")
    # one load, one place: booked -> pickup day only; loaded -> drop day only
    one = mk_load(tara, "V415-ONE", T, dtime(23, 0), "America/Denver", T + timedelta(days=1), dtime(23, 0), "America/Denver")
    kinds = lambda: [(e["kind"], e["day"]) for e in board.events(T - timedelta(days=2), T + timedelta(days=3)) if e["id"] == one]  # noqa: E731
    check(kinds() == [("pickup", T)], f"booked load shows only on its pickup day ({kinds()})")
    loadstore.set_status(one, "loaded")
    check(kinds() == [("drop", T)], f"v4.6.3: a loaded load stays on its pickup day, showing its delivery ({kinds()})")
    evo = [e for e in board.events(T - timedelta(days=2), T + timedelta(days=3)) if e["id"] == one][0]
    check(evo["drop_day"] == T + timedelta(days=1) and evo["time_label"].startswith((T + timedelta(days=1)).strftime("%a %m/%d")),
          "the row says the drop day and time")
    loadstore.set_status(one, "delivered")
    check(kinds() == [("drop", T)], "delivered load also stays on its pickup day")
    # v4.6.5: loaded on an earlier day, delivering later -> "On the road" (not "Still open from earlier days")
    _bs = q("SELECT value FROM settings WHERE key = 'board_start'")[0]["value"]
    with db.conn() as c:
        c.execute("UPDATE settings SET value = %s WHERE key = 'board_start'", ((T - timedelta(days=5)).isoformat(),))
    road = mk_load(tara, "V465-ROAD", T - timedelta(days=1), dtime(8, 0), "America/Denver", T + timedelta(days=1), dtime(23, 0), "America/Denver")
    loadstore.set_status(road, "loaded")
    page = cl.get("/today?show=all").text
    sec_road = page.split('id="on-road"')[1].split("</section>")[0] if 'id="on-road"' in page else ""
    sec_open = page.split("Still open from earlier days")[1].split("</section>")[0] if "Still open from earlier days" in page else ""
    if f'data-key="ev-{road}"' not in sec_road:
        print("DEBUG road", 'id="on-road"' in page, f'ev-{road}' in page, [e["day"] for e in board.events(T - timedelta(days=14), T + timedelta(days=2)) if e["id"] == road],
              [(e.get("drop_day"), e["problem"], e["status"], e["kind"]) for e in board.events(T - timedelta(days=14), T + timedelta(days=2)) if e["id"] == road])
    check(f'data-key="ev-{road}"' in sec_road and f'data-key="ev-{road}"' not in sec_open,
          "v4.6.5: a load loaded yesterday that delivers tomorrow is 'On the road', not 'Still open from earlier days'")
    with db.conn() as c:
        c.execute("DELETE FROM loads WHERE id = %s", (road,))
        c.execute("UPDATE settings SET value = %s WHERE key = 'board_start'", (_bs,))
    # status switch can go any step back (no delete)
    cl.post(f"/loads/{one}/status", data={"status": "loaded"}, headers={"HX-Request": "true"})
    check(q("SELECT status FROM loads_ext WHERE id=%s", one)[0]["status"] == "loaded", "switch: Delivered back to Loaded")
    cl.post(f"/loads/{one}/status", data={"status": "booked"}, headers={"HX-Request": "true"})
    check(q("SELECT status FROM loads_ext WHERE id=%s", one)[0]["status"] == "booked"
          and q("SELECT count(*) AS n FROM loads WHERE id=%s", one)[0]["n"] == 1, "switch: back to Booked keeps the load")
    # city from the address, never the customer name
    with db.conn() as c:
        c.execute("""UPDATE stops SET city = NULL, state = NULL, location_name = 'CALIFORNIA CLOSETS DEN',
                       address = '6001 E 39th Ave, Denver, CO 80207' WHERE load_id = %s AND kind = 'pickup'""", (one,))
    ev = [e for e in board.events(T, T + timedelta(days=1)) if e["id"] == one][0]
    check(ev["place"] == "Denver, CO", f"city taken from the address when the city is empty ({ev['place']})")
    page = cl.get("/today?show=all").text
    row = page.split('data-key="ev-%d"' % one)[1].split("</summary>")[0]
    check("Denver, CO" in row and "CALIFORNIA CLOSETS" not in row, "row shows the city, not the customer name")
    check('name="status" value="loaded"' in page.split('data-key="ev-%d"' % one)[1].split("</details>")[0],
          "open panel has the Booked · Loaded · Delivered switch")
    # status buttons: combine, and remembered (cookie)
    un = mk_load(None, "V415-UN", T, dtime(23, 30), "America/Denver", T + timedelta(days=2), None, "America/Denver")
    r = cl.get("/today?show=unassigned")
    check("V415-UN" in r.text and "V415-ONE" not in r.text and "ft_show=unassigned" in r.headers.get("set-cookie", ""),
          "Unassigned button shows only loads without a driver, and is remembered")
    _blk = r.text.split('data-key="ev-%d"' % un)[1].split("</details>")[0]
    check('data-source="drivers"' in _blk and 'name="driver_id"' in _blk, "load without a driver gets the driver picker")
    r = cl.get("/today")
    check("V415-UN" in r.text and "V415-ONE" not in r.text, "coming back: same buttons still on")
    r = cl.get("/today?show=unassigned,booked")
    check("V415-UN" in r.text and "V415-ONE" in r.text, "buttons combine (Booked + Unassigned)")
    r = cl.get("/today?show=all")
    check("V415-ONE" in r.text and "Showing all loads" in r.text, "All resets the buttons")
    # ---- v4.1.7: rows, driver week, address reader
    from app.checks import city_state
    forms = ["2450 Commerce Ave North Platte NE 69101", "2450 Commerce Ave, North Platte NE 69101",
             "2450 Commerce Ave, North Platte, NE, 69101", "2450 Commerce Ave, North Platte, Nebraska 69101",
             "2450 Commerce Ave, North Platte, NE 69101-7709, USA"]
    check(all(city_state(a) == ("North Platte", "NE") for a in forms), "city read from every common address format")
    check(city_state("just a warehouse name") == (None, None), "no city invented when the address has none")
    page = cl.get("/today?show=all").text
    row = page.split('data-key="ev-%d"' % one)[1].split("</summary>")[0]
    check(f'href="/drivers/{tara}"' in row and "#V415-ONE" not in row, "row: driver name links to the driver, no bill # on the line")
    check("#V415-ONE" in page.split('data-key="ev-%d"' % one)[1].split("</details>")[0], "bill # is in the open panel")
    with db.conn() as c:
        tid = c.execute("INSERT INTO trailers (trailer_number) VALUES ('Y777') RETURNING id").fetchone()["id"]
        c.execute("UPDATE loads SET preloaded_trailer_id = %s WHERE id = %s", (tid, one))
    row = cl.get("/today?show=all").text.split('data-key="ev-%d"' % one)[1].split("</summary>")[0]
    check('class="pre-trl"' in row and "Y777" in row and "Preloaded ·" not in row, "preloaded trailer shown in yellow, no separate tag")
    dp = cl.get(f"/drivers/{tara}").text
    check("Omaha, NE → Denver, CO" in dp and "→</a>" in dp and "loads" in dp,
          "driver page: this week's loads, first city → last city, week arrows")
    W = board.week_days(T)
    dp_prev = cl.get(f"/drivers/{tara}", params={"week": (W[0] - timedelta(days=7)).isoformat()}).text
    pm = W[0] - timedelta(days=7)
    check(f"{pm:%m/%d/%Y} – {(pm + timedelta(days=6)):%m/%d/%Y}" in dp_prev and "V4-LATE" not in dp_prev.split('id="loads"')[1].split('id="checks"')[0] and "This week</a>" in dp_prev,
          "driver page: switch to the previous week")
    # ---- v4.1.8: multi-stop tags, numbers-only equipment, city letters, week bars that open
    from app.board import nice_city
    check(nice_city("GREAT FALLS") == "Great Falls" and nice_city("WINSTON-SALEM") == "Winston-Salem"
          and nice_city("McAllen") == "McAllen", "city names shown in normal letters")
    ms = mk_load(tara, "V418-MS", T, None, "America/Chicago", T + timedelta(days=2), None, "America/Denver",
                 pu=("NORTH PLATTE", "NE"), dr=("Salt Lake City", "UT"))
    with db.conn() as c:
        c.execute("""INSERT INTO stops (load_id, seq, kind, location_name, city, state, stop_date) VALUES
                     (%s, 3, 'pickup', 'B', 'Kearney', 'NE', %s), (%s, 4, 'drop', 'C', 'Denver', 'CO', %s)""",
                  (ms, T, ms, T + timedelta(days=1)))
        c.execute("UPDATE stops SET seq = 5 WHERE load_id = %s AND kind = 'drop' AND city = 'Salt Lake City'", (ms,))
    page = cl.get("/today?show=all").text
    blk = page.split('data-key="ev-%d"' % ms)[1].split("</details>")[0]
    summ = blk.split("</summary>")[0]
    check("North Platte, NE" in summ and "+1 pick" in summ, "pickup row: first pickup city + '+1 pick'")
    check(all(x in blk for x in ("P1", "P2", "D1", "D2", "Kearney, NE", "Denver, CO", "Salt Lake City, UT")),
          "open panel lists every stop")
    eq = summ.split('class="equip"')[1].split(">", 1)[1].split("</span>")[0]
    check(" / " in eq and "Truck" not in eq and "Trailer" not in eq, f"truck / trailer shown as numbers only ({eq.strip()})")
    loadstore.set_status(ms, "loaded")
    ev = [e for e in board.events(T, T + timedelta(days=4)) if e["id"] == ms][0]
    check(ev["kind"] == "drop" and ev["place"] == "Salt Lake City, UT" and ev["more_tag"] == "+1 drop",
          "drop row: last drop city + '+1 drop'")
    wk = cl.get("/today?view=drivers").text
    check(f'data-panel="lp-{ms}"' in wk and f'id="lp-{ms}"' in wk and 'name="status" value="delivered"' in wk.split(f'id="lp-{ms}"')[1].split("</form>")[0]
          and "Mark loaded</button>" not in wk, "week by driver: bar opens a panel with the status switch, no old buttons")
    with db.conn() as c:
        c.execute("DELETE FROM loads WHERE id = %s", (ms,))

    # ---- v4.1.9: preloaded load waits for its driver (hook day), confirm on pickup
    with db.conn() as c:
        hk = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Hank', 'fold-H9') RETURNING id").fetchone()["id"]
        FOLDERS["fold-H9"] = []
        t_old = c.execute("INSERT INTO trailers (trailer_number) VALUES ('H-OLD') RETURNING id").fetchone()["id"]
        t_pre = c.execute("INSERT INTO trailers (trailer_number) VALUES ('H-PRE') RETURNING id").fetchone()["id"]
        c.execute("INSERT INTO trailer_assignments (driver_id, trailer_id, start_date) VALUES (%s, %s, '2026-01-01')", (hk, t_old))
    cur_ = mk_load(hk, "H-CUR", T, None, "America/Chicago", T + timedelta(days=1), None, "America/Denver")
    loadstore.set_status(cur_, "loaded")
    pre = mk_load(hk, "H-PRE-LOAD", T, None, "America/Denver", T + timedelta(days=3), None, "America/Denver",
                  pu=("NAMPA", "ID"), dr=("Ogden", "UT"))
    with db.conn() as c:
        c.execute("UPDATE loads SET preloaded_trailer_id = %s WHERE id = %s", (t_pre, pre))
    evp = [e for e in board.events(T - timedelta(days=1), T + timedelta(days=4)) if e["id"] == pre]
    check(len(evp) == 1 and evp[0]["day"] == T and evp[0]["hook"] == T + timedelta(days=1) and "hooked" in evp[0]["note"]
          and not evp[0]["problem"], f"v4.5.4: preloaded load stays on its scheduled day, says when it's hooked, no alert ({evp and evp[0]['day']})")
    ln = [x for x in board.lanes(board.week_days(T)) if x["driver_id"] == hk][0] if board.week_days(T)[-1] >= T + timedelta(days=1) else None
    if ln:
        bp = [b for b in ln["bars"] if b["id"] == pre][0]
        bc = [b for b in ln["bars"] if b["id"] == cur_][0]
        check(not ln["strips"] and bp["row"] != bc["row"] and bp["col"] < bc["col"] + bc["span"] and bp["pre"]
              and not bp["overlap"] and not bc["overlap"] and bp["when"].startswith("P ") and "hooked" in bp["when"],
              f"v4.5.4 week by driver: the preload keeps its scheduled day and overlaps the current load (own line, no warning)")
        wkp = cl.get(f"/today?view=drivers&d={T.isoformat()}").text
        check('class="pre-trl" title="Preloaded on trailer H-PRE' in wkp and "after his drop" in wkp,
              "week by driver: the preload's bar shows its trailer and when he hooks it")
    page = cl.get("/today?show=all").text
    blk = page.split('data-key="ev-%d"' % pre)[1].split("</details>")[0]
    check('id="pc-%d"' % pre in blk and 'name="picked_up"' in blk and "Old trailer <strong>H-OLD</strong> will be left at <strong>Nampa, ID</strong>" in blk,
          "Loaded on a preloaded load asks: picked up on (date), old trailer left at the pickup")
    r = cl.post(f"/loads/{pre}/status", data={"status": "loaded", "picked_up": T.isoformat()}, headers={"HX-Request": "true"})
    check("left at Nampa, ID" in json.loads(r.headers["HX-Trigger"])["toast"]["value"]
          and q("SELECT parked_at FROM trailers WHERE id=%s", t_old)[0]["parked_at"] == "Nampa, ID", "confirm swaps the trailer and parks the old one")
    with db.conn() as c:
        c.execute("DELETE FROM loads WHERE driver_id = %s", (hk,))
        c.execute("DELETE FROM trailer_assignments WHERE driver_id = %s", (hk,))
        c.execute("DELETE FROM drivers WHERE id = %s", (hk,))

    # ---- v4.2: split a load into 2 legs (relay through the YARD)
    def tas(d):
        return q("SELECT trailer_id, start_date, end_date FROM trailer_assignments WHERE driver_id=%s ORDER BY start_date, id", d)
    with db.conn() as c:
        ar = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Aram Demo', 'fold-AR') RETURNING id").fetchone()["id"]
        bo = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Bob Relay', 'fold-BO') RETURNING id").fetchone()["id"]
        FOLDERS["fold-AR"] = []; FOLDERS["fold-BO"] = []
        t22 = c.execute("INSERT INTO trailers (trailer_number) VALUES ('A2822') RETURNING id").fetchone()["id"]
        tbo = c.execute("INSERT INTO trailers (trailer_number) VALUES ('B-OLD') RETURNING id").fetchone()["id"]
        t54 = c.execute("INSERT INTO trailers (trailer_number, parked_at, parked_since) VALUES ('5466', 'YARD', %s) RETURNING id",
                        (T - timedelta(days=5),)).fetchone()["id"]
        c.execute("INSERT INTO trailer_assignments (driver_id, trailer_id, start_date) VALUES (%s, %s, '2026-01-01'), (%s, %s, '2026-01-01')",
                  (ar, t22, bo, tbo))
    sl = mk_load(ar, "SPLIT-1", T, dtime(10, 0), "America/Chicago", T + timedelta(days=4), dtime(6, 0), "America/Denver",
                 pu=("GRAPEVINE", "TX"), dr=("Aurora", "CO"))
    page = cl.get("/today?show=all&view=week").text
    blk = page.split('data-key="ev-%d"' % sl)[1].split("</details>")[0]
    check('data-reveal="sp-%d"' % sl in blk and 'id="sp-%d"' % sl in blk and 'name="handoff" value="YARD"' in blk
          and blk.count('name="handoff_date"') == 5, "every load has a Split button that opens the split form (handoff YARD, one pill per day)")
    tpl = page.split('id="combo-trailers"')[1].split("</template>")[0]
    check(tpl.index(">5466<") < tpl.index(">A2822<") and "Empty · at YARD" in tpl and "In use" in tpl,
          "trailer search list: free trailers at the YARD first, trailers in use greyed")
    r = cl.post(f"/loads/{sl}/split", data={"handoff": "YARD", "handoff_date": (T + timedelta(days=1)).isoformat(),
                                             "empty_trailer_id": str(t54), "leg2_driver_id": ""}, headers={"HX-Request": "true"})
    check(r.status_code == 204 and "split at YARD" in json.loads(r.headers["HX-Trigger"])["toast"]["value"], "Split saves the 2 legs")
    r = cl.post(f"/loads/{sl}/split", data={"handoff": "YARD", "handoff_date": T.isoformat()}, headers={"HX-Request": "true"})
    check(json.loads(r.headers["HX-Trigger"])["toast"]["kind"] == "error", "a load can't be split twice")
    legs = {e["key"]: e for e in board.events(T - timedelta(days=1), T + timedelta(days=6)) if e["id"] == sl}
    check(set(legs) == {f"{sl}-1", f"{sl}-2"} and legs[f"{sl}-1"]["driver_id"] == ar and legs[f"{sl}-2"]["driver_id"] is None
          and legs[f"{sl}-2"]["day"] == T + timedelta(days=1) and legs[f"{sl}-2"]["place"] == "YARD",
          f"board shows leg 1 (Aram) and leg 2 (no driver, picks up at YARD) ({[(k, v['day'], v['place']) for k, v in legs.items()]})")
    check(legs[f"{sl}-1"]["route"] == "Grapevine, TX → YARD" and legs[f"{sl}-2"]["preloaded_trailer_number"] == "A2822",
          "leg 1 ends at the YARD; leg 2 hooks Aram's loaded trailer A2822")
    check(any(u["key"] == f"{sl}-2" for u in board.unassigned(50)), "leg 2 without a driver is listed as Unassigned")
    nd = {n["driver_id"]: n for n in board.needs()}
    check("YARD" in nd[ar]["text"], f"Aram becomes empty at the YARD ({nd[ar]['text']})")
    ln = {x["driver_id"]: x for x in board.lanes(board.week_days(T))}
    b1 = [b for b in ln[ar]["bars"] if b["id"] == sl]
    check(b1 and b1[0]["leg"] == 1 and b1[0]["route"] == "Grapevine → YARD", "week by driver: Aram's bar is leg 1 to the YARD")
    if (T + timedelta(days=1)) <= board.week_days(T)[-1]:
        check(any(s_.get("relay") for s_ in ln[ar]["strips"]) and any(b["leg"] == 2 for b in ln[None]["bars"]),
              "week by driver: purple 'waiting at YARD for leg 2' strip + leg 2 bar in Unassigned")
    page = cl.get("/today?show=all&view=week").text
    if 'data-key="ev-%d-2"' % sl not in page:          # 5.3.19: on a Sunday, tomorrow (leg 2) is in next week's list
        page = cl.get(f"/today?show=all&view=week&week={(T + timedelta(days=1)).isoformat()}").text + cl.get("/today?show=all").text
    blk = page.split('data-key="ev-%d-2"' % sl)[1].split("</details>")[0]
    check(f'/loads/{sl}/leg/2/assign' in blk and "Undo split" in blk and "Leg 2 of 2" in blk, "leg 2 row: driver search + Undo split")
    check(cl.get("/today?view=drivers").status_code == 200 and f'data-panel="lp-{sl}-1"' in cl.get("/today?view=drivers").text,
          "week by driver page renders the legs")
    r = cl.post(f"/loads/{sl}/status", data={"status": "loaded"}, headers={"HX-Request": "true"})
    check(json.loads(r.headers["HX-Trigger"])["toast"]["kind"] == "error", "the whole-load status button refuses a split load")
    notes = []
    loadstore.assign_load(sl, bo, notes=notes)
    check(q("SELECT driver_id FROM loads WHERE id=%s", sl)[0]["driver_id"] == ar and "undo the split" in notes[0],
          "changing the load's driver is refused while it is split")
    r = cl.post(f"/loads/{sl}/leg/2/status", data={"status": "loaded"}, headers={"HX-Request": "true"})
    check(json.loads(r.headers["HX-Trigger"])["toast"]["kind"] == "error", "leg 2 can't be Loaded without a driver")
    cl.post(f"/loads/{sl}/leg/2/assign", data={"driver_id": str(bo)}, headers={"HX-Request": "true"})
    check(q("SELECT leg2_driver_id FROM load_splits WHERE load_id=%s", sl)[0]["leg2_driver_id"] == bo, "leg 2 gets Bob")
    wk_b = [r for r in board.driver_week(bo, board.week_days(T + timedelta(days=1))[0]) if r["id"] == sl]
    wk_a = [r for r in board.driver_week(ar, board.week_days(T)[0]) if r["id"] == sl]
    check(wk_b and wk_b[0]["leg"] == 2 and wk_b[0]["total_usd"] is None and wk_a and wk_a[0]["total_usd"],
          "driver page week: leg 2 is on Bob's week without money; the money stays on Aram's leg 1")
    # leg 1 drops at the YARD: Aram leaves A2822 loaded there and takes 5466
    r = cl.post(f"/loads/{sl}/leg/1/status", data={"status": "delivered"}, headers={"HX-Request": "true"})
    msg = json.loads(r.headers["HX-Trigger"])["toast"]["value"]
    a22 = q("SELECT parked_at, parked_load_id FROM trailers WHERE id=%s", t22)[0]
    check(tas(ar)[-1]["trailer_id"] == t54 and a22["parked_at"] == "YARD" and a22["parked_load_id"] == sl
          and q("SELECT loaded_at FROM loads WHERE id=%s", sl)[0]["loaded_at"] is not None,
          f"leg 1 Delivered: A2822 left loaded at YARD, Aram takes 5466, load counts as picked up ({msg})")
    check("Loaded · waiting for leg 2" in cl.get("/fleet/trailers").text, "Fleet → Trailers: A2822 loaded, waiting for leg 2")
    r = cl.post(f"/loads/{sl}/leg/2/status", data={"status": "loaded", "picked_up": (T + timedelta(days=2)).isoformat()},
                headers={"HX-Request": "true"})
    check(tas(bo)[-1]["trailer_id"] == t22 and q("SELECT parked_at FROM trailers WHERE id=%s", tbo)[0]["parked_at"] == "YARD"
          and q("SELECT parked_load_id FROM trailers WHERE id=%s", t22)[0]["parked_load_id"] is None,
          "leg 2 Loaded: Bob hooks A2822 at YARD, his old trailer stays there")
    r = cl.post(f"/loads/{sl}/unsplit", headers={"HX-Request": "true"})
    check(json.loads(r.headers["HX-Trigger"])["toast"]["kind"] == "error", "undo split refused while leg 2 is picked up")
    cl.post(f"/loads/{sl}/leg/2/status", data={"status": "delivered"}, headers={"HX-Request": "true"})
    check(q("SELECT status FROM loads_ext WHERE id=%s", sl)[0]["status"] == "delivered", "leg 2 Delivered = the load is delivered")
    cl.post(f"/loads/{sl}/leg/2/status", data={"status": "booked"}, headers={"HX-Request": "true"})
    a22 = q("SELECT parked_at, parked_load_id FROM trailers WHERE id=%s", t22)[0]
    check(tas(bo)[-1]["trailer_id"] == tbo and tas(bo)[-1]["end_date"] is None and a22["parked_load_id"] == sl
          and q("SELECT status FROM loads_ext WHERE id=%s", sl)[0]["status"] == "loaded",
          "leg 2 back to Booked: Bob has his trailer again, A2822 waits at YARD again")
    page = cl.get(f"/loads/{sl}").text
    check("Split into 2 legs" in page and f"/loads/{sl}/leg/2/assign" in page and "Undo split" in page, "load page shows both legs")
    r = cl.post(f"/loads/{sl}/unsplit", headers={"HX-Request": "true"})
    check(r.status_code == 204 and not q("SELECT 1 FROM load_splits WHERE load_id=%s", sl)
          and tas(ar)[-1]["trailer_id"] == t22 and tas(ar)[-1]["end_date"] is None
          and q("SELECT parked_at FROM trailers WHERE id=%s", t54)[0]["parked_at"] == "YARD"
          and q("SELECT parked_load_id FROM trailers WHERE id=%s", t22)[0]["parked_load_id"] is None,
          "Undo split: one load again, Aram has A2822 back, 5466 is free at YARD again")
    check([e["key"] for e in board.events(T - timedelta(days=1), T + timedelta(days=6)) if e["id"] == sl] == [str(sl)],
          "after undo the board shows one load again")
    # breakdown case: split in a city, no trailer swap
    r = cl.post(f"/loads/{sl}/split", data={"handoff": "Amarillo, TX", "handoff_date": (T + timedelta(days=2)).isoformat(),
                                             "empty_trailer_id": "", "leg2_driver_id": str(bo)}, headers={"HX-Request": "true"})
    e2 = [e for e in board.events(T - timedelta(days=1), T + timedelta(days=6)) if e["key"] == f"{sl}-2"][0]
    check(e2["driver_id"] == bo and e2["place"] == "Amarillo, TX", "split anywhere (a city), leg 2 driver chosen right away")
    cl.post(f"/loads/{sl}/leg/1/status", data={"status": "delivered"}, headers={"HX-Request": "true"})
    check(tas(ar)[-1]["trailer_id"] == t22 and tas(ar)[-1]["end_date"] is not None
          and q("SELECT parked_at FROM trailers WHERE id=%s", t22)[0]["parked_at"] == "Amarillo, TX",
          "no trailer swap: Aram leaves A2822 in Amarillo and takes nothing")
    cl.post(f"/loads/{sl}/leg/1/status", data={"status": "loaded"}, headers={"HX-Request": "true"})
    check(tas(ar)[-1]["trailer_id"] == t22 and tas(ar)[-1]["end_date"] is None, "leg 1 back to Loaded gives A2822 back")
    # v4.2.1: empty trailer "Decide later"
    cl.post(f"/loads/{sl}/leg/1/status", data={"status": "booked"}, headers={"HX-Request": "true"})
    cl.post(f"/loads/{sl}/unsplit", headers={"HX-Request": "true"})
    page = cl.get("/today?show=all&view=week").text
    blk = page.split('data-key="ev-%d"' % sl)[1].split("</details>")[0]
    check('data-value="later"' in blk and blk.index('data-value="later"') < blk.index('data-value="none"')
          and 'name="empty_trailer_id" value="later"' in blk, "split form: empty trailer defaults to Decide later")
    cl.post(f"/loads/{sl}/split", data={"handoff": "YARD", "handoff_date": (T + timedelta(days=1)).isoformat(),
                                         "empty_trailer_id": "later", "leg2_driver_id": str(bo)}, headers={"HX-Request": "true"})
    check(q("SELECT empty_later, empty_trailer_id FROM load_splits WHERE load_id=%s", sl)[0]["empty_later"] is True, "Decide later is saved")
    page = cl.get("/today?show=all&view=week").text
    blk = page.split('data-key="ev-%d-1"' % sl)[1].split("</details>")[0]
    check("not decided yet" in blk and 'id="dc-%d-1"' % sl in blk and 'data-reveal="dc-%d-1"' % sl in blk,
          "leg 1: 'not decided yet' + Delivered asks which empty trailer he took")
    r = cl.post(f"/loads/{sl}/leg/2/status", data={"status": "loaded"}, headers={"HX-Request": "true"})
    check(json.loads(r.headers["HX-Trigger"])["toast"]["kind"] == "error", "leg 2 can't be picked up before the empty trailer is chosen")
    r = cl.post(f"/loads/{sl}/leg/1/status", data={"status": "delivered"}, headers={"HX-Request": "true"})
    check(json.loads(r.headers["HX-Trigger"])["toast"]["kind"] == "error" and not q("SELECT leg1_done_at FROM load_splits WHERE load_id=%s", sl)[0]["leg1_done_at"],
          "leg 1 Delivered without choosing the trailer is refused")
    cl.post(f"/loads/{sl}/split/empty", data={"empty_trailer_id": str(t54)}, headers={"HX-Request": "true"})
    cl.post(f"/loads/{sl}/split/empty", data={"empty_trailer_id": "later"}, headers={"HX-Request": "true"})
    check(q("SELECT empty_later FROM load_splits WHERE load_id=%s", sl)[0]["empty_later"] is True, "the empty trailer can be set and changed before the drop")
    cl.post(f"/loads/{sl}/leg/1/status", data={"status": "delivered", "empty_trailer_id": str(t54)}, headers={"HX-Request": "true"})
    check(tas(ar)[-1]["trailer_id"] == t54 and q("SELECT empty_later FROM load_splits WHERE load_id=%s", sl)[0]["empty_later"] is False,
          "confirming the drop with trailer 5466 gives Aram 5466")
    check("Split into 2 legs" in cl.get(f"/loads/{sl}").text, "load page with the split still renders")
    cl.post(f"/loads/{sl}/leg/1/status", data={"status": "booked"}, headers={"HX-Request": "true"})
    cl.post(f"/loads/{sl}/unsplit", headers={"HX-Request": "true"})

    # v4.2.1: driver page - short history, All loads tab
    with db.conn() as c:
        c.execute("INSERT INTO trailer_assignments (driver_id, trailer_id, start_date, end_date) VALUES (%s, %s, '2025-01-01', '2025-12-31')", (ar, tbo))
    for i in range(12):
        mk_load(ar, f"AR-OLD-{i:02d}", T - timedelta(days=30 + i * 5), None, "America/Chicago", T - timedelta(days=29 + i * 5), None, "America/Chicago",
                pu=("Wichita", "KS"), dr=("Tulsa", "OK"))
    dp = cl.get(f"/drivers/{ar}").text
    check('id="hist-trailer" class="hist-old" hidden' in dp and "Show history · 1 earlier trailer" in dp,
          "driver page: only the current trailer, older ones behind 'Show history'")
    check("All loads · 13" in dp and "?loads=all#loads" in dp, "driver page: All loads tab with the count")
    dp = cl.get(f"/drivers/{ar}?loads=all").text
    check(dp.count("AR-OLD-") == 9 and "SPLIT-1" in dp and 'class="month-row"' in dp and "Show 3 more · 3 left" in dp,
          "All loads: newest first, by month, 10 at a time with 'Show more'")
    dp = cl.get(f"/drivers/{ar}?loads=all&n=20").text
    check(dp.count("AR-OLD-") == 12, "Show more shows the rest")
    dp = cl.get(f"/drivers/{ar}?loads=all&q=split").text
    check("SPLIT-1" in dp and "AR-OLD-" not in dp.split('id="loads"')[1].split('id="checks"')[0], "All loads: search by bill #")
    dp = cl.get(f"/drivers/{ar}?loads=all&st=delivered").text
    check("SPLIT-1" not in dp.split('id="loads"')[1].split('id="checks"')[0] and "No loads." in dp, "All loads: status buttons")
    # v4.2.3: a preload hooked after this week ends must not add columns to the lane
    wk = board.week_days(T)
    nxt_mon = wk[-1] + timedelta(days=1)
    with db.conn() as c:
        xd = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Next Week Hook', 'fold-NW') RETURNING id").fetchone()["id"]
        FOLDERS["fold-NW"] = []
        tpx = c.execute("INSERT INTO trailers (trailer_number) VALUES ('NW-PRE') RETURNING id").fetchone()["id"]
    mk_load(xd, "NW-CUR", T, dtime(14, 0), "America/Denver", nxt_mon, dtime(14, 0), "America/Denver")
    pre_nw = mk_load(xd, "NW-PRE", T, None, "America/Chicago", nxt_mon + timedelta(days=1), None, "America/Denver")
    with db.conn() as c:
        c.execute("UPDATE loads SET preloaded_trailer_id = %s WHERE id = %s", (tpx, pre_nw))
    lnx = [x for x in board.lanes(wk) if x["driver_id"] == xd][0]
    bpn = [b_ for b_ in lnx["bars"] if b_["id"] == pre_nw]
    check(all(b_["col"] + b_["span"] - 1 <= 43 for b_ in lnx["bars"]) and bpn and bpn[0]["pre"] and not lnx["strips"],
          f"v4.5.4 preload hooked next Monday: shown on its scheduled day this week (overlapping), never past Sunday ({[(b_['col'], b_['span']) for b_ in lnx['bars']]})")
    with db.conn() as c:
        c.execute("DELETE FROM loads WHERE driver_id = %s", (xd,))
        c.execute("DELETE FROM drivers WHERE id = %s", (xd,))

    # v4.2.5: Week by driver uses the real times inside a day
    W2 = board.week_days(T + timedelta(days=7))
    with db.conn() as c:
        rt = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Real Times', 'fold-RT') RETURNING id").fetchone()["id"]
        ov = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Over Lap', 'fold-OV') RETURNING id").fetchone()["id"]
        FOLDERS["fold-RT"] = []; FOLDERS["fold-OV"] = []
    r1 = mk_load(rt, "RT-1", W2[0] - timedelta(days=1), dtime(10, 0), "America/Denver", W2[0], dtime(14, 0), "America/Denver")
    r2 = mk_load(rt, "RT-2", W2[0], dtime(21, 0), "America/Chicago", W2[2], dtime(7, 0), "America/Chicago")
    o1 = mk_load(ov, "OV-1", W2[0] - timedelta(days=1), None, "America/Chicago", W2[0], dtime(12, 0), "America/Chicago")
    o2 = mk_load(ov, "OV-2", W2[0], dtime(7, 0), "America/Chicago", W2[1], dtime(7, 0), "America/Denver")
    lanes2 = {x["driver_id"]: x for x in board.lanes(W2)}
    bb = {x["id"]: x for x in lanes2[rt]["bars"]}
    check(bb[r1]["row"] == bb[r2]["row"] == 1 and lanes2[rt]["rows"] == 1 and bb[r2]["col"] > bb[r1]["col"] + bb[r1]["span"] - 1
          and bb[r2]["col"] - 2 == 5,
          f"drop Mon 2:00 PM MT, next pickup Mon 9:00 PM CT: same line, Monday cut at the times ({bb[r1]['col']},{bb[r1]['span']},{bb[r2]['col']})")
    oo = {x["id"]: x for x in lanes2[ov]["bars"]}
    check(oo[o1]["row"] != oo[o2]["row"] and oo[o2]["overlap"] and oo[o1]["overlap"],
          "pickup Mon 7:00 AM before the Mon 12:00 PM drop: two lines, both marked 'Overlaps'")
    check('class="overlap-tag"' in cl.get(f"/today?view=drivers&date={W2[0].isoformat()}").text, "the overlap mark shows on the board")
    with db.conn() as c:
        c.execute("DELETE FROM loads WHERE driver_id IN (%s, %s)", (rt, ov))
        c.execute("DELETE FROM drivers WHERE id IN (%s, %s)", (rt, ov))
    # v4.2.5: drivers away (vacation)
    with db.conn() as c:
        aw1 = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Vacation Vic', 'fold-VV') RETURNING id").fetchone()["id"]
        aw2 = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Busy Away', 'fold-BA') RETURNING id").fetchone()["id"]
        FOLDERS["fold-VV"] = []; FOLDERS["fold-BA"] = []
    check(any(n["driver_id"] == aw1 for n in board.needs()), "before: Vic is in 'Who needs a load'")
    r = cl.post(f"/drivers/{aw1}/away", data={"start_date": T.isoformat(), "back_on": (T + timedelta(days=10)).isoformat(),
                                              "reason": "Vacation"}, headers={"HX-Request": "true"})
    check(r.status_code == 204 and "is away" in json.loads(r.headers["HX-Trigger"])["toast"]["value"], "set a driver away")
    check(not any(n["driver_id"] == aw1 for n in board.needs()), "away driver is not in 'Who needs a load'")
    ln_aw = {x["driver_id"]: x for x in board.lanes(board.week_days(T))}
    check(ln_aw[aw1]["hidden"] and ln_aw[aw1]["away"]["reason"] == "Vacation", "away driver with no loads: hidden from the board")
    page = cl.get("/today?view=drivers").text
    check('class="away-group"' in page and "Vacation Vic" in page.split('class="away-group"')[1] and "Back now" in page,
          "Week by driver: 'Away (N)' row at the bottom with Back now")
    check(f'data-reveal="aw-{aw2}"' in page and f'id="aw-{aw2}"' in page, "the ⋯ next to a driver opens the 'is away' form")
    opts = page.split('id="combo-drivers"')[1].split("</template>")[0] if 'id="combo-drivers"' in page else ""
    mk_load(aw2, "AWAY-BUSY", T, dtime(9, 0), "America/Denver", T + timedelta(days=1), dtime(9, 0), "America/Denver")
    cl.post(f"/drivers/{aw2}/away", data={"start_date": T.isoformat(), "not_sure": "1", "reason": "Home time"})
    ln_aw = {x["driver_id"]: x for x in board.lanes(board.week_days(T))}
    check(not ln_aw[aw2]["hidden"] and any(s_.get("away") for s_ in ln_aw[aw2]["strips"]),
          "away driver who still has a load stays on the board with a grey 'Away' block")
    bz = q("SELECT id FROM loads WHERE bill_number = 'AWAY-BUSY'")[0]["id"]
    with db.conn() as c:
        c.execute("UPDATE loads SET loaded_at = now() - interval '2 hours', delivered_at = now() - interval '1 hour' WHERE id = %s", (bz,))
    ln_aw = {x["driver_id"]: x for x in board.lanes(board.week_days(T))}
    check(ln_aw[aw2]["hidden"], "away driver whose only load this week is delivered: hidden (in 'Away' at the bottom)")
    with db.conn() as c:
        c.execute("UPDATE loads SET loaded_at = NULL, delivered_at = NULL WHERE id = %s", (bz,))
    page = cl.get("/today").text
    tpl = page.split('id="combo-drivers"')[1].split("</template>")[0]
    check(tpl.rfind("Vacation Vic") > tpl.find("Tara") and "Away</span>" in tpl, "driver pickers: away drivers at the bottom, tagged Away")
    dp = cl.get(f"/drivers/{aw1}").text
    check("Vacation · back" in dp and "Back now" in dp and "Change dates" in dp, "driver page shows the away line")
    cl.post(f"/drivers/{aw1}/away/end", data={})
    check(not board.away_on(T).get(aw1) and any(n["driver_id"] == aw1 for n in board.needs()), "Back now: on the board again")
    with db.conn() as c:
        c.execute("UPDATE driver_away SET start_date = %s, back_on = %s WHERE driver_id = %s", (T - timedelta(days=5), T, aw2))
    check(not board.away_on(T).get(aw2), "away ends by itself on the 'back on' day")
    with db.conn() as c:
        c.execute("DELETE FROM loads WHERE driver_id IN (%s, %s)", (aw1, aw2))
        c.execute("DELETE FROM drivers WHERE id IN (%s, %s)", (aw1, aw2))

    # v4.2.5: search pickers + history buttons
    dp = cl.get(f"/drivers/{tara}").text
    check('data-source="trailers"' in dp and 'data-source="trucks"' in dp and 'name="equipment_id"' in dp and "<select name=\"equipment_id\"" not in dp,
          "driver page: swap trailer / switch truck are search pickers")
    check(dp.count('class="hist-more"') >= 2 and ("No earlier trucks" in dp or "earlier truck" in dp), "driver page: history button on both cards")
    lp = cl.get(f"/loads/{later}").text
    check('id="combo-drivers"' in lp and 'id="combo-trailers"' in lp and 'name="trailer_id"' in lp, "load page: search pickers")
    ep = cl.get(f"/loads/{later}/edit").text
    check('data-source="trucks"' in ep and 'data-source="drivers"' in ep and '<select name="driver_id"' not in ep, "load edit: search pickers")

    # v4.2.5: calendar
    cp = cl.get("/today?view=calendar")
    check(cp.status_code == 200 and 'class="cal-grid"' in cp.text and cp.text.count('data-cal-day=') >= 28 and "Calendar" in cp.text,
          "calendar tab renders a month")
    cal = board.calendar(T.replace(day=1))
    check(len(cal["days"]) % 7 == 0 and cal["days"][0]["date"].weekday() == 0 and any(d_["today"] for d_ in cal["days"]),
          "calendar: whole weeks Monday-Sunday, today marked")
    allp = board.calendar(T.replace(day=1), mode="pickup")
    check(sum(len(d_["events"]) for d_ in allp["days"]) >= sum(1 for d_ in allp["days"] for e in d_["events"] if e["kind"] == "pickup")
          and all(e["kind"] == "pickup" for d_ in allp["days"] for e in d_["events"]), "calendar 'All pickups' shows pickups only")
    cal1 = board.calendar(T.replace(day=1), driver_id=tara)
    check(all(e["driver_id"] == tara for d_ in cal1["days"] for e in d_["events"]), "calendar: one driver at a time")

    # v4.2.5: red only 2 hours after the appointment
    from datetime import datetime as _dt, timezone as _tz2
    nowu = _dt.now(_tz2.utc)
    with db.conn() as c:
        gd = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Grace Test', 'fold-GR') RETURNING id").fetchone()["id"]
        FOLDERS["fold-GR"] = []
    def at_ago(mins):
        local = (nowu - timedelta(minutes=mins)).astimezone(ZoneInfo("America/Denver"))
        return local.date(), local.time().replace(second=0, microsecond=0)
    d1, t1 = at_ago(60)
    d2, t2 = at_ago(150)
    g1 = mk_load(gd, "GR-1H", d1, t1, "America/Denver", d1 + timedelta(days=2), None, "America/Denver")
    g2 = mk_load(gd, "GR-2H", d2, t2, "America/Denver", d2 + timedelta(days=2), None, "America/Denver")
    with db.conn() as c:
        c.execute("UPDATE settings SET value = %s WHERE key = 'board_start'", ((d2 - timedelta(days=1)).isoformat(),))
    ge = {e["id"]: e for e in board.events(d2 - timedelta(days=1), d1 + timedelta(days=1)) if e["id"] in (g1, g2)}
    check(not ge[g1]["problem"] and "turns red at" in ge[g1]["note"] and ge[g2]["problem"],
          f"1 h after the pickup: not red yet ('{ge[g1]['note']}'); 2 h 30 min after: red")
    with db.conn() as c:
        c.execute("DELETE FROM loads WHERE driver_id = %s", (gd,))
        c.execute("DELETE FROM drivers WHERE id = %s", (gd,))
    with db.conn() as c:
        c.execute("DELETE FROM loads WHERE id = %s", (sl,))
        c.execute("DELETE FROM trailer_assignments WHERE driver_id IN (%s, %s)", (ar, bo))
        c.execute("DELETE FROM drivers WHERE id IN (%s, %s)", (ar, bo))
    with db.conn() as c:
        c.execute("DELETE FROM loads WHERE id IN (%s, %s)", (one, un))
    r = cl.get("/loads", params={"period": "all", "status": "booked", "q": "V4-"})
    check("V4-LATE" in r.text and "V4-LATER" in r.text, "Loads status filter")
    check(f'href="/drivers/{tara}"' in r.text and f'href="/loads/{late}"' in r.text and '>Open</a>' not in r.text,  # v4.8: the back link remembers the list
          "Loads list: driver name opens the driver, bill # opens the load, no Open button")
    r = cl.get("/today")
    check('id="live-dot"' not in r.text and 'data-live="0"' in r.text and cl.get("/events").status_code == 204,
          "live updates off by default (LIVE_UPDATES)")
    _row = next(x for x in r.text.split("<details class=\"ev ")[1:] if "V4-LATE" in x.split("</details>")[0])
    ev_html = _row.split("</summary>")[0]          # the row itself (the opened panel has the details)
    check("Omaha, NE" in ev_html and "<div class=\"sub\">" not in ev_html and "$1,500" not in ev_html,
          "Today rows: place + bill # only (no route / rate line)")
    page = cl.get(f"/loads/{later}").text
    check("Open in Google Maps" in page and "google.com/maps/dir/" in page and 'title="Mark loaded"' in page,
          "load page: Google Maps route link + status buttons in the header (v4.5)")

    for path, title in [("/loads?tab=unassigned", "Loads"), ("/loads?tab=review", "Loads"), ("/fleet/map", "Fleet"),
                        ("/fleet/drivers", "Fleet"), ("/fleet/trucks", "Fleet"), ("/fleet/trailers", "Fleet"),
                        ("/reports", "Reports"), ("/reports?range=ytd", "Reports"), ("/reports?range=custom&from=2026-09-01&to=2026-10-31", "Reports"),
                        ("/settings", "Settings")]:
        rr = cl.get(path)
        check(rr.status_code == 200 and f"<title>{title}" in rr.text, f"{path} renders")
    check("Revenue per week" in cl.get("/reports").text and "Connections" in cl.get("/settings").text, "Reports and Settings content")
    for old, new in [("/unassigned", "/loads?tab=unassigned"), ("/review", "/loads?tab=review"),
                     ("/drivers", "/fleet/drivers"), ("/equipment", "/fleet/trucks")]:
        check(cl.get(old, follow_redirects=False).headers.get("location") == new, f"old link {old} → {new}")
    r = cl.post("/settings", data={"diesel_price": "3.9", "default_mpg": "6.6"}, follow_redirects=False)
    check(r.headers["location"] == "/settings", "Settings save returns to Settings")

    # live region request (what htmx sends) returns the page with the live part
    r = cl.get("/today", headers={"HX-Request": "true"})
    check(r.status_code == 200 and 'id="live"' in r.text and 'id="nav-badges"' in r.text, "live refresh request")

# Live updates: a change in the database reaches /events subscribers
import asyncio  # noqa: E402


async def _live_check():
    live.start()
    qq = live.subscribe()
    await asyncio.sleep(1.5)                       # listener connects
    await asyncio.to_thread(loadstore.set_status, later, "loaded")
    try:
        got = await asyncio.wait_for(qq.get(), timeout=10)
    finally:
        live.unsubscribe(qq)
        await live.stop()
    return got

got = asyncio.run(_live_check())
check("loads" in got, f"database change announced to open pages ({got})")

# PDF with a printed time + zone -> stop gets appointment time and zone; old stops are back-filled
FOLDERS["fold-T4"].append(("t4", "tz.pdf"))
R["t4"] = {"freight_bill_number": "V4-TZ", "broker_name": "X", "truck_number": None, "trailer_number": None,
           "stops": [{**u_stop("pickup", "A", "1 A St, Dallas, TX", "Dallas", "TX", str(T)), "time": "14:30", "timezone": "CST"},
                     {**u_stop("drop", "B", "2 B St, El Paso, TX", "El Paso", "TX", str(T + timedelta(days=1))), "time": None, "timezone": None,
                      "date_text": f"{T + timedelta(days=1):%m/%d/%Y} 0700 hrs"}],
           "weight_lbs": 1, "total_rate_usd": 1000, "charges": []}
with db.conn() as c:
    lid_old = c.execute("INSERT INTO loads (driver_id, bill_number) VALUES (%s, 'V4-OLD') RETURNING id", (tara,)).fetchone()["id"]
    c.execute("""INSERT INTO stops (load_id, seq, kind, city, state, stop_date, date_text) VALUES
                 (%s, 1, 'pickup', 'Scottsbluff', 'NE', %s, '10/05/2026 08:00 MT')""", (lid_old, T))
collector.run_once()
st = q("""SELECT s.kind, s.appt_time, s.tz FROM stops s JOIN loads l ON l.id = s.load_id
           WHERE l.bill_number = 'V4-TZ' ORDER BY s.seq""")
check(st[0]["appt_time"] == dtime(14, 30) and st[0]["tz"] == "America/Chicago"
      and st[1]["appt_time"] == dtime(7, 0) and st[1]["tz"] == "America/Denver",
      f"stop times and zones from the rate con ({st})")
old = q("SELECT appt_time, tz FROM stops WHERE load_id=%s", lid_old)[0]
check(old["appt_time"] == dtime(8, 0) and old["tz"] == "America/Denver", f"older stops back-filled ({old})")

# v4.2.4: times written as "10/09/2026 1500" and FCFS windows
from app import timezones as _tz  # noqa: E402
check(_tz.parse_time("Arrive Between: 10/09/2026 1500 And:") == dtime(15, 0) and _tz.parse_time("10/11/2026 0500") == dtime(5, 0)
      and _tz.parse_time("10/13/2026 FCFS 10:00:00-17:00:00") == dtime(10, 0) and _tz.parse_time("AURORA CO 80019") is None
      and _tz.parse_time("1500 Main St, Denver CO 80019") is None and _tz.parse_time("10/13/2026") is None,
      "time reader: military time after a date, FCFS window start; ZIPs and street numbers ignored")
with db.conn() as c:
    c.execute("DELETE FROM settings WHERE key = 'times_backfill_424'")
    sid = c.execute("""INSERT INTO stops (load_id, seq, kind, city, state, stop_date, date_text, tz)
                       VALUES (%s, 9, 'pickup', 'Wilmington', 'IL', %s, '10/09/2026 1500', 'America/Chicago') RETURNING id""",
                    (lid_old, T)).fetchone()["id"]
loadstore.backfill_missing_times()
check(q("SELECT appt_time FROM stops WHERE id=%s", sid)[0]["appt_time"] == dtime(15, 0), "saved stops get the time the old reader missed")
check("1500" in extract.PROMPT and "FCFS" in extract.PROMPT and "Ignore times" not in extract.PROMPT,
      "Gemini is told about military times and FCFS windows (and no longer to ignore times)")

# v4.3: Preloads tab - preloads by loading day, trailers' last known place, yards
from app import yard as yd  # noqa: E402
with db.conn() as c:
    c.execute("UPDATE settings SET value = %s WHERE key = 'board_start'", ((T - timedelta(days=40)).isoformat(),))
    ys = c.execute("SELECT * FROM yards ORDER BY kind <> 'home', sort").fetchall()
    check(ys[0]["kind"] == "home" and any(y["city"] == "North Platte" and y["state"] == "NE" for y in ys),
          "yards: our yard + North Platte are there from the start")
    np_id = next(y["id"] for y in ys if y["city"] == "North Platte")
    home_id = ys[0]["id"]
    pd1 = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Pre Driver', 'fold-PD1') RETURNING id").fetchone()["id"]
    FOLDERS["fold-PD1"] = []
    tA = c.execute("INSERT INTO trailers (trailer_number) VALUES ('PT-A') RETURNING id").fetchone()["id"]
    tB = c.execute("INSERT INTO trailers (trailer_number) VALUES ('PT-B') RETURNING id").fetchone()["id"]
    tC = c.execute("INSERT INTO trailers (trailer_number) VALUES ('PT-C') RETURNING id").fetchone()["id"]
    tD = c.execute("INSERT INTO trailers (trailer_number) VALUES ('PT-D') RETURNING id").fetchone()["id"]
NP = ("North Platte", "NE")
p_old = mk_load(None, "PRE-OLD", T - timedelta(days=2), None, "America/Chicago", T + timedelta(days=1), None, "America/Denver", pu=NP, dr=("Boise", "ID"))
p_tmr = mk_load(None, "PRE-TMR", T + timedelta(days=1), dtime(8, 0), "America/Chicago", T + timedelta(days=3), None, "America/Denver", pu=NP, dr=("Moberly", "MO"))
p_flag = mk_load(None, "PRE-FLAG", T + timedelta(days=2), None, "America/Chicago", T + timedelta(days=4), None, "America/Denver", pu=NP, dr=("Nampa", "ID"))
p_sug = mk_load(None, "PRE-SUG", T + timedelta(days=3), None, "America/Chicago", T + timedelta(days=5), None, "America/Denver", pu=NP, dr=("Caldwell", "ID"))
p_oth = mk_load(None, "PRE-OTH", T + timedelta(days=1), None, "America/Chicago", T + timedelta(days=3), None, "America/Denver", pu=("Grapevine", "TX"))
loadstore.set_preloaded_trailer(p_old, tA)
loadstore.set_preloaded_trailer(p_tmr, tB)
loadstore.set_preloaded_trailer(p_oth, tC)
loadstore.mark_preload(p_flag, True)
pre = yd.preloads("", T)
col = {c_["key"]: c_ for c_ in pre["cols"]}
bills = lambda cs: [x["bill_number"] for x in cs]  # noqa: E731
check(pre["at"] == str(np_id) and "PRE-OLD" in bills(col["yard"]["cards"]) and col["yard"]["cards"][0]["state"] == "yard",
      "a preload loaded 2 days ago and not hooked waits in the yard column")
check("PRE-TMR" in bills(col[(T + timedelta(days=1)).isoformat()]["cards"]) and "PRE-FLAG" in bills(col[(T + timedelta(days=2)).isoformat()]["cards"]),
      "preloads sit on the day the shipper loads them (a marked preload with no trailer too)")
check("PRE-OTH" not in [x["bill_number"] for c_ in pre["cols"] for x in c_["cards"]]
      and "PRE-OTH" in [x["bill_number"] for c_ in yd.preloads("other", T)["cols"] for x in c_["cards"]],
      "shipper filter: North Platte by default, other shippers on their own button")
check("PRE-SUG" in [x["bill_number"] for x in pre["suggest"]] and "PRE-TMR" not in [x["bill_number"] for x in pre["suggest"]],
      "a North Platte pickup that isn't marked is suggested as a preload")
check(yd.waiting_count(T) >= 1, "the Preloads tab shows how many wait")

# trailers: preloaded in North Platte -> North Platte yard; YARD -> our yard; set by hand -> elsewhere
with db.conn() as c:
    c.execute("UPDATE trailers SET parked_at = 'YARD', parked_since = %s WHERE id = %s", (T - timedelta(days=12), tD))
tp = {r["id"]: r for r in yd.trailer_places(T)["rows"]}
check(tp[tA]["group"] == f"y{np_id}" and tp[tA]["state"] == "Loaded" and "PRE-OLD" in tp[tA]["how"],
      f"a trailer loaded with a waiting preload is in the North Platte yard, Loaded ({tp[tA]['how']})")
check(tp[tB]["group"] == f"y{np_id}" and tp[tB]["state"] == "Empty", "a trailer waiting to be loaded tomorrow: North Platte, Empty")
check(tp[tD]["group"] == f"y{home_id}" and tp[tD]["old"] and tp[tD]["age"] == "12 days",
      "a trailer left at YARD 12 days ago is in our yard, marked not seen for 10+ days")
loadstore.set_trailer_location(tD, "Denver, CO", "In shop", "needs tires")
tp = {r["id"]: r for r in yd.trailer_places(T)["rows"]}
check(tp[tD]["group"] == "else" and tp[tD]["state"] == "In shop" and "needs tires" in tp[tD]["how"] and tp[tD]["manual"],
      "Set location by hand wins (Denver shop, In shop, with the note)")
with db.conn() as c:
    c.execute("UPDATE yards SET city = 'Denver', state = 'CO' WHERE id = %s", (home_id,))
tp = {r["id"]: r for r in yd.trailer_places(T)["rows"]}
check(tp[tD]["group"] == f"y{home_id}", "once our yard has a city, a trailer in that city shows in our yard")
with db.conn() as c:
    c.execute("UPDATE yards SET city = NULL, state = NULL WHERE id = %s", (home_id,))

with TestClient(app) as cl:
    from tests._auth import login as _login  # v5.0: email + password, then the authenticator code
    _login(cl)
    h = {"HX-Request": "true"}
    r = cl.post(f"/loads/{p_tmr}/preload/state", data={"state": "hooked"}, headers=h)
    check(r.status_code == 204 and "hooks it first" in r.headers.get("HX-Trigger", ""), "Hooked needs a driver first")
    r = cl.post(f"/loads/{p_tmr}/preload/state", data={"state": "yard"}, headers=h)
    check(r.status_code == 204 and q("SELECT yard_state FROM loads WHERE id=%s", p_tmr)[0]["yard_state"] == "yard",
          "status: Loaded · in yard set by hand")
    cl.post(f"/loads/{p_tmr}/assign", data={"driver_id": str(pd1)}, headers=h)
    r = cl.post(f"/loads/{p_tmr}/preload/state", data={"state": "hooked"}, headers=h)
    st = q("SELECT loaded_at, trailer_swap FROM loads WHERE id=%s", p_tmr)[0]
    check(r.status_code == 204 and st["loaded_at"] and st["trailer_swap"], "Hooked = Loaded, and the driver gets the preloaded trailer")
    tp = {r_["id"]: r_ for r_ in yd.trailer_places(T)["rows"]}
    check(tp[tB]["group"] == "road" and "Pre Driver" in tp[tB]["place"], "after hooking, the trailer is on the road with the driver")
    cl.post(f"/loads/{p_tmr}/preload/state", data={"state": "scheduled"}, headers=h)
    st = q("SELECT loaded_at, trailer_swap, yard_state FROM loads WHERE id=%s", p_tmr)[0]
    check(not st["loaded_at"] and not st["trailer_swap"] and st["yard_state"] == "scheduled", "back to Scheduled undoes the hook")
    r = cl.post(f"/loads/{p_sug}/preload/mark", data={"on": "1"}, headers=h)
    check(q("SELECT preload FROM loads WHERE id=%s", p_sug)[0]["preload"], "It's a preload puts a suggested load on the page")
    r = cl.post(f"/loads/{p_flag}/preload", data={"trailer_id": str(tC), "keep": "1"}, headers=h)
    cl.post(f"/loads/{p_flag}/preload", data={"trailer_id": "", "keep": "1"}, headers=h)
    check(q("SELECT preload, preloaded_trailer_id FROM loads WHERE id=%s", p_flag)[0]["preload"],
          "clearing the trailer on the Preloads page keeps it a preload")
    page = cl.get(f"/today?view=preloads&pre={p_old}").text
    check("Waiting in yard" in page and "PRE-OLD" in page and "PRE-FLAG" in page and "No trailer yet" in page
          and 'data-pre-panel="%d"' % p_old in page and "Trailers · last known location" in page and "Our yard" in page
          and "North Platte yard" in page and 'id="combo-pretrailers"' in page, "the Preloads tab shows the days, the panel and the trailers")
    check("Preloads" in cl.get("/today").text, "Preloads tab on Today")
    r = cl.post(f"/trailers/{tD}/location", data={"place": "other", "other": "Greeley, CO", "state": "Empty", "note": ""}, headers=h)
    check(q("SELECT loc_place FROM trailers WHERE id=%s", tD)[0]["loc_place"] == "Greeley, CO", "Set location form: other place")
    cl.post(f"/trailers/{tD}/location", data={"clear": "1"}, headers=h)
    check(q("SELECT loc_place FROM trailers WHERE id=%s", tD)[0]["loc_place"] is None, "Back to automatic clears it")
    cl.post("/yards", data={"name": "Ogden", "city": "Ogden", "state": "ut"})
    y2 = q("SELECT * FROM yards WHERE name='Ogden'")
    check(y2 and y2[0]["state"] == "UT" and "Ogden" in cl.get("/settings").text, "Settings: add a shipper yard")
    cl.post(f"/yards/{y2[0]['id']}", data={"delete": "1"})
    cl.post(f"/yards/{home_id}", data={"delete": "1"})
    check(not q("SELECT 1 FROM yards WHERE name='Ogden'") and q("SELECT 1 FROM yards WHERE id=%s", home_id),
          "a shipper yard can be removed, our yard can't")
    cl.post(f"/loads/{p_flag}/preload/mark", data={"on": "0"}, headers=h)
    check(not q("SELECT preload FROM loads WHERE id=%s", p_flag)[0]["preload"], "Not a preload takes it off the page")

# v4.4: ELDs (GTG via Logitex, Sharp) against a fake server - keys, polling, linking, map, parking, trip, IFTA
import httpx as _hx  # noqa: E402
from datetime import timezone as _tz_utc  # noqa: E402
from app import eld as E, vault as V, config as _cfg  # noqa: E402
_cfg.APP_ENCRYPTION_KEY = "Zm9yLXRlc3RzLW9ubHktMzItYnl0ZXMtbG9uZy1rZXk="
check(V.available() and V.decrypt(V.encrypt("secret-token-1234")) == "secret-token-1234" and V.encrypt("x") != "x"
      and V.last4("secret-token-1234") == "1234", "keys are encrypted and can be read back with APP_ENCRYPTION_KEY")
CID, OTHER = "11111111-2222-3333-4444-555555555555", "99999999-0000-0000-0000-000000000000"
LTOK, STOK = "eyJ-logitex-test-token-abcd", "eyJ-sharp-test-token-wxyz"
NOW = datetime.now(_tz_utc.utc).replace(microsecond=0)
iso = lambda d: d.astimezone(_tz_utc.utc).replace(tzinfo=None).isoformat()  # noqa: E731  (Logitex: UTC, no zone)
SEEN = []
EV = {"v47": []}
HOS_FAKE: list = []  # noqa: E305  (v4.3.3: what the fake Sharp /hos-status/ returns)
def fake(method, url, params=None, json=None, headers=None):  # noqa: E302
    params = dict(params or {})
    SEEN.append((method, url, params, headers or {}))
    if url.startswith(E.LOGITEX_BASE):
        if (headers or {}).get("Authorization") != f"Bearer {LTOK}":
            return _hx.Response(401, request=_hx.Request(method, url))
        path = url[len(E.LOGITEX_BASE):]
        if path == "/company":
            data = [{"id": CID, "name": "Test Freight LLC"}] if params.get("id") == f"eq.{CID}" else []
        elif path == "/vehicle":
            data = [{"id": "v47", "name": " E47", "vin": "1TESTTRUCK0000047", "is_active": True, "company_id": CID},
                    {"id": "vX", "name": "OTHERS", "vin": "X", "is_active": True, "company_id": OTHER}]
        elif path == "/driver":
            data = [{"id": "d1", "first_name": "Eldon", "last_name": "Tester", "is_active": True, "company_id": CID},
                    {"id": "d2", "first_name": "Kim", "last_name": "", "is_active": True, "company_id": CID}]
        elif path == "/vehicle_state":
            data = [{"company_id": CID, "location_lat": 41.05, "location_lon": -100.75, "location_text": "8mi S from North platte, NE",
                     "location_state": "NE", "speed": 99, "odometer": 759387.211718, "fuel_level": 49.6,
                     "updated_at": iso(NOW - timedelta(minutes=1)), "vehicle": {"id": "v47", "name": " E47", "vin": "1TESTTRUCK0000047"}}]
        elif path == "/rpc/get_vehicle_events":
            data = EV.get(json["vehicle_id"], [])[json.get("offset", 0): json.get("offset", 0) + json.get("limit", 100)]
        else:
            data = []
        return _hx.Response(200, json=data, request=_hx.Request(method, url))
    if url.startswith(E.SHARP_BASE):
        if params.get("token") != STOK:
            return _hx.Response(401, request=_hx.Request(method, url))
        path = url[len(E.SHARP_BASE):]
        if path == "/asset-position/truck-list":
            data = [{"truckId": 5423, "truckNumber": "E168", "vin": "1TESTTRUCK0000168", "signalTime": int((NOW - timedelta(minutes=3)).timestamp() * 1000),
                     "lat": "41.10057", "lng": "-104.84859", "odometer": "47733.81", "locality": "WY", "address": "Cheyenne",
                     "driverId": 1154, "speed": "0 mph"}]
        elif path == "/drivers/":
            data = [{"driverId": 1154, "firstName": "Arnold", "lastName": "Bagwell", "status": "active"}]
        elif path == "/asset/trucks":
            data = [{"truckId": 5423, "truckNumber": "E168", "vin": "1TESTTRUCK0000168", "status": "ACTIVE"}]
        elif path == "/hos-status/":
            ids = set((params.get("ids") or "").split(","))
            data = {"result": [h for h in HOS_FAKE if str(h["driverId"]) in ids]}
        else:
            data = []
        return _hx.Response(200, json=data, request=_hx.Request(method, url))
    return _hx.Response(404, request=_hx.Request(method, url))
E._client.request = fake

p_ = E.parse_logitex_state({"location_lat": 1, "location_lon": 2, "speed": 100, "odometer": 1000, "location_state": "ne",
                            "updated_at": "2026-10-12T00:23:11.498406", "vehicle": {"id": "a", "name": " 47"}})
check(p_["odometer_mi"] == 621.37 and p_["speed_mph"] == 62.1 and p_["state"] == "NE" and p_["name"] == "47"
      and p_["at"].tzinfo is not None and p_["at"].hour == 0, "GTG: km -> miles, km/h -> mph, time without zone = UTC")
s_ = E.parse_sharp_truck({"truckId": 1, "truckNumber": "083", "signalTime": 1791840141581, "lat": "39.87", "lng": "-104.9",
                          "odometer": "600468.89", "locality": "CO", "address": "Thornton", "speed": "57 mph", "driverId": 817})
check(s_["odometer_mi"] == 600468.89 and s_["speed_mph"] == 57 and s_["place"] == "Thornton, CO" and s_["driver_ext"] == "817",
      "Sharp: odometer already in miles, speed from '57 mph', city + state")

with db.conn() as c:
    c.execute("DELETE FROM eld_connections")
    t47 = c.execute("INSERT INTO trucks (unit_number, vin) VALUES ('E47', NULL) RETURNING id").fetchone()["id"]
    t168 = c.execute("INSERT INTO trucks (unit_number, vin) VALUES ('E-168', '1TESTTRUCK0000168') RETURNING id").fetchone()["id"]
    edr = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Eldon Tester', 'fold-ELD') RETURNING id").fetchone()["id"]
    FOLDERS["fold-ELD"] = []
    c.execute("INSERT INTO truck_assignments (driver_id, truck_id, start_date) VALUES (%s, %s, %s)", (edr, t47, T - timedelta(days=30)))

with TestClient(app) as cl:
    from tests._auth import login as _login  # v5.0: email + password, then the authenticator code
    _login(cl)
    r = cl.post("/eld/connections", data={"provider": "logitex", "token": "wrong-token-0000", "company_id": CID}, follow_redirects=False)
    check(not q("SELECT 1 FROM eld_connections"), "a token that fails the test is not saved")
    r = cl.post("/eld/connections", data={"provider": "logitex", "token": LTOK, "company_id": OTHER + "x"})
    check(not q("SELECT 1 FROM eld_connections"), "a company ID the token can't see is not saved")
    cl.post("/eld/connections", data={"provider": "logitex", "token": LTOK, "company_id": CID})
    cl.post("/eld/connections", data={"provider": "sharp", "token": STOK})
    rows = q("SELECT provider, secret_enc, secret_last4, company_id FROM eld_connections ORDER BY id")
    check(len(rows) == 2 and all(r_["secret_enc"] and LTOK not in r_["secret_enc"] and STOK not in r_["secret_enc"] for r_ in rows)
          and rows[0]["secret_last4"] == "abcd" and rows[0]["company_id"] == CID, "both ELDs saved, tokens encrypted, last 4 kept")
    page = cl.get("/settings/eld").text
    check("Test Freight LLC" in page or "Test OK" in page or "ELD connections" in page, "Settings → ELD page opens")
    check(LTOK not in page and STOK not in page and "••••abcd" in page.replace("••••••••••••", "••••"), "the page never shows a saved token, only its last 4")
    gtg_calls = [x for x in SEEN if x[1].startswith(E.LOGITEX_BASE) and x[1].endswith(("/vehicle", "/driver", "/vehicle_state"))]
    check(all(x[2].get("company_id") == f"eq.{CID}" for x in gtg_calls) and gtg_calls, "every GTG list request is filtered to your company")

    # first check: lists, auto-linking, positions; GTG history
    base = NOW - timedelta(hours=3)
    EV["v47"] = [{"created_at": iso(base + timedelta(minutes=2 * i)), "location_lat": 41.0 + i * 0.01, "location_lon": -101.0,
                  "location_state": "NE" if i < 30 else "KS", "odometer": 759000 + i * 3.2, "speed": 96, "location_valid": True}
                 for i in range(60)]
    E.poll(force=True)
    v = {r_["ext_id"]: r_ for r_ in q("SELECT * FROM eld_vehicles")}
    check("vX" not in v, "another company's truck in the answer is dropped (company filter)")
    check(v["v47"]["truck_id"] == t47 and v["v47"]["match_how"] == "unit" and v["5423"]["truck_id"] == t168 and v["5423"]["match_how"] == "vin",
          "trucks linked automatically: by unit # (E47) and by VIN (Sharp 168)")
    dr = {r_["name"]: r_ for r_ in q("SELECT * FROM eld_drivers")}
    check(dr["Eldon Tester"]["driver_id"] == edr and dr["Eldon Tester"]["match_how"] == "name" and dr["Kim"]["driver_id"] is None,
          "drivers linked by full name; one-word accounts like 'Kim' are left for you")
    n47 = q("SELECT count(*) AS n, max(odometer_mi) AS mx FROM truck_positions WHERE truck_id=%s", t47)[0]
    check(n47["n"] >= 61 and float(n47["mx"]) > 470000, f"GTG: live position + history saved, in miles ({n47['n']} points)")
    check(q("SELECT count(*) AS n FROM truck_positions WHERE truck_id=%s", t168)[0]["n"] == 1, "Sharp: position saved")
    E.poll(force=True)
    check(q("SELECT count(*) AS n FROM truck_positions WHERE truck_id=%s", t168)[0]["n"] == 1, "the same position isn't saved twice")
    check(q("SELECT last_error, info FROM eld_connections WHERE provider='sharp'")[0]["last_error"] is None, "Sharp check OK")

    lv = E.live(T)
    a47 = next(x for x in lv["active"] if x["id"] == t47)
    a168 = next(x for x in lv["active"] if x["id"] == t168)
    check(a47["moving"] and a47["status"].startswith("Moving · 61") and a47["eld"] == "GTG" and a47["driver"] == "Eldon Tester"
          and a47["fuel"] == "50%", f"map: E47 moving 61 mph, GTG, its driver, fuel ({a47['status']})")
    check(not a168["moving"] and a168["status"].startswith("Stopped") and a168["eld"] == "Sharp" and a168["pos"]["place"] == "Cheyenne, WY",
          "map: Sharp truck stopped in Cheyenne, WY")
    fm = cl.get("/fleet/map").text
    check('id="fleet-map"' in fm and 'data-unit="E47"' in fm and "Cheyenne, WY" in fm and LTOK not in fm, "Fleet → Map shows the trucks")

    # park / back / off
    cl.post(f"/trucks/{t168}/park", data={"action": "park", "reason": "In shop", "until": (T + timedelta(days=3)).isoformat()},
            headers={"HX-Request": "true"})
    lv = E.live(T)
    check(any(x["id"] == t168 for x in lv["parked"]) and not any(x["id"] == t168 for x in lv["active"]), "a parked truck moves to the Parked group")
    check(any(x["id"] == t168 for x in E.live(T + timedelta(days=3))["active"]), "it's back by itself on the back-on date")
    cl.post(f"/trucks/{t168}/park", data={"action": "off"}, headers={"HX-Request": "true"})
    before = q("SELECT count(*) AS n FROM truck_positions WHERE truck_id=%s", t168)[0]["n"]
    NOW2 = NOW
    NOW = NOW + timedelta(minutes=10)
    E.poll(force=True)
    check(q("SELECT count(*) AS n FROM truck_positions WHERE truck_id=%s", t168)[0]["n"] == before and any(x["id"] == t168 for x in E.live(T)["off"]),
          "an Off truck: no new positions saved, history kept")
    cl.post(f"/trucks/{t168}/park", data={"action": "back"}, headers={"HX-Request": "true"})

    # a load: arrival / departure at the stops, actual miles, suggestion, miles by state
    lid = mk_load(edr, "ELD-TRIP", base.date(), None, "America/Chicago", (base + timedelta(hours=2)).date(), None, "America/Chicago",
                  pu=("North Platte", "NE"), dr=("Hays", "KS"))
    with db.conn() as c:
        c.execute("UPDATE loads SET truck_id = %s WHERE id = %s", (t47, lid))
        c.execute("UPDATE stops SET lat = 41.05, lng = -101.0 WHERE load_id = %s AND seq = 1", (lid,))
        c.execute("UPDATE stops SET lat = 41.55, lng = -101.0 WHERE load_id = %s AND seq = 2", (lid,))
        c.execute("UPDATE truck_positions SET speed_mph = 0 WHERE truck_id = %s AND (lat BETWEEN 41.04 AND 41.06 OR lat BETWEEN 41.545 AND 41.555)", (t47,))
        ld = c.execute("SELECT * FROM loads_ext WHERE id = %s", (lid,)).fetchone()
        st_ = c.execute("SELECT * FROM stops WHERE load_id = %s ORDER BY seq", (lid,)).fetchall()
    tr = E.trip(ld, st_)
    check(tr and tr["visits"][0]["arrived"] and tr["visits"][0]["left"] and tr["visits"][1]["arrived"],
          "load page: arrival and departure at the pickup, arrival at the delivery, from the truck's positions")
    check(tr["actual"] and 40 <= tr["actual"] <= 120 and "NE" in tr["by_state"] and "KS" in tr["by_state"],
          f"actual miles from the odometer ({tr['actual']} mi) and miles by state ({tr['by_state']})")
    check(tr["suggest"] and tr["suggest"]["status"] == "loaded", "suggestion: the truck left the pickup but the load is Booked")
    dp = cl.get(f"/loads/{lid}").text
    check("From the ELD" in dp and "Mark Loaded at" in dp, "the load page shows the ELD card with the suggestion")
    r = cl.post(f"/loads/{lid}/eld-status", data={"status": "loaded", "at": tr["suggest"]["at"].isoformat()}, headers={"HX-Request": "true"})
    la = q("SELECT loaded_at FROM loads WHERE id=%s", lid)[0]["loaded_at"]
    check(r.status_code == 204 and la and abs((la - tr["suggest"]["at"]).total_seconds()) < 1, "Mark Loaded uses the time the truck left")

    # v4.4.2: live truck + ETA (pure function with a given position)
    from datetime import time as _time
    now_ = datetime(2026, 10, 13, 0, 40, tzinfo=timezone.utc)                      # 6:40 PM MT on 10/12
    pos_ = {"at": now_ - timedelta(minutes=4), "lat": 35.19, "lng": -101.83, "speed_mph": 63, "place": "Amarillo, TX"}
    s1 = {"kind": "pickup", "lat": 32.93, "lng": -97.08, "city": "Grapevine", "state": "TX", "tz": "America/Chicago",
          "stop_date": date(2026, 10, 9), "appt_time": _time(10, 0), "leg_miles": None, "location_name": "S"}
    s2 = {"kind": "drop", "lat": 39.73, "lng": -104.83, "city": "Aurora", "state": "CO", "tz": "America/Denver",
          "stop_date": date(2026, 10, 13), "appt_time": _time(6, 0), "leg_miles": 790, "location_name": "R"}
    geo = [[32.93, -97.08], [35.19, -101.83], [37.03, -104.47], [39.73, -104.83]]
    ld_ = {"eff_truck_id": 1, "status": "loaded", "loaded_at": now_ - timedelta(days=3), "delivered_at": None, "route_geometry": geo}
    o55 = {"mph": 55.0, "dwell_h": 1.0}
    ev = E.eta(ld_, [s1, s2], None, now=now_, pos=pos_, opts=o55)
    r2 = ev["rows"][1]
    check(ev["pin"] and ev["rows"][0]["state"] == "done" and r2["state"] == "ahead" and 330 <= ev["to_next"] <= 420,
          f"ETA: pickup done once Loaded, miles left along the route line ({ev['to_next']} mi)")
    check(r2["eta"] and abs((r2["eta"] - now_).total_seconds() / 3600 - ev["to_next"] / 55) < 0.05 and r2["vs"][0] == "early"
          and r2["eta_text"].startswith("about ") and r2["eta_text"].endswith(" MT"),
          f"ETA = miles ÷ 55 mph, shown in the stop's time zone, Early vs 6:00 AM ({r2['eta_text']} · {r2['vs']})")
    s2b = {**s2, "appt_time": _time(0, 30)}
    r2b = E.eta(ld_, [s1, s2b], None, now=now_, pos=pos_, opts=o55)["rows"][1]
    check(r2b["vs"][0] == "late" and r2b["vs"][1].startswith("Late "), f"ETA after the appointment = Late ({r2b['vs']})")
    far = {**pos_, "lat": 30.0, "lng": -90.0}                                   # 600+ mi off: straight line + 10 h break
    rf = E.eta({**ld_, "status": "booked", "loaded_at": None}, [s1, s2], None, now=now_, pos=far, opts=o55)
    check(rf["rows"][0]["state"] == "ahead" and rf["rows"][1]["rests"] == 0 and rf["to_next"] > 500,
          f"ETA: off the route = straight line × 1.2; no 10 h break counted (v4.3.2) ({rf['to_next']} mi)")
    old = E.eta(ld_, [s1, s2], None, now=now_, pos={**pos_, "at": now_ - timedelta(hours=4)}, opts=o55)
    check(not old["pin"] and not old["rows"][1]["eta"], "a position over 3 h old: no truck pin and no ETA")
    dl = E.eta({**ld_, "status": "delivered", "delivered_at": now_}, [s1, s2], None, now=now_, pos=pos_, opts=o55)
    check(not dl["pin"] and all(r_["state"] == "done" for r_ in dl["rows"]), "a delivered load: no truck pin, every stop done")
    cl.post("/settings/eld/eta", data={"mph": "50", "dwell_h": "2"})
    check(E.eta_settings() == {"mph": 50.0, "dwell_h": 2.0}, "ETA speed and time at a stop are settings")
    r_bad = cl.post("/settings/eld/eta", data={"mph": "500", "dwell_h": "2"})
    check(E.eta_settings()["mph"] == 50.0, "an impossible speed is refused")
    cl.post("/settings/eld/eta", data={"mph": "55", "dwell_h": "1"})
    with db.conn() as c:
        c.execute("UPDATE loads SET route_geometry = %s WHERE id = %s", (json.dumps([[41.05, -101.0], [41.55, -101.0]]), lid))
    dp = cl.get(f"/loads/{lid}").text
    check("maps/embed" not in dp and 'id="lm-full"' in dp and "Open in Google Maps" in dp and "vs appointment" in dp
          and "/fleet/map?sel=" in dp and "kpis-2x2" in dp,
          "load page: Leaflet only (no Google embed), full screen, Google Maps link, ETA table, Fleet map link, KPIs 2×2")

    # v4.3.2: ETA on Today rows
    last_at = q("SELECT max(at) AS m FROM truck_positions WHERE truck_id = %s", t47)[0]["m"]
    ev_ = [{"id": lid, "kind": "drop", "status": "loaded", "driver_id": edr, "leg": None}]
    et = E.etas_for_events(ev_, now=last_at + timedelta(minutes=1))
    check((lid, "drop") in et and (et[(lid, "drop")]["text"].startswith("ETA ") or et[(lid, "drop")]["text"] == "At the stop"),
          f"Today: ETA for a Loaded drop from the truck's last position ({et.get((lid, 'drop'))})")
    et_old = E.etas_for_events(ev_, now=last_at + timedelta(hours=4))
    check(et_old[(lid, "drop")]["text"] == "no ELD data" and "last seen" in et_old[(lid, "drop")]["sub"],
          "Today: a position over 3 h old shows 'no ELD data · last seen …' instead of an ETA")
    check(E.etas_for_events([{**ev_[0], "status": "delivered"}]) == {}, "Today: no ETA for a delivered load")
    tp = cl.get("/today").text
    check('class="eta-cell"' in tp and "<h2>Unassigned</h2>" not in tp and 'every 180s' in tp,
          "Today: ETA column on the rows, no Unassigned card on the right, refreshes every 3 min")

    # v4.3.3: hours of service (Sharp)
    MS = 3_600_000
    def hos_fake(drive, shift, cycle=53.0, brk=8.0, code=3):
        HOS_FAKE[:] = [{"hosStatus": {"usDutyCycle": {"drivingClock": int(drive * MS), "shiftClock": int(shift * MS),
                                                      "cycleClock": int(cycle * MS), "breakClock": int(brk * MS)}},
                        "eventCode": code, "eventType": 1, "driverId": 1154, "currentTruckNumber": "E168",
                        "eventTimestampMs": int((datetime.now(_tz_utc.utc) - timedelta(hours=1)).timestamp() * 1000)}]
    hos_fake(4 + 50 / 60, 5 + 40 / 60)
    sdid = q("""SELECT d.id FROM eld_drivers d JOIN eld_connections c ON c.id = d.conn_id
                 WHERE c.provider = 'sharp' AND d.ext_id = '1154'""")[0]["id"]
    E.link_driver(sdid, edr)
    E.poll(force=True)
    hz = E.hos_by_driver([edr]).get(edr)
    check(hz and hz["status_text"] == "Driving" and hz["drive_hm"] == "4:50" and hz["shift_hm"] == "5:40" and hz["fresh"]
          and hz["level"] == "ok" and hz["log"].startswith("Driving 1 h 0") and hz["log"].endswith("· 4:50 driving left")
          and hz["truck"] == "E168",
          f"HOS: Sharp clocks saved for the linked driver ({hz and hz['text']})")
    check("Hours of service: updated" in cl.get("/settings/eld").text, "Settings → ELD: Sharp card says when hours of service were updated")
    dpg = cl.get(f"/drivers/{edr}").text
    check('class="hos-box ok"' in dpg and "4:50" in dpg and "5:40" in dpg and "53:00" in dpg, "driver page: hours of service box")
    fmp = cl.get("/fleet/map").text
    check("<b>Log:</b> Driving 1 h 0" in fmp and "4:50 driving left" in fmp and "<b>Truck:</b>" in fmp and 'data-hos-d="4:50"' in fmp,
          "Fleet map: 'Truck:' and 'Log:' lines on the row, clocks for the card")
    check("⚠ Logged in on truck E168" in fmp and 'data-warn="Logged in on truck E168"' in fmp,
          "Fleet map: amber warning when the ELD says he's logged in on another truck (E168, not E47)")
    check("Logged in on truck E168" in cl.get(f"/drivers/{edr}").text, "driver page: the same warning")
    check('data-short="Eldon T."' in fmp and 'data-fm-pins="name"' in fmp, "Fleet map: pins can show the driver's short name")
    check(E.short_names({1: "Ariel Griffin", 2: "Ariel Marlowe", 3: "Danny", 4: "Artie Upton"})
          == {1: "Ariel G.", 2: "Ariel M.", 3: "Danny", 4: "Artie U."}, "short names: first name + last initial, one word kept")
    check(E.short_names({1: "Ariel Griffin", 2: "Ariel Gasperi"}) == {1: "Ariel Gr.", 2: "Ariel Ga."},
          "short names: same initials get more letters")
    check(E.same_truck("023048", "23048") and E.same_truck("E-168", "e168") and not E.same_truck("7455", "23048"),
          "truck numbers compared without leading zeros, dashes or case")
    wz = E.hos_warnings({"fresh": True, "truck": "23048", "status": 2, "status_text": "Sleeper"}, "23048", moving=True)
    check(wz == [("red", "Truck is moving but his log says Sleeper")], "red warning: truck moving while his log says Sleeper")
    hos_fake(1.5, 1.6)
    E.poll(force=True)
    check(E.hos_by_driver([edr])[edr]["level"] == "low", "HOS: under 2 h of driving left = low (amber)")
    # the ETA with real hours (pure: the hours are passed in)
    def H(drive, shift, cycle=60.0, brk=8.0, status=3, since_h=1.0):
        return {"drive_h": drive, "shift_h": shift, "cycle_h": cycle, "break_h": brk, "status": status,
                "since": now_ - timedelta(hours=since_h), "fresh": True}
    def eta_h(hh):
        e_ = E.eta(ld_, [s1, s2], None, now=now_, pos=pos_, opts=o55, hos=hh)
        return e_, e_["rows"][1]
    e0, r0 = eta_h(None)
    drive_h = e0["to_next"] / 55
    e1, r1 = eta_h(H(2, 10))
    w1 = (r1["eta"] - now_).total_seconds() / 3600
    check(e1["use_hos"] and r1["out_of_hours"] and "10 h break" in r1["breaks"] and abs(w1 - (drive_h + 10)) < 0.1
          and r1["vs"][0] == "late" and "out of hours" in r1["vs"][1],
          f"ETA with hours: 2 h left → drives 2 h, 10 h break, then the rest ({r1['eta_text']} · {r1['vs'][1]} · {r1['breaks']})")
    e2, r2_ = eta_h(H(11, 14, brk=1))
    check("30-min break" in r2_["breaks"] and not r2_["out_of_hours"] and abs((r2_["eta"] - now_).total_seconds() / 3600 - (drive_h + .5)) < 0.1,
          f"ETA with hours: 30-min break after 8 h of driving ({r2_['breaks']})")
    e3, r3 = eta_h(H(11, 14, cycle=1))
    check("34 h restart" in r3["breaks"] and abs((r3["eta"] - now_).total_seconds() / 3600 - (drive_h + 34)) < 0.1,
          f"ETA with hours: cycle runs out → 34 h restart ({r3['breaks']})")
    e4, r4 = eta_h(H(0, 0, status=2, since_h=4))
    check("rest of his 10 h break" in r4["breaks"] and abs((r4["eta"] - now_).total_seconds() / 3600 - (drive_h + 6)) < 0.1,
          f"ETA with hours: in the sleeper 4 h with no hours → 6 h more rest, then drives ({r4['breaks']})")
    e5, r5 = eta_h({**H(2, 10), "fresh": False})
    check(not e5["use_hos"] and not r5["breaks"], "hours older than 20 min aren't used: ETA without breaks")
    # Today: low on cycle, out of hours before the stop
    hos_fake(0.2, 0.3, cycle=6)
    E.poll(force=True)
    tp = cl.get("/today").text
    check("low on cycle (70 h)" in tp and "Eldon Tester 6:00 left" in tp, "Today: 'low on cycle' card (under 10 h of the 70 h left)")
    evs_t = [e_ for e_ in board.events(board.today(), board.today() + timedelta(days=2))
             if e_["id"] == lid and e_["kind"] == "drop" and e_["status"] == "loaded" and not e_["problem"]
             and e_["day"] in (board.today(), board.today() + timedelta(days=1))]
    et_t = E.etas_for_events(evs_t).get((lid, "drop")) if evs_t else None
    if et_t and et_t.get("out_of_hours"):
        check("out of hours before the stop" in tp, "Today: 'out of hours before the stop' card")
    else:
        print("SKIP out-of-hours card (the test load isn't on today's list at this hour)")
    HOS_FAKE[:] = []

    # IFTA
    qk, qs, qe = E.quarter_bounds(None, base.date())
    data = E.ifta(qs, qe)
    row = next(r_ for r_ in data["rows"] if r_["truck_id"] == t47)
    ne = row["cells"][data["states"].index("NE")] if "NE" in data["states"] else 0
    ks = row["cells"][data["states"].index("KS")] if "KS" in data["states"] else 0
    check(ne and ks and abs((ne + ks) - row["total"]) < 0.5 and 100 < row["total"] < 130,
          f"IFTA: miles per state for the quarter (NE {ne}, KS {ks}, total {row['total']})")
    csv_ = cl.get(f"/reports/ifta.csv?q={qk}")
    check(csv_.status_code == 200 and "E47" in csv_.text and "NE" in csv_.text.splitlines()[0], "IFTA CSV download")
    rp = cl.get(f"/reports?q={qk}").text
    check("IFTA miles by state" in rp and "E47" in rp, "Reports shows IFTA miles")

    # errors: a bad token never ends up in a message; replace keeps the old key until the new one passes
    sid = q("SELECT id FROM eld_connections WHERE provider='sharp'")[0]["id"]
    cl.post(f"/eld/connections/{sid}", data={"action": "replace", "token": "eyJ-broken-new-token-9999"})
    check(V.decrypt(q("SELECT secret_enc FROM eld_connections WHERE id=%s", sid)[0]["secret_enc"]) == STOK,
          "Replace with a key that fails the test: the old key keeps working")
    ok_, msg_ = E.test("sharp", "eyJ-broken-new-token-9999")
    check(not ok_ and "401" in msg_ and "eyJ" not in msg_, "an error message never contains the token")
    check(E.requests_per_hour() >= 60, f"requests per hour shown in Settings ({E.requests_per_hour()})")
    NOW = NOW2

# ---- v4.5: a preload delivered EARLIER on the same day as the driver's other load isn't pushed after it
with db.conn() as c:
    ari = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Ari Overlap', 'fold-AO') RETURNING id").fetchone()["id"]
    FOLDERS["fold-AO"] = []
    t_ao = c.execute("INSERT INTO trailers (trailer_number) VALUES ('AO-PRE') RETURNING id").fetchone()["id"]
M = board.week_days(T + timedelta(days=7))[0]
ao_a = mk_load(ari, "AO-MESQ", M + timedelta(days=3), dtime(15, 0), "America/Chicago", M + timedelta(days=4), dtime(15, 0), "America/Denver",
               pu=("Mesquite", "TX"), dr=("Pueblo", "CO"))
ao_p = mk_load(ari, "AO-NPL", M + timedelta(days=1), None, "America/Chicago", M + timedelta(days=4), dtime(7, 0), "America/Chicago",
               pu=("North Platte", "NE"), dr=("Kansas City", "MO"))
with db.conn() as c:
    c.execute("UPDATE loads SET preloaded_trailer_id = %s WHERE id = %s", (t_ao, ao_p))
lane = [x for x in board.lanes(board.week_days(M)) if x["driver_id"] == ari][0]
bp = next(b for b in lane["bars"] if b["id"] == ao_p)
ba = next(b for b in lane["bars"] if b["id"] == ao_a)
check(not lane["empty"], "week by driver: no 'Booked thru' / 'Needs a load' tags")
check(not bp["when"].startswith("Hooks") and bp["row"] != ba["row"] and not bp["overlap"] and not ba["overlap"] and bp["pre"]
      and bp["col"] < ba["col"] and not lane["strips"],
      f"preload delivered Fri 7 AM CT, other load delivered Fri 3 PM MT: shown at its own dates, overlapping on another line ({bp['when']})")
with db.conn() as c:
    c.execute("UPDATE stops SET appt_time = '05:00' WHERE load_id = %s AND kind = 'drop'", (ao_a,))
lane = [x for x in board.lanes(board.week_days(M)) if x["driver_id"] == ari][0]
bp = next(b for b in lane["bars"] if b["id"] == ao_p)
check(bp["when"].startswith("P ") and "hooked Fri" in bp["when"],
      f"v4.5.4 other load delivered first: the preload stays on its own day and says when it's hooked ({bp['when']})")
with db.conn() as c:
    c.execute("DELETE FROM loads WHERE driver_id = %s", (ari,))
    c.execute("UPDATE drivers SET active = FALSE WHERE id = %s", (ari,))

# ---- v4.5: appointment windows ("08:00-14:00"): late only after the window ends
from app import timezones as TZM  # noqa: E402
for txt, st_, en_ in [("10/13/2026 FCFS 10:00:00-17:00:00", "10:00", "17:00"), ("08:00-14:00", "08:00", "14:00"),
                      ("8:00 AM - 2:00 PM", "08:00", "14:00"), ("0800-1400", "08:00", "14:00"), ("8 AM to 2 PM", "08:00", "14:00"),
                      ("10/13/2026 08:00 - 10/13/2026 14:00", "08:00", "14:00"), ("10/09/2026 1500", "15:00", None),
                      ("Appt 09:00 ZIP 62701-1234", "09:00", None), ("10/13/2026 - 10/14/2026 0800", "08:00", None),
                      ("10/14/2026 0730 10/14/2026 1530", "07:30", "15:30"), ("10/15/2026 0800 10/15/2026 1400", "08:00", "14:00"),
                      ("10/13/2026 0800 10/14/2026 1400", "08:00", None)]:
    a_, b_ = TZM.parse_time(txt), TZM.parse_window_end(txt)
    check(a_ and a_.strftime("%H:%M") == st_ and ((b_ is None and en_ is None) or (b_ and b_.strftime("%H:%M") == en_)),
          f"window read from '{txt}': {a_}–{b_}")
den = ZoneInfo("America/Denver")
nl = datetime.now(den)
with db.conn() as c:
    wd = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Win Dow', 'fold-WD') RETURNING id").fetchone()["id"]
    FOLDERS["fold-WD"] = []
def win_load(bill, start_h_ago, end_h_ahead):
    s0 = (nl - timedelta(hours=start_h_ago)).replace(second=0, microsecond=0)
    e0 = (nl + timedelta(hours=end_h_ahead)).replace(second=0, microsecond=0)
    lid_ = mk_load(wd, bill, s0.date(), s0.time(), "America/Denver", s0.date() + timedelta(days=2), dtime(9, 0), "America/Denver")
    with db.conn() as c:
        c.execute("UPDATE stops SET appt_end = %s, date_text = %s WHERE load_id = %s AND kind = 'pickup'",
                  (e0.time(), f"{s0:%m/%d/%Y} {s0:%H:%M}-{e0:%H:%M}", lid_))
    return lid_, s0, e0
if nl.hour >= 5 and nl.hour <= 19:                 # the window has to fit in today
    w_open, _, _ = win_load("WIN-OPEN", 4, 3)
    w_shut, _, _ = win_load("WIN-SHUT", 5, -3)       # ended 3 h ago (2 h grace passed)
    evw = {e["bill_number"]: e for e in board.events(nl.date() - timedelta(days=1), nl.date() + timedelta(days=1)) if e["kind"] == "pickup"}
    check(not evw["WIN-OPEN"]["problem"] and "–" in evw["WIN-OPEN"]["time_label"] and "window open" in evw["WIN-OPEN"]["note"],
          f"pickup window still open: not late ({evw['WIN-OPEN']['time_label']} · {evw['WIN-OPEN']['note']})")
    check(evw["WIN-SHUT"]["problem"], f"pickup window ended 3 h ago: late ({evw['WIN-SHUT']['time_label']})")
else:
    print("SKIP window late test (needs 5 AM-7 PM Denver time)")
o_ = {"mph": 55.0, "dwell_h": 1.0}
nw = datetime(2026, 10, 13, 15, 0, tzinfo=timezone.utc)            # 9:00 AM MT
sw1 = {"kind": "pickup", "lat": 39.0, "lng": -104.8, "city": "X", "state": "CO", "tz": "America/Denver",
       "stop_date": date(2026, 10, 13), "appt_time": dtime(8, 0), "appt_end": dtime(14, 0), "leg_miles": None, "location_name": "S"}
ew = E.eta({"eff_truck_id": 1, "status": "booked", "loaded_at": None, "delivered_at": None, "route_geometry": None}, [sw1], None,
           now=nw, pos={"at": nw, "lat": 39.5, "lng": -104.8, "speed_mph": 60, "place": "P"}, opts=o_)["rows"][0]
check(ew["vs"] == ("ok", "On time") and "–2:00 PM MT" in ew["appt_text"],
      f"ETA inside the window (8:00 AM–2:00 PM) is On time, not Late ({ew['eta_text']} · {ew['appt_text']})")
with db.conn() as c:
    c.execute("DELETE FROM loads WHERE driver_id = %s", (wd,))
    c.execute("UPDATE drivers SET active = FALSE WHERE id = %s", (wd,))

# ---- v4.3: pickup window that opens before the driver's earlier delivery: starts after it, no overlap
with db.conn() as c:
    bo = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Bo Window', 'fold-BW') RETURNING id").fetchone()["id"]
    FOLDERS["fold-BW"] = []
M2 = board.week_days(T + timedelta(days=14))[0]
b1 = mk_load(bo, "BW-1", M2, dtime(21, 0), "America/Chicago", M2 + timedelta(days=2), dtime(9, 0), "America/Chicago",
             pu=("North Platte", "NE"), dr=("Little Rock", "AR"))
b2 = mk_load(bo, "BW-2", M2 + timedelta(days=2), dtime(7, 30), "America/Chicago", M2 + timedelta(days=3), dtime(8, 0), "America/Chicago",
             pu=("Malvern", "AR"), dr=("Denton", "TX"))
lane = [x for x in board.lanes(board.week_days(M2)) if x["driver_id"] == bo][0]
bb = {x["id"]: x for x in lane["bars"]}
check(bb[b2]["overlap"] and bb[b1]["row"] != bb[b2]["row"], "without a window: 7:30 AM pickup before a 9:00 AM delivery overlaps")
with db.conn() as c:
    c.execute("UPDATE stops SET appt_end = '14:00' WHERE load_id = %s AND kind = 'pickup'", (b2,))
lane = [x for x in board.lanes(board.week_days(M2)) if x["driver_id"] == bo][0]
bb = {x["id"]: x for x in lane["bars"]}
check(not bb[b2]["overlap"] and not bb[b1]["overlap"] and bb[b1]["row"] == bb[b2]["row"] and bb[b2]["col"] > bb[b1]["col"]
      and "2:00 PM" in bb[b2]["when"],
      f"pickup window 7:30 AM-2 PM after a 9 AM delivery: same line, no overlap ({bb[b2]['when']})")
with db.conn() as c:
    c.execute("DELETE FROM loads WHERE driver_id = %s", (bo,))
    c.execute("UPDATE drivers SET active = FALSE WHERE id = %s", (bo,))

# ---- v4.3.5: shipper list (North Platte) + Customer Reference Number from the rate con
from app import loadstore as _ls  # noqa: E402
_f, _s, _x = _ls.normalize({"freight_bill_number": "2550677", "customer_reference_number": " 8600089239 ", "stops": []})
check(_x["customer_ref"] == "8600089239", "rate con: Customer Reference Number read (the whole number)")
from app import extract as _ex  # noqa: E402
check("customer_reference_number" in _ex.PROMPT if hasattr(_ex, "PROMPT") else "customer_reference_number" in open("app/extract.py").read(),
      "Gemini is asked for the Customer Reference Number")
D3 = board.today() + timedelta(days=3)
with db.conn() as c:
    sd1 = c.execute("INSERT INTO drivers (name, folder_id, phone) VALUES ('Sam Shipper', 'fold-S1', '(308) 555-0101') RETURNING id").fetchone()["id"]
    sd2 = c.execute("INSERT INTO drivers (name, folder_id, phone) VALUES ('Tom Yard', 'fold-S2', '(308) 555-0202') RETURNING id").fetchone()["id"]
    FOLDERS["fold-S1"] = []; FOLDERS["fold-S2"] = []
    st_pre = c.execute("INSERT INTO trailers (trailer_number) VALUES ('SL-PRE') RETURNING id").fetchone()["id"]
sl1 = mk_load(sd1, "SL-1001", D3, dtime(8, 0), "America/Chicago", D3 + timedelta(days=1), dtime(9, 0), "America/Chicago",
              pu=("North Platte", "NE"), dr=("Columbia", "MO"))
sl2 = mk_load(sd2, "SL-1002", D3, dtime(6, 0), "America/Chicago", D3 + timedelta(days=2), None, "America/Denver",
              pu=("North Platte", "NE"), dr=("Boise", "ID"))
slx = mk_load(sd2, "SL-OTHER", D3, None, "America/Chicago", D3 + timedelta(days=1), None, "America/Chicago",
              pu=("Omaha", "NE"), dr=("Denver", "CO"))
with db.conn() as c:
    c.execute("UPDATE loads SET customer_ref = '8600089239' WHERE id = %s", (sl1,))
    c.execute("UPDATE loads SET preloaded_trailer_id = %s WHERE id = %s", (st_pre, sl2))
    c.execute("""INSERT INTO stops (load_id, seq, kind, location_name, city, state, stop_date) VALUES
                 (%s, 3, 'drop', 'R2', 'Moberly', 'MO', %s)""", (sl1, D3 + timedelta(days=1)))
np_id = q("SELECT id FROM yards WHERE name = 'North Platte'")[0]["id"]
sl = shipper.rows(np_id, D3)
ids = [r_["id"] for r_ in sl["rows"]]
r1 = next(r_ for r_ in sl["rows"] if r_["id"] == sl1)
r2 = next(r_ for r_ in sl["rows"] if r_["id"] == sl2)
check(sl1 in ids and sl2 in ids and slx not in ids, "shipper list: only loads picking up at North Platte that day")
check(ids.index(sl2) < ids.index(sl1) and r2["n"] == 1 and r1["n"] == 2, "shipper list: numbered 1, 2… by pickup time")
check(r1["ref"] == "8600089239" and r1["stops"] == "Columbia, Moberly" and r1["phone"] == "(308) 555-0101" and r1["driver"] == "Sam Shipper",
      f"shipper list: whole Ref #, stops as city names with commas, driver and phone ({r1['stops']})")
check(r2["pe"] == "SL-PRE" and r2["pe_cls"] == "pre", "shipper list: preloaded → the trailer number in Preload/ETA")
check(shipper._hour_text(datetime(2026, 10, 15, 1, 40, tzinfo=timezone.utc), "America/Chicago", date(2026, 10, 14)) == "9 PM"
      and shipper._hour_text(datetime(2026, 10, 15, 13, 20, tzinfo=timezone.utc), "America/Chicago", date(2026, 10, 14)) == "Thu 8 AM",
      "ETA as a whole hour in the yard's time, with the day when it's another day")
with TestClient(app) as cl:
    from tests._auth import login as _login  # v5.0: email + password, then the authenticator code
    _login(cl)
    pg_ = cl.get(f"/shipper-list?yard={np_id}&day={D3.isoformat()}").text
    check("SL-1001" in pg_ and "8600089239" in pg_ and "Preload/ETA" in pg_ and "Ref #" in pg_ and 'id="sl-copy"' in pg_,
          "shipper list page: table with Copy, Excel and Print")
    check("Shipper list" in cl.get("/today?view=preloads").text, "Preloads tab: Shipper list button")
    r_ = cl.post(f"/loads/{sl2}/customer-ref", data={"ref": "8600090114"})
    check(r_.status_code == 204 and q("SELECT customer_ref FROM loads WHERE id=%s", sl2)[0]["customer_ref"] == "8600090114",
          "Ref # typed on the shipper list is saved on the load")
    x_ = cl.post("/shipper-list.xlsx", data={"rows": json.dumps([["1", "SL-1002", "8600090114", "Boise", "Tom Yard", "(308) 555-0202", "— / —", "SL-PRE"]]),
                                             "title": "North Platte 2026-10-16"})
    check(x_.status_code == 200 and x_.content[:2] == b"PK" and "North_Platte_2026-10-16.xlsx" in x_.headers.get("content-disposition", ""),
          "Excel download with what's on the screen")
with db.conn() as c:
    c.execute("DELETE FROM loads WHERE driver_id IN (%s, %s)", (sd1, sd2))
    c.execute("UPDATE drivers SET active = FALSE WHERE id IN (%s, %s)", (sd1, sd2))

# ---- v4.3.6: a street line without the city (rate con prints the city on another line) gets city + state for the map
check(_ls.full_address({"address": "1011 Industrial Dr", "city": "Jefferson City", "state": "MO"}) == "1011 Industrial Dr, Jefferson City, MO"
      and _ls.full_address({"address": "2617 N Great Southwest Pkwy, Grand Prairie, TX 75050", "city": "Grand Prairie", "state": "TX"})
      == "2617 N Great Southwest Pkwy, Grand Prairie, TX 75050" and _ls.full_address({"address": "1 A St", "city": None, "state": None}) == "1 A St",
      "map address: city + state added only when the street line doesn't have them")
_sent = []
_orig_compute = _ls.routing.compute
_ls.routing.compute = lambda addrs: (_sent.append(list(addrs)) or {"miles": 550, "geometry": [[38.6, -92.2], [32.7, -97.0]],
                                                                    "points": [(38.6, -92.2), (32.7, -97.0)], "legs": [None, 550]})
_ls.routing.provider = (lambda f: (lambda: f() or "google"))(_ls.routing.provider)
with db.conn() as c:
    rl = c.execute("INSERT INTO loads (bill_number, pickup_date, drop_date) VALUES ('ADDR-1', %s, %s) RETURNING id",
                   (board.today(), board.today() + timedelta(days=1))).fetchone()["id"]
    c.execute("""INSERT INTO stops (load_id, seq, kind, location_name, address, city, state, stop_date) VALUES
                 (%s, 1, 'pickup', 'MR installation', '1011 Industrial Dr', 'Jefferson City', 'MO', %s),
                 (%s, 2, 'drop', 'Loftwall', '2617 N Great Southwest Pkwy Ste 100', 'Grand Prairie', 'TX', %s)""",
              (rl, board.today(), rl, board.today() + timedelta(days=1)))
_ls.route_load(rl)
_ls.routing.compute = _orig_compute
check(_sent and _sent[-1] == ["1011 Industrial Dr, Jefferson City, MO", "2617 N Great Southwest Pkwy Ste 100, Grand Prairie, TX"],
      f"routing gets the full address with the city ({_sent[-1] if _sent else None})")
with db.conn() as c:
    c.execute("DELETE FROM settings WHERE key = 'reroute_436'")
    c.execute("UPDATE loads SET route_status = 'ok' WHERE id = %s", (rl,))
n_ = _ls.reroute_short_addresses()
check(n_ >= 1 and q("SELECT route_status FROM loads WHERE id = %s", rl)[0]["route_status"] is None and _ls.reroute_short_addresses() == 0,
      "loads whose street line had no city get their route again, once")
with db.conn() as c:
    c.execute("DELETE FROM loads WHERE id = %s", (rl,))

print("\nALL TESTS PASSED")
