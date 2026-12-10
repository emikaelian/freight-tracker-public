"""
v4.5.0 Factoring and weekly driver settlements.

Pay week (v4.6.12): Monday..Sunday, by the load's PICKUP day. The check is paid the Tuesday after; a load is on it
when its BOL is in (accepted / received without a file / no BOL needed) by that Tuesday 2:00 PM office time -
otherwise it goes to the first check whose deadline comes after its BOL. A load can be moved to another week's check
by hand (`loads.pay_week`, a Monday): later, or earlier = paid up front (no BOL needed for that).
Factoring is daily: a load is ready to upload as soon as its BOL is in.

A settlement (one driver, one week) follows the driver's Excel sheet:
    Revenues      each load: amount - dispatch % - trailer % (both of the gross) = driver's part
                  + extra lines (bonus, detention...) with their own %
    Fuel          fuel, DEF (deducted), cash advance (deducted), dead head (paid back)
    Deductions    Truck/Trailer, Insurance, IFTA, 2290, Drug Test, Tollways, Miscellaneous, Log Books, Parking, Lumpers/Delivery
    Total after all deductions = driver's part - fuel - DEF - deductions
    + dead head adjustment - cash advance = net before escrow;  - escrow = TOTAL CHECK PAID
"Mark check paid" saves exactly what was paid (paid_totals) and locks the week.
"""
import io
import json
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

from . import auth, bols, config, db, loadstore

TZ = ZoneInfo(config.APP_TIMEZONE)
CENT = Decimal("0.01")
DEDUCTIONS = ["Truck/Trailer", "Insurance", "IFTA", "2290", "Drug Test", "Tollways", "Miscellaneous", "Log Books", "Parking",
              "Lumpers/Delivery"]                     # v4.6.13: the list on the driver's sheet
EXTRA_KINDS = ["Layover", "Detention", "TONU", "Extra stop", "Lumper back", "Other"]   # v4.6.13: extras on a load
# v4.6.12: a load's check = the Mon-Sun week it's PICKED UP, if its BOL is in by the pay day (the Tuesday after the
# week) 2:00 PM office time; otherwise the first check whose deadline comes after its BOL. loads.pay_week (a Monday)
# puts it on another check by hand (earlier = paid up front, works without a BOL).
DELIV = f"COALESCE(l.drop_date, (l.delivered_at AT TIME ZONE '{config.APP_TIMEZONE}')::date)"
PU = "COALESCE((SELECT min(s.stop_date) FROM stops s WHERE s.load_id = l.id AND s.kind = 'pickup'), l.pickup_date)"
PAY_CUTOFF = time(14, 0)          # BOLs in by Tuesday 2:00 PM
LOOKBACK_WEEKS = 10               # how far back a load can roll over from


def D(v) -> Decimal:
    if v is None or v == "":
        return Decimal(0)
    return v if isinstance(v, Decimal) else Decimal(str(v))


def c2(v) -> Decimal:
    return D(v).quantize(CENT, rounding=ROUND_HALF_UP)


def today() -> date:
    return datetime.now(TZ).date()


def week_start(d: date) -> date:
    """The Monday on or before d (v4.6.12: weeks run Mon-Sun)."""
    return d - timedelta(days=d.weekday())


def pay_date(ws: date) -> date:
    """The Tuesday after the week (the BOL deadline day; the money goes out that day)."""
    return ws + timedelta(days=8)


def receive_date(ws: date) -> date:
    """v4.6.13: the Wednesday after the week - the day the driver gets it, the "Pay Date" on his sheet."""
    return ws + timedelta(days=9)


def deadline(ws: date) -> datetime:
    """BOLs in by this moment = on this week's check."""
    return datetime.combine(pay_date(ws), PAY_CUTOFF, TZ)


def default_week(t: date | None = None) -> date:
    """The check being made now: last week's until Tuesday 2 PM, then this week's."""
    now = datetime.now(TZ) if t is None else datetime.combine(t, time(12, 0), TZ)
    cw = week_start(now.date())
    return cw - timedelta(days=7) if now < deadline(cw - timedelta(days=7)) else cw


def week_info(ws: date) -> dict:
    we = ws + timedelta(days=6)
    return {"start": ws, "end": we, "pay": pay_date(ws), "paid_on": receive_date(ws), "no": ws.isocalendar()[1], "deadline": deadline(ws),
            "label": f"Week {ws.isocalendar()[1]} · Mon {ws:%m/%d} – Sun {we:%m/%d}",
            "pay_label": f"paid Wed {receive_date(ws):%m/%d}",
            "prev": ws - timedelta(days=7), "next": ws + timedelta(days=7),
            "days": [ws + timedelta(days=i) for i in range(7)]}


def parse_week(s: str | None) -> date | None:
    try:
        return week_start(date.fromisoformat((s or "")[:10]))
    except ValueError:
        return None


def _rule_from() -> datetime:
    """Loads delivered before the BOL rule started (no BOLs in the app then) count as "BOL in" when delivered."""
    with db.conn() as c:
        r = c.execute("SELECT value FROM settings WHERE key = 'pay_bol_rule_from'").fetchone()
        if not r:
            c.execute("INSERT INTO settings (key, value) VALUES ('pay_bol_rule_from', %s) ON CONFLICT DO NOTHING",
                      (datetime.now(TZ).isoformat(),))
            return datetime.now(TZ)
    try:
        return datetime.fromisoformat(r["value"])
    except ValueError:
        return datetime.now(TZ)


_LOADS = f"""SELECT l.id, l.bill_number, l.broker_name, l.driver, l.driver_id, l.total_usd, l.lumper_usd,
                    l.pay_amount, l.pay_week, l.pay_note, l.factored_at, l.delivered_at, l.loaded_at, l.status,
                    l.pickup_date, l.drop_date, l.customer_ref, l.bol_skip_at, l.bol_skip_note,
                    l.pay_pct, l.pay_tpct, l.pay_driver, l.pay_edit_note,
                    l.paid_outside_on, l.paid_outside_how, l.paid_outside_note, l.pay_skip_at,
                    {PU} AS pu_day, {DELIV} AS deliv,
                    (SELECT initcap(s.city) || ', ' || COALESCE(s.state, '') FROM stops s WHERE s.load_id = l.id AND s.kind = 'pickup' ORDER BY s.seq LIMIT 1) AS pu_place,
                    (SELECT initcap(s.city) || ', ' || COALESCE(s.state, '') FROM stops s WHERE s.load_id = l.id AND s.kind = 'drop' ORDER BY s.seq DESC LIMIT 1) AS dr_place,
                    (SELECT count(*) FROM stops s WHERE s.load_id = l.id AND s.kind = 'drop') AS drops,
                    (SELECT CASE WHEN bool_or(b.all_stops) THEN (SELECT count(*) FROM stops x WHERE x.load_id = l.id AND x.kind = 'drop') ELSE count(DISTINCT b.stop_id) END FROM bols b WHERE b.load_id = l.id AND b.status = 'accepted') AS bols_ok,
                    (SELECT max(b.decided_at) FROM bols b WHERE b.load_id = l.id AND b.status = 'accepted') AS bols_at,
                    (SELECT count(*) FROM bols b WHERE b.load_id = l.id) AS bols_any
               FROM loads_ext l"""


ON_PAY = "l.paid_outside_on IS NULL AND l.pay_skip_at IS NULL"   # v5.3.4: not kept off the checks


def rolled(natural: date, done: datetime) -> date:
    """The first check (from the pickup week on) whose deadline is at or after the BOL time."""
    w = natural
    while deadline(w) < done:
        w += timedelta(days=7)
    return w


def _enrich(r, rule_from: datetime) -> dict:
    r = dict(r)
    complete = bool(r["drops"]) and r["bols_ok"] >= r["drops"]
    r["bol_skip"] = r["bol_skip_at"] is not None and not complete
    r["bol_ok"] = complete or r["bol_skip"]
    done = r["bols_at"] if complete else (r["bol_skip_at"] if r["bol_skip"] else None)
    r["bol_legacy"] = False
    if done is None and not r["bols_any"] and r["delivered_at"] and r["delivered_at"] < rule_from:
        done, r["bol_legacy"] = r["delivered_at"], True          # delivered before BOLs were in the app
    r["bol_at"] = done
    # v4.6.14: delivered before BOLs counted for pay -> its check goes by the delivery, even when its BOL is found in
    # Drive only now (an old BOL must not push an old load onto this week's check)
    pay_done = r["delivered_at"] if (r["delivered_at"] and r["delivered_at"] < rule_from) else done
    # long before the rule (factored the old way): its BOL found now doesn't put it on Factoring's Ready list
    r["pre_rule_old"] = bool(r["delivered_at"] and r["delivered_at"] < rule_from - timedelta(days=10))
    r["natural_week"] = week_start(r["pu_day"]) if r["pu_day"] else None
    r["auto_week"] = rolled(r["natural_week"], pay_done) if (r["natural_week"] and pay_done) else None
    r["week"] = r["pay_week"] or r["auto_week"]
    r["amount"] = c2(r["pay_amount"] if r["pay_amount"] is not None else (r["total_usd"] or 0))
    r["up_front"] = bool(r["pay_week"]) and (done is None or (r["auto_week"] and r["pay_week"] < r["auto_week"]))
    r["moved"] = bool(r["pay_week"]) and not r["up_front"] and r["pay_week"] != r["auto_week"]
    if r["up_front"]:
        r["why"], r["why_kind"] = "paid up front" + (" · no BOL yet" if done is None else ""), "up"
    elif r["moved"]:
        r["why"], r["why_kind"] = "moved by hand", "up"
    elif r["week"] and r["natural_week"] and r["week"] > r["natural_week"]:
        r["why"], r["why_kind"] = f"from week {r['natural_week'].isocalendar()[1]} · BOL came after its pay day", "roll"
    else:
        r["why"], r["why_kind"] = "picked up this week", "ok"
    # v4.6.13: the small tag under the load # - only when it isn't a normal pickup of this week
    r["tag"] = {"up": "paid up front" if r["up_front"] else "moved",
                "roll": f"late BOL · wk {r['natural_week'].isocalendar()[1]}" if r["natural_week"] else "late BOL"}.get(r["why_kind"], "")
    r["week_start"] = r["week"]
    return r


