"""v5.4.3 (owner, 11/30): OTR's broker check as soon as a load comes in - not only at factoring time.

- `tick()` (collector, every minute): brokers with an MC # and an open load whose OTR answer is missing or older than
  `otrsend.CHECK_HOURS` are asked (a few per minute; after a failed call that broker waits `RETRY_MINUTES`, `otr_failed_at`).
- The answer is saved on the broker (`brokers.otr_status`); `brokers.set_otr / save / set_mc` call `refresh_broker()`.
- Needs review: an open load (not factored, not sent to OTR, not our own load, not edited by hand, picked up in the last
  `OPEN_DAYS` days - v5.4.6) whose broker is
  Not Approved / Call Office gets a reason starting with `PREFIX`. Hand-typed loads see the answer on the New load form.
- `for_loads(ids)` = what the tags show (load page, Unassigned, Factoring). Approved stays quiet on the lists.
- v5.4.4 / v5.4.5 (owner 11/30): "✓ Called OTR — OK" (`mark_ok` / `mark_broker_ok`) - once per BROKER (5.4.5; 5.4.4 was
  per load): `brokers.otr_call_ok_at/by/note`. Counts for all its loads while the answer is Call Office (Not Approved
  is never covered); `brokers.set_otr` clears it when the answer changes, a changed MC too. Its loads leave Needs review,
  the tag says "OK by phone", Send to OTR works. `unmark_*` undoes it.
"""
import logging
from datetime import datetime, timedelta

from . import auth, brokers, config, db, otr

log = logging.getLogger(__name__)

PREFIX = "OTR: "
PER_TICK = 5
RETRY_MINUTES = 60
FLAG = ("not", "call")
OPEN_DAYS = 30                       # v5.4.6 (owner 11/30): older loads (factored outside the app…) don't ask for attention

# open = OTR's answer still matters for it
_OPEN = f"""l.factored_at IS NULL AND l.otr_invoice_id IS NULL AND NOT COALESCE(l.own_load, FALSE)
           AND COALESCE(l.status, '') <> 'old'
           AND (l.pickup_date IS NULL OR l.pickup_date >= (now() AT TIME ZONE '{config.APP_TIMEZONE}')::date - {OPEN_DAYS})"""


def _hours() -> int:
    from . import otrsend
    return otrsend.CHECK_HOURS


def reason(b: dict | None) -> str | None:
    if not b or b.get("otr_status") not in FLAG:
        return None
    if b["otr_status"] == "call" and b.get("otr_call_ok_at"):     # v5.4.5: we called OTR about this broker - OK
        return None
    if b["otr_status"] == "not":
        return f"{PREFIX}broker {b['name']} (MC {b['mc']}) is Not Approved - OTR won't buy this invoice"
    return f"{PREFIX}OTR says Call Office about broker {b['name']} (MC {b['mc']}) - call before hauling"


def _broker_of(c, load_id: int) -> dict | None:
    return c.execute("""SELECT b.* FROM loads l JOIN brokers b ON b.name_key = broker_key(l.broker_name)
                         WHERE l.id = %s""", (load_id,)).fetchone()


def set_reasons(c, load_id: int) -> str | None:
    """Puts (or takes away) the load's "OTR: …" review reason; other reasons stay."""
    row = c.execute(f"SELECT l.edited, l.review_reasons, ({_OPEN}) AS open FROM loads_ext l WHERE l.id = %s",
                    (load_id,)).fetchone()
    if not row:
        return None
    r = None if (row["edited"] or not row["open"]) else reason(_broker_of(c, load_id))
    keep = [x for x in (row["review_reasons"] or []) if not x.startswith(PREFIX)]
    new = keep + ([r] if r else [])
    if new != list(row["review_reasons"] or []):
        c.execute("UPDATE loads SET review_reasons = %s WHERE id = %s", (new, load_id))
    return r


def refresh_broker(c, broker_id: int) -> None:
    """After the broker's OTR answer or MC changed: every load of theirs that has or may need the reason."""
    ids = [r["id"] for r in c.execute(
        f"""SELECT l.id FROM loads_ext l JOIN brokers b ON b.name_key = broker_key(l.broker_name)
             WHERE b.id = %s AND (({_OPEN}) OR EXISTS (SELECT 1 FROM unnest(l.review_reasons) x WHERE x LIKE %s))""",
        (broker_id, PREFIX + "%")).fetchall()]
    for i in ids:
        set_reasons(c, i)


