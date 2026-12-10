"""v5.4.0 (owner, 11/24): brokers - their MC # (OTR needs it), DOT, address, phone, OTR's broker check, and every load
with them. A load belongs to a broker by name: broker_key(loads.broker_name) = brokers.name_key ("Sample Brokerage, LLC"
and "SAMPLE BROKERAGE" are one broker). The rate con reader fills empty MC / DOT / address / phone; typed values win."""
import re

from . import db

FILL = ("mc", "dot", "address", "phone")
OTR_WORDS = {"approved": "Approved", "call": "Call Office", "not": "Not Approved", "unknown": "Checked"}


def digits(s) -> str:
    return re.sub(r"\D", "", str(s or ""))


def clean_mc(s) -> str | None:
    d = digits(s)
    return d[:8] or None


def name_key(c, name: str | None) -> str | None:
    return c.execute("SELECT broker_key(%s) AS k", (name,)).fetchone()["k"]


def ensure(c, name: str | None, info: dict | None = None) -> dict | None:
    """The broker row for a name (made when new). info fills only what's still empty (the reader never overwrites)."""
    k = name_key(c, name)
    if not k:
        return None
    row = c.execute("""INSERT INTO brokers (name, name_key) VALUES (%s, %s)
                       ON CONFLICT (name_key) DO UPDATE SET name_key = EXCLUDED.name_key RETURNING *""",
                    (name.strip(), k)).fetchone()
    info = info or {}
    vals = {"mc": clean_mc(info.get("mc")), "dot": digits(info.get("dot"))[:9] or None,
            "address": (info.get("address") or "").strip()[:300] or None, "phone": (info.get("phone") or "").strip()[:40] or None}
    sets = {f: v for f, v in vals.items() if v and not row[f]}
    if sets:
        row = c.execute(f"""UPDATE brokers SET {", ".join(f"{f} = %({f})s" for f in sets)}, updated_at = now()
                            WHERE id = %(id)s RETURNING *""", {**sets, "id": row["id"]}).fetchone()
    return row


def get(c, broker_id: int) -> dict | None:
    return c.execute("SELECT * FROM brokers WHERE id = %s", (broker_id,)).fetchone()


def for_load(c, load_id: int) -> dict | None:
    l = c.execute("SELECT broker_name FROM loads WHERE id = %s", (load_id,)).fetchone()
    return ensure(c, l["broker_name"]) if l and l["broker_name"] else None


def save(c, broker_id: int, form: dict) -> None:
    c.execute("""UPDATE brokers SET mc = %s, dot = %s, address = %s, phone = %s, notes = %s,
                        otr_status = CASE WHEN mc IS DISTINCT FROM %s THEN NULL ELSE otr_status END,
                        otr_checked_at = CASE WHEN mc IS DISTINCT FROM %s THEN NULL ELSE otr_checked_at END,
                        otr_call_ok_at = CASE WHEN mc IS DISTINCT FROM %s THEN NULL ELSE otr_call_ok_at END,
                        updated_at = now() WHERE id = %s""",
              (clean_mc(form.get("mc")), digits(form.get("dot"))[:9] or None, (form.get("address") or "").strip()[:300] or None,
               (form.get("phone") or "").strip()[:40] or None, (form.get("notes") or "").strip()[:1000] or None,
               clean_mc(form.get("mc")), clean_mc(form.get("mc")), clean_mc(form.get("mc")), broker_id))
    _changed(c, broker_id)