def _candidates(where: str, args: dict) -> list[dict]:
    rf = _rule_from()
    with db.conn() as c:
        rows = c.execute(_LOADS + " WHERE " + where + " ORDER BY pu_day NULLS LAST, l.driver, l.id", args).fetchall()
    return [_enrich(r, rf) for r in rows]


def week_loads(ws: date, driver_id: int | None = None) -> list[dict]:
    """Loads on this week's checks (all drivers, or one)."""
    where = f"(l.pay_week = %(ws)s OR (l.pay_week IS NULL AND {PU} >= %(a)s AND {PU} < %(b)s)) AND {ON_PAY}"
    args = {"ws": ws, "a": ws - timedelta(days=7 * LOOKBACK_WEEKS), "b": ws + timedelta(days=7)}
    if driver_id:
        where += " AND l.driver_id = %(d)s"
        args["d"] = driver_id
    return [r for r in _candidates(where, args) if r["week"] == ws]


def waiting_loads(ws: date, driver_id: int | None = None) -> list[dict]:
    """Not on this check: picked up this week (or still waiting from an earlier one), no BOL yet, not moved by hand."""
    where = f"l.pay_week IS NULL AND {PU} >= %(a)s AND {PU} < %(b)s AND l.status <> 'old' AND {ON_PAY}"
    args = {"a": ws - timedelta(days=7 * LOOKBACK_WEEKS), "b": ws + timedelta(days=7)}
    if driver_id:
        where += " AND l.driver_id = %(d)s"
        args["d"] = driver_id
    out = []
    for r in _candidates(where, args):
        if r["bol_at"] is not None or r["auto_week"]:
            continue
        if r["natural_week"] < ws and r["status"] == "booked":
            continue                                   # an old booking never picked up isn't "waiting for a BOL"
        r["since"] = r["natural_week"]
        out.append(r)
    return out


def add_candidates(ws: date, driver_id: int) -> list[dict]:
    """The driver's other unpaid loads that could go on this check (+ Add a load)."""
    where = f"l.driver_id = %(d)s AND {PU} >= %(a)s AND {PU} < %(b)s AND l.status <> 'old' AND {ON_PAY}"
    rows = _candidates(where, {"d": driver_id, "a": ws - timedelta(days=7 * LOOKBACK_WEEKS), "b": ws + timedelta(days=35)})
    paid = _paid_weeks(driver_id)
    return [r for r in rows if r["week"] != ws and not (r["week"] and r["week"] in paid)
            and not (r["bol_at"] is None and r["pay_week"] is None and r["natural_week"] <= ws)]   # those are in "Not on this check"


def _paid_weeks(driver_id: int) -> set:
    with db.conn() as c:
        return {r["week_start"] for r in c.execute("SELECT week_start FROM settlements WHERE driver_id = %s AND paid_at IS NOT NULL",
                                                  (driver_id,)).fetchall()}


def load_week(load_id: int) -> dict | None:
    """One load with its check (for the load page)."""
    rows = _candidates("l.id = %(i)s", {"i": load_id})
    if not rows:
        return None
    r = rows[0]
    r["pay_day"] = receive_date(r["week"]) if r["week"] else None
    return r


def paid_earlier(ws: date, driver_id: int) -> list[dict]:
    """v4.6.13: loads picked up this week that were already paid up front on an earlier check (not paid again here)."""
    where = f"l.driver_id = %(d)s AND l.pay_week < %(ws)s AND {PU} >= %(ws)s AND {PU} < %(b)s AND {ON_PAY}"
    out = [r for r in _candidates(where, {"d": driver_id, "ws": ws, "b": ws + timedelta(days=7)}) if r["week"] and r["week"] < ws]
    for r in out:
        r["week_end"] = r["week"] + timedelta(days=6)
    return out


# --------------------------------------------------------------------------- factoring (v4.6.12: every day, by BOL)

FACT_DAYS_BACK = 180


def _fact_all() -> list[dict]:
    return _candidates(f"{PU} >= %(a)s AND l.status <> 'old'", {"a": today() - timedelta(days=FACT_DAYS_BACK)})


def fact_ready(rows: list[dict] | None = None) -> list[dict]:
    """BOL in, not uploaded to factoring yet - newest BOL first."""
    rows = _fact_all() if rows is None else rows
    out = [r for r in rows if r["bol_at"] and not r["factored_at"] and not r["bol_legacy"] and not r["pre_rule_old"]]
    out.sort(key=lambda r: r["bol_at"], reverse=True)
    return out


def fact_waiting(rows: list[dict] | None = None) -> list[dict]:
    """Delivered (or paid up front) and still no BOL."""
    rows = _fact_all() if rows is None else rows
    out = [r for r in rows if not r["bol_at"] and not r["factored_at"] and (r["delivered_at"] or r["pay_week"])]
    out.sort(key=lambda r: (r["deliv"] or date.max, r["id"]))
    return out


def fact_uploaded(ws: date) -> list[dict]:
    """Marked uploaded in this Mon-Sun week, newest first."""
    a = datetime.combine(ws, time(0, 0), TZ)
    rows = _candidates("l.factored_at >= %(a)s AND l.factored_at < %(b)s", {"a": a, "b": a + timedelta(days=7)})
    rows.sort(key=lambda r: r["factored_at"], reverse=True)
    return rows


# v5.2.5 the order of a Factoring tab. v5.3.2: sorted by clicking the column names (Load # / Driver / Broker / BOL in /
# Amount / Check, again = the other way) or My order (dragged by hand). Saved as "column" or "column:asc|desc".
FACT_TABS = ("ready", "wait", "up")
FACT_SORTS = {"day": "BOL in", "load": "Load #", "driver": "Driver", "broker": "Broker", "amount": "Amount", "check": "Check",
              "mine": "My order"}
FACT_DESC = {"day", "amount"}                     # newest BOL first, biggest amount first; the rest A to Z / earliest first


def fact_sort_parse(sort: str | None) -> tuple[str, bool]:
    """'driver' / 'driver:desc' -> ('driver', descending?). Anything unknown -> By BOL in, newest first."""
    k, _, d = (sort or "").partition(":")
    if k not in FACT_SORTS:
        return "day", True
    if k == "mine":
        return "mine", False
    return k, (d == "desc") if d in ("asc", "desc") else (k in FACT_DESC)


def fact_sort_get(tab: str) -> str:
    with db.conn() as c:
        r = c.execute("SELECT value FROM settings WHERE key = %s", (f"fact_sort:{tab}",)).fetchone()
    k, desc = fact_sort_parse(r["value"] if r else None)
    return k if k == "mine" or desc == (k in FACT_DESC) else f"{k}:{'desc' if desc else 'asc'}"


def fact_sort_set(tab: str, sort: str) -> None:
    if tab not in FACT_TABS or (sort or "").partition(":")[0] not in FACT_SORTS:
        return
    with db.conn() as c:
        c.execute("""INSERT INTO settings (key, value) VALUES (%s, %s)
                     ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""", (f"fact_sort:{tab}", sort))


def fact_sort_click(tab: str, col: str) -> str:
    """A column name was clicked: the same column -> the other way; another column -> its usual way. -> the new sort."""
    if col not in FACT_SORTS:
        return fact_sort_get(tab)
    k, desc = fact_sort_parse(fact_sort_get(tab))
    if col == "mine":
        new = "mine"
    elif col == k:
        new = f"{col}:{'asc' if desc else 'desc'}"
    else:
        new = col
    fact_sort_set(tab, new)
    return new


def _fact_pos(tab: str) -> dict[int, int]:
    with db.conn() as c:
        return {r["load_id"]: r["pos"] for r in c.execute("SELECT load_id, pos FROM fact_order WHERE tab = %s ORDER BY pos",
                                                           (tab,)).fetchall()}


