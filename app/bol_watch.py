"""
v4.6.4 BOLs dropped into the BOL folders in Google Drive.

You (or the office) keep saving BOLs into each driver's BOL folder in Drive, under one main BOL folder. The collector
looks there every few minutes (read-only: it never moves, renames or deletes anything) and when a new PDF / photo has a
load number the app knows in its name, it becomes a BOL in "BOLs to review", already matched to the load:
    "... 132139962 BOL.pdf"   -> load 132139962 (one drop)
    "... 132139962 BOL2.pdf"  -> load 132139962, 2nd drop ("BOL 2", "BOL-2" work too)
Accept it there and the load is Delivered once every stop has its BOL. Files with no known load number are listed on
the BOLs page ("In the Drive BOL folder, not matched") so you can see what wasn't picked up.
The first look goes back 30 days; after that only new / changed files. Files the app itself copied into Drive are skipped.
v4.6.14: a BOL from the Drive folders isn't copied to the server - it stays in Drive and opens there.
Each folder remembers its own last look - a folder added later (a driver's BOL folder) gets a full first look
(LOOKBACK_DAYS) instead of only files newer than the main folder's last look. "Look again" on the BOLs page does the
full look for every folder and retries files that matched no load before. A BOL found this way counts as "in" when it
was saved to Drive (not when the app found it), so an old BOL doesn't push an old load onto this week's check.
"""
import logging
import re
from datetime import datetime, timedelta, timezone

from . import bols, config, db, drive

log = logging.getLogger("bol_watch")
EVERY_MINUTES = 5
FIRST_DAYS = 30
LOOKBACK_DAYS = 120          # v4.6.14: a folder's first look / "Look again" (same window as the load # match)
TYPES = ("application/pdf", "image/jpeg", "image/png", "image/heic", "image/heif", "image/webp", "image/tiff")
STOP_NO = re.compile(r"\bBOL\s*[-#]?\s*(\d{1,2})\b", re.I)
SOLO = re.compile(r"(?<![A-Za-z0-9])SOLO(?![A-Za-z0-9])", re.I)     # v4.6.15: "... 3101148 SOLO BOL.pdf" = all stops


def _get(key):
    with db.conn() as c:
        r = c.execute("SELECT value FROM settings WHERE key = %s", (key,)).fetchone()
    return r["value"] if r else None


def _put(key, value):
    with db.conn() as c:
        c.execute("""INSERT INTO settings (key, value) VALUES (%s, %s)
                     ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""", (key, value))


def driver_folders() -> list[dict]:
    """v4.6.7: active drivers with their own BOL folder (driver page)."""
    with db.conn() as c:
        return c.execute("""SELECT id, name, bol_watch_folder FROM drivers
                             WHERE active AND COALESCE(bol_watch_folder, '') <> '' ORDER BY name""").fetchall()


def enabled() -> bool:
    return bool(config.BOL_WATCH_FOLDER_ID) or bool(driver_folders())


def _roots() -> list[tuple[str, str]]:
    """(folder id, path) of every folder to look in: the main BOL folder and the folders inside it, and each driver's
    BOL folder (and the folders inside it). A folder reached both ways is looked at once."""
    out, ids = [], set()
    groups = []
    if config.BOL_WATCH_FOLDER_ID:
        groups.append((config.BOL_WATCH_FOLDER_ID, "", 3))
    for d in driver_folders():
        groups.append((d["bol_watch_folder"], d["name"], 2))
    for root, label, depth in groups:
        try:
            found = _folders(root, depth)
        except Exception as e:  # noqa: BLE001 - one folder not shared doesn't stop the others
            log.warning("BOL folder %s (%s): %s", root, label or "main", e)
            continue
        for fid, path in found:
            if fid not in ids:
                ids.add(fid)
                out.append((fid, "/".join(x for x in (label, path) if x)))
    return out


def due() -> bool:
    last = _get("bol_watch_at")
    try:
        return not last or datetime.fromisoformat(last) < datetime.now(timezone.utc) - timedelta(minutes=EVERY_MINUTES)
    except ValueError:
        return True


def _folders(root: str, depth: int = 3) -> list[tuple[str, str]]:
    """(folder id, path) of the main folder and the folders inside it (3 levels)."""
    out, todo = [(root, "")], [(root, "", 0)]
    while todo:
        fid, path, lvl = todo.pop()
        if lvl >= depth:
            continue
        for sub in drive.list_children(fid, folders=True):
            p = f"{path}/{sub['name']}".lstrip("/")
            out.append((sub["id"], p))
            todo.append((sub["id"], p, lvl + 1))
    return out


