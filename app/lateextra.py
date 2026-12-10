"""
v5.3.19 (owner, 11/08): money added to a load after it was paid.

A broker sends a revised rate con with the same load # a week later (detention, layover…) - the load's check is already
paid and/or the load was already sent to factoring. The added amount then becomes its own line (`load_extras` with
`pay_week` and `factor`):
  - Settlements: on the driver's next open check (or under the load when its check isn't paid yet), the driver gets all
    of it unless changed (all / minus dispatch % / a typed amount);
  - Factoring: its own item to send (only when the load was already uploaded);
  - the load itself stays at the amount it was paid on (`loads.pay_amount`), so the money is never counted twice.
Also typed by hand from the load page (⋯ → ＋ Extra after paid…) for rate cons that came in before this existed.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal

from . import db

ADDED_LABELS = {"linehaul": "Rate increase", "fuel": "Fuel surcharge", "stop_off": "Stop-off", "lumper": "Lumper",
                "detention": "Detention", "layover": "Layover", "tonu": "TONU", "other": "Other"}
KINDS = ("Detention", "Layover", "TONU", "Lumper", "Stop-off", "Rate increase", "Other")


def _money():
    from . import money
    return money


def D(v) -> Decimal:
    return _money().D(v)


# --------------------------------------------------------------------------- where the load stands

def state(load_id: int) -> dict | None:
    """{driver_id, week, paid (its check is marked paid), factored, paid_amount (what its paid check paid for it)}."""
    m = _money()
    lw = m.load_week(load_id)
    if not lw:
        return None
    paid = bool(lw["driver_id"] and lw["week"] and lw["week"] in m._paid_weeks(lw["driver_id"]))
    out = {"driver_id": lw["driver_id"], "week": lw["week"], "paid": paid, "factored": lw["factored_at"] is not None,
           "factored_at": lw["factored_at"], "bill": lw["bill_number"] or f"#{load_id}", "total": D(lw["total_usd"] or 0),
           "pay_amount": lw["pay_amount"], "paid_amount": None}
    if paid:
        with db.conn() as c:
            s = c.execute("SELECT paid_totals FROM settlements WHERE driver_id = %s AND week_start = %s",
                          (lw["driver_id"], lw["week"])).fetchone()
        for r in ((s and s["paid_totals"]) or {}).get("rev", []):
            if r.get("load_id") == load_id:
                out["paid_amount"] = D(r.get("amount") or 0)
                break
    return out


def next_open_week(driver_id: int, after: date | None) -> date:
    """The driver's first check that isn't paid: from the check being made now (or the week after `after`)."""
    m = _money()
    w = m.default_week()
    if after and after + timedelta(days=7) > w:
        w = after + timedelta(days=7)
    paid = m._paid_weeks(driver_id)
    while w in paid:
        w += timedelta(days=7)
    return w


def added_parts(old: dict[str, Decimal], new: dict[str, Decimal], diff: Decimal) -> list[tuple[str, Decimal]]:
    """What a revised rate con added, by kind ("Detention" +150). When the charges don't explain the new total,
    one line for the whole difference (named after the biggest charge that went up)."""
    ups = [(k, D(new.get(k, 0)) - D(old.get(k, 0))) for k in new]
    ups = [(k, a) for k, a in ups if a > Decimal("0.004")]
    if ups and abs(sum((a for _, a in ups), Decimal(0)) - diff) <= Decimal("1"):
        return [(ADDED_LABELS.get(k, "Other"), _money().c2(a)) for k, a in sorted(ups, key=lambda x: -x[1])]
    k = max(ups, key=lambda x: x[1])[0] if ups else None
    return [(ADDED_LABELS.get(k, "Other") if k and k != "linehaul" else "Added on revised rate con", _money().c2(diff))]


# --------------------------------------------------------------------------- a revised rate con came in

def on_revised(load_id: int, old_rate, old_charges: dict, file_id: str | None, new_charges: dict) -> list[int]:
    """Called after a newer rate con changed a load's total. Paid or factored already -> the difference becomes its own
    line (once per rate con file). Lower than before -> flagged in Needs review. -> new extra ids."""
    st = state(load_id)
    if not st or not st["driver_id"] or not (st["paid"] or st["factored"]) or old_rate is None:
        return []
    m = _money()
    old, new = m.c2(old_rate), st["total"]
    base = st["paid_amount"] if st["paid_amount"] is not None else (m.c2(st["pay_amount"]) if st["pay_amount"] is not None else old)
    if new < base - Decimal("0.5"):
        with db.conn() as c:
            c.execute("UPDATE loads SET late_note = %s WHERE id = %s",
                      (f"Revised rate con lowers the total after it was {'paid' if st['paid'] else 'sent to factoring'}: "
                       f"${float(base):,.2f} → ${float(new):,.2f} - nothing was changed", load_id))
            from . import loadstore
            loadstore.refresh_reasons(c, load_id)
        return []
    with db.conn() as c:
        c.execute("UPDATE loads SET late_note = NULL WHERE id = %s AND late_note IS NOT NULL", (load_id,))
    have = sum((D(x["amount"]) for x in of_load(load_id)), Decimal(0))      # added already (an earlier revision / by hand)
    diff = new - base - have
    if diff <= Decimal("0.5"):
        return []
    with db.conn() as c:
        if file_id and c.execute("SELECT 1 FROM load_extras WHERE load_id = %s AND source = 'ratecon' AND file_id = %s",
                                 (load_id, file_id)).fetchone():
            return []
    parts = added_parts({k: D(v) for k, v in old_charges.items()}, {k: D(v) for k, v in new_charges.items()}, diff)
    return _add(load_id, st, parts, source="ratecon", file_id=file_id, note=f"revised rate con {m.today():%m/%d}",
                factor=st["factored"], base=base)


def _add(load_id: int, st: dict, parts: list[tuple[str, Decimal]], source: str, file_id: str | None, note: str | None,
         factor: bool, base: Decimal | None) -> list[int]:
    m = _money()
    week = next_open_week(st["driver_id"], st["week"]) if st["paid"] else None
    ids = []
    with db.conn() as c:
        for kind, amt in parts:
            ids.append(c.execute("""INSERT INTO load_extras (load_id, kind, day, amount, take_pct, note, pay_week, source, file_id, factor)
                                    VALUES (%s, %s, %s, %s, FALSE, %s, %s, %s, %s, %s) RETURNING id""",
                                 (load_id, kind[:40], m.today(), amt, (note or "")[:200] or None, week, source, file_id,
                                  bool(factor))).fetchone()["id"])
        # the load stays at what it was paid on - the added money is only on its own line (never counted twice)
        if base is not None and st["pay_amount"] is None and st["total"] > base:
            what = ", ".join(f"{k} {float(a):,.2f}" for k, a in parts)
            c.execute("""UPDATE loads SET pay_amount = %s,
                                pay_edit_note = left(concat_ws(' · ', pay_edit_note, %s::text), 200) WHERE id = %s""",
                      (base, f"{what} paid separately" + (f" on the {week:%m/%d} check" if week else ""), load_id))
    if week:
        m.get_settlement(st["driver_id"], week, create=True)
    return ids


def add_after_paid(load_id: int, kind: str, amount, note: str | None = None, factor: bool | None = None) -> list[int]:
    """⋯ → ＋ Extra after paid… on the load page (a load whose check is paid or that was sent to factoring)."""
    st = state(load_id)
    if not st or not st["driver_id"]:
        raise ValueError("This load has no driver.")
    if not (st["paid"] or st["factored"]):
        raise ValueError("This load isn't on a paid check or sent to factoring yet - add it under the load in Settlements.")
    amt = D(amount or 0)
    if amt <= 0:
        raise ValueError("Type the amount.")
    kind = (kind or "Detention").strip()[:40] or "Detention"
    base = None
    if st["paid_amount"] is not None and st["total"] - st["paid_amount"] >= amt - Decimal("0.5"):
        base = st["paid_amount"]        # the load's total already has it (the revised rate con came in) -> keep it out of the load
    return _add(load_id, st, [(kind, _money().c2(amt))], source="after_paid", file_id=None, note=note,
                factor=st["factored"] if factor is None else factor, base=base)


def suggest(load_id: int) -> dict | None:
    """For the load page: the total is higher than what its paid check paid -> the difference to suggest."""
    st = state(load_id)
    if not st or not (st["paid"] or st["factored"]):
        return None
    out = {"paid": st["paid"], "factored": st["factored"], "week": st["week"], "amount": None, "kind": "Detention",
           "to_week": next_open_week(st["driver_id"], st["week"]) if st["paid"] and st["driver_id"] else None}
    if st["paid_amount"] is not None and st["total"] - st["paid_amount"] > Decimal("0.5"):
        have = _money().c2(sum((D(x["amount"]) for x in of_load(load_id)), Decimal(0)))
        left = st["total"] - st["paid_amount"] - have
        if left > Decimal("0.5"):
            out["amount"] = left
    with db.conn() as c:
        k = c.execute("""SELECT kind FROM load_charges WHERE load_id = %s AND source = 'pdf' AND kind <> 'linehaul'
                         ORDER BY amount DESC LIMIT 1""", (load_id,)).fetchone()
    if k:
        out["kind"] = ADDED_LABELS.get(k["kind"], "Detention")
    return out


# --------------------------------------------------------------------------- lists

def of_load(load_id: int) -> list[dict]:
    """The load's extras added after paid (load page box)."""
    with db.conn() as c:
        return c.execute("""SELECT * FROM load_extras WHERE load_id = %s AND (pay_week IS NOT NULL OR factor OR source IS NOT NULL)
                            ORDER BY id""", (load_id,)).fetchall()