def fact_sorted(tab: str, rows: list[dict], sort: str) -> list[dict]:
    """rows come in the By day order (newest BOL first); the other orders keep it as the tie-break (stable sort).
    Empty values (no driver, no broker, no check week) always go last."""
    import re as _re
    rows = list(rows)
    k, desc = fact_sort_parse(sort)
    if k == "mine":
        pos = _fact_pos(tab)
        big = 1 << 30
        rows.sort(key=lambda r: pos.get(r["id"], big))          # no place yet (new) -> at the end, in the By day order
        return rows
    if k == "day":
        return rows if desc else rows[::-1]

    def natural(v):                                           # "TST-10" after "TST-9"
        return [int(t) if t.isdigit() else t for t in _re.split(r"(\d+)", (v or "").lower())]
    val = {"load": lambda r: natural(r["bill_number"] or f"#{r['id']}"),
           "driver": lambda r: (r["driver"] or "").lower(),
           "broker": lambda r: (r["broker_name"] or "").lower(),
           "amount": lambda r: r["amount"] or 0,
           "check": lambda r: r["week"] or date.min}[k]
    empty = {"driver": lambda r: not r["driver"], "broker": lambda r: not r["broker_name"],
             "check": lambda r: not r["week"]}.get(k, lambda r: False)
    have = [r for r in rows if not empty(r)]
    have.sort(key=val, reverse=desc)
    return have + [r for r in rows if empty(r)]


def fact_reorder(tab: str, was: list[int], now: list[int]) -> int:
    """The office dragged rows: `was` = the rows on the screen before, `now` = after (the same ids). Only those rows
    change places among themselves - rows hidden by a filter keep theirs."""
    if tab not in FACT_TABS or sorted(was) != sorted(now) or len(set(now)) != len(now):
        return 0
    pos = _fact_pos(tab)
    full = sorted(pos, key=pos.get) + [i for i in was if i not in pos]
    slots = [k for k, i in enumerate(full) if i in set(was)]
    for k, i in zip(slots, now):
        full[k] = i
    with db.conn() as c:
        live = {r["id"] for r in c.execute("SELECT id FROM loads WHERE id = ANY(%s)", (full,)).fetchall()}
        full = [i for i in full if i in live]
        c.execute("DELETE FROM fact_order WHERE tab = %s", (tab,))
        with c.cursor() as cur:
            cur.executemany("INSERT INTO fact_order (tab, load_id, pos) VALUES (%s, %s, %s)",
                            [(tab, i, k + 1) for k, i in enumerate(full)])
    return len(now)


def open_count() -> int:
    """The count next to Factoring in the menu: ready to upload."""
    return len(fact_ready())


def set_factored(load_ids: list[int], on: bool) -> int:
    with db.conn() as c:
        cur = c.execute(f"UPDATE loads SET factored_at = {'COALESCE(factored_at, now())' if on else 'NULL'} WHERE id = ANY(%s)",
                        (load_ids,))
        return cur.rowcount


def paid_weeks_of(load_ids: list[int]) -> list[str]:
    """Loads that sit on a check already marked paid (they can't move until it's undone)."""
    if not load_ids:
        return []
    out = []
    for r in _candidates("l.id = ANY(%(ids)s)", {"ids": list(load_ids)}):
        if r["driver_id"] and r["week"] and r["week"] in _paid_weeks(r["driver_id"]):
            out.append(r["bill_number"] or f"#{r['id']}")
    return out


def move(load_ids: list[int], to_week: date | None, note: str | None = None) -> tuple[int, list[str]]:
    """to_week None = back to its own week (pickup week, or later if the BOL came late). -> (moved, refused bill #s)."""
    stuck = paid_weeks_of(load_ids)
    if stuck:
        return 0, stuck
    with db.conn() as c:
        if to_week is None:
            cur = c.execute("UPDATE loads SET pay_week = NULL, pay_note = NULL WHERE id = ANY(%s)", (load_ids,))
        else:
            cur = c.execute("UPDATE loads SET pay_week = %s, pay_note = %s WHERE id = ANY(%s)",
                            (week_start(to_week), (note or "").strip()[:200] or None, load_ids))
        n = cur.rowcount
    if to_week is not None:
        stuck = paid_weeks_of(load_ids)      # moved onto a paid week: undo
        if stuck:
            with db.conn() as c:
                c.execute("UPDATE loads SET pay_week = NULL, pay_note = NULL WHERE id = ANY(%s)", (load_ids,))
            return 0, stuck
    return n, []


# --------------------------------------------------------------------------- v5.3.4 settlements: off the checks, order

def set_off(load_ids: list[int], how: str, day: date | None = None, method: str | None = None, note: str | None = None,
            by: int | None = None) -> tuple[int, list[str]]:
    """Keeps loads off every check: how = 'outside' (paid outside the app: day, method, note) or 'remove' (removed from
    settlements). A load on a paid check can't (-> its bill #s, nothing changed)."""
    stuck = paid_weeks_of(load_ids)
    if stuck:
        return 0, stuck
    with db.conn() as c:
        if how == "outside":
            n = c.execute("""UPDATE loads SET paid_outside_on = %s, paid_outside_how = %s, paid_outside_note = %s,
                                    paid_outside_by = %s, pay_skip_at = NULL, pay_skip_by = NULL, pay_week = NULL
                              WHERE id = ANY(%s)""",
                          (day or today(), (method or "").strip()[:40] or None, (note or "").strip()[:200] or None, by,
                           list(load_ids))).rowcount
        else:
            n = c.execute("""UPDATE loads SET pay_skip_at = now(), pay_skip_by = %s, pay_week = NULL,
                                    paid_outside_on = NULL, paid_outside_how = NULL, paid_outside_note = NULL, paid_outside_by = NULL
                              WHERE id = ANY(%s)""", (by, list(load_ids))).rowcount
    return n, []


def put_back(load_ids: list[int]) -> int:
    """Undo 'paid outside the app' / 'removed from settlements': the load goes back to its own check."""
    with db.conn() as c:
        return c.execute("""UPDATE loads SET pay_skip_at = NULL, pay_skip_by = NULL, paid_outside_on = NULL,
                                   paid_outside_how = NULL, paid_outside_note = NULL, paid_outside_by = NULL
                             WHERE id = ANY(%s) AND (pay_skip_at IS NOT NULL OR paid_outside_on IS NOT NULL)""",
                         (list(load_ids),)).rowcount


def off_loads(ws: date, driver_id: int) -> list[dict]:
    """His loads kept off the checks, picked up around this week (the same weeks as "Not on this check") - shown under
    the check with Put back."""
    where = f"l.driver_id = %(d)s AND {PU} >= %(a)s AND {PU} < %(b)s AND NOT ({ON_PAY})"
    return _candidates(where, {"d": driver_id, "a": ws - timedelta(days=7 * LOOKBACK_WEEKS), "b": ws + timedelta(days=35)})


REV_SORTS = {"load": "Load #", "pickup": "Pick-up", "delivery": "Drop", "amount": "Amount", "driver": "Driver pay",
             "mine": "My order"}
REV_DESC = {"amount", "driver"}


def rev_sort_parse(sort: str | None) -> tuple[str, bool]:
    """'amount' / 'amount:asc' -> ('amount', descending?). Unknown -> Pick-up, earliest first."""
    k, _, d = (sort or "").partition(":")
    if k not in REV_SORTS:
        return "pickup", False
    if k == "mine":
        return "mine", False
    return k, (d == "desc") if d in ("asc", "desc") else (k in REV_DESC)


def rev_sort_get(driver_id: int, ws: date) -> str:
    s = get_settlement(driver_id, ws)
    k, desc = rev_sort_parse(s["rev_sort"] if s else None)
    return k if k == "mine" or desc == (k in REV_DESC) else f"{k}:{'desc' if desc else 'asc'}"


def rev_sort_set(driver_id: int, ws: date, sort: str) -> bool:
    if (sort or "").partition(":")[0] not in REV_SORTS or is_paid(driver_id, ws):
        return False
    get_settlement(driver_id, ws, create=True)
    with db.conn() as c:
        c.execute("UPDATE settlements SET rev_sort = %s WHERE driver_id = %s AND week_start = %s", (sort, driver_id, ws))
    return True


def rev_sort_click(driver_id: int, ws: date, col: str) -> str:
    """A column name was clicked: the same column -> the other way; another one -> its usual way."""
    k, desc = rev_sort_parse(rev_sort_get(driver_id, ws))
    if col not in REV_SORTS:
        return rev_sort_get(driver_id, ws)
    new = "mine" if col == "mine" else (f"{col}:{'asc' if desc else 'desc'}" if col == k else col)
    rev_sort_set(driver_id, ws, new)
    return rev_sort_get(driver_id, ws)


def _rev_pos(driver_id: int, ws: date) -> dict[str, int]:
    with db.conn() as c:
        return {r["item"]: r["pos"] for r in c.execute(
            "SELECT item, pos FROM check_order WHERE driver_id = %s AND week_start = %s", (driver_id, ws)).fetchall()}


def rev_reorder(driver_id: int, ws: date, items: list[str]) -> bool:
    """Dragged on the screen: `items` = every load of the check in the new order ('l12', 'm5'). -> My order."""
    import re as _re
    if is_paid(driver_id, ws) or not items or len(set(items)) != len(items) or \
            not all(_re.fullmatch(r"[lmx]\d+", i or "") for i in items):
        return False
    rev_sort_set(driver_id, ws, "mine")
    with db.conn() as c:
        c.execute("DELETE FROM check_order WHERE driver_id = %s AND week_start = %s", (driver_id, ws))
        with c.cursor() as cur:
            cur.executemany("INSERT INTO check_order (driver_id, week_start, item, pos) VALUES (%s, %s, %s, %s)",
                            [(driver_id, ws, i, k + 1) for k, i in enumerate(items)])
    return True