def _narrow(hits: set, base: str, driver_id: int | None) -> set:
    """v4.6.15: the same load # on 2+ loads (different brokers can use the same number): keep the one of the driver
    whose BOL folder it's in, then the one whose pickup / drop cities are in the file name."""
    if len(hits) > 1 and driver_id:
        with db.conn() as c:
            mine = {r["id"] for r in c.execute("SELECT id FROM loads WHERE id = ANY(%s) AND driver_id = %s",
                                                (list(hits), driver_id)).fetchall()}
        if mine:
            hits = mine
    if len(hits) > 1:
        up = base.upper()
        with db.conn() as c:
            cities = {}
            for r in c.execute("SELECT load_id, upper(city) AS city FROM stops WHERE load_id = ANY(%s) AND city IS NOT NULL",
                               (list(hits),)).fetchall():
                cities.setdefault(r["load_id"], set()).add(r["city"])
        score = {i: sum(1 for x in cities.get(i, ()) if len(x) >= 3 and x in up) for i in hits}
        best = max(score.values()) if score else 0
        top = {i for i, n in score.items() if n == best}
        if best and len(top) == 1:
            hits = top
    return hits


def match(name: str, driver_id: int | None = None) -> tuple[int | None, int | None, str]:
    """File name -> (load id, stop id, note). Finds a load # or Ref # of a load from the last 120 days in the name."""
    base = re.sub(r"\.(pdf|jpe?g|png|heic|heif|webp|tiff?)$", "", name or "", flags=re.I)
    with db.conn() as c:
        rows = c.execute("""SELECT id, bill_number, customer_ref FROM loads
                             WHERE COALESCE(drop_date, pickup_date, created_at::date) > CURRENT_DATE - 120
                               AND (bill_number IS NOT NULL OR customer_ref IS NOT NULL)""").fetchall()
    hits = set()
    for r in rows:
        for v in (r["bill_number"], r["customer_ref"]):
            v = (v or "").strip()
            if len(v) >= 4 and re.search(r"(?<![A-Za-z0-9])" + re.escape(v) + r"(?![A-Za-z0-9])", base, re.I):
                hits.add(r["id"])
    if not hits:
        return None, None, "no load # in the name that the app knows"
    hits = _narrow(hits, base, driver_id)
    if len(hits) > 1:
        return None, None, "the same load # is on more than one load - upload it on the right load"
    load_id = hits.pop()
    ds = bols.drops(load_id)
    m = STOP_NO.search(base)
    if len(ds) <= 1:
        return load_id, (ds[0]["id"] if ds else None), ""
    if SOLO.search(base):
        return load_id, ds[0]["id"], "SOLO BOL - all stops"
    if m and 1 <= int(m.group(1)) <= len(ds):
        return load_id, ds[int(m.group(1)) - 1]["id"], ""
    return load_id, None, f"{len(ds)} drops - pick the stop (name it BOL1, BOL2…)"


def _rfc(iso: str) -> str:
    return datetime.fromisoformat(iso).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def _when(f: dict) -> datetime | None:
    """When the file was saved to Drive (the BOL's "in" time)."""
    for k in ("createdTime", "modifiedTime"):
        try:
            return datetime.fromisoformat((f.get(k) or "").replace("Z", "+00:00"))
        except ValueError:
            continue
    return None


