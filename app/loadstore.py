"""
Writing loads: turning a Gemini result into a load + its stops, re-reading a PDF into the
same load, review flags, and route miles. Used by the collector and by the web app.
"""
import logging
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import psycopg
from psycopg.types.json import Jsonb

from . import apptimes, auth, checks, config, db, routing, timezones

log = logging.getLogger("loadstore")


# --------------------------------------------------------------------------- normalising a Gemini result

def normalize(r: dict) -> tuple[dict, list[dict], dict]:
    """
    -> (load fields, stops, extras)
    Accepts the current result shape (with a "stops" list) and the older one
    (pickup_* / drop_* fields), so earlier raw results still work.
    """
    stops = []
    for s in (r.get("stops") or []):
        if not isinstance(s, dict):
            continue
        kind = "drop" if str(s.get("kind", "")).lower().startswith(("drop", "deliver", "cons")) else "pickup"
        stop = {
            "kind": kind,
            "location_name": checks.clean_text(s.get("location_name")),
            "address": checks.clean_text(s.get("address")),
            "city": checks.clean_text(s.get("city")),
            "state": (checks.clean_text(s.get("state")) or "").upper()[:2] or None,
            "stop_date": checks.parse_date(s.get("date")),
            "date_text": checks.clean_text(s.get("date_text")),
            "time_text": checks.clean_text(s.get("time")),
            "tz_text": checks.clean_text(s.get("timezone")),
            "end_date_m": checks.clean_text(s.get("end_date")),        # v5.3.3: the reader's end of a window
            "end_time_m": checks.clean_text(s.get("end_time")),
            "appt_type": checks.clean_text(s.get("appt_type")),
        }
        # v5.3.3: the date printed on the rate con wins over the reader's own (code does the date math)
        stop["stop_date"] = apptimes.window(stop)["start_date"] or stop["stop_date"]
        if any(stop[k] for k in ("location_name", "address", "stop_date")):
            stops.append(stop)

    if not stops:  # older result format
        for kind, p in (("pickup", "pickup"), ("drop", "drop")):
            stop = {
                "kind": kind,
                "location_name": checks.clean_text(r.get(f"{p}_location")),
                "address": checks.clean_text(r.get(f"{p}_address")),
                "stop_date": checks.parse_date(r.get(f"{p}_date")),
                "date_text": checks.clean_text(r.get(f"{p}_date_text")),
            }
            if any(stop[k] for k in ("location_name", "address", "stop_date")):
                stops.append(stop)

    first_pu = next((s for s in stops if s["kind"] == "pickup"), stops[0] if stops else {})
    last_dr = next((s for s in reversed(stops) if s["kind"] == "drop"), stops[-1] if stops else {})

    fields = {
        "bill_number": checks.clean_bill(r.get("freight_bill_number")),
        "pickup_location": first_pu.get("location_name"),
        "pickup_address": first_pu.get("address"),
        "pickup_date": first_pu.get("stop_date"),
        "drop_location": last_dr.get("location_name"),
        "drop_address": last_dr.get("address"),
        "drop_date": last_dr.get("stop_date"),
        "weight_lbs": checks.to_number(r.get("weight_lbs")),
        "rate_usd": checks.to_number(r.get("total_rate_usd")),
    }
    # v4.2.1: the truck / trailer printed on the rate con are not used any more (often wrong or old);
    # a load's truck and trailer come only from the driver's assignments or the load page.
    extras = {
        "broker_name": checks.clean_text(r.get("broker_name")),
        "customer_ref": checks.clean_text(r.get("customer_reference_number")),
        "ratecon_truck": None,
        "ratecon_trailer": None,
    }
    return fields, stops, extras


CHARGE_KINDS = ("linehaul", "fuel", "stop_off", "lumper", "detention", "layover", "tonu", "other")
CHARGE_LABELS = {"linehaul": "Linehaul", "fuel": "Fuel surcharge", "stop_off": "Stop-off", "lumper": "Lumper",
                 "detention": "Detention", "layover": "Layover", "tonu": "TONU", "other": "Other"}


def normalize_charges(r: dict) -> list[dict]:
    """Money lines of one Gemini result (older results have none -> [])."""
    out = []
    for ch in (r.get("charges") or []):
        if not isinstance(ch, dict):
            continue
        amount = checks.to_number(ch.get("amount"))
        if amount is None:
            continue
        kind = str(ch.get("kind") or "other").lower()
        out.append({"kind": kind if kind in CHARGE_KINDS else "other",
                    "description": checks.clean_text(ch.get("description")), "amount": round(float(amount), 2)})
    return out


# --------------------------------------------------------------------------- saving

_FILL = ["pickup_location", "pickup_address", "drop_location", "drop_address", "weight_lbs", "rate_usd"]


def _upsert(c, driver_id: int, f: dict) -> tuple[int, bool]:
    """Insert, or merge into the existing load with the same identity. -> (id, merged)"""
    v = {"driver_id": driver_id, **f}
    if f.get("bill_number") and f.get("pickup_date"):
        # Same driver + bill # + pickup date = the same load, even when the drop date moved (a revised
        # rate con after a layover). Unassigned loads (NULL driver) are matched here too.
        # The lock makes two copies read at the same moment by two workers wait for each other.
        c.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",
                  (f"load|{driver_id}|{f['bill_number']}|{f['pickup_date']}",))
        same = c.execute("""SELECT id FROM loads WHERE driver_id IS NOT DISTINCT FROM %s AND bill_number = %s
                              AND pickup_date = %s
                            ORDER BY (drop_date IS NOT DISTINCT FROM %s) DESC, id LIMIT 1""",
                         (driver_id, f["bill_number"], f["pickup_date"], f["drop_date"])).fetchone()
        if same:
            return same["id"], True
    set_clause = ", ".join(
        f"{k} = CASE WHEN loads.edited THEN loads.{k} ELSE COALESCE(loads.{k}, EXCLUDED.{k}) END" for k in _FILL)
    row = c.execute(
        f"""INSERT INTO loads ({", ".join(v)}) VALUES ({", ".join("%(" + k + ")s" for k in v)})
            ON CONFLICT (driver_id, bill_number, pickup_date, drop_date)
            DO UPDATE SET {set_clause}, updated_at = now()
            RETURNING id, (xmax <> 0) AS merged""", v).fetchone()
    return row["id"], row["merged"]


def save_extracted(driver_id: int, r: dict, uploaded, file_name: str | None = None,
                   existing_load_id: int | None = None) -> tuple[int, str]:
    """
    Works out which load one PDF belongs to. -> (load_id, action): Added / Merged into / Updated / Kept.
    existing_load_id: the load this PDF produced before (when a PDF is re-read); it is updated in place.
    The load's content (fields, stops, charges) is then set by rebuild_from_files() once the PDF's
    result is stored - the newest PDF wins. Loads edited by hand are never changed.
    """
    fields, stops, extras = normalize(r)
    with db.conn() as c:
        cur = None
        if existing_load_id:
            cur = c.execute("SELECT id, edited FROM loads WHERE id = %s", (existing_load_id,)).fetchone()
        if cur and cur["edited"]:
            return cur["id"], "Kept (edited by hand)"

        if cur:
            try:
                with c.transaction():
                    c.execute(
                        f"""UPDATE loads SET bill_number = %(bill_number)s, pickup_date = %(pickup_date)s,
                                   drop_date = %(drop_date)s,
                                   {", ".join(f"{k} = COALESCE(%({k})s, {k})" for k in _FILL)},
                                   updated_at = now()
                             WHERE id = %(id)s""", {**fields, "id": cur["id"]})
                load_id, action = cur["id"], "Updated"
            except psycopg.errors.UniqueViolation:
                load_id, _ = _upsert(c, driver_id, fields)
                action = "Merged into"
        else:
            load_id, merged = _upsert(c, driver_id, fields)
            action = "Merged into" if merged else "Added"

        if action == "Added":
            _flag_possible_revision(c, load_id, driver_id, fields, stops)
        if action != "Kept (edited by hand)":
            refresh_reasons(c, load_id, uploaded)
        bname = checks.clean_text(r.get("broker_name"))
        if bname:                                    # v5.4.0: the broker list (MC / DOT / address / phone from the rate con)
            try:
                from . import brokers
                with c.transaction():
                    brokers.ensure(c, bname, {"mc": r.get("broker_mc"), "dot": r.get("broker_dot"),
                                                              "address": r.get("broker_address"), "phone": r.get("broker_phone")})
                    from . import otrwatch
                    otrwatch.set_reasons(c, load_id)     # v5.4.3: the broker may already have OTR's answer
            except Exception:  # noqa: BLE001 - never stops a rate con from being saved
                log.exception("broker")
    return load_id, action


def _merge_stops(old: list[dict], new: list[dict]) -> list[dict] | None:
    """Combines two copies' stop lists. None = keep the old list unchanged."""
    if not old or len(new) > len(old):
        return new                       # the new copy knows more stops
    if [s["kind"] for s in old] != [s["kind"] for s in new]:
        return None                      # different shape: trust what we have
    keys = ("location_name", "address", "city", "state", "stop_date", "date_text")
    merged = [{"kind": o["kind"], **{k: o.get(k) or n.get(k) for k in keys}} for o, n in zip(old, new)]
    return None if merged == [dict(o) for o in old] else merged


def stop_time_zone(s: dict) -> tuple:
    """(appointment time, IANA zone) of a stop, from what the rate con printed."""
    city, state = s.get("city"), s.get("state")
    if not (city and state):
        city, state = checks.city_state(s.get("address"))
    appt = apptimes.window(s)["start_time"]
    tz = timezones.zone_for(state, city, " ".join(x for x in (s.get("tz_text"), s.get("date_text")) if x))
    return appt, tz


def window_end(s: dict):
    """v4.5: end (time) of the appointment window printed for a stop, or None."""
    return apptimes.window(s)["end_time"]


