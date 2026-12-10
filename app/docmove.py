"""
v5.3.13 (owner, 11/05): papers that are not what they first looked like.

- A PDF in the Unassigned folder that is not a new load (a BOL from the pickup, a lumper receipt…) → a document of the
  load it belongs to (`attach_as_doc`). The load's rate, dates and stops don't change. The PDF stays known (status
  'ignored', so it is never read as a rate con again), is nobody's rate con, and the collector moves it to the driver's
  folder and names it "<load #> BOL PU.pdf" (`files.doc_name`). The wrong "load" row is deleted.
- v5.3.15: the same from a load's page (⋯ → 🔀 Combine with another load…) when a wrong row was assigned to a driver:
  its BOLs, documents and chat lines move to the other load first; blocked when it is on a paid check, uploaded to
  factoring or split into legs (`combine_info`).
- A BOL from a driver (Telegram, driver app, email, upload) that is not the delivery BOL → the load's Documents as
  BOL PU (`bol_to_doc`). The stop waits for its BOL again; a load that was Delivered because of it goes back to Loaded.
  The driver isn't told (owner).
"""
import logging
import re
from datetime import timedelta

from . import auth, bols, chat, db, drive, loaddocs, loadstore, money

log = logging.getLogger("docmove")


class MoveError(Exception):
    pass


def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r'[\\/:*?"<>|]+', " ", s or "")).strip()


def candidates(exclude_id: int | None = None, days: int = 45) -> list[dict]:
    """Loads a paper may belong to: picked up in the last `days` days (or coming up), newest first."""
    t = money.today()
    with db.conn() as c:
        return c.execute(
            """SELECT l.id, l.bill_number, l.pickup_date, l.broker_name, d.name AS driver,
                      (SELECT s.city || COALESCE(' ' || s.state, '') FROM stops s WHERE s.load_id = l.id AND s.kind = 'pickup'
                        ORDER BY s.seq LIMIT 1) AS pu,
                      (SELECT s.city || COALESCE(' ' || s.state, '') FROM stops s WHERE s.load_id = l.id AND s.kind = 'drop'
                        ORDER BY s.seq DESC LIMIT 1) AS dr
                 FROM loads l LEFT JOIN drivers d ON d.id = l.driver_id
                WHERE l.id IS DISTINCT FROM %s AND l.driver_id IS NOT NULL
                  AND (l.pickup_date IS NULL OR l.pickup_date BETWEEN %s AND %s)
                ORDER BY l.pickup_date DESC NULLS LAST, l.id DESC LIMIT 200""",
            (exclude_id, t - timedelta(days=days), t + timedelta(days=14))).fetchall()


def _place(x: str | None) -> str:
    """"TESTVILLE TX" -> "Testville TX" (the state stays in capitals)."""
    if not x:
        return "?"
    w = x.split()
    if len(w) > 1 and len(w[-1]) == 2:
        return " ".join(w[:-1]).title() + " " + w[-1].upper()
    return x.title() if x.isupper() else x


def label(r: dict) -> str:
    route = " → ".join(_place(x) for x in (r.get("pu"), r.get("dr")))
    return " · ".join(x for x in (r["bill_number"] or f"#{r['id']}", r.get("driver") or "no driver", route) if x)


def blocked(load_id: int) -> str | None:
    """v5.3.15: why a load can't be combined away (money records must never point at a load that is gone)."""
    with db.conn() as c:
        l_ = c.execute("""SELECT l.id, l.driver_id, l.factored_at, d.name AS driver,
                                 EXISTS (SELECT 1 FROM load_splits s WHERE s.load_id = l.id) AS split
                            FROM loads l LEFT JOIN drivers d ON d.id = l.driver_id WHERE l.id = %s""", (load_id,)).fetchone()
    if not l_:
        return "That load is gone already."
    if l_["factored_at"]:
        return 'It was uploaded to factoring - undo "uploaded to factoring" (⋯ menu) first.'
    if l_["split"]:
        return "It's split into two legs - join the legs back first."
    if l_["driver_id"]:
        w = money.load_week(load_id)
        if w and w.get("week") and money.is_paid(l_["driver_id"], w["week"]):
            return (f"It's on {l_['driver']}'s check for the week of {w['week']:%m/%d}, already marked paid - "
                    "Undo paid on Settlements first.")
    return None