def check(c, b: dict) -> dict:
    """Asks OTR about this broker now and saves the answer. -> {status, message} (status 'error' when the call failed)."""
    try:
        res = otr.broker_check(mc=b["mc"], by=auth.current_id())
    except otr.OtrError as e:
        log.warning("OTR broker check for MC %s failed: %s", b["mc"], e)
        c.execute("UPDATE brokers SET otr_failed_at = now() WHERE id = %s", (b["id"],))
        return {"status": "error", "message": str(e)}
    c.execute("UPDATE brokers SET otr_failed_at = NULL WHERE id = %s", (b["id"],))
    brokers.set_otr(c, b["id"], res)
    return res


def check_mc(mc: str) -> dict:
    """New load form: OTR's answer for a typed MC #. A fresh saved answer is reused; a known broker gets it saved."""
    m = brokers.clean_mc(mc)
    if not m:
        return {"status": None, "message": ""}
    with db.conn() as c:
        b = c.execute("SELECT * FROM brokers WHERE mc = %s ORDER BY otr_checked_at DESC NULLS LAST, id LIMIT 1",
                      (m,)).fetchone()
        if b and b["otr_status"] and b["otr_checked_at"] and \
                b["otr_checked_at"] > datetime.now(b["otr_checked_at"].tzinfo) - timedelta(hours=_hours()):
            return {"status": b["otr_status"], "message": b["otr_message"] or "", "broker": b["name"]}
        if not otr.enabled():
            return {"status": None, "message": "OTR isn't set up yet (Settings → Connections → OTR)."}
        if b:
            return {**check(c, b), "broker": b["name"]}
    try:
        return otr.broker_check(mc=m, by=auth.current_id())
    except otr.OtrError as e:
        return {"status": "error", "message": str(e)}


def due(c, limit: int = PER_TICK) -> list[dict]:
    """Brokers to ask now: MC known, an open load with them, answer missing / old, no failed call in the last hour."""
    return c.execute(
        f"""SELECT b.* FROM brokers b
             WHERE b.mc IS NOT NULL
               AND (b.otr_checked_at IS NULL OR b.otr_checked_at < now() - make_interval(hours => %s))
               AND (b.otr_failed_at IS NULL OR b.otr_failed_at < now() - make_interval(mins => %s))
               AND EXISTS (SELECT 1 FROM loads_ext l WHERE broker_key(l.broker_name) = b.name_key AND {_OPEN})
             ORDER BY b.otr_checked_at NULLS FIRST, b.id LIMIT %s""", (_hours(), RETRY_MINUTES, limit)).fetchall()


def tidy(c) -> None:
    """Loads that still carry an "OTR: …" reason but are no longer open (factored, sent to OTR…) lose it."""
    for r in c.execute(f"""SELECT l.id FROM loads_ext l WHERE NOT ({_OPEN})
                            AND EXISTS (SELECT 1 FROM unnest(l.review_reasons) x WHERE x LIKE %s)""",
                       (PREFIX + "%",)).fetchall():
        set_reasons(c, r["id"])


def tick() -> int:
    """Collector, every minute. -> how many brokers were asked."""
    with db.conn() as c:
        tidy(c)
    if not otr.enabled():
        return 0
    n = 0
    with db.conn() as c:
        for b in due(c):
            check(c, b)
            n += 1
    return n


# --------------------------------------------------------------------------- what the pages show

WORDS = {"approved": "OTR approved", "call": "Call OTR", "not": "Not approved by OTR", "unknown": "OTR checked",
         "nomc": "No broker MC", "wait": "OTR not checked yet", "callok": "OK by phone"}


def tag_of(b: dict | None, broker_name: str | None, own: bool = False, ok: dict | None = None) -> dict | None:
    """{kind, word, title} for a load's tag. None = nothing to say (no broker, our own load)."""
    if own or not broker_name:
        return None
    if not b or not b.get("mc"):
        return {"kind": "nomc", "word": WORDS["nomc"], "title": "The rate con has no broker MC # - can't check with OTR. "
                                                                "Add it on the broker's page."}
    st = b.get("otr_status")
    if not st:
        return {"kind": "wait", "word": WORDS["wait"], "title": f"MC {b['mc']} - the app asks OTR within a few minutes"}
    at = b.get("otr_checked_at")
    if at:
        from .money import TZ
        at = at.astimezone(TZ)
    title = f"MC {b['mc']} · {b.get('otr_message') or ''}".rstrip(" ·") + (f" · checked {at:%m/%d %I:%M %p}" if at else "")
    if st == "call" and ok:                                  # v5.4.4 / 5.4.5 (the broker's mark)
        return {"kind": "callok", "word": WORDS["callok"], "ok": ok,
                "title": f"OTR said Call Office - {ok_text(ok)}. {title}"}
    return {"kind": st, "word": WORDS.get(st, st), "title": title}