def scan(force: bool = False, full: bool = False) -> dict:
    """Looks for new files. full = every folder back LOOKBACK_DAYS, files that matched no load are tried again. -> counts."""
    res = {"new": 0, "review": 0, "accepted": 0, "no_load": 0}
    auto = str(config.BOL_WATCH_AUTO or "1") != "0"
    if not enabled() or not (force or full or due()):
        return res
    start = datetime.now(timezone.utc)
    first = (start - timedelta(days=LOOKBACK_DAYS)).isoformat()
    with db.conn() as c:
        own = {r["drive_file_id"] for r in c.execute("SELECT drive_file_id FROM bols WHERE drive_file_id IS NOT NULL").fetchall()}
        rows = c.execute("SELECT drive_file_id, result FROM drive_bol_files").fetchall()
    retry = {r["drive_file_id"] for r in rows if r["result"] in ("no_load", "error")}
    seen_all = {r["drive_file_id"] for r in rows}
    by_name = {d["name"]: d["id"] for d in driver_folders()}
    for fid, path in _roots():
        drv_id = by_name.get((path or "").split("/")[0])          # a driver's own BOL folder (or one inside it)
        mine = _get(f"bol_watch_since:{fid}")
        fresh = full or not mine                   # a folder never looked at on its own: the full look
        since = first if fresh else mine
        seen = (seen_all - retry) if fresh else seen_all
        files = drive.list_children(fid, since=_rfc(since))
        for f in files:
            if f["id"] in seen or (f.get("mimeType") or "") not in TYPES:
                continue
            seen.add(f["id"])
            res["new"] += 1
            row = {"id": f["id"], "name": f["name"], "folder": path or "(main folder)", "link": f.get("webViewLink"),
                   "mod": f.get("modifiedTime"), "result": "", "note": None, "load": None, "bol": None}
            try:
                if f["id"] in own:
                    row["result"], row["note"] = "own_copy", "copied there by the app"
                else:
                    load_id, stop_id, note = match(f["name"], drv_id)
                    row["load"], row["note"] = load_id, note or None
                    if not load_id:
                        row["result"] = "no_load"
                        res["no_load"] += 1
                    else:
                        info = bols.for_load(load_id)
                        saved = _when(f)
                        done = next((x for x in info["drops"] if stop_id and x["stop"]["id"] == stop_id and x["ok"]), None)
                        if info["complete"] or done:
                            row["result"], row["note"] = "already", "that stop already has an accepted BOL"
                        else:
                            with db.conn() as c:
                                drv = c.execute("SELECT driver_id FROM loads WHERE id = %s", (load_id,)).fetchone()
                            # v4.6.14: no copy on the server - the file stays in Drive and opens there
                            bid = bols.create(load_id=load_id, stop_id=stop_id, driver_id=drv["driver_id"] if drv else None,
                                              source="drive", status="review", sender=f"Drive · {path or 'BOL folder'}",
                                              all_stops=note.startswith("SOLO"))
                            with db.conn() as c:     # it's already in Drive: never copied there again
                                c.execute("""UPDATE bols SET note = %s, drive_file_id = %s, drive_copied_at = now()
                                              WHERE id = %s""",
                                          (f'"{f["name"][:120]}"' + (f" · {note}" if note else ""), f["id"], bid))
                            row["result"], row["bol"] = "review", bid
                            n_drops = len(bols.drops(load_id))
                            # v4.6.12: saved into the folder by the office = checked already -> accepted right away
                            if auto and (stop_id or n_drops == 1):
                                bols.accept(bid)
                                if saved and saved < start:     # v4.6.14: in when it was saved to Drive
                                    with db.conn() as c:
                                        c.execute("UPDATE bols SET decided_at = %s WHERE id = %s", (saved, bid))
                                row["result"] = "accepted"
                                res["accepted"] += 1
                            else:
                                res["review"] += 1
            except Exception as e:  # noqa: BLE001
                row["result"], row["note"] = "error", str(e)[:200]
                log.warning("Drive BOL %s: %s", f.get("name"), e)
            with db.conn() as c:
                c.execute("""INSERT INTO drive_bol_files (drive_file_id, name, folder_name, web_link, modified_at, result, note, load_id, bol_id)
                             VALUES (%(id)s, %(name)s, %(folder)s, %(link)s, %(mod)s, %(result)s, %(note)s, %(load)s, %(bol)s)
                             ON CONFLICT (drive_file_id) DO UPDATE SET result = EXCLUDED.result, note = EXCLUDED.note,
                                 load_id = EXCLUDED.load_id, bol_id = EXCLUDED.bol_id, seen_at = now()""", row)
        _put(f"bol_watch_since:{fid}", (start - timedelta(minutes=10)).isoformat())   # a little overlap; seen files are skipped
    _put("bol_watch_since", (start - timedelta(minutes=10)).isoformat())   # (before v4.6.14: one time for all folders)
    _put("bol_watch_at", start.isoformat())
    if res["new"]:
        log.info("Drive BOL folder: %s new file(s), %s accepted, %s to review, %s not matched",
                 res["new"], res["accepted"], res["review"], res["no_load"])
    return res


def hide(file_ids: list[str] | None = None) -> int:
    """v4.6.15: off the "not matched" list (e.g. loads delivered before their rate cons were in the app). Only the
    list here - nothing in Drive is touched. "Look again" doesn't bring them back."""
    with db.conn() as c:
        if file_ids is None:
            return c.execute("UPDATE drive_bol_files SET result = 'hidden' WHERE result IN ('no_load', 'error')").rowcount
        return c.execute("UPDATE drive_bol_files SET result = 'hidden' WHERE drive_file_id = ANY(%s) AND result IN ('no_load', 'error')",
                         (list(file_ids),)).rowcount


def unmatched(limit: int = 200) -> list[dict]:
    with db.conn() as c:
        return c.execute("""SELECT * FROM drive_bol_files WHERE result IN ('no_load', 'error')
                             ORDER BY seen_at DESC LIMIT %s""", (limit,)).fetchall()


def status() -> dict:
    with db.conn() as c:
        n = c.execute("""SELECT count(*) FILTER (WHERE result = 'review') AS review, count(*) FILTER (WHERE result = 'no_load') AS no_load,
                                count(*) AS total FROM drive_bol_files""").fetchone()
    at = _get("bol_watch_at")
    try:
        at = datetime.fromisoformat(at) if at else None
    except ValueError:
        at = None
    return {"on": enabled(), "at": at, "main": bool(config.BOL_WATCH_FOLDER_ID),
            "drivers": len(driver_folders()), **n}