def combine_info(load: dict) -> dict:
    """v5.3.15: what the load page's 🔀 Combine box shows - why not, who it was sent to, the loads to pick from
    (the same load # first, then the same driver's, newest first)."""
    lid = load["id"]
    why = blocked(lid)
    with db.conn() as c:
        sent = c.execute("""SELECT m.sent_at, d.name FROM driver_messages m JOIN drivers d ON d.id = m.driver_id
                             WHERE m.load_id = %s AND m.kind IN ('load', 'resend') AND m.ok
                             ORDER BY m.sent_at DESC LIMIT 1""", (lid,)).fetchone()
    rows = []
    if not why:
        drv = load.get("driver")
        base = (load.get("bill_number") or "").split("-")[0]
        for r in candidates(exclude_id=lid):
            same_bill = bool(base and r["bill_number"] and r["bill_number"].split("-")[0] == base)
            rows.append(dict(r, label=label(r), same_bill=same_bill, exact=bool(base and r["bill_number"] == base),
                             same_driver=bool(drv and r["driver"] == drv)))
        # "47480-BOL" → the plain "47480" first (the original load), then other "47480-…", then the same driver's loads
        rows.sort(key=lambda r: (not r["exact"], not r["same_bill"], not r["same_driver"]))
    return {"blocked": why, "sent": sent, "loads": rows}


def _doc_files(src: int) -> list[dict]:
    with db.conn() as c:
        return c.execute("""SELECT drive_file_id, name FROM files WHERE load_id = %s AND hidden_at IS NULL
                             ORDER BY uploaded_at NULLS LAST""", (src,)).fetchall()


def attach_as_doc(src: int, dst: int, kind: str, from_page: bool = False) -> dict:
    """The row `src` was a document of load `dst`. -> {'doc_id', 'bill', 'files': n, 'names': [...]}
    from_page (v5.3.15, the load page): `src` may have a driver - its BOLs, documents and chat go to `dst` first."""
    if kind not in loaddocs.KINDS:
        raise MoveError("Pick what kind of document it is.")
    with db.conn() as c:
        s_ = c.execute("SELECT id, driver_id, bill_number FROM loads WHERE id = %s", (src,)).fetchone()
        d_ = c.execute("""SELECT l.id, l.bill_number, l.driver_id, d.folder_id FROM loads l
                            LEFT JOIN drivers d ON d.id = l.driver_id WHERE l.id = %s""", (dst,)).fetchone()
    if not s_:
        raise MoveError("That row is gone already.")
    if s_["driver_id"] and not from_page:
        raise MoveError("Only a row without a driver (Unassigned) can be attached to another load.")
    why = blocked(src)
    if why:
        raise MoveError(why)
    if not d_ or dst == src:
        raise MoveError("Pick the load it belongs to.")
    files = _doc_files(src)
    blobs = []
    for f in files:
        try:
            blobs.append((drive.download(f["drive_file_id"]), f["name"] or "document.pdf", "application/pdf"))
        except Exception as e:  # noqa: BLE001
            raise MoveError(f"Couldn't get {f['name']} from Drive ({e.__class__.__name__}) - try again in a minute.") from e
    if not blobs:
        from . import newload
        rc = newload.ratecon(src)
        if rc:
            blobs = [(rc[0], rc[1] or "document.pdf", "application/pdf")]
    if not blobs:
        raise MoveError("This row has no PDF to attach.")
    try:
        did = loaddocs.create(load_id=dst, kind=kind, stop_id=None, title=None, amount=None, driver_id=None,
                              user_id=auth.current_id(), source="office", files=blobs)
    except loaddocs.DocError as e:
        raise MoveError(str(e)) from e
    bill = _clean(d_["bill_number"] or f"load {dst}")
    what = _clean(loaddocs.KINDS[kind])
    names = []
    with db.conn() as c:
        for i, f in enumerate(files, start=1):
            name = f"{bill} {what}{'' if len(files) == 1 else ' ' + str(i)}.pdf"
            names.append(name)
            c.execute("""UPDATE files SET status = 'ignored', load_id = NULL, doc_load_id = %s, doc_id = %s, doc_name = %s,
                                rename_wanted = TRUE, driver_id = COALESCE(%s, driver_id),
                                target_folder_id = COALESCE(%s, target_folder_id)
                          WHERE drive_file_id = %s""",
                      (dst, did, name, d_["driver_id"], d_["folder_id"], f["drive_file_id"]))
        # v5.3.15: what was attached to it goes along (nothing of it is lost); a preload trailer swap is undone first
        if from_page:
            if c.execute("SELECT trailer_swap IS NOT NULL AS sw FROM loads WHERE id = %s", (src,)).fetchone()["sw"]:
                loadstore.undo_trailer_swap(c, src)
            bol_drop = c.execute("""SELECT b.id, (SELECT count(*) FROM stops s2 WHERE s2.load_id = s.load_id AND s2.kind = 'drop'
                                                         AND s2.seq <= s.seq) AS n
                                      FROM bols b JOIN stops s ON s.id = b.stop_id WHERE b.load_id = %s""", (src,)).fetchall()
            c.execute("UPDATE bols SET load_id = %s WHERE load_id = %s", (dst, src))
            loadstore._relink_bols(c, dst, bol_drop)              # noqa: SLF001
            c.execute("UPDATE load_docs SET load_id = %s, stop_id = NULL WHERE load_id = %s", (dst, src))
            for t_ in ("chat_messages", "drive_bol_files"):
                c.execute(f"UPDATE {t_} SET load_id = %s WHERE load_id = %s", (dst, src))
            c.execute("UPDATE drivers SET tg_expect_load = %s WHERE tg_expect_load = %s", (dst, src))
        c.execute("UPDATE loads SET maybe_same_as = NULL WHERE maybe_same_as = %s", (src,))
        c.execute("DELETE FROM load_twins_ok WHERE a = %s OR b = %s", (src, src))
        c.execute("DELETE FROM loads WHERE id = %s", (src,))
    log.info("Unassigned #%s attached to load %s as %s (%s file(s))", src, dst, kind, len(files))
    return {"doc_id": did, "bill": d_["bill_number"] or f"#{dst}", "files": len(files), "names": names,
            "moves": bool(d_["folder_id"])}