def ok_text(ok: dict) -> str:
    """"called OTR: OK - Alex, 11/30 9:12 AM · Maria, approved up to $2,500"."""
    from .money import TZ
    return (f"called OTR: OK - {ok.get('by') or 'someone'}, {ok['at'].astimezone(TZ):%m/%d %I:%M %p}"
            + (f" · {ok['note']}" if ok.get("note") else ""))


_OK_SQL = """SELECT b.otr_call_ok_at AS at, b.otr_call_ok_note AS note,
                    COALESCE(NULLIF(u.full_name, ''), u.email) AS by
               FROM brokers b LEFT JOIN users u ON u.id = b.otr_call_ok_by
              WHERE b.id = %s AND b.otr_status = 'call' AND b.otr_call_ok_at IS NOT NULL"""


def broker_ok(c, broker_id: int) -> dict | None:
    """v5.4.5: the broker's "✓ Called OTR — OK" (at, by, note) while OTR says Call Office, else None."""
    r = c.execute(_OK_SQL, (broker_id,)).fetchone()
    return dict(r) if r else None


def call_ok(c, load_id: int) -> dict | None:
    """The mark that covers this load (its broker's), or None."""
    b = _broker_of(c, load_id)
    return broker_ok(c, b["id"]) if b else None


def mark_broker_ok(broker_id: int, note: str | None, by: int | None) -> str | None:
    """✓ Called OTR — OK for every load of this broker. -> None when saved, else why not (in plain words)."""
    with db.conn() as c:
        b = brokers.get(c, broker_id)
        if not b or b.get("otr_status") != "call":
            return ("OTR says Not Approved for this broker - a phone call can't clear that here."
                    if b and b.get("otr_status") == "not" else "OTR doesn't say Call Office for this broker now.")
        c.execute("UPDATE brokers SET otr_call_ok_at = now(), otr_call_ok_by = %s, otr_call_ok_note = %s WHERE id = %s",
                  (by, (note or "").strip()[:300] or None, broker_id))
        refresh_broker(c, broker_id)
    return None


def unmark_broker_ok(broker_id: int) -> None:
    with db.conn() as c:
        c.execute("UPDATE brokers SET otr_call_ok_at = NULL, otr_call_ok_by = NULL, otr_call_ok_note = NULL WHERE id = %s",
                  (broker_id,))
        refresh_broker(c, broker_id)


def _load_broker_id(load_id: int) -> int | None:
    with db.conn() as c:
        b = _broker_of(c, load_id)
    return b["id"] if b else None


def mark_ok(load_id: int, note: str | None, by: int | None) -> str | None:
    """From a load page / Needs review: the mark goes on the load's broker."""
    bid = _load_broker_id(load_id)
    return mark_broker_ok(bid, note, by) if bid else "This load has no broker."


def unmark_ok(load_id: int) -> None:
    bid = _load_broker_id(load_id)
    if bid:
        unmark_broker_ok(bid)


def for_loads(load_ids: list[int]) -> dict[int, dict]:
    """{load id: tag} for the rows on a page (one query)."""
    if not load_ids:
        return {}
    with db.conn() as c:
        rows = c.execute("""SELECT l.id, l.broker_name, COALESCE(l.own_load, FALSE) AS own, b.mc, b.otr_status,
                                   b.otr_message, b.otr_checked_at, b.otr_call_ok_at, b.otr_call_ok_note,
                                   COALESCE(NULLIF(u.full_name, ''), u.email) AS ok_by
                              FROM loads l LEFT JOIN brokers b ON b.name_key = broker_key(l.broker_name)
                                   LEFT JOIN users u ON u.id = b.otr_call_ok_by
                             WHERE l.id = ANY(%s)""", (list(load_ids),)).fetchall()
    out = {}
    for r in rows:
        ok = {"at": r["otr_call_ok_at"], "by": r["ok_by"], "note": r["otr_call_ok_note"]} if r["otr_call_ok_at"] else None
        t = tag_of(r if r["mc"] or r["otr_status"] else None, r["broker_name"], r["own"], ok)
        if t:
            out[r["id"]] = t
    return out