def rev_key(r: dict) -> str | None:
    """The key of a load's line on a check: 'l<load id>' or 'm<line id>' (a load not in the app)."""
    if r.get("load_id"):
        return f"l{r['load_id']}"
    if r.get("manual") and r.get("line_id"):
        return f"m{r['line_id']}"
    if r.get("late") and r.get("extra_id"):
        return f"x{r['extra_id']}"
    return None


def order_rev(rev: list[dict], sort: str, pos: dict[str, int] | None = None) -> list[dict]:
    """The check's lines in the chosen order. A load keeps its extras (layover…) right under it; bonus lines stay last."""
    import re as _re
    blocks, tail = [], []
    for r in rev:
        if rev_key(r):
            blocks.append([r])
        elif r.get("extra_of") and blocks:
            blocks[-1].append(r)
        else:
            tail.append(r)
    k, desc = rev_sort_parse(sort)
    if k == "mine":
        big = 1 << 30
        p = pos or {}
        blocks.sort(key=lambda b: p.get(rev_key(b[0]), big))          # not dragged yet (new) -> at the end
        return [r for b in blocks for r in b] + tail

    def natural(v):
        return [int(t) if t.isdigit() else t for t in _re.split(r"(\d+)", (v or "").lower())]
    val = {"load": lambda r: natural(r.get("bill")), "pickup": lambda r: r.get("pickup"), "delivery": lambda r: r.get("delivery"),
           "amount": lambda r: r.get("amount") or 0, "driver": lambda r: r.get("driver") or 0}[k]
    have = [b for b in blocks if val(b[0]) is not None]
    have.sort(key=lambda b: val(b[0]), reverse=desc)
    return [r for b in have + [b for b in blocks if val(b[0]) is None] for r in b] + tail


def _ordered(calc: dict, driver_id: int, ws: date) -> dict:
    sort = rev_sort_get(driver_id, ws)
    calc["rev"] = order_rev(calc["rev"], sort, _rev_pos(driver_id, ws) if sort == "mine" else None)
    calc["rev_sort"] = sort
    return calc


def bol_zip(load_ids: list[int]) -> tuple[bytes, list[str]]:
    """RC + accepted BOLs of the loads in one zip (for the factoring website). -> (zip, problems)."""
    import zipfile
    from . import drive
    buf, problems = io.BytesIO(), []
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z, db.conn() as c:
        for lid in load_ids:
            ld = c.execute("SELECT bill_number FROM loads WHERE id = %s", (lid,)).fetchone()
            if not ld:
                continue
            bill = ld["bill_number"] or f"load-{lid}"
            folder = bill.replace("/", "-")
            rc = c.execute(f"""SELECT drive_file_id, name FROM files f WHERE f.load_id = %s AND f.status = 'done'
                                 AND NOT {loadstore.SUPERSEDED} ORDER BY f.uploaded_at DESC NULLS LAST LIMIT 1""",
                           (lid,)).fetchone()
            mine = None
            if not rc:                                      # v5.3.22: a rate con kept in the app / our own RC + invoice
                from . import newload, owndocs
                mine = newload.ratecon(lid)
                if owndocs.is_own(lid):
                    try:
                        inv, inv_name = owndocs.invoice(lid)
                        z.writestr(f"{folder}/{inv_name}", inv)
                    except Exception as e:  # noqa: BLE001
                        problems.append(f"{bill}: invoice not made ({e.__class__.__name__})")
            if rc:
                try:
                    z.writestr(f"{folder}/{rc['name']}", drive.download(rc["drive_file_id"]))
                except Exception as e:  # noqa: BLE001
                    problems.append(f"{bill}: rate con not downloaded ({e.__class__.__name__})")
            elif mine:
                z.writestr(f"{folder}/{mine[1]}", mine[0])
            else:
                problems.append(f"{bill}: no rate con PDF")
            bl = c.execute(f"SELECT {bols._COLS} FROM {bols._FROM} WHERE b.load_id = %s AND b.status = 'accepted' ORDER BY s.seq, b.id",
                           (lid,)).fetchall()
            if not bl:
                problems.append(f"{bill}: no accepted BOL")
            for b in bl:
                if b["source"] == "manual":
                    problems.append(f"{bill}: BOL marked received without a file ({b['note'] or 'no note'})")
                    continue
                p = bols.pdf_path(b["id"])
                if p.exists():
                    z.writestr(f"{folder}/{bols.file_name(b)}", p.read_bytes())
                elif bols.drive_url(b):                 # v4.6.14: it's in Drive only - taken from there for the zip
                    try:
                        data = drive.download(b["drive_file_id"])
                        name = bols.file_name(b)
                        if data[:5] != b"%PDF-":
                            name = name.rsplit(".", 1)[0] + ".jpg"
                        z.writestr(f"{folder}/{name}", data)
                    except Exception as e:  # noqa: BLE001
                        problems.append(f"{bill}: BOL not downloaded from Drive ({e.__class__.__name__})")
        if problems:
            z.writestr("_READ ME - missing.txt", "\n".join(problems) + "\n")
    return buf.getvalue(), problems


# --------------------------------------------------------------------------- settlements

def get_settlement(driver_id: int, ws: date, create: bool = False) -> dict | None:
    with db.conn() as c:
        s = c.execute("SELECT * FROM settlements WHERE driver_id = %s AND week_start = %s", (driver_id, ws)).fetchone()
        if not s and create:
            s = c.execute("""INSERT INTO settlements (driver_id, week_start, made_on) VALUES (%s, %s, %s)
                             ON CONFLICT (driver_id, week_start) DO UPDATE SET note = settlements.note RETURNING *""",
                          (driver_id, ws, today())).fetchone()
    return s


def lines(settlement_id: int | None) -> list[dict]:
    if not settlement_id:
        return []
    with db.conn() as c:
        return c.execute("""SELECT * FROM settlement_lines WHERE settlement_id = %s
                             ORDER BY kind, day NULLS LAST, id""", (settlement_id,)).fetchall()


def _driver(driver_id: int) -> dict | None:
    with db.conn() as c:
        return c.execute("SELECT * FROM drivers WHERE id = %s", (driver_id,)).fetchone()


def _unit(driver_id: int, day: date) -> str | None:
    with db.conn() as c:
        r = c.execute("""SELECT t.unit_number FROM truck_assignments a JOIN trucks t ON t.id = a.truck_id
                          WHERE a.driver_id = %s AND a.start_date <= %s AND (a.end_date IS NULL OR a.end_date >= %s)
                          ORDER BY a.start_date DESC LIMIT 1""", (driver_id, day, day)).fetchone()
    return r["unit_number"] if r else None


def _xpay(x: dict, dp: Decimal) -> tuple[Decimal, Decimal, Decimal]:
    """An extra's (amount, %, dispatch) - the driver gets all of it unless 'take dispatch %' or a typed amount (v5.3.19)."""
    xa = c2(x["amount"])
    if x.get("driver_amt") is not None:
        drv = c2(x["driver_amt"])
        return xa, (c2((xa - drv) * 100 / xa) if xa else Decimal(0)), xa - drv
    xp = dp if x["take_pct"] else Decimal(0)
    return xa, xp, c2(xa * xp / 100)