def set_mc(c, broker_id: int, mc: str, legal_name: str | None = None, dot: str | None = None,
           address: str | None = None, phone: str | None = None) -> None:
    """MC found (FMCSA pick / typed in the Send to OTR box) - remembered for the broker's next loads."""
    c.execute("""UPDATE brokers SET mc = %s, legal_name = COALESCE(%s, legal_name), dot = COALESCE(%s, dot),
                        address = COALESCE(address, %s), phone = COALESCE(phone, %s),
                        otr_status = CASE WHEN mc IS DISTINCT FROM %s THEN NULL ELSE otr_status END,
                        otr_call_ok_at = CASE WHEN mc IS DISTINCT FROM %s THEN NULL ELSE otr_call_ok_at END,
                        updated_at = now() WHERE id = %s""",
              (clean_mc(mc), legal_name or None, digits(dot)[:9] or None, address or None, phone or None, clean_mc(mc),
               clean_mc(mc), broker_id))
    _changed(c, broker_id)


def set_otr(c, broker_id: int, res: dict) -> None:
    # v5.4.5: a changed answer clears "✓ Called OTR — OK" (in SET, otr_status is still the old value)
    c.execute("""UPDATE brokers SET otr_call_ok_at = CASE WHEN otr_status IS DISTINCT FROM %(s)s THEN NULL ELSE otr_call_ok_at END,
                        otr_call_ok_by = CASE WHEN otr_status IS DISTINCT FROM %(s)s THEN NULL ELSE otr_call_ok_by END,
                        otr_call_ok_note = CASE WHEN otr_status IS DISTINCT FROM %(s)s THEN NULL ELSE otr_call_ok_note END,
                        otr_status = %(s)s, otr_message = %(m)s, otr_checked_at = now(), updated_at = now()
                 WHERE id = %(id)s""", {"s": res.get("status"), "m": (res.get("message") or "")[:400], "id": broker_id})
    _changed(c, broker_id)


def _changed(c, broker_id: int) -> None:
    """v5.4.3: the OTR answer or the MC changed -> the "OTR: ..." Needs review reason of the broker's open loads."""
    from . import otrwatch
    otrwatch.refresh_broker(c, broker_id)


_STATS = """SELECT broker_key(l.broker_name) AS k, count(*) AS n, sum(l.total_usd) AS total,
                   min(l.pickup_date) AS first, max(l.pickup_date) AS last
              FROM loads_ext l WHERE broker_key(l.broker_name) IS NOT NULL AND l.status <> 'old'"""


def all_with_stats(c) -> list[dict]:
    stats = {r["k"]: r for r in c.execute(_STATS + " GROUP BY 1").fetchall()}
    rows = c.execute("SELECT * FROM brokers ORDER BY name").fetchall()
    out = []
    for b in rows:
        s = stats.get(b["name_key"]) or {}
        out.append({**b, "n": s.get("n") or 0, "total": s.get("total") or 0, "first": s.get("first"), "last": s.get("last")})
    out.sort(key=lambda b: (b["last"] is None, -(b["last"].toordinal() if b["last"] else 0), b["name"]))
    return out


def loads_of(c, b: dict, limit: int = 500) -> list[dict]:
    return c.execute("""SELECT l.id, l.bill_number, l.customer_ref, l.driver_id, l.driver, l.pickup_date, l.drop_date,
                               l.total_usd, l.status, l.factored_at, l.otr_invoice_id, l.broker_name,
                               (SELECT s.city || ', ' || s.state FROM stops s WHERE s.load_id = l.id AND s.kind = 'pickup'
                                 ORDER BY s.seq LIMIT 1) AS pu,
                               (SELECT s.city || ', ' || s.state FROM stops s WHERE s.load_id = l.id AND s.kind = 'drop'
                                 ORDER BY s.seq DESC LIMIT 1) AS dr
                          FROM loads_ext l WHERE broker_key(l.broker_name) = %s AND l.status <> 'old'
                         ORDER BY l.pickup_date DESC NULLS LAST, l.id DESC LIMIT %s""", (b["name_key"], limit)).fetchall()


def stats_of(c, b: dict) -> dict:
    r = c.execute(_STATS + " AND broker_key(l.broker_name) = %s GROUP BY 1", (b["name_key"],)).fetchone()
    return r or {"n": 0, "total": 0, "first": None, "last": None}