def replace_stops(c, load_id: int, stops: list[dict]) -> None:
    """Replaces a load's stops; if the addresses changed, its route is recalculated later."""
    keep = c.execute("SELECT seq, address, lat, lng, leg_miles FROM stops WHERE load_id = %s ORDER BY seq",
                     (load_id,)).fetchall()
    old = [r["address"] for r in keep]
    # v4.6.11: a BOL stays with "its" drop (1st drop, 2nd drop…) when the stops are replaced (revised rate con)
    bol_drop = c.execute("""SELECT b.id, (SELECT count(*) FROM stops s2 WHERE s2.load_id = s.load_id AND s2.kind = 'drop'
                                                 AND s2.seq <= s.seq) AS n
                              FROM bols b JOIN stops s ON s.id = b.stop_id WHERE s.load_id = %s AND s.kind = 'drop'""",
                         (load_id,)).fetchall()
    c.execute("DELETE FROM stops WHERE load_id = %s", (load_id,))
    for i, s in enumerate(stops, start=1):
        city, state = s.get("city"), s.get("state")
        if not (city and state):                 # fall back to the address
            city, state = checks.city_state(s.get("address"))
        _, tz = stop_time_zone({**s, "city": city, "state": state})
        v = apptimes.stored(s)
        c.execute("""INSERT INTO stops (load_id, seq, kind, location_name, address, city, state, stop_date, date_text,
                                        appt_time, tz, appt_end, appt_end_date, appt_kind, po_ref, phone)
                     VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                  (load_id, i, s["kind"], s.get("location_name"), s.get("address"), city, state,
                   v["stop_date"] or s.get("stop_date"), s.get("date_text"), v["appt_time"], tz or "", v["appt_end"],
                   v["appt_end_date"], v["appt_kind"], s.get("po_ref") or None, s.get("phone") or None))   # v5.3.22
    _relink_bols(c, load_id, bol_drop)
    if [s.get("address") for s in stops] != old:
        c.execute("UPDATE loads SET route_status = NULL WHERE id = %s", (load_id,))
    elif keep:
        for k in keep:   # same addresses: keep the map points and leg miles
            c.execute("UPDATE stops SET lat = %(lat)s, lng = %(lng)s, leg_miles = %(leg_miles)s "
                      "WHERE load_id = %(load_id)s AND seq = %(seq)s", {**k, "load_id": load_id})


def _relink_bols(c, load_id: int, bol_drop: list) -> None:
    """Puts BOLs back on the load's n-th drop (or its last drop when it has fewer now)."""
    if not bol_drop:
        return
    drops = [r["id"] for r in c.execute("SELECT id FROM stops WHERE load_id = %s AND kind = 'drop' ORDER BY seq", (load_id,)).fetchall()]
    for b in bol_drop:
        if drops:
            c.execute("UPDATE bols SET stop_id = %s, load_id = %s WHERE id = %s", (drops[min(b["n"], len(drops)) - 1], load_id, b["id"]))


def refresh_reasons(c, load_id: int, uploaded=None) -> None:
    row = c.execute("SELECT * FROM loads WHERE id = %s", (load_id,)).fetchone()
    if not row or row["edited"]:
        return
    reasons = checks.review_reasons(row["pickup_date"], row["drop_date"], row["rate_usd"],
                                    uploaded, row["bill_number"])
    ch = c.execute("SELECT count(*) AS n, sum(amount) AS total FROM load_charges WHERE load_id = %s AND source = 'pdf'",
                   (load_id,)).fetchone()
    if ch["n"] and row["rate_usd"] is not None and abs(float(ch["total"]) - float(row["rate_usd"])) > 1:
        reasons.append(f"Charges add up to ${float(ch['total']):,.2f} but the total is ${float(row['rate_usd']):,.2f}")
    if row.get("late_note"):                  # v5.3.19: a revised rate con lowered a paid / factored load
        reasons.append(row["late_note"])
    if row["maybe_same_as"]:
        o = c.execute("SELECT bill_number, pickup_date FROM loads WHERE id = %s", (row["maybe_same_as"],)).fetchone()
        if o:
            reasons.append(f"Looks like a revised rate con of load {o['bill_number']}"
                           f"{' (pickup ' + o['pickup_date'].strftime('%m/%d') + ')' if o['pickup_date'] else ''}")
    c.execute("UPDATE loads SET review_reasons = %s WHERE id = %s", (reasons, load_id))
    apptimes.set_reasons(c, load_id)          # v5.3.3: "Check times: …"
    from . import otrwatch
    otrwatch.set_reasons(c, load_id)          # v5.4.3: "OTR: …" (broker Not Approved / Call Office)


def delete_if_orphan(load_id: int) -> None:
    """After a re-read moved a PDF to another load: drop the old load if nothing points to it."""
    with db.conn() as c:
        c.execute("""DELETE FROM loads l WHERE l.id = %s AND NOT l.edited
                       AND NOT EXISTS (SELECT 1 FROM files f WHERE f.load_id = l.id)""", (load_id,))


# --------------------------------------------------------------------------- newest PDF wins

def _ends(stops: list[dict]) -> tuple:
    """(pickup city, pickup state, drop city, drop state) - upper case, from the stop or its address."""
    def cs(st):
        if not st:
            return None, None
        city, state = st.get("city"), st.get("state")
        if not (city and state):
            city, state = checks.city_state(st.get("address"))
        return (city or "").strip().upper() or None, (state or "").strip().upper() or None
    pu = next((x for x in stops if x["kind"] == "pickup"), None)
    dr = next((x for x in reversed(stops) if x["kind"] == "drop"), None)
    return cs(pu) + cs(dr)


def _flag_possible_revision(c, load_id: int, driver_id, f: dict, stops: list[dict]) -> None:
    """A new load with the same bill #, pickup city and drop city as another load of the same driver
    picked up within 14 days: probably a revised rate con whose pickup date moved. Not merged
    automatically (bill #s are sometimes misread) - shown in Needs Review with a Merge button."""
    ends = _ends(stops)
    if not f.get("bill_number") or not f.get("pickup_date") or None in ends:
        return
    for o in c.execute("""SELECT id FROM loads WHERE id <> %s AND driver_id IS NOT DISTINCT FROM %s
                            AND bill_number = %s AND pickup_date BETWEEN %s::date - 14 AND %s::date + 14
                          ORDER BY abs(pickup_date - %s::date), id""",
                       (load_id, driver_id, f["bill_number"], f["pickup_date"], f["pickup_date"],
                        f["pickup_date"])).fetchall():
        theirs = c.execute("SELECT kind, city, state, address FROM stops WHERE load_id = %s ORDER BY seq",
                           (o["id"],)).fetchall()
        if _ends([dict(x) for x in theirs]) == ends:
            c.execute("UPDATE loads SET maybe_same_as = %s WHERE id = %s", (o["id"], load_id))
            return


def _results(c, load_id: int) -> list[dict]:
    """The load's read PDFs, newest upload first, each with its normalized result."""
    rows = c.execute("""SELECT drive_file_id, uploaded_at, raw_result FROM files
                         WHERE load_id = %s AND status = 'done' AND raw_result IS NOT NULL
                         ORDER BY uploaded_at DESC NULLS LAST, drive_file_id DESC""", (load_id,)).fetchall()
    out = []
    for r in rows:
        fields, stops, extras = normalize(r["raw_result"])
        out.append({**r, "fields": fields, "stops": stops, "extras": extras,
                    "charges": normalize_charges(r["raw_result"])})
    return out


def _upload_day(ts):
    return ts.astimezone(ZoneInfo(config.APP_TIMEZONE)).date() if ts else None


def _pick_stops(res: list[dict]) -> list[dict]:
    """Stops from the newest PDF that has a usable list; gaps filled from older PDFs with the same stops."""
    base = next((r["stops"] for r in res if sum(1 for s in r["stops"] if s.get("address")) >= 2),
                next((r["stops"] for r in res if r["stops"]), []))
    out = [dict(s) for s in base]
    for r in res:
        if [s["kind"] for s in r["stops"]] != [s["kind"] for s in out]:
            continue
        for o, n in zip(out, r["stops"]):
            for k in ("location_name", "address", "city", "state", "stop_date", "date_text", "time_text", "tz_text",
                      "end_date_m", "end_time_m", "appt_type"):
                if not o.get(k) and n.get(k):
                    o[k] = n[k]
    return out


def _store_pdf_charges(c, load_id: int, priced: dict | None) -> None:
    c.execute("DELETE FROM load_charges WHERE load_id = %s AND source = 'pdf'", (load_id,))
    for ch in (priced["charges"] if priced else []):
        c.execute("""INSERT INTO load_charges (load_id, kind, description, amount, source, file_id)
                     VALUES (%s, %s, %s, %s, 'pdf', %s)""",
                  (load_id, ch["kind"], ch["description"], ch["amount"], priced["drive_file_id"]))


def rebuild_from_files(load_id: int, force: bool = False) -> None:
    """
    Sets a load's fields, stops and charges from its PDFs: the newest PDF wins, older copies only
    fill gaps (a driver copy without a rate keeps the rate of the broker copy). A revised rate con
    therefore replaces the total, the charges and changed dates.
    Hand-edited loads are not changed (unless force=True, the "Apply revised rate con" button); a newer
    PDF with a different total is flagged for review instead.
    """
    with db.conn() as c:
        c.execute("SELECT pg_advisory_xact_lock(724100, %s)", (load_id,))   # one rebuild per load at a time
        load = c.execute("SELECT * FROM loads WHERE id = %s", (load_id,)).fetchone()
        res = _results(c, load_id) if load else []
        if not res:
            return
        priced = next((r for r in res if r["fields"]["rate_usd"] is not None), None)

        if load["edited"] and not force:
            if priced and float(priced["fields"]["rate_usd"]) == float(load["rate_usd"] or 0):
                # same total as you approved: only fill in the charge breakdown
                _store_pdf_charges(c, load_id, priced)
                return
            if priced and priced["drive_file_id"] != load["ack_file"]:
                msg = (f"Revised rate con: total ${float(priced['fields']['rate_usd']):,.2f} "
                       f"(this load has ${float(load['rate_usd'] or 0):,.2f})")
                reasons = [r for r in load["review_reasons"] if not r.startswith("Revised rate con:")] + [msg]
                c.execute("UPDATE loads SET review_reasons = %s WHERE id = %s", (reasons, load_id))
            return

        # v5.3.19: what the load had before a newer rate con (money added after it was paid -> its own line)
        late = None
        if priced and load["rate_usd"] is not None:
            oc = c.execute("""SELECT kind, sum(amount) AS a, min(file_id) AS f FROM load_charges
                               WHERE load_id = %s AND source = 'pdf' GROUP BY kind""", (load_id,)).fetchall()
            if not oc or priced["drive_file_id"] not in {r["f"] for r in oc}:
                late = (load["rate_usd"], {r["kind"]: r["a"] for r in oc}, priced["drive_file_id"])

        def newest(get):
            return next((v for v in (get(r) for r in res) if v is not None), None)

        vals = {k: newest(lambda r, k=k: r["fields"][k]) for k in
                ("bill_number", "pickup_date", "drop_date", "weight_lbs")}
        vals["rate_usd"] = priced["fields"]["rate_usd"] if priced else None
        for k in ("broker_name",):   # (rate con truck / trailer: kept as they are, not used)
            vals[k] = newest(lambda r, k=k: r["extras"][k])
        ref = newest(lambda r: r["extras"].get("customer_ref"))
        if ref:                       # v4.3.5: never wipes a Ref # typed by hand when a rate con has none
            vals["customer_ref"] = ref
        stops = _pick_stops(res)
        pu = next((x for x in stops if x["kind"] == "pickup"), stops[0] if stops else {})
        dr = next((x for x in reversed(stops) if x["kind"] == "drop"), stops[-1] if stops else {})
        vals.update(pickup_location=pu.get("location_name"), pickup_address=pu.get("address"),
                    drop_location=dr.get("location_name"), drop_address=dr.get("address"))
        if stops:   # dates follow the chosen stops (a layover moves the drop date)
            vals["pickup_date"] = pu.get("stop_date") or vals["pickup_date"]
            vals["drop_date"] = dr.get("stop_date") or vals["drop_date"]

        ident = ("bill_number", "pickup_date", "drop_date")
        try:
            with c.transaction():
                c.execute(f"""UPDATE loads SET {", ".join(f"{k} = %({k})s" for k in vals)}, updated_at = now()
                               WHERE id = %(id)s""", {**vals, "id": load_id})
        except psycopg.errors.UniqueViolation:   # another load already has these dates: keep ours
            rest = {k: v for k, v in vals.items() if k not in ident}
            c.execute(f"""UPDATE loads SET {", ".join(f"{k} = %({k})s" for k in rest)}, updated_at = now()
                           WHERE id = %(id)s""", {**rest, "id": load_id})

        if stops:
            cur = c.execute("""SELECT kind, location_name, address, city, state, stop_date, date_text, appt_time, tz, appt_end,
                                      appt_end_date, appt_kind
                                 FROM stops WHERE load_id = %s ORDER BY seq""", (load_id,)).fetchall()
            want = []
            for s in stops:
                w = {k: s.get(k) for k in ("kind", "location_name", "address", "city", "state", "stop_date", "date_text")}
                if not (w["city"] and w["state"]):
                    w["city"], w["state"] = checks.city_state(s.get("address"))
                _, w["tz"] = stop_time_zone(s | {"city": w["city"], "state": w["state"]})
                w["tz"] = w["tz"] or ""
                v = apptimes.stored(s)
                w["stop_date"] = v["stop_date"] or w["stop_date"]
                w.update(appt_time=v["appt_time"], appt_end=v["appt_end"], appt_end_date=v["appt_end_date"], appt_kind=v["appt_kind"])
                want.append(w)
            if [dict(x) for x in cur] != want:
                replace_stops(c, load_id, stops)

        _store_pdf_charges(c, load_id, priced)
        if force:
            c.execute("UPDATE loads SET ack_file = %s, review_reasons = '{}' WHERE id = %s",
                      (priced["drive_file_id"] if priced else None, load_id))
        else:
            refresh_reasons(c, load_id, _upload_day(res[0]["uploaded_at"]))
    if late and abs(float(priced["fields"]["rate_usd"]) - float(late[0])) > 0.5:
        from . import lateextra
        new_ch: dict = {}
        for ch in priced["charges"]:
            new_ch[ch["kind"]] = new_ch.get(ch["kind"], 0) + float(ch["amount"] or 0)
        lateextra.on_revised(load_id, late[0], late[1], late[2], new_ch)


def twins(load_id: int) -> list[dict]:
    """v4.6.11: other loads of the same driver with the same load # picked up within 30 days (a revised rate con that
    became its own load) - unless marked "different loads"."""
    with db.conn() as c:
        return c.execute("""SELECT o.id, o.bill_number, o.pickup_date, o.drop_date, o.total_usd, o.status, o.driver
                              FROM loads_ext l JOIN loads_ext o ON o.id <> l.id AND o.bill_number = l.bill_number
                                    AND o.driver_id IS NOT DISTINCT FROM l.driver_id
                                    AND abs(COALESCE(o.pickup_date, o.created_at::date) - COALESCE(l.pickup_date, l.created_at::date)) <= 30
                             WHERE l.id = %s AND length(trim(COALESCE(l.bill_number, ''))) >= 4
                               AND NOT EXISTS (SELECT 1 FROM load_splits sp WHERE sp.load_id IN (l.id, o.id))
                               AND NOT EXISTS (SELECT 1 FROM load_twins_ok k WHERE (k.a = l.id AND k.b = o.id) OR (k.a = o.id AND k.b = l.id))
                             ORDER BY o.pickup_date, o.id""", (load_id,)).fetchall()


def twin_groups(days: int = 60) -> list[dict]:
    """Load #s that are on 2+ loads of the same driver (recent pickups) -> [{bill_number, ids, driver}] for Needs attention."""
    with db.conn() as c:
        rows = c.execute("""SELECT l.bill_number, l.driver, array_agg(l.id ORDER BY l.id) AS ids
                              FROM loads_ext l
                             WHERE length(trim(COALESCE(l.bill_number, ''))) >= 4 AND l.pickup_date >= CURRENT_DATE - %s
                               AND NOT EXISTS (SELECT 1 FROM load_splits sp WHERE sp.load_id = l.id)
                             GROUP BY l.bill_number, l.driver_id, l.driver HAVING count(*) > 1""", (days,)).fetchall()
        ok = {(r["a"], r["b"]) for r in c.execute("SELECT a, b FROM load_twins_ok").fetchall()}
    out = []
    for r in rows:
        ids = r["ids"]
        if all((min(x, y), max(x, y)) in ok for i, x in enumerate(ids) for y in ids[i + 1:]):
            continue
        out.append(dict(r))
    return out


def review_twins() -> list[dict]:
    """v5.3.19 (owner): the same load # on 2 loads of a driver, for Needs review - with both loads. Not the ones already
    listed there as "Looks like a revised rate con of load …" (that row has its own Merge)."""
    groups = twin_groups()
    if not groups:
        return []
    ids = sorted({i for g in groups for i in g["ids"]})
    with db.conn() as c:
        rows = {r["id"]: r for r in c.execute(
            """SELECT l.id, l.bill_number, l.driver, l.driver_id, l.pickup_date, l.drop_date, l.total_usd, l.status, l.factored_at,
                      l.maybe_same_as, l.created_at,
                      (SELECT initcap(s.city) || ', ' || COALESCE(s.state, '') FROM stops s WHERE s.load_id = l.id AND s.kind = 'pickup' ORDER BY s.seq LIMIT 1) AS pu_place,
                      (SELECT initcap(s.city) || ', ' || COALESCE(s.state, '') FROM stops s WHERE s.load_id = l.id AND s.kind = 'drop' ORDER BY s.seq DESC LIMIT 1) AS dr_place
                 FROM loads_ext l WHERE l.id = ANY(%s)""", (ids,)).fetchall()}
    from . import money
    out = []
    for g in groups:
        ls = [dict(rows[i]) for i in g["ids"] if i in rows]
        if len(ls) < 2 or any(x["maybe_same_as"] in g["ids"] for x in ls) or not ls[0]["driver_id"]:
            continue                       # (no driver: Unassigned → "It's not a new load…" handles those)
        for x in ls:
            lw = money.load_week(x["id"])
            x["paid"] = bool(lw and lw["week"] and x["driver_id"] and money.is_paid(x["driver_id"], lw["week"]))
        out.append({"bill_number": g["bill_number"], "driver": g["driver"], "loads": ls})
    return out


def not_twins(a: int, b: int) -> None:
    with db.conn() as c:
        c.execute("INSERT INTO load_twins_ok (a, b) VALUES (%s, %s) ON CONFLICT DO NOTHING", (min(a, b), max(a, b)))


def merge_loads(src: int, dst: int) -> int:
    """Moves everything of load `src` (a revised rate con read as its own load) into `dst`."""
    if src == dst:
        return dst
    with db.conn() as c:
        s_ = c.execute("SELECT * FROM loads WHERE id = %s", (src,)).fetchone()
        d_ = c.execute("SELECT * FROM loads WHERE id = %s", (dst,)).fetchone()
        if not s_ or not d_:
            return dst
        if s_["trailer_swap"]:
            undo_trailer_swap(c, src)
        c.execute("UPDATE files SET load_id = %s, driver_id = %s WHERE load_id = %s", (dst, d_["driver_id"], src))
        c.execute("UPDATE load_charges SET load_id = %s WHERE load_id = %s AND source = 'manual'", (dst, src))
        # v4.6.11: nothing of the other load is lost - BOLs (on the same drop), what was sent, chat, Drive BOL files,
        # and its progress (loaded / delivered / factoring / pay week / note) where this load has none
        bol_drop = c.execute("""SELECT b.id, (SELECT count(*) FROM stops s2 WHERE s2.load_id = s.load_id AND s2.kind = 'drop'
                                                     AND s2.seq <= s.seq) AS n
                                  FROM bols b JOIN stops s ON s.id = b.stop_id WHERE b.load_id = %s""", (src,)).fetchall()
        c.execute("UPDATE bols SET load_id = %s WHERE load_id = %s", (dst, src))
        _relink_bols(c, dst, bol_drop)
        for t_ in ("driver_messages", "chat_messages", "drive_bol_files"):
            c.execute(f"UPDATE {t_} SET load_id = %s WHERE load_id = %s", (dst, src))
        c.execute("UPDATE drivers SET tg_expect_load = %s WHERE tg_expect_load = %s", (dst, src))
        c.execute("UPDATE trailers SET parked_load_id = %s WHERE parked_load_id = %s", (dst, src))
        keep = ("loaded_at", "delivered_at", "factored_at", "pay_week", "pay_note", "pay_amount", "customer_ref",
                "driver_note", "bol_skip_at", "bol_skip_note", "ratecon_file", "ratecon_name")   # v5.1.1: rate con kept in the app
        c.execute(f"""UPDATE loads d SET {", ".join(f"{k} = COALESCE(d.{k}, s.{k})" for k in keep)}
                        FROM loads s WHERE d.id = %s AND s.id = %s""", (dst, src))
        c.execute("DELETE FROM load_twins_ok WHERE a = %s OR b = %s", (src, src))
        if s_["preloaded_trailer_id"] and not d_["preloaded_trailer_id"]:
            c.execute("UPDATE loads SET preloaded_trailer_id = %s WHERE id = %s", (s_["preloaded_trailer_id"], dst))
        c.execute("UPDATE loads SET maybe_same_as = NULL WHERE maybe_same_as = %s", (src,))
        c.execute("DELETE FROM loads WHERE id = %s", (src,))
        # the merged PDFs follow the destination load's folder / naming
        folder = None
        if d_["driver_id"]:
            row = c.execute("SELECT folder_id FROM drivers WHERE id = %s", (d_["driver_id"],)).fetchone()
            folder = row and row["folder_id"]
        c.execute("""UPDATE files SET target_folder_id = COALESCE(%s, target_folder_id),
                            rename_wanted = rename_wanted OR EXISTS (SELECT 1 FROM files o WHERE o.load_id = %s
                                                                       AND o.rename_wanted)
                      WHERE load_id = %s""", (folder, dst, dst))
    rebuild_from_files(dst)
    return dst


# --------------------------------------------------------------------------- routes

def full_address(s: dict) -> str:
    """v4.3.6: the stop's address with its city and state when the street line doesn't have them
    ('1011 Industrial Dr' -> '1011 Industrial Dr, Jefferson City, MO'), so the map finds the right town."""
    addr = (s.get("address") or "").strip()
    city, state = (s.get("city") or "").strip(), (s.get("state") or "").strip()
    if not city:
        return addr
    low = addr.lower()
    if city.lower() in low:
        return addr
    return ", ".join(x for x in (addr, city, state) if x)


def route_load(load_id: int) -> str:
    """Calculates route miles + map line for a load. -> 'ok' or an error message."""
    with db.conn() as c:
        stops = c.execute("""SELECT id, address, city, state FROM stops WHERE load_id = %s AND address IS NOT NULL
                             ORDER BY seq""", (load_id,)).fetchall()
    provider = routing.provider()
    try:
        res = routing.compute([full_address(s) for s in stops])
    except routing.QuotaError as e:          # limit hit: stay "not calculated", retried later
        with db.conn() as c:
            c.execute("UPDATE loads SET route_status = NULL, route_error = %s WHERE id = %s",
                      (str(e)[:300], load_id))
        return str(e)
    except Exception as e:  # noqa: BLE001
        msg = str(e)[:300] or e.__class__.__name__
        with db.conn() as c:
            c.execute("""UPDATE loads SET route_status = 'error', route_error = %s, route_provider = %s,
                                route_at = now() WHERE id = %s""", (msg, provider, load_id))
        return msg

    with db.conn() as c:
        c.execute("""UPDATE loads SET route_miles = %s, route_geometry = %s, route_status = 'ok',
                            route_error = NULL, route_provider = %s, route_at = now()
                      WHERE id = %s""", (res["miles"], Jsonb(res["geometry"]), provider, load_id))
        for s, (lat, lng), leg in zip(stops, res["points"], res["legs"]):
            c.execute("UPDATE stops SET lat = %s, lng = %s, leg_miles = %s WHERE id = %s",
                      (lat, lng, leg, s["id"]))
        apptimes.set_reasons(c, load_id)      # v5.3.3: now with the miles of each leg
    return "ok"


def loads_needing_route(limit: int) -> list[int]:
    with db.conn() as c:
        return [r["id"] for r in c.execute(
            """SELECT l.id FROM loads l
                WHERE l.route_status IS NULL
                  AND (SELECT count(*) FROM stops s WHERE s.load_id = l.id AND s.address IS NOT NULL) >= 2
                ORDER BY l.pickup_date DESC NULLS LAST LIMIT %s""", (limit,)).fetchall()]


# --------------------------------------------------------------------------- assigning drivers

_ID_FIELDS = ("bill_number", "pickup_date", "drop_date")


def assign_load(load_id: int, driver_id: int | None, hook_date: date | None = None,
                notes: list[str] | None = None) -> int:
    """
    Gives a load to a driver (None = back to unassigned). If that driver already has the same load
    (same bill # and dates), the two are merged. Its PDFs are queued to move into the driver's
    folder; PDFs that came through the Unassigned folder are also queued for renaming.
    A preloaded trailer becomes the new driver's trailer (see apply_trailer_swap); a swap made for
    the previous driver is undone first. Messages for the user are appended to `notes`.
    Returns the id of the load that now holds the PDFs.
    """
    notes = notes if notes is not None else []
    with db.conn() as c:
        load = c.execute("SELECT * FROM loads WHERE id = %s", (load_id,)).fetchone()
        if not load:
            return load_id
        if load["driver_id"] == driver_id and driver_id is not None:
            return load_id
        if get_split(c, load_id):
            notes.append("This load is split into 2 legs - undo the split before changing its driver.")
            return load_id
        if load["trailer_swap"]:
            _note(notes, undo_trailer_swap(c, load_id))
        target = load_id
        dup = None
        if driver_id is not None and load["bill_number"] and load["pickup_date"]:
            # v4.6.11: same bill # + pickup date = the same load even when the drop date moved (like reading a PDF)
            dup = c.execute("""SELECT * FROM loads WHERE driver_id = %s AND bill_number = %s
                                 AND pickup_date = %s AND id <> %s
                               ORDER BY (drop_date IS NOT DISTINCT FROM %s) DESC, id LIMIT 1""",
                            (driver_id, load["bill_number"], load["pickup_date"], load_id, load["drop_date"])).fetchone()
        if dup:
            target = dup["id"]
            c.execute("UPDATE files SET load_id = %s WHERE load_id = %s", (target, load_id))
            if load["ratecon_file"] and not dup["ratecon_file"]:      # v5.1.1: the rate con kept in the app goes along
                c.execute("UPDATE loads SET ratecon_file = %s, ratecon_name = %s WHERE id = %s",
                          (load["ratecon_file"], load["ratecon_name"], target))
            if load["preloaded_trailer_id"] and not dup["preloaded_trailer_id"]:
                c.execute("UPDATE loads SET preloaded_trailer_id = %s WHERE id = %s",
                          (load["preloaded_trailer_id"], target))
            if not dup["edited"]:
                fill = _FILL + ["broker_name", "ratecon_truck", "ratecon_trailer"]
                c.execute(f"""UPDATE loads SET {", ".join(f"{k} = COALESCE({k}, %({k})s)" for k in fill)},
                                     updated_at = now() WHERE id = %(id)s""",
                          {**{k: load[k] for k in fill}, "id": target})
                refresh_reasons(c, target)
            c.execute("DELETE FROM loads WHERE id = %s", (load_id,))
        else:
            c.execute("UPDATE loads SET driver_id = %s, assigned_by = %s, updated_at = now() WHERE id = %s",
                      (driver_id, auth.current_id(), load_id))

        folder = None
        if driver_id is not None:
            row = c.execute("SELECT folder_id FROM drivers WHERE id = %s", (driver_id,)).fetchone()
            folder = row["folder_id"] if row else None
        else:
            folder = config.UNASSIGNED_FOLDER_ID or None
        c.execute("""UPDATE files SET driver_id = %s, target_folder_id = COALESCE(%s, target_folder_id),
                            rename_wanted = rename_wanted OR (via_unassigned AND %s), drive_error = NULL
                      WHERE load_id = %s""", (driver_id, folder, driver_id is not None, target))

        if driver_id is not None:
            # the trailer swap happens when the preloaded load is marked picked up (set_status);
            # only a load that is already Loaded swaps right away
            t = c.execute("SELECT preloaded_trailer_id, trailer_swap, loaded_at FROM loads WHERE id = %s", (target,)).fetchone()
            if t and t["preloaded_trailer_id"] and not t["trailer_swap"] and t["loaded_at"]:
                _note(notes, apply_trailer_swap(c, target, driver_id, hook_date or t["loaded_at"].date(), on_pickup=True))
    if dup:
        rebuild_from_files(target)
    return target


# --------------------------------------------------------------------------- preloaded trailers

def _today() -> date:
    return datetime.now(ZoneInfo(config.APP_TIMEZONE)).date()


def _note(notes: list[str], msg: str | None) -> None:
    if msg:
        notes.append(msg)


def _trailer_no(c, trailer_id) -> str:
    r = c.execute("SELECT trailer_number FROM trailers WHERE id = %s", (trailer_id,)).fetchone()
    return r["trailer_number"] if r else "?"


def _driver_name(c, driver_id) -> str:
    r = c.execute("SELECT name FROM drivers WHERE id = %s", (driver_id,)).fetchone()
    return r["name"] if r else "?"


def suggest_hook_date(c, driver_id: int, load_id: int) -> tuple[date, dict | None]:
    """
    When does the driver pick up the preloaded trailer? Right after dropping their previous load:
    the latest drop date among the driver's other loads that drop no later than this one does.
    -> (date, that previous load or None). Without earlier loads: today.
    """
    me = c.execute("SELECT drop_date FROM loads WHERE id = %s", (load_id,)).fetchone()
    bound = me["drop_date"] if me else None
    prev = c.execute(
        """SELECT l.id, l.bill_number, l.drop_date, pu.city AS pu_city, pu.state AS pu_state,
                  dr.city AS dr_city, dr.state AS dr_state
             FROM loads l
             LEFT JOIN LATERAL (SELECT city, state FROM stops s WHERE s.load_id = l.id
                                 ORDER BY (s.kind <> 'pickup'), s.seq LIMIT 1) pu ON TRUE
             LEFT JOIN LATERAL (SELECT city, state FROM stops s WHERE s.load_id = l.id
                                 ORDER BY (s.kind <> 'drop'), s.seq DESC LIMIT 1) dr ON TRUE
            WHERE l.driver_id = %s AND l.id <> %s AND l.drop_date IS NOT NULL
              AND (%s::date IS NULL OR l.drop_date <= %s::date)
            ORDER BY l.drop_date DESC, l.id DESC LIMIT 1""",
        (driver_id, load_id, bound, bound)).fetchone()
    return (prev["drop_date"], prev) if prev else (_today(), None)


def pickup_place(c, load_id: int) -> str | None:
    """'Nampa, ID': the load's first pickup - where a driver swapping to its preloaded trailer leaves his old one."""
    st = c.execute("""SELECT city, state, address, location_name FROM stops WHERE load_id = %s
                       ORDER BY (kind <> 'pickup'), seq LIMIT 1""", (load_id,)).fetchone()
    if not st:
        return None
    city, state = st["city"], st["state"]
    if not city:
        city, state = checks.city_state(st["address"])
    if city and (city.isupper() or city.islower()):
        city = " ".join(w[:1].upper() + w[1:].lower() for w in city.split())
    return (f"{city}, {(state or '').upper()}".strip(", ") if city else st["location_name"]) or None


def later_entries(c, driver_id: int, trailer_id: int, start: date) -> list[dict]:
    """v5.3.20: trailer changes already set on/after `start` for this driver or this trailer (what holds a swap back)."""
    return c.execute("""SELECT a.id, a.driver_id, a.trailer_id, a.start_date, a.end_date, a.left_at, d.name AS driver,
                               t.trailer_number
                          FROM trailer_assignments a JOIN drivers d ON d.id = a.driver_id JOIN trailers t ON t.id = a.trailer_id
                         WHERE (a.driver_id = %s OR a.trailer_id = %s) AND a.start_date >= %s
                         ORDER BY a.start_date, a.id""", (driver_id, trailer_id, start)).fetchall()


def clash_lines(entries: list[dict], driver_id: int, trailer_id: int, tno: str, name: str) -> list[str]:
    out = []
    for e in entries:
        when = f"from {e['start_date']:%m/%d}" + (f" to {e['end_date']:%m/%d}" if e["end_date"] else "")
        if e["driver_id"] == driver_id and e["trailer_id"] == trailer_id:
            out.append(f"{name} has trailer {tno} {when}")
        elif e["driver_id"] == driver_id:
            out.append(f"{name} has trailer {e['trailer_number']} {when}")
        else:
            out.append(f"{tno} is with {e['driver']} {when}")
    return out


def apply_trailer_swap(c, load_id: int, driver_id: int, start: date | None = None, on_pickup: bool = False,
                       force: bool = False) -> str | None:
    """
    The driver takes the load's preloaded trailer from `start` (default: suggest_hook_date).
    Their current trailer period - and the trailer's previous holder's, if any - end the day before.
    Everything changed is recorded in loads.trailer_swap so undo_trailer_swap can put it back.
    -> a message for the user.
    """
    load = c.execute("SELECT preloaded_trailer_id FROM loads WHERE id = %s", (load_id,)).fetchone()
    tid = load and load["preloaded_trailer_id"]
    if not tid:
        return None
    start = start or suggest_hook_date(c, driver_id, load_id)[0]
    tno, name = _trailer_no(c, tid), _driver_name(c, driver_id)
    cur = c.execute("""SELECT trailer_id FROM trailer_assignments
                        WHERE driver_id = %s AND start_date <= %s AND (end_date IS NULL OR end_date >= %s)
                        ORDER BY start_date DESC LIMIT 1""", (driver_id, start, start)).fetchone()
    if cur and cur["trailer_id"] == tid:
        c.execute("UPDATE loads SET trailer_swap = NULL, trailer_note = NULL, trailer_clash = NULL WHERE id = %s", (load_id,))
        return f"{name} already has trailer {tno}."
    later = later_entries(c, driver_id, tid, start)
    removed = []
    if later and not force:
        # v5.3.20 (owner): say exactly what is in the way; the load page offers "Give it … anyway"
        lines = clash_lines(later, driver_id, tid, tno, name)
        msg = f"Trailer {tno} wasn't given to {name} from {start:%m/%d}: already set - " + "; ".join(lines) + "."
        c.execute("UPDATE loads SET trailer_swap = NULL, trailer_note = %s, trailer_clash = %s WHERE id = %s",
                  (msg, Jsonb({"start": start.isoformat(), "lines": lines, "on_pickup": on_pickup}), load_id))
        return msg
    for e in later:                  # "anyway": the later entries go (kept with the load - Booked puts them back)
        removed.append({k: (v.isoformat() if isinstance(v, date) else v)
                        for k, v in e.items() if k in ("driver_id", "trailer_id", "start_date", "end_date", "left_at")})
        c.execute("DELETE FROM trailer_assignments WHERE id = %s", (e["id"],))
    ended = c.execute("""SELECT id, end_date FROM trailer_assignments
                          WHERE (driver_id = %s OR trailer_id = %s)
                            AND start_date < %s AND (end_date IS NULL OR end_date >= %s)
                          FOR UPDATE""", (driver_id, tid, start, start)).fetchall()
    for e in ended:
        c.execute("UPDATE trailer_assignments SET end_date = %s WHERE id = %s", (start - timedelta(days=1), e["id"]))
    was = c.execute("SELECT parked_at, parked_since FROM trailers WHERE id = %s", (tid,)).fetchone()
    new_id = c.execute("""INSERT INTO trailer_assignments (driver_id, trailer_id, start_date)
                          VALUES (%s, %s, %s) RETURNING id""", (driver_id, tid, start)).fetchone()["id"]
    # the driver's old trailer stays where he picked up the preloaded one
    place = pickup_place(c, load_id)
    left = []
    for e in ended:
        a = c.execute("SELECT driver_id, trailer_id FROM trailer_assignments WHERE id = %s", (e["id"],)).fetchone()
        if a and a["driver_id"] == driver_id and a["trailer_id"] != tid:
            c.execute("UPDATE trailer_assignments SET left_at = %s WHERE id = %s", (place, e["id"]))
            c.execute("UPDATE trailers SET parked_at = %s, parked_since = %s WHERE id = %s", (place, start, a["trailer_id"]))
            left.append({"assignment": e["id"], "trailer_id": a["trailer_id"]})
    swap = {"driver_id": driver_id, "trailer_id": tid, "start": start.isoformat(), "created": new_id,
            "ended": [{"id": e["id"], "old_end": e["end_date"].isoformat() if e["end_date"] else None}
                      for e in ended],
            "on_pickup": on_pickup, "left": left, "place": place, "removed": removed,
            "tid_parked": [was["parked_at"], was["parked_since"].isoformat() if was and was["parked_since"] else None] if was else [None, None]}
    c.execute("UPDATE loads SET trailer_swap = %s, trailer_note = NULL, trailer_clash = NULL WHERE id = %s", (Jsonb(swap), load_id))
    old = ", ".join(_trailer_no(c, x["trailer_id"]) for x in left)
    return (f"{name} picked up trailer {tno} on {start:%m/%d/%Y}"
            + (f"; trailer {old} left at {place}." if old and place else "."))


def trailer_anyway(load_id: int) -> str:
    """v5.3.20 load page → "Give <trailer> to <driver> from <day> anyway": the swap that was held back, the later
    entries removed (saved with the load: setting it back to Booked puts them back)."""
    with db.conn() as c:
        ld = c.execute("SELECT driver_id, preloaded_trailer_id, trailer_clash, trailer_swap FROM loads WHERE id = %s",
                       (load_id,)).fetchone()
        if not ld or not ld["driver_id"] or not ld["preloaded_trailer_id"] or not ld["trailer_clash"] or ld["trailer_swap"]:
            raise ValueError("Nothing to do - reload the page.")
        cl = ld["trailer_clash"]
        return apply_trailer_swap(c, load_id, ld["driver_id"], date.fromisoformat(cl["start"]),
                                  on_pickup=bool(cl.get("on_pickup")), force=True) or "Done."


def undo_trailer_swap(c, load_id: int) -> str | None:
    """Puts the driver's trailers back the way they were before apply_trailer_swap. -> message or None."""
    row = c.execute("SELECT trailer_swap FROM loads WHERE id = %s", (load_id,)).fetchone()
    sw = row and row["trailer_swap"]
    if not sw:
        return None
    start = date.fromisoformat(sw["start"])
    did, tid = sw["driver_id"], sw["trailer_id"]
    name, tno = _driver_name(c, did), _trailer_no(c, tid)
    created = c.execute("SELECT * FROM trailer_assignments WHERE id = %s", (sw["created"],)).fetchone()
    newer = c.execute("SELECT 1 FROM trailer_assignments WHERE driver_id = %s AND start_date > %s LIMIT 1",
                      (did, start)).fetchone()
    intact = (created and created["driver_id"] == did and created["trailer_id"] == tid
              and created["start_date"] == start and created["end_date"] is None and not newer)
    c.execute("UPDATE loads SET trailer_swap = NULL WHERE id = %s", (load_id,))
    if not intact:
        msg = (f"{name}'s trailers were changed by hand after {name} got trailer {tno}, "
               f"so they were left as they are - check {name}'s page.")
        c.execute("UPDATE loads SET trailer_note = %s WHERE id = %s", (msg, load_id))
        return msg
    c.execute("DELETE FROM trailer_assignments WHERE id = %s", (created["id"],))
    # the old trailer is the driver's again (no longer left anywhere); the preloaded one goes back where it was
    for x in sw.get("left", []):
        c.execute("UPDATE trailer_assignments SET left_at = NULL WHERE id = %s", (x["assignment"],))
        c.execute("UPDATE trailers SET parked_at = NULL, parked_since = NULL WHERE id = %s", (x["trailer_id"],))
    tp = sw.get("tid_parked") or [None, None]
    if tp[0]:
        c.execute("UPDATE trailers SET parked_at = %s, parked_since = %s WHERE id = %s",
                  (tp[0], date.fromisoformat(tp[1]) if tp[1] else None, tid))
    problems = []
    for e in sw["ended"]:
        a = c.execute("SELECT * FROM trailer_assignments WHERE id = %s", (e["id"],)).fetchone()
        if not a or a["end_date"] != start - timedelta(days=1):
            continue                              # changed by hand since - leave it
        old_end = date.fromisoformat(e["old_end"]) if e["old_end"] else None
        clash = c.execute(
            """SELECT d.name FROM trailer_assignments x JOIN drivers d ON d.id = x.driver_id
                WHERE x.id <> %(id)s AND (x.trailer_id = %(t)s OR x.driver_id = %(d)s)
                  AND x.start_date >= %(s)s AND (%(e)s::date IS NULL OR x.start_date <= %(e)s::date)
                LIMIT 1""",
            {"id": a["id"], "t": a["trailer_id"], "d": a["driver_id"], "s": start, "e": old_end}).fetchone()
        if clash:
            problems.append(f"trailer {_trailer_no(c, a['trailer_id'])} is now with {clash['name']}")
            continue
        c.execute("UPDATE trailer_assignments SET end_date = %s WHERE id = %s", (old_end, a["id"]))
    for r in sw.get("removed") or []:          # v5.3.20: what "Give it anyway" removed comes back
        if not c.execute("SELECT 1 FROM trailers WHERE id = %s", (r["trailer_id"],)).fetchone():
            continue                              # v5.3.23: that trailer was deleted since
        c.execute("""INSERT INTO trailer_assignments (driver_id, trailer_id, start_date, end_date, left_at)
                     VALUES (%s, %s, %s, %s, %s)""",
                  (r["driver_id"], r["trailer_id"], date.fromisoformat(r["start_date"]),
                   date.fromisoformat(r["end_date"]) if r.get("end_date") else None, r.get("left_at")))
    if problems:
        msg = (f"Trailer {tno} was taken back from {name}, but " + "; ".join(problems)
               + f" - {name} may have no trailer now, check {name}'s page.")
    else:
        msg = None
    c.execute("UPDATE loads SET trailer_note = %s WHERE id = %s", (msg, load_id))
    return msg or f"Trailer {tno} taken back from {name}; their previous trailer is restored."


def set_preloaded_trailer(load_id: int, trailer_id: int | None) -> list[str]:
    """Marks (or clears) the preloaded trailer of a load. On an assigned load the swap is redone."""
    notes: list[str] = []
    with db.conn() as c:
        load = c.execute("SELECT * FROM loads WHERE id = %s", (load_id,)).fetchone()
        if not load or load["preloaded_trailer_id"] == trailer_id:
            return notes
        start = date.fromisoformat(load["trailer_swap"]["start"]) if load["trailer_swap"] else None
        if load["trailer_swap"]:
            _note(notes, undo_trailer_swap(c, load_id))
        c.execute("UPDATE loads SET preloaded_trailer_id = %s, trailer_note = NULL, trailer_clash = NULL WHERE id = %s",
                  (trailer_id, load_id))
        if trailer_id:
            other = c.execute("""SELECT bill_number, id FROM loads WHERE preloaded_trailer_id = %s AND id <> %s
                                    AND driver_id IS NULL LIMIT 1""", (trailer_id, load_id)).fetchone()
            if other:
                notes.append(f"Note: trailer {_trailer_no(c, trailer_id)} is also marked preloaded on load "
                             f"{other['bill_number'] or '#' + str(other['id'])}.")
            if load["driver_id"] and load["loaded_at"]:
                _note(notes, apply_trailer_swap(c, load_id, load["driver_id"], start or load["loaded_at"].date(), on_pickup=True))
    return notes


def set_hook_date(load_id: int, hook_date: date) -> list[str]:
    """Moves the date the driver picks up the preloaded trailer."""
    notes: list[str] = []
    with db.conn() as c:
        load = c.execute("SELECT * FROM loads WHERE id = %s", (load_id,)).fetchone()
        if not load or not load["driver_id"] or not load["preloaded_trailer_id"]:
            return notes
        if load["trailer_swap"]:
            msg = undo_trailer_swap(c, load_id)
            if c.execute("SELECT trailer_note FROM loads WHERE id = %s", (load_id,)).fetchone()["trailer_note"]:
                return [msg]                    # couldn't undo cleanly - don't stack another change on top
        _note(notes, apply_trailer_swap(c, load_id, load["driver_id"], hook_date, on_pickup=True))
    return notes


# --------------------------------------------------------------------------- v4.3: preloads page, trailer places

def mark_preload(load_id: int, on: bool) -> list[str]:
    """Puts a load on the Preloads page (or takes it off - which also clears its preloaded trailer)."""
    notes: list[str] = []
    with db.conn() as c:
        c.execute("UPDATE loads SET preload = %s, yard_state = CASE WHEN %s THEN yard_state END WHERE id = %s",
                  (on, on, load_id))
    if not on:
        notes += set_preloaded_trailer(load_id, None)
    return notes


def set_preload_state(load_id: int, state: str) -> tuple[bool, list[str]]:
    """Scheduled / Loaded in the yard / Hooked. Hooked = the load is Loaded (a driver took the trailer);
    going back from Hooked sets the load to Booked again (and undoes the trailer swap). -> (ok, messages)"""
    notes: list[str] = []
    if state not in ("scheduled", "yard", "hooked"):
        return False, notes
    with db.conn() as c:
        load = c.execute("SELECT driver_id, loaded_at, delivered_at FROM loads WHERE id = %s", (load_id,)).fetchone()
        if not load or get_split(c, load_id):
            return False, ["A split load is set leg by leg on its load page."] if load else notes
        if state == "hooked":
            if not load["driver_id"]:
                return False, ["Pick the driver who hooks it first."]
            if not load["loaded_at"]:
                _set_status(c, load_id, "loaded", None, notes)
            return True, notes
        if load["loaded_at"] and not load["delivered_at"]:
            _set_status(c, load_id, "booked", None, notes)
        c.execute("UPDATE loads SET yard_state = %s, preload = TRUE WHERE id = %s", (state, load_id))
    return True, notes


LOC_STATES = ("Empty", "Loaded", "In shop", "Out of service")


def set_trailer_location(trailer_id: int, place: str | None, state: str | None, note: str | None) -> None:
    """'Set location' by hand. Empty place and state = back to what the loads say."""
    place = checks.clean_text(place) if place else None
    note = checks.clean_text(note) if note else None
    state = state if state in LOC_STATES else None
    with db.conn() as c:
        if not place and not state:
            c.execute("""UPDATE trailers SET loc_place = NULL, loc_state = NULL, loc_note = NULL, loc_set_at = NULL
                          WHERE id = %s""", (trailer_id,))
        else:
            c.execute("""UPDATE trailers SET loc_place = %s, loc_state = %s, loc_note = %s, loc_set_at = now()
                          WHERE id = %s""", (place, state, note, trailer_id))


# --------------------------------------------------------------------------- file names

# A PDF is "superseded" when a newer PDF of the same load has a different total (a revised rate con).
# v4.6.4: a PDF removed from the load in the app counts as replaced too (hidden_at), and doesn't replace others
SUPERSEDED = """(f.hidden_at IS NOT NULL OR EXISTS (SELECT 1 FROM files n WHERE n.load_id = f.load_id AND n.status = 'done'
                           AND n.hidden_at IS NULL AND n.uploaded_at > f.uploaded_at
                           AND n.raw_result->>'total_rate_usd' IS NOT NULL
                           AND (n.raw_result->>'total_rate_usd')::numeric
                               IS DISTINCT FROM (f.raw_result->>'total_rate_usd')::numeric))"""

def desired_file_names(load_ids: list[int] | None = None) -> list[dict]:
    """
    For PDFs that should carry the standard name, works out that name:
        "GARDENA CA-AURORA CO TRUCK 777 12345678.pdf"   (second copy of a load: "... - 2.pdf")
    Each row: drive_file_id, current name, wanted name (None if something is missing), missing parts.
    """
    where, args = "", []
    if load_ids:
        where, args = " AND f.load_id = ANY(%s)", [load_ids]
    with db.conn() as c:
        rows = c.execute(
            f"""SELECT f.drive_file_id, f.name, f.load_id,
                       row_number() OVER (PARTITION BY f.load_id, {SUPERSEDED}
                                          ORDER BY f.uploaded_at, f.drive_file_id) AS copy_no,
                       l.bill_number, l.assigned_truck_number AS truck, {SUPERSEDED} AS superseded,
                       pu.city AS pu_city, pu.state AS pu_state, dr.city AS dr_city, dr.state AS dr_state
                  FROM files f
                  JOIN loads_ext l ON l.id = f.load_id
                  LEFT JOIN LATERAL (SELECT city, state FROM stops s WHERE s.load_id = l.id
                                      ORDER BY (s.kind <> 'pickup'), s.seq LIMIT 1) pu ON TRUE
                  LEFT JOIN LATERAL (SELECT city, state FROM stops s WHERE s.load_id = l.id
                                      ORDER BY (s.kind <> 'drop'), s.seq DESC LIMIT 1) dr ON TRUE
                 WHERE f.rename_wanted AND f.status = 'done' AND l.driver_id IS NOT NULL{where}""",
            args).fetchall()
    out = []
    for r in rows:
        if r["superseded"]:
            continue          # an older version of a revised rate con keeps its name; the new one takes it
        missing = [label for label, v in (("pickup city", r["pu_city"] and r["pu_state"]),
                                          ("drop city", r["dr_city"] and r["dr_state"]),
                                          ("truck", r["truck"]), ("bill #", r["bill_number"])) if not v]
        wanted = None
        if not missing:
            base = checks.file_name_part(
                f"{r['pu_city']} {r['pu_state']}-{r['dr_city']} {r['dr_state']} TRUCK {r['truck']} {r['bill_number']}")
            wanted = base + (f" - {r['copy_no']}" if r["copy_no"] > 1 else "") + ".pdf"
        out.append({**r, "wanted": wanted, "missing": missing})
    return out


# --------------------------------------------------------------------------- v4: status & stop times

STATUSES = ("booked", "loaded", "delivered")


def set_status(load_id: int, status: str, picked_up: date | None = None) -> list[str]:
    """Booked -> Loaded -> Delivered (and back). Delivered also fills in Loaded if it was skipped.
    A preloaded load that gets picked up gives the driver its trailer from `picked_up` (default today) and
    leaves his old trailer at the pickup; setting it back to Booked undoes that. -> messages for the user."""
    notes: list[str] = []
    if status not in STATUSES:
        return notes
    with db.conn() as c:
        _set_status(c, load_id, status, picked_up, notes)
    return notes


def _set_status(c, load_id: int, status: str, picked_up: date | None, notes: list[str]) -> None:
    load = c.execute("SELECT driver_id, preloaded_trailer_id, trailer_swap, loaded_at FROM loads WHERE id = %s",
                     (load_id,)).fetchone()
    if load and load["preloaded_trailer_id"] and load["driver_id"]:
        sw = load["trailer_swap"]
        if status != "booked" and not load["loaded_at"] and not sw:
            _note(notes, apply_trailer_swap(c, load_id, load["driver_id"], picked_up or _today(), on_pickup=True))
        elif status == "booked" and sw and sw.get("on_pickup"):
            _note(notes, undo_trailer_swap(c, load_id))
    if status == "booked":
        c.execute("""UPDATE loads SET loaded_at = NULL, delivered_at = NULL,
                            trailer_clash = NULL, trailer_note = CASE WHEN trailer_clash IS NOT NULL THEN NULL ELSE trailer_note END
                      WHERE id = %s""", (load_id,))       # v5.3.20: back to Booked - a held-back swap isn't due any more
    elif status == "loaded":
        c.execute("UPDATE loads SET loaded_at = COALESCE(loaded_at, now()), delivered_at = NULL WHERE id = %s",
                  (load_id,))
    else:
        c.execute("""UPDATE loads SET loaded_at = COALESCE(loaded_at, now()), delivered_at = COALESCE(delivered_at, now())
                      WHERE id = %s""", (load_id,))


def backfill_stop_times(limit: int = 1000) -> int:
    """Stops saved before v4 get their appointment time and time zone (from the printed date text)."""
    with db.conn() as c:
        rows = c.execute("""SELECT id, city, state, address, date_text FROM stops WHERE tz IS NULL LIMIT %s""",
                         (limit,)).fetchall()
        for r in rows:
            appt, tz = stop_time_zone(dict(r))
            c.execute("UPDATE stops SET appt_time = %s, tz = %s WHERE id = %s", (appt, tz or "", r["id"]))
    return len(rows)



# --------------------------------------------------------------------------- v4.2: split loads (relay)
# A load split into 2 legs: leg 1 (the load's driver) drops the loaded trailer at a handoff place ("YARD"
# or a city), leg 2 (another driver, or nobody yet) hooks it there and delivers it. The load row, its
# stops and its money stay as they are; load_splits holds the handoff and the legs' own status.

def get_split(c, load_id: int) -> dict | None:
    return c.execute("SELECT * FROM load_splits WHERE load_id = %s", (load_id,)).fetchone()


def _trailer_at(c, driver_id, day: date) -> int | None:
    r = c.execute("""SELECT trailer_id FROM trailer_assignments
                      WHERE driver_id = %s AND start_date <= %s AND (end_date IS NULL OR end_date >= %s)
                      ORDER BY start_date DESC LIMIT 1""", (driver_id, day, day)).fetchone()
    return r["trailer_id"] if r else None


def _parked(c, tid) -> list:
    r = c.execute("SELECT parked_at, parked_since, parked_load_id FROM trailers WHERE id = %s", (tid,)).fetchone()
    if not r:
        return [None, None, None]
    return [r["parked_at"], r["parked_since"].isoformat() if r["parked_since"] else None, r["parked_load_id"]]


def _set_parked(c, tid, p: list) -> None:
    c.execute("UPDATE trailers SET parked_at = %s, parked_since = %s, parked_load_id = %s WHERE id = %s",
              (p[0], date.fromisoformat(p[1]) if p[1] else None, p[2], tid))


def trailer_change(c, driver_id: int, new_tid: int | None, start: date, place: str,
                   parked_load_id: int | None = None) -> tuple[dict | None, str | None]:
    """
    On `start`, at `place`, the driver leaves the trailer he has and takes `new_tid` (None = takes none).
    The trailer he leaves is marked as standing at `place` (loaded for leg 2 when parked_load_id is set).
    -> (record for trailer_change_undo, message). The record is None when nothing was changed.
    """
    name = _driver_name(c, driver_id)
    later = c.execute("""SELECT 1 FROM trailer_assignments
                          WHERE (driver_id = %s OR trailer_id = %s) AND start_date >= %s LIMIT 1""",
                      (driver_id, new_tid, start)).fetchone()
    if later:
        return None, (f"{name}'s trailers were not changed: there is already a trailer change on or after "
                      f"{start:%m/%d/%Y}. Set it on {name}'s page.")
    ended = c.execute("""SELECT id, driver_id, trailer_id, end_date FROM trailer_assignments
                          WHERE (driver_id = %s OR trailer_id = %s)
                            AND start_date < %s AND (end_date IS NULL OR end_date >= %s)
                          FOR UPDATE""", (driver_id, new_tid, start, start)).fetchall()
    if not ended and not new_tid:
        return None, None
    rec = {"driver_id": driver_id, "trailer_id": new_tid, "start": start.isoformat(), "place": place,
           "created": None, "ended": [], "left": [], "tid_parked": _parked(c, new_tid) if new_tid else None}
    for e in ended:
        c.execute("UPDATE trailer_assignments SET end_date = %s WHERE id = %s", (start - timedelta(days=1), e["id"]))
        rec["ended"].append({"id": e["id"], "old_end": e["end_date"].isoformat() if e["end_date"] else None})
    if new_tid:
        rec["created"] = c.execute("""INSERT INTO trailer_assignments (driver_id, trailer_id, start_date)
                                      VALUES (%s, %s, %s) RETURNING id""", (driver_id, new_tid, start)).fetchone()["id"]
    left = []
    for e in ended:
        if e["driver_id"] == driver_id and e["trailer_id"] != new_tid:
            rec["left"].append({"assignment": e["id"], "trailer_id": e["trailer_id"], "was": _parked(c, e["trailer_id"])})
            c.execute("UPDATE trailer_assignments SET left_at = %s WHERE id = %s", (place, e["id"]))
            _set_parked(c, e["trailer_id"], [place, start.isoformat(), parked_load_id])
            left.append(_trailer_no(c, e["trailer_id"]))
    parts = []
    if left:
        parts.append(f"left trailer {', '.join(left)} at {place}")
    if new_tid:
        parts.append(f"took trailer {_trailer_no(c, new_tid)}")
    return rec, f"{name} {' and '.join(parts)} on {start:%m/%d/%Y}." if parts else None


def trailer_change_undo(c, rec: dict | None) -> str | None:
    """Puts back what trailer_change did. -> a warning if it could not be done cleanly, else None."""
    if not rec:
        return None
    start = date.fromisoformat(rec["start"])
    did, tid = rec["driver_id"], rec["trailer_id"]
    name = _driver_name(c, did)
    newer = c.execute("SELECT 1 FROM trailer_assignments WHERE driver_id = %s AND start_date > %s LIMIT 1",
                      (did, start)).fetchone()
    created = c.execute("SELECT * FROM trailer_assignments WHERE id = %s", (rec["created"],)).fetchone() if rec["created"] else None
    intact = not newer and (not rec["created"] or (created and created["driver_id"] == did and created["trailer_id"] == tid
                                                    and created["start_date"] == start and created["end_date"] is None))
    if not intact:
        return (f"{name}'s trailers were changed by hand after {start:%m/%d/%Y}, so they were left as they are "
                f"- check {name}'s page.")
    if created:
        c.execute("DELETE FROM trailer_assignments WHERE id = %s", (created["id"],))
    for x in rec["left"]:
        c.execute("UPDATE trailer_assignments SET left_at = NULL WHERE id = %s", (x["assignment"],))
        _set_parked(c, x["trailer_id"], x.get("was") or [None, None, None])
    if tid and rec.get("tid_parked"):
        _set_parked(c, tid, rec["tid_parked"])
    problems = []
    for e in rec["ended"]:
        a = c.execute("SELECT * FROM trailer_assignments WHERE id = %s", (e["id"],)).fetchone()
        if not a or a["end_date"] != start - timedelta(days=1):
            continue
        old_end = date.fromisoformat(e["old_end"]) if e["old_end"] else None
        clash = c.execute(
            """SELECT d.name FROM trailer_assignments x JOIN drivers d ON d.id = x.driver_id
                WHERE x.id <> %(id)s AND (x.trailer_id = %(t)s OR x.driver_id = %(d)s)
                  AND x.start_date >= %(s)s AND (%(e)s::date IS NULL OR x.start_date <= %(e)s::date) LIMIT 1""",
            {"id": a["id"], "t": a["trailer_id"], "d": a["driver_id"], "s": start, "e": old_end}).fetchone()
        if clash:
            problems.append(f"trailer {_trailer_no(c, a['trailer_id'])} is now with {clash['name']}")
            continue
        c.execute("UPDATE trailer_assignments SET end_date = %s WHERE id = %s", (old_end, a["id"]))
    if problems:
        return f"{name}'s trailers were put back, but " + "; ".join(problems) + f" - {name} may have no trailer now, check {name}'s page."
    return None


def split_load(load_id: int, handoff: str, handoff_date: date, empty_trailer_id: int | None,
               leg2_driver_id: int | None, empty_later: bool = False) -> tuple[bool, str]:
    """Splits a load into 2 legs. empty_later: which empty trailer leg 1 takes is decided later. -> (ok, message)."""
    handoff = (handoff or "").strip() or "YARD"
    with db.conn() as c:
        load = c.execute("SELECT * FROM loads_ext WHERE id = %s", (load_id,)).fetchone()
        if not load:
            return False, "Load not found."
        if get_split(c, load_id):
            return False, "This load is already split."
        if not load["driver_id"]:
            return False, "Give the load a driver first - leg 1 is his part."
        if load["delivered_at"]:
            return False, "This load is already delivered."
        if load["pickup_date"] and handoff_date < load["pickup_date"] or load["drop_date"] and handoff_date > load["drop_date"]:
            return False, "The handoff day has to be between the pickup and the delivery."
        if leg2_driver_id == load["driver_id"]:
            leg2_driver_id = None
        c.execute("""INSERT INTO load_splits (load_id, handoff, handoff_date, empty_trailer_id, leg2_driver_id, empty_later)
                     VALUES (%s, %s, %s, %s, %s, %s)""",
                  (load_id, handoff, handoff_date, None if empty_later else empty_trailer_id, leg2_driver_id, empty_later))
        who = _driver_name(c, leg2_driver_id) if leg2_driver_id else "no driver yet"
    return True, (f"Load {load['bill_number'] or load_id} split at {handoff} on {handoff_date:%a %m/%d}: "
                  f"leg 2 has {who}.")


def unsplit_load(load_id: int) -> tuple[bool, list[str]]:
    """Joins the two legs back into one load. Not possible once leg 2 is picked up."""
    with db.conn() as c:
        sp = get_split(c, load_id)
        if not sp:
            return False, ["This load is not split."]
        load = c.execute("SELECT bill_number, driver_id FROM loads WHERE id = %s", (load_id,)).fetchone()
        if sp["leg2_loaded_at"] or c.execute("SELECT delivered_at FROM loads WHERE id = %s", (load_id,)).fetchone()["delivered_at"]:
            return False, ["Leg 2 is already picked up - set leg 2 back to Booked first, then undo the split."]
        notes: list[str] = []
        _note(notes, trailer_change_undo(c, sp["leg1_swap"]))
        c.execute("DELETE FROM load_splits WHERE load_id = %s", (load_id,))
        notes.insert(0, f"Load {load['bill_number'] or load_id} is one load again for {_driver_name(c, load['driver_id'])}.")
    return True, notes


def set_split_empty(load_id: int, choice: str) -> tuple[bool, str]:
    """Which empty trailer leg 1 takes at the handoff: a trailer id, 'none' (no swap) or 'later'."""
    with db.conn() as c:
        sp = get_split(c, load_id)
        if not sp:
            return False, "This load is not split."
        if sp["leg1_done_at"]:
            return False, "Leg 1 already dropped the trailer - set leg 1 back to Loaded to change it."
        tid = int(choice) if choice.isdigit() else None
        c.execute("UPDATE load_splits SET empty_trailer_id = %s, empty_later = %s WHERE load_id = %s",
                  (tid, choice == "later", load_id))
        what = (f"takes trailer {_trailer_no(c, tid)}" if tid else
                "decides later" if choice == "later" else "takes no trailer")
        name = _driver_name(c, c.execute("SELECT driver_id FROM loads WHERE id = %s", (load_id,)).fetchone()["driver_id"])
    return True, f"At {sp['handoff']} {name} {what}."


def assign_leg2(load_id: int, driver_id: int | None) -> tuple[bool, str]:
    with db.conn() as c:
        sp = get_split(c, load_id)
        if not sp:
            return False, "This load is not split."
        if sp["leg2_loaded_at"]:
            return False, "Leg 2 is already picked up - set it back to Booked to change its driver."
        load = c.execute("SELECT bill_number, driver_id FROM loads WHERE id = %s", (load_id,)).fetchone()
        if driver_id is not None and driver_id == load["driver_id"]:
            return False, "That driver already has leg 1 - undo the split instead."
        c.execute("UPDATE load_splits SET leg2_driver_id = %s WHERE load_id = %s", (driver_id, load_id))
        who = _driver_name(c, driver_id) if driver_id else "no driver"
    return True, f"Leg 2 of load {load['bill_number'] or load_id} now has {who}."


def _leg1_drop(c, load_id: int, sp: dict, notes: list[str]) -> None:
    """Leg 1 reached the handoff: his loaded trailer stays there; he takes the empty one (if any)."""
    if sp["leg1_done_at"]:
        return
    load = c.execute("SELECT driver_id, loaded_at FROM loads WHERE id = %s", (load_id,)).fetchone()
    if not load["loaded_at"]:
        _set_status(c, load_id, "loaded", None, notes)
    start = min(_today(), sp["handoff_date"])
    tid = _trailer_at(c, load["driver_id"], start)
    rec, msg = trailer_change(c, load["driver_id"], sp["empty_trailer_id"], start, sp["handoff"], parked_load_id=load_id)
    if not rec and not msg and not tid:
        # no trailer on record for him: at least mark the load's trailer as waiting at the handoff
        r = c.execute("SELECT eff_trailer_id FROM loads_ext WHERE id = %s", (load_id,)).fetchone()
        tid = r and r["eff_trailer_id"]
        if tid:
            rec = {"parked_only": tid, "was": _parked(c, tid)}
            _set_parked(c, tid, [sp["handoff"], start.isoformat(), load_id])
    _note(notes, msg)
    c.execute("UPDATE load_splits SET leg1_done_at = now(), leg1_swap = %s, loaded_trailer_id = %s WHERE load_id = %s",
              (Jsonb(rec) if rec else None, tid, load_id))


def _leg1_undrop(c, load_id: int, sp: dict, notes: list[str]) -> None:
    rec = sp["leg1_swap"]
    if rec and rec.get("parked_only"):
        _set_parked(c, rec["parked_only"], rec["was"])
    else:
        _note(notes, trailer_change_undo(c, rec))
    c.execute("UPDATE load_splits SET leg1_done_at = NULL, leg1_swap = NULL, loaded_trailer_id = NULL WHERE load_id = %s",
              (load_id,))


def set_leg_status(load_id: int, leg: int, status: str, picked_up: date | None = None,
                   empty: str | None = None) -> list[str]:
    """Booked -> Loaded -> Delivered for one leg of a split load. -> messages for the user.
    empty: the empty trailer leg 1 took at the handoff (trailer id or 'none'), when it was left for later."""
    notes: list[str] = []
    if status not in STATUSES or leg not in (1, 2):
        return notes
    with db.conn() as c:
        sp = get_split(c, load_id)
        if not sp:
            return ["This load is not split anymore."]
        if sp["empty_later"] and not sp["leg1_done_at"] and status != "booked" and (leg == 1 and status == "delivered" or leg == 2):
            if empty and (empty.isdigit() or empty == "none"):
                tid = int(empty) if empty.isdigit() else None
                c.execute("UPDATE load_splits SET empty_trailer_id = %s, empty_later = FALSE WHERE load_id = %s", (tid, load_id))
                sp = get_split(c, load_id)
            else:
                return ["Pick the empty trailer leg 1 took at the handoff first (mark leg 1 Delivered)."]
        load = c.execute("SELECT driver_id, loaded_at, delivered_at FROM loads WHERE id = %s", (load_id,)).fetchone()
        leg2_moving = sp["leg2_loaded_at"] or load["delivered_at"]
        if leg == 1:
            if status != "delivered" and leg2_moving:
                return ["Leg 2 is already picked up - set leg 2 back to Booked first."]
            if status == "delivered":
                _leg1_drop(c, load_id, sp, notes)
            else:
                if sp["leg1_done_at"]:
                    _leg1_undrop(c, load_id, sp, notes)
                _set_status(c, load_id, status, picked_up, notes)
            return notes
        # leg 2
        d2 = sp["leg2_driver_id"]
        if status != "booked" and not d2:
            return ["Give leg 2 a driver first."]
        if status == "booked":
            if sp["leg2_swap"]:
                _note(notes, trailer_change_undo(c, sp["leg2_swap"]))
            c.execute("UPDATE load_splits SET leg2_loaded_at = NULL, leg2_swap = NULL WHERE load_id = %s", (load_id,))
            c.execute("UPDATE loads SET delivered_at = NULL WHERE id = %s", (load_id,))
            return notes
        if not sp["leg1_done_at"]:
            _leg1_drop(c, load_id, sp, notes)
            sp = get_split(c, load_id)
        if not sp["leg2_loaded_at"]:
            rec, msg = None, None
            if sp["loaded_trailer_id"]:
                rec, msg = trailer_change(c, d2, sp["loaded_trailer_id"], picked_up or _today(), sp["handoff"])
            _note(notes, msg)
            c.execute("UPDATE load_splits SET leg2_loaded_at = now(), leg2_swap = %s WHERE load_id = %s",
                      (Jsonb(rec) if rec else None, load_id))
        if status == "delivered":
            c.execute("UPDATE loads SET loaded_at = COALESCE(loaded_at, now()), delivered_at = COALESCE(delivered_at, now()) WHERE id = %s",
                      (load_id,))
        else:
            c.execute("UPDATE loads SET delivered_at = NULL WHERE id = %s", (load_id,))
    return notes


def reroute_short_addresses() -> int:
    """v4.3.6, once: loads of the last 30 days and later whose stop address has no city get their route again
    (the map may have found a street with the same name in another state)."""
    with db.conn() as c:
        if c.execute("SELECT 1 FROM settings WHERE key = 'reroute_436'").fetchone():
            return 0
        rows = c.execute("""SELECT DISTINCT l.id FROM loads l JOIN stops s ON s.load_id = l.id
                             WHERE s.address IS NOT NULL AND s.city IS NOT NULL AND s.city <> ''
                               AND position(lower(s.city) in lower(s.address)) = 0
                               AND COALESCE(l.drop_date, l.pickup_date) >= CURRENT_DATE - 30""").fetchall()
        ids = [r["id"] for r in rows]
        if ids:
            c.execute("UPDATE loads SET route_status = NULL, route_error = NULL WHERE id = ANY(%s)", (ids,))
        c.execute("INSERT INTO settings (key, value) VALUES ('reroute_436', %s) ON CONFLICT (key) DO NOTHING", (str(len(ids)),))
    return len(ids)


def backfill_windows() -> int:
    """v4.5, once: stops saved before v4.5 get the end of their appointment window from the printed text."""
    with db.conn() as c:
        if c.execute("SELECT 1 FROM settings WHERE key = 'windows_backfill_43b'").fetchone():
            return 0
        n = 0
        for r in c.execute("""SELECT id, date_text FROM stops
                               WHERE appt_end IS NULL AND appt_time IS NOT NULL AND date_text IS NOT NULL""").fetchall():
            e = timezones.parse_window_end(r["date_text"])
            if e:
                c.execute("UPDATE stops SET appt_end = %s WHERE id = %s", (e, r["id"]))
                n += 1
        c.execute("INSERT INTO settings (key, value) VALUES ('windows_backfill_43b', %s) ON CONFLICT (key) DO NOTHING", (str(n),))
    return n


def backfill_missing_times() -> int:
    """v4.2.4, once: stops saved without a time whose printed date text has one the old reader missed
    (e.g. "10/09/2026 1500") get it now. Rate cons where Gemini left the time out need a re-read."""
    with db.conn() as c:
        if c.execute("SELECT 1 FROM settings WHERE key = 'times_backfill_424'").fetchone():
            return 0
        n = 0
        for r in c.execute("""SELECT id, date_text FROM stops
                               WHERE appt_time IS NULL AND date_text IS NOT NULL""").fetchall():
            t = timezones.parse_time(r["date_text"])
            if t:
                c.execute("UPDATE stops SET appt_time = %s WHERE id = %s", (t, r["id"]))
                n += 1
        c.execute("INSERT INTO settings (key, value) VALUES ('times_backfill_424', %s) ON CONFLICT (key) DO NOTHING", (str(n),))
    return n


def backfill_windows_533() -> int:
    """v5.3.3, once: stops whose printed text holds a window the old reader cut short (two stacked date/time lines,
    "11/02/2026 1600 11/03/2026 0700") get its end - the start date and time stay as they are. Loads edited by hand
    and loads more than 60 days old are left alone."""
    with db.conn() as c:
        if c.execute("SELECT 1 FROM settings WHERE key = 'windows_backfill_533'").fetchone():
            return 0
        n = 0
        for r in c.execute("""SELECT s.id, s.date_text, s.stop_date, s.appt_time FROM stops s JOIN loads l ON l.id = s.load_id
                               WHERE NOT l.edited AND s.appt_end IS NULL AND s.appt_end_date IS NULL
                                 AND s.date_text IS NOT NULL AND s.stop_date >= current_date - 60""").fetchall():
            w = apptimes.window({"date_text": r["date_text"], "stop_date": r["stop_date"]})
            if w["start_date"] != r["stop_date"] or not (w["end_time"] or w["end_date"]):
                continue
            end_date = w["end_date"] if w["end_date"] and w["end_date"] != r["stop_date"] else None
            c.execute("UPDATE stops SET appt_end = %s, appt_end_date = %s, appt_kind = %s WHERE id = %s",
                      (w["end_time"] if (r["appt_time"] or end_date) else None, end_date, w["kind"], r["id"]))
            n += 1
        c.execute("INSERT INTO settings (key, value) VALUES ('windows_backfill_533', %s) ON CONFLICT (key) DO NOTHING", (str(n),))
    return n