def compute(driver: dict, loads: list[dict], lns: list[dict], escrow, late: list[dict] | None = None) -> dict:
    """All the numbers of one settlement (Decimals, rounded to cents per line like the sheet shows).
    `late` (v5.3.19) = extras added after their load was paid, on this check by themselves."""
    dp, tp = D(driver.get("dispatch_pct")), D(driver.get("trailer_pct"))
    rev = []
    xs = extras_of([l["id"] for l in loads])
    for l in loads:
        amt = c2(l["amount"])
        pct = D(l["pay_pct"]) if l.get("pay_pct") is not None else dp            # v4.6.13: Edit numbers
        tpct = D(l["pay_tpct"]) if l.get("pay_tpct") is not None else tp
        fee = c2(amt * pct / 100)
        tfee = c2(amt * tpct / 100)
        drv = c2(l["pay_driver"]) if l.get("pay_driver") is not None else amt - fee - tfee
        edited = any(l.get(k) is not None for k in ("pay_amount", "pay_pct", "pay_tpct", "pay_driver"))
        bill = l["bill_number"] or f"#{l['id']}"
        rev.append({"load_id": l["id"], "bill": bill, "broker": l.get("broker_name") or "",
                    "pickup": l.get("pu_day") or l.get("pickup_date"), "delivery": l.get("deliv"), "amount": amt, "pct": pct, "fee": fee,
                    "tpct": tpct, "tfee": tfee, "driver": drv, "up_front": l.get("up_front"),
                    "moved": l.get("moved"), "pay_note": l.get("pay_note"), "line_id": None,
                    "bol_at": l.get("bol_at"), "bol_legacy": l.get("bol_legacy"), "why": l.get("why"), "why_kind": l.get("why_kind"),
                    "tag": l.get("tag") or "", "edited": edited, "edit_note": l.get("pay_edit_note"),
                    "rc_amount": c2(l.get("total_usd") or 0), "pay_driver_set": l.get("pay_driver") is not None,
                    "pay_pct_set": l.get("pay_pct") is not None, "pay_tpct_set": l.get("pay_tpct") is not None,
                    "pay_amount_set": l.get("pay_amount") is not None, "extra_of": None})
        for x in xs.get(l["id"], []):           # layover, detention... right under its load, usually 100% to the driver
            xa, xp, xf = _xpay(x, dp)
            rev.append({"load_id": None, "extra_of": l["id"], "extra_id": x["id"], "bill": f"{bill} {x['kind']}",
                        "kind": x["kind"], "broker": "", "pickup": x["day"], "delivery": None, "note": x["note"] or "",
                        "amount": xa, "pct": xp, "fee": xf, "tpct": Decimal(0), "tfee": Decimal(0), "driver": xa - xf,
                        "take_pct": x["take_pct"], "driver_amt": x.get("driver_amt"), "line_id": None})
    for x in late or []:                        # v5.3.19: detention… that came after its load's check was paid
        xa, xp, xf = _xpay(x, dp)
        bill = x["bill_number"] or f"#{x['load_id']}"
        rev.append({"load_id": None, "extra_of": None, "late": True, "extra_id": x["id"], "of_load": x["load_id"],
                    "bill": bill, "kind": x["kind"], "broker": x.get("broker_name") or "", "pickup": x.get("pickup_date"),
                    "delivery": None, "note": x["note"] or "", "amount": xa, "pct": xp, "fee": xf, "tpct": Decimal(0),
                    "tfee": Decimal(0), "driver": xa - xf, "take_pct": x["take_pct"], "driver_amt": x.get("driver_amt"),
                    "line_id": None})
    for x in lns:
        if x["kind"] != "revenue":
            continue
        amt = c2(x["amount"])
        pct = D(x["pct"]) if x["pct"] is not None else dp
        fee = c2(amt * pct / 100)
        if x.get("manual_load"):            # v4.8.1: a load that isn't in the app - on this check only
            drv = c2(x["driver_amt"]) if x.get("driver_amt") is not None else amt - fee
            rev.append({"load_id": None, "bill": x["label"] or "Load", "broker": x.get("broker") or "", "pickup": x["day"],
                        "delivery": x.get("day2"), "amount": amt, "pct": pct, "fee": fee, "tpct": Decimal(0), "tfee": Decimal(0),
                        "driver": drv, "line_id": x["id"], "extra_of": None, "note": x.get("reason") or "", "manual": True,
                        "pu_place": x.get("pu_place") or "", "dr_place": x.get("dr_place") or "",
                        "driver_set": x.get("driver_amt") is not None, "pct_set": x["pct"] is not None, "tag": "not in the app"})
            continue
        rev.append({"load_id": None, "bill": x["label"] or "Extra", "broker": x["reason"] or "", "pickup": x["day"],
                    "delivery": None, "amount": amt, "pct": pct, "fee": fee, "tpct": Decimal(0), "tfee": Decimal(0),
                    "driver": amt - fee, "line_id": x["id"], "extra_of": None, "note": x.get("note")})
    fuel = [x for x in lns if x["kind"] == "fuel"]
    ded = [x for x in lns if x["kind"] == "deduction"]
    esc = [x for x in lns if x["kind"] == "escrow"]          # v4.8.1: 'in' = put into escrow (− check), 'out' = taken out (+ check)
    t = {
        "gross": sum((r["amount"] for r in rev), Decimal(0)),
        "dispatch": sum((r["fee"] for r in rev), Decimal(0)),
        "trailer": sum((r["tfee"] for r in rev), Decimal(0)),
        "fuel": sum((c2(x["amount"]) for x in fuel), Decimal(0)),
        "def": sum((c2(x["def_amt"]) for x in fuel), Decimal(0)),
        "cash_adv": sum((c2(x["cash_adv"]) for x in fuel), Decimal(0)),
        "dead_head": sum((c2(x["dead_head"]) for x in fuel), Decimal(0)),
        "deductions": sum((c2(x["amount"]) for x in ded), Decimal(0)),
        "fees": sum((c2(x.get("fee") or 0) for x in fuel), Decimal(0)),
    }
    t["driver_rev"] = sum((r["driver"] for r in rev), Decimal(0))      # v4.6.13: a typed driver pay counts as typed
    t["fuel_def"] = t["fuel"] + t["def"] + t["fees"]          # v4.8.1: the report's fees come off with the fuel
    t["after_deductions"] = t["driver_rev"] - t["fuel_def"] - t["deductions"]
    t["before_escrow"] = t["after_deductions"] + t["dead_head"] - t["cash_adv"]
    t["escrow_week"] = c2(escrow if escrow is not None else driver.get("escrow_week") or 0)
    t["escrow_in"] = sum((c2(x["amount"]) for x in esc if (x["label"] or "in") == "in"), Decimal(0))
    t["escrow_out"] = sum((c2(x["amount"]) for x in esc if x["label"] == "out"), Decimal(0))
    t["escrow"] = t["escrow_week"] + t["escrow_in"] - t["escrow_out"]     # what the check puts into escrow (− = paid out)
    t["check"] = t["before_escrow"] - t["escrow"]
    return {"rev": rev, "fuel": fuel, "ded": ded, "esc": esc, "t": t, "dispatch_pct": dp, "trailer_pct": tp}