def for_week(ws: date, driver_id: int | None = None) -> list[dict]:
    """Extras paid on this week's check (pay_week) - with their load's #, pickup and driver."""
    q = """SELECT x.*, l.bill_number, l.driver_id, l.pickup_date, l.broker_name
             FROM load_extras x JOIN loads l ON l.id = x.load_id
            WHERE x.pay_week = %s"""
    args: list = [ws]
    if driver_id:
        q += " AND l.driver_id = %s"
        args.append(driver_id)
    with db.conn() as c:
        return c.execute(q + " ORDER BY x.id", args).fetchall()


def to_factor() -> list[dict]:
    """Factoring → Ready: extras of loads already uploaded, not sent yet."""
    with db.conn() as c:
        return c.execute("""SELECT x.*, l.bill_number, l.broker_name, l.customer_ref, l.driver_id, d.name AS driver
                              FROM load_extras x JOIN loads l ON l.id = x.load_id LEFT JOIN drivers d ON d.id = l.driver_id
                             WHERE x.factor AND x.factored_at IS NULL ORDER BY x.created_at, x.id""").fetchall()


def factored_in(ws: date) -> list[dict]:
    """Factoring → Uploaded: extras marked sent in this Mon-Sun week."""
    m = _money()
    a = datetime.combine(ws, datetime.min.time(), m.TZ)
    with db.conn() as c:
        return c.execute("""SELECT x.*, l.bill_number, l.broker_name, l.customer_ref, l.driver_id, d.name AS driver
                              FROM load_extras x JOIN loads l ON l.id = x.load_id LEFT JOIN drivers d ON d.id = l.driver_id
                             WHERE x.factor AND x.factored_at >= %s AND x.factored_at < %s ORDER BY x.factored_at DESC""",
                         (a, a + timedelta(days=7))).fetchall()


