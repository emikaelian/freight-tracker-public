"""
Background collector: Google Drive folders -> Gemini -> PostgreSQL.

Loop:
  1. sync   - list every active driver's folder and register new PDFs as 'pending'
  2. process - read pending PDFs with Gemini (several in parallel) and store the loads
  3. sleep  - POLL_SECONDS, or less if someone pressed "Sync now" in the web app
"""
import logging
import signal
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

from zoneinfo import ZoneInfo

import httpx
from psycopg.types.json import Jsonb

from . import apptimes, eld, checks, config, db, drive, loadstore, routing
from .extract import ExtractError, extract_checked as extract

log = logging.getLogger("collector")
TZ = ZoneInfo(config.APP_TIMEZONE)
_stop = False


# --------------------------------------------------------------------------- sync

def sync_folders() -> int:
    """
    Registers new PDFs from every active driver's folder and the Unassigned folder.
    Also notices PDFs that were moved by hand in Drive and follows them (Drive is the truth).
    Returns how many PDFs were new.
    """
    with db.conn() as c:
        sources = [dict(r, limit=config.FILES_PER_FOLDER) for r in
                   c.execute("SELECT id, name, folder_id FROM drivers WHERE active ORDER BY id").fetchall()]
    if config.UNASSIGNED_FOLDER_ID:
        sources.append({"id": None, "name": "Unassigned", "folder_id": config.UNASSIGNED_FOLDER_ID,
                        "limit": config.UNASSIGNED_FILES_LIMIT})

    new_total, moved_by_hand = 0, []
    for src in sources:
        try:
            pdfs = drive.list_pdfs(src["folder_id"], limit=src["limit"])
        except Exception as e:  # noqa: BLE001
            msg = _short_error(e)
            log.warning("Cannot read folder for %s: %s", src["name"], msg)
            if src["id"]:
                with db.conn() as c:
                    c.execute("UPDATE drivers SET last_error = %s, last_sync = now() WHERE id = %s", (msg, src["id"]))
            continue

        new = 0
        with db.conn() as c:
            for f in pdfs:
                row = c.execute("""SELECT driver_id, folder_id, load_id FROM files
                                    WHERE drive_file_id = %s FOR UPDATE""", (f["id"],)).fetchone()
                if not row:
                    c.execute("""INSERT INTO files (drive_file_id, driver_id, name, original_name, web_link,
                                                    uploaded_at, folder_id, via_unassigned)
                                 VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                              (f["id"], src["id"], f["name"], f["name"], f.get("webViewLink"),
                               f.get("createdTime"), src["folder_id"], src["id"] is None))
                    new += 1
                    continue
                c.execute("UPDATE files SET name = %s, web_link = %s WHERE drive_file_id = %s",
                          (f["name"], f.get("webViewLink"), f["id"]))
                if row["folder_id"] == src["folder_id"]:
                    continue
                # The PDF is in a different folder than we knew: someone moved it in Drive.
                c.execute("""UPDATE files SET folder_id = %s, target_folder_id = NULL, drive_error = NULL
                              WHERE drive_file_id = %s""", (src["folder_id"], f["id"]))
                if row["driver_id"] != src["id"]:
                    moved_by_hand.append((f["id"], f["name"], row["load_id"], src["id"], src["name"]))
            if src["id"]:
                c.execute("UPDATE drivers SET last_error = NULL, last_sync = now() WHERE id = %s", (src["id"],))
        if new:
            log.info("%s: %d new PDF(s)", src["name"], new)
        new_total += new

    for fid, fname, load_id, driver_id, folder_name in moved_by_hand:
        _follow_manual_move(fid, fname, load_id, driver_id, folder_name)
    return new_total


def _follow_manual_move(fid: str, fname: str, load_id: int | None, driver_id: int | None, folder_name: str) -> None:
    """A PDF was moved by hand to another driver's folder (or to Unassigned): the load follows it."""
    with db.conn() as c:
        load = c.execute("SELECT id, edited FROM loads WHERE id = %s", (load_id,)).fetchone() if load_id else None
        if not load:
            c.execute("UPDATE files SET driver_id = %s WHERE drive_file_id = %s", (driver_id, fid))
            log.info("%s was moved in Drive to %s", fname, folder_name)
            return
        if load["edited"]:
            c.execute("""UPDATE loads SET review_reasons = array_append(review_reasons, %s)
                          WHERE id = %s AND NOT (%s = ANY(review_reasons))""",
                      (f"PDF moved in Drive to {folder_name}'s folder", load_id,
                       f"PDF moved in Drive to {folder_name}'s folder"))
            log.info("%s was moved in Drive to %s, but load #%s was edited by hand: flagged for review",
                     fname, folder_name, load_id)
            return
    loadstore.assign_load(load_id, driver_id)
    log.info("%s was moved in Drive: load #%s now belongs to %s", fname, load_id, folder_name)


def apply_drive_changes() -> int:
    """Moves PDFs to the folder of the driver they were assigned to, and gives PDFs that came through
    the Unassigned folder their standard name once every part of it is known."""
    if not config.UNASSIGNED_FOLDER_ID:
        with db.conn() as c:   # nothing to do unless something was assigned/reassigned in the app
            if not c.execute("""SELECT 1 FROM files WHERE (target_folder_id IS NOT NULL
                                 AND target_folder_id IS DISTINCT FROM folder_id) OR rename_wanted LIMIT 1""").fetchone():
                return 0
    names = {r["drive_file_id"]: r for r in loadstore.desired_file_names()}
    with db.conn() as c:
        rows = c.execute("""SELECT drive_file_id, name, folder_id, target_folder_id, rename_wanted, rename_note, doc_name
                              FROM files
                             WHERE (status = 'done' OR doc_name IS NOT NULL)          -- v5.3.13: a BOL PU from Unassigned
                               AND ((target_folder_id IS NOT NULL AND target_folder_id IS DISTINCT FROM folder_id)
                                    OR rename_wanted)""").fetchall()
    changed = 0
    for f in rows:
        move_to = f["target_folder_id"] if f["target_folder_id"] and f["target_folder_id"] != f["folder_id"] else None
        n = names.get(f["drive_file_id"])
        new_name = n["wanted"] if n and n["wanted"] and n["wanted"] != f["name"] else None
        if f["doc_name"]:                       # v5.3.13: its own name ("4815162 BOL PU.pdf"), not a rate con name
            n, new_name = None, (f["doc_name"] if f["doc_name"] != f["name"] else None)
        note = ("waiting for: " + ", ".join(n["missing"])) if n and n["missing"] else None
        if note != f["rename_note"]:
            with db.conn() as c:
                c.execute("UPDATE files SET rename_note = %s WHERE drive_file_id = %s", (note, f["drive_file_id"]))
        if not move_to and not new_name:
            continue
        try:
            res = drive.update_file(f["drive_file_id"], folder_id=move_to, name=new_name)
        except Exception as e:  # noqa: BLE001
            msg = _short_error(e)
            if "403" in msg or "insufficient" in msg.lower() or "No access" in msg:
                msg = "Drive refused the move/rename - share both folders with the service account as Editor"
            with db.conn() as c:
                c.execute("UPDATE files SET drive_error = %s WHERE drive_file_id = %s", (msg, f["drive_file_id"]))
            log.warning("Drive change failed for %s: %s", f["name"], msg)
            continue
        with db.conn() as c:
            c.execute("""UPDATE files SET folder_id = COALESCE(%s, folder_id), name = COALESCE(%s, name),
                                web_link = COALESCE(%s, web_link), drive_error = NULL,
                                rename_wanted = rename_wanted AND doc_name IS NULL
                          WHERE drive_file_id = %s""",
                      (move_to, new_name, res.get("webViewLink") if isinstance(res, dict) else None,
                       f["drive_file_id"]))
        changed += 1
        log.info("Drive: %s%s%s", f["name"], f" -> moved" if move_to else "", f" -> renamed {new_name}" if new_name else "")
    return changed


# --------------------------------------------------------------------------- process

def pending_files() -> list[dict]:
    """Files to work on, interleaved across drivers so nobody waits behind a big backlog."""
    with db.conn() as c:
        return c.execute(
            """SELECT f.drive_file_id, f.driver_id, f.name, f.uploaded_at, f.load_id,
                      COALESCE(d.name, 'Unassigned') AS driver
                 FROM files f LEFT JOIN drivers d ON d.id = f.driver_id
                WHERE (d.id IS NULL OR d.active)
                  AND (f.status = 'pending' OR (f.status = 'failed' AND f.attempts < %s))
                ORDER BY row_number() OVER (PARTITION BY f.driver_id ORDER BY f.uploaded_at DESC NULLS LAST),
                         f.driver_id NULLS LAST""",
            (config.MAX_ATTEMPTS,),
        ).fetchall()


def process_file(f: dict) -> str:
    """Downloads, extracts and stores one PDF. Returns a short status line for the log."""
    fid = f["drive_file_id"]
    with db.conn() as c:
        c.execute("UPDATE files SET status = 'processing' WHERE drive_file_id = %s", (fid,))

    uploaded = f["uploaded_at"].astimezone(TZ).date() if f["uploaded_at"] else None
    try:
        pdf = drive.download(fid)
        result = extract(pdf, uploaded)
    except (ExtractError, Exception) as e:  # noqa: BLE001
        msg = _short_error(e)
        with db.conn() as c:
            c.execute(
                """UPDATE files SET status = 'failed', attempts = attempts + 1,
                          last_error = %s, processed_at = now()
                    WHERE drive_file_id = %s""",
                (msg, fid),
            )
        return f"FAILED {f['driver']}: {f['name']} - {msg}"

    old_load = f.get("load_id")
    load_id, action = loadstore.save_extracted(f["driver_id"], result, uploaded, existing_load_id=old_load)
    stops = result.get("stops") or []
    first_pu = next((x for x in stops if isinstance(x, dict) and x.get("kind") == "pickup"), {})
    last_dr = next((x for x in reversed(stops) if isinstance(x, dict) and x.get("kind") == "drop"), {})
    with db.conn() as c:
        c.execute(
            """UPDATE files SET status = 'done', attempts = attempts + 1, last_error = NULL,
                      load_id = %s, pickup_date_text = %s, drop_date_text = %s,
                      raw_result = %s, processed_at = now()
                WHERE drive_file_id = %s""",
            (load_id, checks.clean_text(first_pu.get("date_text") or result.get("pickup_date_text")),
             checks.clean_text(last_dr.get("date_text") or result.get("drop_date_text")), Jsonb(result), fid),
        )
        # a revised rate con (or second copy) of a load whose PDF got the standard name gets it too
        c.execute("""UPDATE files SET rename_wanted = TRUE
                      WHERE drive_file_id = %s AND NOT rename_wanted
                        AND EXISTS (SELECT 1 FROM files o WHERE o.load_id = %s AND o.drive_file_id <> %s
                                      AND o.rename_wanted)""", (fid, load_id, fid))
    try:
        apptimes.log_check(result.get("_times"), fid, load_id)     # v5.3.3
    except Exception:  # noqa: BLE001
        log.exception("time check log")
    loadstore.rebuild_from_files(load_id)      # the newest PDF of the load wins
    if old_load and old_load != load_id:
        loadstore.delete_if_orphan(old_load)
        loadstore.rebuild_from_files(old_load)
    if routing.provider() and not routing.paused():
        with db.conn() as c:     # only when the stops changed - a re-read with the same addresses costs nothing
            row = c.execute("SELECT route_status IS NULL AS needs FROM loads WHERE id = %s", (load_id,)).fetchone()
        if row and row["needs"]:
            loadstore.route_load(load_id)
    return f"{action} load #{load_id} - {f['driver']}: {f['name']}"


def process_pending() -> int:
    files = pending_files()
    if not files:
        return 0
    log.info("Processing %d PDF(s) with %d worker(s)", len(files), config.WORKERS)
    done = 0
    with ThreadPoolExecutor(max_workers=config.WORKERS) as pool:
        futures = [pool.submit(process_file, f) for f in files]
        for fut in as_completed(futures):
            try:
                log.info(fut.result())
                done += 1
            except Exception:  # noqa: BLE001
                log.exception("Unexpected error while processing a file")
    return done


# --------------------------------------------------------------------------- loop

def _short_error(e: Exception) -> str:
    s = str(e) or e.__class__.__name__
    if "HttpError 404" in s or "File not found" in s:
        return "Folder/file not found - check the ID and that it is shared with the service account"
    if "HttpError 403" in s:
        return "No access - share the folder with the service account email"
    return s[:500]


def _sync_requested() -> bool:
    with db.conn() as c:
        row = c.execute("DELETE FROM settings WHERE key = 'sync_requested' RETURNING value").fetchone()
    return row is not None


def _heartbeat() -> None:
    with db.conn() as c:
        c.execute(
            """INSERT INTO settings (key, value) VALUES ('collector_heartbeat', %s)
               ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""",
            (datetime.now().astimezone().isoformat(),),
        )


def route_pending() -> int:
    """Calculates route miles for loads that don't have them yet (older loads, edited stops)."""
    if not routing.provider() or routing.paused():
        return 0
    ids = loadstore.loads_needing_route(config.ROUTES_PER_CYCLE)
    if not ids:
        return 0
    with ThreadPoolExecutor(max_workers=min(4, config.WORKERS)) as pool:
        results = list(pool.map(loadstore.route_load, ids))
    ok = sum(1 for r in results if r == "ok")
    log.info("Routes: %d calculated, %d failed", ok, len(ids) - ok)
    if routing.paused():
        log.info("Route limit reached - pausing route requests for an hour")
    return ok


def refresh_diesel_price() -> None:
    """Weekly diesel price from the U.S. EIA (only when EIA_API_KEY is set). Checked twice a day."""
    if not config.EIA_API_KEY:
        return
    with db.conn() as c:
        row = c.execute("""SELECT value FROM settings WHERE key = 'diesel_checked'
                             AND value::timestamptz > now() - interval '12 hours'""").fetchone()
    if row:
        return
    try:
        r = httpx.get(
            "https://api.eia.gov/v2/petroleum/pri/gnd/data/",
            params=[("api_key", config.EIA_API_KEY), ("frequency", "weekly"), ("data[0]", "value"),
                    ("facets[duoarea][]", config.EIA_AREA), ("facets[product][]", "EPD2D"),
                    ("sort[0][column]", "period"), ("sort[0][direction]", "desc"), ("length", "1")],
            timeout=30,
        )
        r.raise_for_status()
        item = r.json()["response"]["data"][0]
        price, period = float(item["value"]), item["period"]
    except Exception as e:  # noqa: BLE001
        log.warning("Diesel price update failed: %s", e)
        price = None
    with db.conn() as c:
        rows = [("diesel_checked", datetime.now().astimezone().isoformat())]
        if price:
            rows += [("diesel_price", f"{price:.3f}"), ("diesel_source", f"EIA weekly, {config.EIA_AREA}, week of {period}")]
            log.info("Diesel price updated: $%.3f (%s, %s)", price, config.EIA_AREA, period)
        for k, v in rows:
            c.execute("""INSERT INTO settings (key, value) VALUES (%s, %s)
                         ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""", (k, v))


def run_once() -> None:
    loadstore.backfill_stop_times()
    loadstore.backfill_missing_times()
    loadstore.backfill_windows()
    loadstore.backfill_windows_533()
    loadstore.reroute_short_addresses()
    sync_folders()
    process_pending()
    apply_drive_changes()
    route_pending()
    refresh_diesel_price()
    try:                                  # v4.6.4: BOLs saved into the drivers' BOL folders in Drive -> To review
        from . import bol_watch
        bol_watch.scan()
    except Exception:  # noqa: BLE001
        log.exception("Drive BOL folder check failed")
    _heartbeat()


_EXTRA = {"push": 0.0, "backup": 0.0, "otr": 0.0}


def _extras_tick() -> None:
    """v5.3.0: driver notifications (every minute) and the nightly database backup (checked every 5 minutes)."""
    now = time.time()
    if now - _EXTRA["push"] >= 60:
        _EXTRA["push"] = now
        try:
            from . import push
            push.tick()
        except Exception:  # noqa: BLE001
            log.exception("Notifications check failed")
    if now - _EXTRA["otr"] >= 60:             # v5.4.3: OTR broker check for brokers of new loads
        _EXTRA["otr"] = now
        try:
            from . import otrwatch
            otrwatch.tick()
        except Exception:  # noqa: BLE001
            log.exception("OTR broker check failed")
    if not _EXTRA.get("reread547"):          # v5.4.7: once - printed times read again (dates with the time glued on)
        _EXTRA["reread547"] = 1.0
        try:
            from . import apptimes, db
            with db.conn() as c:
                done = c.execute("SELECT 1 FROM settings WHERE key = 'fix:printed547'").fetchone()
            if not done:
                n = apptimes.reread_printed()
                with db.conn() as c:
                    c.execute("INSERT INTO settings (key, value) VALUES ('fix:printed547', %s) ON CONFLICT (key) DO NOTHING",
                              (str(n),))
                log.info("5.4.7: printed times read again from %s rate cons", n)
        except Exception:  # noqa: BLE001
            log.exception("5.4.7 re-read of printed times failed")
    if now - _EXTRA["backup"] >= 300:
        _EXTRA["backup"] = now
        try:
            from . import backup
            backup.nightly()
        except Exception:  # noqa: BLE001
            log.exception("Backup check failed")


def _eld_tick() -> None:
    """ELD positions: eld.poll() only works when the check interval (Settings -> ELD) has passed."""
    try:
        eld.poll()
    except Exception:  # noqa: BLE001
        log.exception("ELD check failed")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    signal.signal(signal.SIGTERM, lambda *_: globals().__setitem__("_stop", True))

    db.init_schema()
    with db.conn() as c:   # files left 'processing' by a crash/restart go back in the queue
        c.execute("UPDATE files SET status = 'pending' WHERE status = 'processing'")

    email = drive.service_account_email()
    log.info("Collector started. Share driver folders with: %s", email or "(credentials file missing!)")
    log.info("Route miles: %s", routing.provider() or "off (set MAPS_PROVIDER and its API key to turn on)")
    log.info("Unassigned folder: %s", config.UNASSIGNED_FOLDER_ID or "off (set UNASSIGNED_FOLDER_ID to turn on)")

    try:
        eld.ensure_env_connections()
    except Exception:  # noqa: BLE001
        log.exception("ELD setup failed")
    while not _stop:
        try:
            run_once()
        except Exception:  # noqa: BLE001
            log.exception("Cycle failed; will retry next cycle")
        _eld_tick()
        _extras_tick()
        # sleep, but wake up early for "Sync now"
        for _ in range(max(1, config.POLL_SECONDS // 5)):
            if _stop:
                break
            time.sleep(5)
            _eld_tick()
            _extras_tick()
            try:
                if _sync_requested():
                    log.info("Sync requested from the web app")
                    break
            except Exception:  # noqa: BLE001
                pass


if __name__ == "__main__":
    main()