def _jsonable(v):
    if isinstance(v, Decimal):
        return str(v)
    if isinstance(v, (date, datetime)):
        return v.isoformat()
    if isinstance(v, dict):
        return {k: _jsonable(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_jsonable(x) for x in v]
    return v


def _from_json(snap: dict) -> dict:
    def dec(d, keys):
        return {k: (Decimal(v) if k in keys and v is not None else v) for k, v in d.items()}
    money = {"amount", "pct", "fee", "tpct", "tfee", "driver", "def_amt", "cash_adv", "dead_head", "rc_amount", "driver_amt"}
    out = dict(snap)
    out["rev"] = [dec(r, money) for r in snap.get("rev", [])]
    for r in out["rev"]:
        r.setdefault("driver_amt", None)                    # checks paid before 5.3.19
        for k in ("pickup", "delivery"):
            if isinstance(r.get(k), str):
                r[k] = date.fromisoformat(r[k][:10])
        if isinstance(r.get("bol_at"), str):
            r["bol_at"] = datetime.fromisoformat(r["bol_at"])
    out["fuel"] = [dec(x, money) for x in snap.get("fuel", [])]
    out["ded"] = [dec(x, money) for x in snap.get("ded", [])]
    out["esc"] = [dec(x, money) for x in snap.get("esc", [])]
    for x in out["fuel"] + out["ded"] + out["esc"]:
        if isinstance(x.get("day"), str):
            x["day"] = date.fromisoformat(x["day"][:10])
    out["t"] = {k: Decimal(v) for k, v in snap.get("t", {}).items()}
    for k in ("fees", "escrow_in", "escrow_out"):          # checks paid before 4.8.1
        out["t"].setdefault(k, Decimal(0))
    out["t"].setdefault("escrow_week", out["t"].get("escrow", Decimal(0)))
    for k in ("dispatch_pct", "trailer_pct"):
        out[k] = Decimal(snap.get(k) or 0)
    return out


def sheet(driver_id: int, ws: date) -> dict:
    """Everything the settlement page shows. A paid week shows what was paid, not today's numbers."""
    d = _driver(driver_id)
    s = get_settlement(driver_id, ws)
    if s and s["paid_at"] and s["paid_totals"]:
        calc = _from_json(s["paid_totals"])
        live = False
    else:
        calc = _ordered(compute(d, week_loads(ws, driver_id), lines(s["id"] if s else None), s["escrow"] if s else None,
                                late_extras(ws, driver_id)), driver_id, ws)
        live = True
    # v5.2.7: escrow YTD on the sheet = total saved as of this check (frozen when the check is marked paid)
    if not live and calc.get("esc_total") is not None:
        calc["esc_total"] = Decimal(calc["esc_total"])
    else:
        calc["esc_total"] = escrow_total_at(driver_id, ws, calc["t"].get("escrow", 0))
    wait = waiting_loads(ws, driver_id) if live else []
    info = week_info(ws)
    name = (d["name"] or "").upper() + (f" / {d['short_code'].strip()}" if (d.get("short_code") or "").strip() else "")
    return {"driver": d, "s": s, "live": live, "week": info, "unit": _unit(driver_id, ws + timedelta(days=6)),
            "lines": lines(s["id"]) if s else [], **calc, "ytd": ytd(driver_id, ws),
            "waiting": wait, "add_rows": add_candidates(ws, driver_id) if live else [],
            "earlier": paid_earlier(ws, driver_id) if live else [],
            "off": off_loads(ws, driver_id) if live else [],
            "before_deadline": datetime.now(TZ) < info["deadline"],
            # v4.6.13: the printed sheet - Date (Monday) · Date (the day the settlement was made) · Pay Date (Wednesday)
            "name_line": name, "made_on": (s["made_on"] if s and s.get("made_on") else today()), "company": company(),
            "esc_sent": escrow_sent_on(driver_id, ws), "esc_have": escrow_book(driver_id)["after"] if live else Decimal(0)}


def mark_paid(driver_id: int, ws: date) -> dict:
    s = get_settlement(driver_id, ws, create=True)
    d = _driver(driver_id)
    calc = _ordered(compute(d, week_loads(ws, driver_id), lines(s["id"]), s["escrow"], late_extras(ws, driver_id)),
                    driver_id, ws)   # v5.3.4: its order
    calc["esc_total"] = escrow_total_at(driver_id, ws, calc["t"].get("escrow", 0))     # v5.2.7: frozen with the check
    with db.conn() as c:
        c.execute("UPDATE settlements SET paid_at = now(), paid_totals = %s, paid_by = %s WHERE id = %s",
                  (json.dumps(_jsonable(calc)), auth.current_id(), s["id"]))
    return calc["t"]


def unmark_paid(driver_id: int, ws: date, reopen: bool = True) -> None:
    """v5.3.1: undoing 'paid' on a check he already got = reopened (the next send is marked CORRECTED)."""
    with db.conn() as c:
        c.execute("""UPDATE settlements SET paid_at = NULL, paid_totals = NULL,
                            reopened_at = CASE WHEN %s AND sent_at IS NOT NULL THEN now() ELSE reopened_at END
                      WHERE driver_id = %s AND week_start = %s""", (reopen, driver_id, ws))


def is_paid(driver_id: int, ws: date) -> bool:
    s = get_settlement(driver_id, ws)
    return bool(s and s["paid_at"])


def add_line(driver_id: int, ws: date, kind: str, **f) -> int:
    s = get_settlement(driver_id, ws, create=True)
    if s["paid_at"]:
        raise ValueError("This week is marked paid - undo it first.")
    with db.conn() as c:
        return c.execute("""INSERT INTO settlement_lines (settlement_id, kind, day, label, reason, amount, pct,
                                                          def_amt, cash_adv, dead_head, fee, manual_load, broker, pu_place, dr_place,
                                                          day2, driver_amt)
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
                         (s["id"], kind, f.get("day"), f.get("label"), f.get("reason"), c2(f.get("amount")),
                          f.get("pct"), c2(f.get("def_amt")), c2(f.get("cash_adv")), c2(f.get("dead_head")), c2(f.get("fee")),
                          bool(f.get("manual_load")), f.get("broker"), f.get("pu_place"), f.get("dr_place"), f.get("day2"),
                          c2(f["driver_amt"]) if f.get("driver_amt") is not None else None)).fetchone()["id"]


def set_line_info(line_id: int, reason: str | None, day: date | None) -> None:
    """v4.8 ⋮ → Edit on a deduction / bonus: what's printed next to it and its date."""
    with db.conn() as c:
        if reason is not None:
            c.execute("UPDATE settlement_lines SET reason = %s WHERE id = %s", ((reason or "").strip()[:80] or None, line_id))
        if day is not None:
            c.execute("UPDATE settlement_lines SET day = %s WHERE id = %s", (day, line_id))


def delete_line(line_id: int) -> None:
    with db.conn() as c:
        row = c.execute("""SELECT s.paid_at FROM settlement_lines x JOIN settlements s ON s.id = x.settlement_id
                            WHERE x.id = %s""", (line_id,)).fetchone()
        if row and row["paid_at"]:
            raise ValueError("This week is marked paid - undo it first.")
        c.execute("DELETE FROM settlement_lines WHERE id = %s", (line_id,))


# --------------------------------------------------------------------------- v4.8.1: escrow in and out

def _escrow_on_week(day: date) -> date:
    """Money sent from escrow on `day` shows on the next check paid (the first pay Wednesday on or after it)."""
    ws = week_start(day) - timedelta(days=14)
    while receive_date(ws) < day:
        ws += timedelta(days=7)
    return ws


def escrow_send(driver_id: int, day: date, amount, how: str | None, note: str | None) -> int:
    a = c2(amount)
    if a <= 0:
        raise ValueError("Type the amount sent.")
    with db.conn() as c:
        return c.execute("""INSERT INTO escrow_moves (driver_id, day, amount, how, note, on_week) VALUES (%s, %s, %s, %s, %s, %s)
                            RETURNING id""", (driver_id, day, a, (how or "").strip()[:30] or None, (note or "").strip()[:200] or None,
                                              _escrow_on_week(day))).fetchone()["id"]


def escrow_send_delete(move_id: int) -> int | None:
    with db.conn() as c:
        r = c.execute("DELETE FROM escrow_moves WHERE id = %s RETURNING driver_id", (move_id,)).fetchone()
    return r["driver_id"] if r else None


def escrow_sent_on(driver_id: int, ws: date) -> list[dict]:
    with db.conn() as c:
        return c.execute("SELECT * FROM escrow_moves WHERE driver_id = %s AND on_week = %s ORDER BY day, id", (driver_id, ws)).fetchall()


def escrow_book(driver_id: int) -> dict:
    """The driver page: saved now and every move with its date (paid checks, checks not paid yet, money sent)."""
    d = _driver(driver_id)
    with db.conn() as c:
        sets = c.execute("""SELECT s.*, (SELECT count(*) FROM settlement_lines x WHERE x.settlement_id = s.id AND x.kind = 'escrow') AS n_esc
                              FROM settlements s WHERE s.driver_id = %s ORDER BY s.week_start DESC""", (driver_id,)).fetchall()
        sent = c.execute("SELECT * FROM escrow_moves WHERE driver_id = %s ORDER BY day DESC, id DESC", (driver_id,)).fetchall()
    rows, saved, pending = [], D(d.get("escrow_start") or 0), Decimal(0)
    for s in sets:
        wk = s["week_start"].isocalendar()[1]
        if s["paid_at"] and s["paid_totals"]:
            t = s["paid_totals"].get("t", {})
            net = D(t.get("escrow", 0))
            if not net and not D(t.get("escrow_out", 0)):
                continue
            wkly, xin, xout = D(t.get("escrow_week", t.get("escrow", 0))), D(t.get("escrow_in", 0)), D(t.get("escrow_out", 0))
            saved += net
            bits = [f"weekly ${wkly:,.2f}"] if wkly else []
            if xin:
                bits.append(f"extra ${xin:,.2f} he asked to save")
            if xout:
                bits.append(f"${xout:,.2f} paid out on the check")
            rows.append({"day": receive_date(s["week_start"]), "what": f"Week {wk} check", "sub": " · ".join(bits), "amount": net,
                         "state": "paid", "week": s["week_start"]})
        elif s["n_esc"]:
            with db.conn() as c:
                xs = c.execute("SELECT * FROM settlement_lines WHERE settlement_id = %s AND kind = 'escrow'", (s["id"],)).fetchall()
            for x in xs:
                a = c2(x["amount"]) * (1 if (x["label"] or "in") == "in" else -1)
                pending += a
                rows.append({"day": x["day"] or receive_date(s["week_start"]), "what": ("Save more" if a > 0 else "Pay out") + f" on the week {wk} check",
                             "sub": x["reason"] or "", "amount": a, "state": "open", "week": s["week_start"], "line_id": x["id"]})
    for m in sent:
        saved -= c2(m["amount"])
        rows.append({"day": m["day"], "what": "Sent to him" + (f" · {m['how']}" if m["how"] else ""),
                     "sub": " · ".join(v for v in (m["note"], f"shows on the week {m['on_week'].isocalendar()[1]} check" if m["on_week"] else "") if v),
                     "amount": -c2(m["amount"]), "state": "sent", "move_id": m["id"], "week": m["on_week"]})
    rows.sort(key=lambda r: (r["day"] or date.min), reverse=True)
    return {"start": D(d.get("escrow_start") or 0), "saved": saved, "pending": pending, "after": saved + pending,
            "weekly": D(d.get("escrow_week") or 0), "rows": rows}


def escrow_total_at(driver_id: int, ws: date, this_check) -> Decimal:
    """v5.2.7: the sheet's escrow YTD = everything he has saved, as of the week-`ws` check: "saved before the app"
    + escrow of the paid checks before this week + this check's escrow (`this_check`, net: weekly + put in - paid out)
    - money sent to him outside a check, shown on this check or an earlier one. Unpaid earlier checks don't count yet."""
    d = _driver(driver_id)
    with db.conn() as c:
        prev = c.execute("""SELECT COALESCE(sum((paid_totals->'t'->>'escrow')::numeric), 0) AS e FROM settlements
                             WHERE driver_id = %s AND paid_at IS NOT NULL AND paid_totals IS NOT NULL AND week_start < %s""",
                         (driver_id, ws)).fetchone()["e"]
        sent = c.execute("""SELECT COALESCE(sum(amount), 0) AS a FROM escrow_moves
                             WHERE driver_id = %s AND COALESCE(on_week, day) <= %s""", (driver_id, ws)).fetchone()["a"]
    return c2(D(d.get("escrow_start") or 0) + D(prev) + D(this_check or 0) - D(sent))


def escrow_line(driver_id: int, ws: date, direction: str, amount, note: str | None = None, day: date | None = None) -> int:
    """On a check: 'in' = put into escrow (− from the check), 'out' = take from escrow (+ on the check)."""
    a = c2(amount)
    if a <= 0:
        raise ValueError("Type the amount.")
    return add_line(driver_id, ws, "escrow", label="out" if direction == "out" else "in", amount=a,
                    reason=(note or "").strip()[:80] or None, day=day or today())


def set_escrow(driver_id: int, ws: date, amount) -> None:
    s = get_settlement(driver_id, ws, create=True)
    if s["paid_at"]:
        raise ValueError("This week is marked paid - undo it first.")
    with db.conn() as c:
        c.execute("UPDATE settlements SET escrow = %s WHERE id = %s", (None if amount in (None, "") else c2(amount), s["id"]))


# --------------------------------------------------------------------------- v4.6.13: ⋮ on a load of the check

def late_extras(ws: date, driver_id: int | None = None) -> list[dict]:
    """v5.3.19: extras paid on this week's check by themselves (added after their load's check was paid)."""
    from . import lateextra
    return lateextra.for_week(ws, driver_id)


def extras_of(load_ids: list[int]) -> dict:
    """Layover, detention... typed on loads -> {load_id: [rows]}."""
    if not load_ids:
        return {}
    with db.conn() as c:
        rows = c.execute("""SELECT * FROM load_extras WHERE load_id = ANY(%s) AND pay_week IS NULL
                            ORDER BY day NULLS LAST, id""", (list(load_ids),)).fetchall()    # v5.3.19: pay_week = its own check
    out: dict = {}
    for r in rows:
        out.setdefault(r["load_id"], []).append(r)
    return out


def _locked(load_id: int) -> None:
    if paid_weeks_of([load_id]):
        raise ValueError("That check is marked paid - undo it first.")


def _touch(load_id: int) -> None:
    """Something was typed on this load's check: the settlement exists from today (the 2nd date on the sheet)."""
    lw = load_week(load_id)
    if lw and lw["driver_id"] and lw["week"]:
        get_settlement(lw["driver_id"], lw["week"], create=True)


def set_pay(load_id: int, amount=None, pct=None, tpct=None, driver=None, note: str | None = None) -> None:
    """Edit numbers: what's paid for this load on its check. None = the usual (load total, driver's %, amount - fees).
    The rate con / load total stay as they are."""
    _locked(load_id)
    for v, lo, hi in ((pct, 0, 100), (tpct, 0, 100)):
        if v is not None and not (lo <= D(v) <= hi):
            raise ValueError("Percents are 0–100.")
    with db.conn() as c:
        c.execute("""UPDATE loads SET pay_amount = %s, pay_pct = %s, pay_tpct = %s, pay_driver = %s, pay_edit_note = %s
                      WHERE id = %s""",
                  (None if amount is None else c2(amount), pct, tpct, None if driver is None else c2(driver),
                   (note or "").strip()[:200] or None, load_id))
    _touch(load_id)


def add_extra(load_id: int, kind: str, amount, day: date | None = None, take_pct: bool = False, note: str | None = None) -> int:
    _locked(load_id)
    if D(amount) == 0:
        raise ValueError("Type the amount.")
    with db.conn() as c:
        i = c.execute("""INSERT INTO load_extras (load_id, kind, day, amount, take_pct, note) VALUES (%s, %s, %s, %s, %s, %s)
                         RETURNING id""", (load_id, (kind or "Layover").strip()[:40] or "Layover", day, c2(amount), bool(take_pct),
                                           (note or "").strip()[:200] or None)).fetchone()["id"]
    _touch(load_id)
    return i


def delete_extra(extra_id: int) -> int | None:
    from . import lateextra
    x = lateextra.get(extra_id)
    if not x:
        return None
    if x["pay_week"]:                 # v5.3.19: on its own check - that check decides
        if is_paid(x["driver_id"], x["pay_week"]):
            raise ValueError("That check is marked paid - undo it first.")
    else:
        _locked(x["load_id"])
    if x["factored_at"]:
        raise ValueError("It was sent to factoring - undo that on Factoring first.")
    with db.conn() as c:
        c.execute("DELETE FROM load_extras WHERE id = %s", (extra_id,))
    return x["load_id"]


COMPANY_KEYS = ("company_name", "company_address", "company_phone", "company_email",
                # v5.3.22: our own loads' RC / BOL / invoice
                "company_mc", "company_dot", "company_terms", "company_remit", "company_factor_remit", "company_factor_notice",
                "company_rc_terms", "company_bol_text")


def company() -> dict:
    """Settings → Company: printed at the top of every settlement."""
    with db.conn() as c:
        rows = c.execute("SELECT key, value FROM settings WHERE key = ANY(%s)", (list(COMPANY_KEYS),)).fetchall()
    got = {r["key"]: r["value"] for r in rows}
    return {k.split("_", 1)[1]: (got.get(k) or "").strip() for k in COMPANY_KEYS}


def week_drivers(ws: date) -> list[dict]:
    """Left list of the settlement page: every active driver + anyone with loads this week, with his check."""
    from . import dispatch
    all_loads = week_loads(ws)
    all_late = late_extras(ws)
    waiting = waiting_loads(ws) if datetime.now(TZ) < deadline(ws) else []
    with db.conn() as c:
        drivers = c.execute("""SELECT d.* FROM drivers d WHERE d.active OR d.id = ANY(%s) ORDER BY d.name""",
                            (list({l["driver_id"] for l in all_loads if l["driver_id"]} | {x["driver_id"] for x in all_late}),)).fetchall()
        sets = {r["driver_id"]: r for r in c.execute("SELECT * FROM settlements WHERE week_start = %s", (ws,)).fetchall()}
    out = []
    for d in drivers:
        s = sets.get(d["id"])
        mine = [l for l in all_loads if l["driver_id"] == d["id"]]
        if s and s["paid_at"] and s["paid_totals"]:
            t = {k: Decimal(v) for k, v in s["paid_totals"]["t"].items()}
            n = len(s["paid_totals"].get("rev", []))
        else:
            late = [x for x in all_late if x["driver_id"] == d["id"]]
            calc = compute(d, mine, lines(s["id"] if s else None), s["escrow"] if s else None, late)
            t, n = calc["t"], len(mine) + len(late)
        has_fuel = bool(s) and any(x["kind"] == "fuel" for x in lines(s["id"]))
        status = "paid" if (s and s["paid_at"]) else ("empty" if not mine and not (s and lines(s["id"])) and not n else
                                                     ("ready" if has_fuel else "nofuel"))
        n_wait = sum(1 for l in waiting if l["driver_id"] == d["id"] and l["natural_week"] == ws)
        out.append({"driver": d, "loads": n, "check": t["check"], "status": status, "waiting": 0 if status == "paid" else n_wait,
                    "gross": t.get("gross", Decimal(0)), "fuel": t.get("fuel", Decimal(0)) + t.get("def", Decimal(0)),
                    "sent": bool(s and s.get("sent_at")), "reach": bool(dispatch.default_via(d))})
    out.sort(key=lambda x: (x["status"] == "empty", x["driver"]["name"]))
    return out


def ytd(driver_id: int, ws: date) -> dict:
    """Paid checks this year up to this week (like the YTD sheet)."""
    year_start = date(ws.year, 1, 1)
    with db.conn() as c:
        rows = c.execute("""SELECT week_start, paid_totals FROM settlements
                             WHERE driver_id = %s AND paid_at IS NOT NULL AND week_start >= %s AND week_start <= %s
                             ORDER BY week_start""", (driver_id, year_start, ws)).fetchall()
    keys = ("gross", "dispatch", "trailer", "fuel", "def", "deductions", "dead_head", "cash_adv", "escrow", "check")
    tot = {k: Decimal(0) for k in keys}
    for r in rows:
        for k in keys:
            tot[k] += Decimal((r["paid_totals"] or {}).get("t", {}).get(k, "0"))
    with db.conn() as c:
        esc = c.execute("""SELECT COALESCE(sum((paid_totals->'t'->>'escrow')::numeric), 0) AS e FROM settlements
                            WHERE driver_id = %s AND paid_at IS NOT NULL AND week_start <= %s""", (driver_id, ws)).fetchone()["e"]
    return {**tot, "weeks": len(rows), "escrow_all": D(esc), "year": ws.year,
            "rows": [{"week": r["week_start"], "check": Decimal(r["paid_totals"]["t"]["check"]),
                      "gross": Decimal(r["paid_totals"]["t"]["gross"])} for r in rows]}


# --------------------------------------------------------------------------- Excel / PDF (v4.6.13: app/paysheet.py)

def excel(sh: dict) -> bytes:
    from . import paysheet
    return paysheet.excel(sh)


def pdf(sh: dict) -> bytes:
    from . import paysheet
    return paysheet.pdf(sh)


def factoring_excel(title: str, rows: list[dict]) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font
    wb = Workbook()
    sh = wb.active
    sh.title = title[:30]
    hdr = ["BOL in", "Load #", "Ref #", "Broker", "Driver", "Amount", "BOL", "Uploaded to factoring", "Driver's check", "Note"]
    sh.append(hdr)
    for c in sh[1]:
        c.font = Font(bold=True)
    for r in rows:
        sh.append([r["bol_at"].astimezone(TZ).replace(tzinfo=None) if r.get("bol_at") else None, r["bill_number"], r["customer_ref"],
                   r["broker_name"], r["driver"], float(r["amount"]),
                   "no BOL needed" if r["bol_skip"] else f"{r['bols_ok']} of {r['drops']}",
                   r["factored_at"].astimezone(TZ).replace(tzinfo=None) if r["factored_at"] else None,
                   r["week"], ("up front" if r["up_front"] else ("moved" if r["moved"] else "")) +
                   (f" - {r['pay_note']}" if r["pay_note"] else "")])
    for col, wd in zip("ABCDEFGHIJ", (18, 14, 14, 22, 24, 12, 12, 20, 12, 30)):
        sh.column_dimensions[col].width = wd
    for row in sh.iter_rows(min_row=2):
        row[0].number_format = row[7].number_format = "mm/dd/yyyy h:mm AM/PM"
        row[8].number_format = "mm/dd/yyyy"
        row[5].number_format = "#,##0.00"
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


# --------------------------------------------------------------------------- v4.9.0: Settlements → Totals for a period of weeks

def _paid_row(s: dict) -> dict:
    """One paid check, from what was saved when it was marked paid."""
    snap = s["paid_totals"] or {}
    t = {k: D(v) for k, v in (snap.get("t") or {}).items()}
    rev = snap.get("rev") or []
    fuel_def = t.get("fuel_def", t.get("fuel", Decimal(0)) + t.get("def", Decimal(0)) + t.get("fees", Decimal(0)))
    return {"week": s["week_start"], "paid_on": receive_date(s["week_start"]), "driver_id": s["driver_id"],
            "sent": bool(s.get("sent_at")), "paid_at": s["paid_at"],
            "loads": sum(1 for r in rev if r.get("load_id") or r.get("manual")),
            "load_ids": [r["load_id"] for r in rev if r.get("load_id")],
            "gross": t.get("gross", Decimal(0)), "dispatch": t.get("dispatch", Decimal(0)) + t.get("trailer", Decimal(0)),
            "fuel_def": fuel_def, "deductions": t.get("deductions", Decimal(0)), "dead_head": t.get("dead_head", Decimal(0)),
            "cash_adv": t.get("cash_adv", Decimal(0)), "escrow": t.get("escrow", Decimal(0)), "check": t.get("check", Decimal(0)),
            "ded": [(x.get("label") or "Miscellaneous", D(x.get("amount"))) for x in snap.get("ded") or []],
            "extras": sum((D(r.get("amount")) for r in rev if r.get("extra_of") or r.get("late")), Decimal(0)),
            "added": sum((D(r.get("amount")) for r in rev if r.get("line_id")), Decimal(0))}


TOTAL_KEYS = ("loads", "gross", "dispatch", "fuel_def", "deductions", "dead_head", "cash_adv", "escrow", "check")


def totals(driver_id: int | None, ws_from: date, ws_to: date) -> dict:
    """Paid checks only, week ws_from .. ws_to (Mondays). One driver: a line per week; all drivers: a line per driver."""
    if ws_to < ws_from:
        ws_from, ws_to = ws_to, ws_from
    with db.conn() as c:
        sets = c.execute("""SELECT s.*, d.name FROM settlements s JOIN drivers d ON d.id = s.driver_id
                             WHERE s.week_start >= %s AND s.week_start <= %s AND (%s::int IS NULL OR s.driver_id = %s)
                             ORDER BY s.week_start DESC, d.name""", (ws_from, ws_to, driver_id, driver_id)).fetchall()
    paid = [dict(_paid_row(s), name=s["name"]) for s in sets if s["paid_at"] and s["paid_totals"]]
    tot = {k: sum((r[k] for r in paid), Decimal(0)) for k in TOTAL_KEYS}
    tot["checks"] = len(paid)
    ded: dict = {}
    for r in paid:
        for lab, a in r["ded"]:
            ded[lab] = ded.get(lab, Decimal(0)) + a
    ded_rows = [(k, ded[k]) for k in DEDUCTIONS if ded.get(k)] + [(k, v) for k, v in ded.items() if k not in DEDUCTIONS and v]
    # not marked paid yet (named under the total, not counted)
    unpaid = []
    ws = ws_from
    while ws <= ws_to:
        for x in week_drivers(ws):
            if x["status"] not in ("paid", "empty") and (driver_id is None or x["driver"]["id"] == driver_id):
                unpaid.append({"week": ws, "driver": x["driver"]["name"], "driver_id": x["driver"]["id"], "check": x["check"]})
        ws += timedelta(days=7)
    with db.conn() as c:
        sent = c.execute("""SELECT COALESCE(sum(amount), 0) AS a FROM escrow_moves WHERE on_week >= %s AND on_week <= %s
                             AND (%s::int IS NULL OR driver_id = %s)""", (ws_from, ws_to, driver_id, driver_id)).fetchone()["a"]
        ids = [i for r in paid for i in r["load_ids"]]
        miles = c.execute("SELECT COALESCE(sum(route_miles), 0) AS m FROM loads WHERE id = ANY(%s)", (ids,)).fetchone()["m"] if ids else 0
    by_driver = []
    if driver_id is None:
        g: dict = {}
        for r in paid:
            x = g.setdefault(r["driver_id"], {"driver_id": r["driver_id"], "name": r["name"], "checks": 0, **{k: Decimal(0) for k in TOTAL_KEYS}})
            x["checks"] += 1
            for k in TOTAL_KEYS:
                x[k] += r[k]
        by_driver = sorted(g.values(), key=lambda x: x["name"])
    return {"rows": paid, "tot": tot, "ded": ded_rows, "ded_total": sum((v for _, v in ded_rows), Decimal(0)),
            "unpaid": unpaid, "escrow_sent": D(sent), "miles": D(miles),
            "extras": sum((r["extras"] for r in paid), Decimal(0)), "added": sum((r["added"] for r in paid), Decimal(0)),
            "by_driver": by_driver, "from": ws_from, "to": ws_to}


def totals_excel(tt: dict, title: str) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font
    wb = Workbook()
    ws = wb.active
    ws.title = "Totals"
    ws.append([title])
    ws["A1"].font = Font(bold=True, size=12)
    ws.append([f"Weeks {tt['from']:%m/%d/%Y} – {tt['to'] + timedelta(days=6):%m/%d/%Y} · paid checks only"])
    ws.append([])
    MON = '"$"#,##0.00'
    if tt["by_driver"]:
        head = ["Driver", "Checks", "Loads", "Gross", "Dispatch", "Fuel + DEF + fees", "Deductions", "Dead head", "Cash adv.", "Escrow", "Checks paid"]
        ws.append(head)
        for x in tt["by_driver"]:
            ws.append([x["name"], x["checks"], x["loads"]] + [float(x[k]) for k in TOTAL_KEYS[1:]])
        ws.append(["Total", tt["tot"]["checks"], tt["tot"]["loads"]] + [float(tt["tot"][k]) for k in TOTAL_KEYS[1:]])
        first_money = 4
    else:
        head = ["Week (Mon)", "Paid (Wed)", "Loads", "Gross", "Dispatch", "Fuel + DEF + fees", "Deductions", "Dead head", "Cash adv.", "Escrow", "Check"]
        ws.append(head)
        for r in sorted(tt["rows"], key=lambda r: r["week"]):
            ws.append([r["week"], r["paid_on"], r["loads"]] + [float(r[k]) for k in TOTAL_KEYS[1:]])
        ws.append(["Total", f"{tt['tot']['checks']} checks", tt["tot"]["loads"]] + [float(tt["tot"][k]) for k in TOTAL_KEYS[1:]])
        first_money = 4
        ws.append([])
        ws.append(["Deductions by type"])
        for k, v in tt["ded"]:
            ws.append([k, float(v)])
    for row in ws.iter_rows(min_row=4):
        for c in row:
            if c.column >= first_money and isinstance(c.value, float):
                c.number_format = MON
            if hasattr(c.value, "strftime"):
                c.number_format = "mm/dd/yyyy"
    for i, w in enumerate((18, 12, 8, 13, 12, 16, 12, 12, 12, 11, 13), 1):
        ws.column_dimensions["ABCDEFGHIJK"[i - 1]].width = w
    for c in ws[4]:
        c.font = Font(bold=True)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def last_deductions(driver_id: int) -> dict:
    """v4.9.2: the last amount of each deduction kind this driver had - the grey "last: $…" in the ＋ deduction list."""
    with db.conn() as c:
        rows = c.execute("""SELECT DISTINCT ON (l.label) l.label, l.amount FROM settlement_lines l JOIN settlements s ON s.id = l.settlement_id
                             WHERE s.driver_id = %s AND l.kind = 'deduction' AND l.amount IS NOT NULL
                             ORDER BY l.label, s.week_start DESC, l.id DESC""", (driver_id,)).fetchall()
    return {r["label"]: r["amount"] for r in rows}