def set_factored(extra_id: int, on: bool) -> int | None:
    with db.conn() as c:
        r = c.execute("UPDATE load_extras SET factored_at = CASE WHEN %s THEN now() ELSE NULL END WHERE id = %s AND factor RETURNING load_id",
                      (on, extra_id)).fetchone()
    return r and r["load_id"]


def get(extra_id: int) -> dict | None:
    with db.conn() as c:
        return c.execute("""SELECT x.*, l.driver_id FROM load_extras x JOIN loads l ON l.id = x.load_id WHERE x.id = %s""",
                         (extra_id,)).fetchone()


def check_of(x: dict) -> tuple[int | None, date | None]:
    """(driver, week) of the check an extra is paid on."""
    if x["pay_week"]:
        return x["driver_id"], x["pay_week"]
    lw = _money().load_week(x["load_id"])
    return (lw["driver_id"], lw["week"]) if lw else (None, None)


def set_share(extra_id: int, mode: str, amount=None) -> int:
    """Settlements ⋮ → what the driver gets: 'all' / 'pct' (minus dispatch %) / 'typed' (amount). -> load id."""
    x = get(extra_id)
    if not x:
        raise ValueError("Not found.")
    d, w = check_of(x)
    if d and w and _money().is_paid(d, w):
        raise ValueError("That check is marked paid - undo it first.")
    if mode == "typed":
        a = D(amount or 0)
        if a < 0 or amount in (None, ""):
            raise ValueError("Type what the driver gets.")
        vals = (False, _money().c2(a))
    else:
        vals = (mode == "pct", None)
    with db.conn() as c:
        c.execute("UPDATE load_extras SET take_pct = %s, driver_amt = %s WHERE id = %s", (*vals, extra_id))
    return x["load_id"]


def move_week(extra_id: int, ws: date) -> int:
    """Settlements ⋮ → put it on another (unpaid) check."""
    x = get(extra_id)
    if not x or not x["pay_week"]:
        raise ValueError("Not found.")
    m = _money()
    if m.is_paid(x["driver_id"], x["pay_week"]) or m.is_paid(x["driver_id"], ws):
        raise ValueError("That check is marked paid - undo it first.")
    with db.conn() as c:
        c.execute("UPDATE load_extras SET pay_week = %s WHERE id = %s", (ws, extra_id))
    m.get_settlement(x["driver_id"], ws, create=True)
    return x["load_id"]