SOURCE = {"telegram": "telegram", "app": "app"}


def can_move(b: dict | None) -> bool:
    """A BOL whose file is on the server (not a Drive-folder BOL, not 'received, no file')."""
    return bool(b and b.get("load_id") and b.get("source") not in ("drive", "manual") and bols.pdf_path(b["id"]).exists())


def bol_to_doc(bol_id: int, kind: str = "pu_bol") -> dict:
    """A driver's BOL that isn't the delivery BOL -> the load's Documents. -> {'doc_id', 'load_id', 'bill', 'reopened'}"""
    b = bols.get(bol_id)
    if not b:
        raise MoveError("BOL not found.")
    if kind not in loaddocs.KINDS:
        raise MoveError("Pick what kind of document it is.")
    if not b["load_id"]:
        raise MoveError("Pick the load first.")
    if not can_move(b):
        raise MoveError("This BOL has no file in the app (it's in Drive, or marked received without a file).")
    data = bols.pdf_path(bol_id).read_bytes()
    try:
        did = loaddocs.create(load_id=b["load_id"], kind=kind, stop_id=None, title=None, amount=None,
                              driver_id=b["driver_id"], user_id=auth.current_id(), source=SOURCE.get(b["source"], "office"),
                              files=[(data, "bol.pdf", "application/pdf")])
    except loaddocs.DocError as e:
        raise MoveError(str(e)) from e
    with db.conn() as c:            # its line in the chat stays, as a file
        line = c.execute("SELECT id FROM chat_messages WHERE bol_id = %s", (bol_id,)).fetchone()
        if line:
            name = f"{_clean(loaddocs.KINDS[kind])}.pdf"
            c.execute("""UPDATE chat_messages SET kind = 'file', bol_id = NULL, mime = 'application/pdf', size_bytes = %s,
                                file_name = %s WHERE id = %s""", (len(data), name, line["id"]))
            try:
                d = chat.folder(line["id"])
                d.mkdir(parents=True, exist_ok=True)
                (d / name).write_bytes(data)
            except OSError:
                log.warning("chat copy of BOL %s not saved", bol_id)
    was_accepted = b["status"] == "accepted"
    bols.remove(bol_id)
    reopened = False
    if was_accepted:
        info = bols.for_load(b["load_id"])
        with db.conn() as c:
            row = c.execute("SELECT delivered_at FROM loads WHERE id = %s", (b["load_id"],)).fetchone()
        if row and row["delivered_at"] and not info["complete"]:
            loadstore.set_status(b["load_id"], "loaded")
            reopened = True
    with db.conn() as c:
        bill = c.execute("SELECT bill_number FROM loads WHERE id = %s", (b["load_id"],)).fetchone()
    log.info("BOL #%s -> %s of load %s (doc #%s)%s", bol_id, kind, b["load_id"], did, " - load back to Loaded" if reopened else "")
    return {"doc_id": did, "load_id": b["load_id"], "bill": (bill and bill["bill_number"]) or f"#{b['load_id']}",
            "reopened": reopened, "drive_copy": b.get("drive_file_id")}
