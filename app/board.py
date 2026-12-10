"""
Today / week board: pickups and drops per day, Loaded / Delivered, late flags in each stop's
local time, and "who needs a load" per driver.
"""
import re
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from . import checks, config, db, timezones

OFFICE = config.APP_TIMEZONE
GRACE = timedelta(hours=2)
SHOW_EMPTY_TAGS = False         # v4.3: no "Needs a load / No load booked" tags on Week by driver (Today has them)
SLOTS_PER_DAY = 6               # Week by driver: each day is cut into 4-hour slots (office time)
MIN_SLOTS = 4                   # a bar is at least 16 hours wide, so its text can be read      # how long after the appointment a stop that isn't marked turns red

_LOADS = """
SELECT l.id, l.driver_id, l.driver, l.bill_number, l.status, l.loaded_at, l.delivered_at,
       COALESCE(l.truck_number, (SELECT t.unit_number FROM truck_assignments a JOIN trucks t ON t.id = a.truck_id
                                  WHERE a.driver_id = l.driver_id AND a.end_date IS NULL
                                  ORDER BY a.start_date DESC LIMIT 1)) AS truck_number,
       COALESCE(l.trailer_number, (SELECT t.trailer_number FROM trailer_assignments a JOIN trailers t ON t.id = a.trailer_id
                                    WHERE a.driver_id = l.driver_id AND a.end_date IS NULL
                                    ORDER BY a.start_date DESC LIMIT 1)) AS trailer_number,
       l.preloaded_trailer_number, l.preloaded_trailer_id, l.total_usd, l.extras_usd, l.lumper_usd,
       l.route_miles, l.rate_per_mile, l.trailer_swap, l.preload, l.yard_state, l.customer_ref,
       (SELECT t.trailer_number FROM trailer_assignments a JOIN trailers t ON t.id = a.trailer_id
         WHERE a.driver_id = l.driver_id AND a.end_date IS NULL ORDER BY a.start_date DESC LIMIT 1) AS cur_trailer_number,
       (SELECT max(x.d) FROM (
            -- the driver's other loads end on their drop day - or on the handoff day when he only does leg 1
            -- v4.5: a load delivered the same day but LATER than this one isn't "before" it (both are shown as they are)
            SELECT COALESCE(s2.handoff_date, o.drop_date) AS d,
                   CASE WHEN s2.handoff_date IS NULL THEN {DROP_TS} END AS ts
              FROM loads o LEFT JOIN load_splits s2 ON s2.load_id = o.id
             WHERE o.driver_id = l.driver_id AND o.id <> l.id
            UNION ALL
            SELECT o.drop_date, {DROP_TS} FROM loads o JOIN load_splits s2 ON s2.load_id = o.id
             WHERE s2.leg2_driver_id = l.driver_id AND o.id <> l.id) x
         WHERE x.d IS NOT NULL AND l.drop_date IS NOT NULL AND x.d <= l.drop_date
           AND NOT (x.d = l.drop_date AND x.ts IS NOT NULL AND x.ts > {DROP_TS_L})) AS prev_drop,
       l.pickup_date, l.drop_date, l.review_reasons,
       (SELECT fl.web_link FROM files fl WHERE fl.load_id = l.id AND fl.web_link IS NOT NULL
         ORDER BY fl.uploaded_at DESC NULLS LAST LIMIT 1) AS pdf_link,
       pu.location_name AS pu_name, pu.city AS pu_city, pu.state AS pu_state, pu.stop_date AS pu_day,
       pu.appt_time AS pu_time, pu.appt_end AS pu_end, pu.appt_end_date AS pu_end_date, pu.tz AS pu_tz, pu.address AS pu_address,
       dr.location_name AS dr_name, dr.city AS dr_city, dr.state AS dr_state, dr.stop_date AS dr_day,
       dr.appt_time AS dr_time, dr.appt_end AS dr_end, dr.tz AS dr_tz, dr.address AS dr_address,
       (SELECT count(*) FROM stops s WHERE s.load_id = l.id) AS n_stops,
       (SELECT count(*) FROM stops s WHERE s.load_id = l.id AND s.kind = 'pickup') AS n_pick,
       (SELECT count(*) FROM stops s WHERE s.load_id = l.id AND s.kind = 'drop') AS n_drop,
       (SELECT json_agg(json_build_object('kind', s.kind, 'city', s.city, 'state', s.state, 'address', s.address,
                                          'day', s.stop_date, 'time', s.appt_time, 'tz', s.tz) ORDER BY s.seq)
          FROM stops s WHERE s.load_id = l.id) AS stop_list,
       sp.handoff AS sp_handoff, sp.handoff_date AS sp_date, sp.leg1_done_at AS sp_done1,
       sp.leg2_driver_id AS sp_d2, sp.leg2_loaded_at AS sp_loaded2, sp.leg2_swap AS sp_swap2,
       (SELECT name FROM drivers WHERE id = sp.leg2_driver_id) AS sp_d2_name,
       (SELECT t.unit_number FROM truck_assignments a JOIN trucks t ON t.id = a.truck_id
         WHERE a.driver_id = sp.leg2_driver_id AND a.end_date IS NULL ORDER BY a.start_date DESC LIMIT 1) AS sp_d2_truck,
       (SELECT t.trailer_number FROM trailer_assignments a JOIN trailers t ON t.id = a.trailer_id
         WHERE a.driver_id = sp.leg2_driver_id AND a.end_date IS NULL ORDER BY a.start_date DESC LIMIT 1) AS sp_d2_trailer,
       (SELECT trailer_number FROM trailers WHERE id = sp.loaded_trailer_id) AS sp_loaded_trl,
       (SELECT trailer_number FROM trailers WHERE id = sp.empty_trailer_id) AS sp_empty_trl,
       sp.empty_later AS sp_later, sp.empty_trailer_id AS sp_eid
  FROM loads_ext l
  LEFT JOIN load_splits sp ON sp.load_id = l.id
  LEFT JOIN LATERAL (SELECT * FROM stops s WHERE s.load_id = l.id
                      ORDER BY (s.kind <> 'pickup'), s.seq LIMIT 1) pu ON TRUE
  LEFT JOIN LATERAL (SELECT * FROM stops s WHERE s.load_id = l.id
                      ORDER BY (s.kind <> 'drop'), s.seq DESC LIMIT 1) dr ON TRUE
"""


# Loads picked up before the board start date are history: never on Today or the week boards,
# even if someone marked them Loaded / Delivered. ("Who needs a load" still uses them.)
# v4.5: the real time of a load's last delivery (NULL when it has no appointment time)
def _drop_ts(alias: str) -> str:
    tz = OFFICE.replace("'", "")
    return (f"(SELECT CASE WHEN s.appt_time IS NOT NULL THEN (s.stop_date + s.appt_time) AT TIME ZONE COALESCE(s.tz, '{tz}') END"
            f" FROM stops s WHERE s.load_id = {alias}.id AND s.kind = 'drop' AND s.stop_date IS NOT NULL ORDER BY s.seq DESC LIMIT 1)")


_LOADS = _LOADS.replace("{DROP_TS}", _drop_ts("o")).replace("{DROP_TS_L}", _drop_ts("l"))

ON_BOARD = """(l.pickup_date IS NULL OR l.pickup_date >=
                 COALESCE((SELECT value::date FROM settings WHERE key = 'board_start'), DATE '1900-01-01'))"""

# The status buttons above the lists. A load can match several (a preloaded load is also Booked).
FILTERS = (("booked", "Booked"), ("loaded", "Loaded"), ("delivered", "Delivered"),
           ("preloaded", "Preloaded"), ("unassigned", "Unassigned"))


def matches(l: dict, key: str) -> bool:
    if key == "preloaded":
        return bool(l.get("preloaded_trailer_id")) and l["status"] == "booked"
    if key == "unassigned":
        return l["driver_id"] is None
    return l["status"] == key


def today() -> date:
    return datetime.now(ZoneInfo(OFFICE)).date()


_SMALL = {"of", "the", "de", "la", "and"}


def nice_city(city: str | None) -> str | None:
    """'GREAT FALLS' / 'great falls' -> 'Great Falls' (narrower, and every row looks the same).
    Mixed-case names from the rate con ('McAllen', 'DeKalb') are kept as they are."""
    if not city or not (city.isupper() or city.islower()):
        return city
    def word(w: str, first: bool) -> str:
        lw = w.lower()
        if not first and lw in _SMALL:
            return lw
        parts = re.split(r"([-'.])", lw)        # Winston-Salem, O'Fallon, St.
        return "".join(x[:1].upper() + x[1:] if x and x not in "-'." else x for x in parts)
    words = city.split()
    return " ".join(word(w, i == 0) for i, w in enumerate(words))


def _city(city, state, address=None) -> tuple:
    """City and state of a stop; when Gemini didn't save the city, take it from the address."""
    if not city:
        city, state = checks.city_state(address)
    return nice_city(city.strip()) if city else city, (state or "").upper() or state


def _place(city, state, address=None) -> str:
    """'Denver, CO'. Never the customer name: if no city can be found, a dash."""
    city, state = _city(city, state, address)
    if city and state:
        return f"{city}, {state}"
    return city or "—"


def _pl(l: dict, p: str) -> str:
    """Place of the pickup ('pu') or drop ('dr') of a row: a split leg's handoff is shown as typed ("YARD")."""
    return l.get(f"{p}_fixed") or _place(l[f"{p}_city"], l[f"{p}_state"], l[f"{p}_address"])


def _pcity(l: dict, p: str) -> str:
    """Just the city, for the narrow week bars."""
    return l.get(f"{p}_fixed") or _city(l[f"{p}_city"], l[f"{p}_state"], l[f"{p}_address"])[0] or "?"


def _sday(st: dict):
    return date.fromisoformat(str(st["day"])[:10]) if st.get("day") else None


def expand(rows) -> list[dict]:
    """
    One board row per load - or two for a split load: leg 1 (the load's driver, pickup → handoff) and
    leg 2 (the leg 2 driver or nobody, handoff → delivery). Each row gets a `key` ("12", "12-1", "12-2")
    and the URLs its buttons post to.
    """
    out = []
    for r in rows:
        r = dict(r)
        lid = r["id"]
        if not r.get("sp_handoff"):
            a = r["pu_day"] or r["pickup_date"]
            b = r["dr_day"] or r["drop_date"] or a
            days = [a + timedelta(days=i) for i in range(min((b - a).days, 13) + 1)] if a and b and b >= a else []
            out.append({**r, "leg": None, "key": str(lid), "status_url": f"/loads/{lid}/status",
                        "assign_url": f"/loads/{lid}/assign", "split_days": days, "split_default": 1 if len(days) > 1 else 0,
                        "can_split": bool(days) and r["driver_id"] is not None and r["status"] in ("booked", "loaded")})
            continue
        h, d = r["sp_handoff"], r["sp_date"]
        stops = r.get("stop_list") or []
        drops = [x for x in stops if x["kind"] == "drop"]
        early = [x for x in drops if _sday(x) and _sday(x) < d]          # delivered by leg 1 before the handoff
        rest = [x for x in drops if x not in early] or drops[-1:]
        hand = {"kind": "drop", "city": None, "state": None, "address": None, "day": d.isoformat(), "time": None, "tz": None, "fixed": h}
        base = {**r, "status_url": None, "can_split": False, "split_handoff": h, "split_date": d,
                "sp_last_drop": r["dr_day"] or r["drop_date"]}
        # leg 1: the load's driver; Loaded = picked up, Delivered = dropped at the handoff
        s1 = "delivered" if (r["sp_done1"] or r["delivered_at"]) else r["status"]
        if s1 == "delivered" and r["status"] == "old":
            s1 = "old"
        leg1 = {**base, "leg": 1, "key": f"{lid}-1", "status": s1, "delivered_at": r["sp_done1"] or r["delivered_at"],
                "status_url": f"/loads/{lid}/leg/1/status", "assign_url": None,
                "stop_list": [x for x in stops if x["kind"] == "pickup"] + early + [hand],
                "n_drop": len(early) + 1,
                "dr_fixed": h, "dr_name": h, "dr_city": None, "dr_state": None, "dr_address": None,
                "dr_day": d, "dr_time": None, "dr_end": None, "dr_tz": None, "drop_date": d,
                "other_driver": r["sp_d2_name"], "leg2_moving": bool(r["sp_loaded2"] or r["delivered_at"]),
                "empty_later": bool(r["sp_later"]) and not r["sp_done1"],
                "empty_text": ("not decided yet" if r["sp_later"] else (r["sp_empty_trl"] or "no trailer")),
                "empty_editable": not r["sp_done1"]}
        # leg 2: hooks the loaded trailer at the handoff and delivers
        s2 = "delivered" if r["delivered_at"] else ("loaded" if r["sp_loaded2"] else "booked")
        trl = r["sp_loaded_trl"] or r["trailer_number"]
        leg2 = {**base, "leg": 2, "key": f"{lid}-2", "status": s2, "loaded_at": r["sp_loaded2"],
                "status_url": f"/loads/{lid}/leg/2/status", "assign_url": f"/loads/{lid}/leg/2/assign",
                "driver_id": r["sp_d2"], "driver": r["sp_d2_name"] or "Unassigned",
                "truck_number": r["sp_d2_truck"] if r["sp_d2"] else None,
                "trailer_number": trl if s2 == "booked" else (r["sp_d2_trailer"] or trl),
                "cur_trailer_number": r["sp_d2_trailer"], "preloaded_trailer_id": None,
                "preloaded_trailer_number": trl, "leg_pre": bool(trl) and s2 == "booked",
                "trailer_swap": None, "prev_drop": None,
                "stop_list": [{**hand, "kind": "pickup"}] + rest, "n_pick": 1, "n_drop": len(rest),
                "pu_fixed": h, "pu_name": h, "pu_city": None, "pu_state": None, "pu_address": None,
                "pu_day": d, "pu_time": None, "pu_end": None, "pu_tz": None, "pickup_date": d,
                "other_driver": r["driver"], "leg2_moving": bool(r["sp_loaded2"] or r["delivered_at"])}
        out += [leg1, leg2]
    return out


def _rel(delta: timedelta) -> str:
    mins = int(abs(delta.total_seconds()) // 60)
    if mins < 1:
        return "now"
    txt = f"{mins} min" if mins < 60 else (f"{mins // 60} h {mins % 60:02d} min" if mins < 600 else f"{mins // 60} h")
    if mins >= 60 * 24:
        txt = f"{mins // (60 * 24)} d"
    return f"in {txt}" if delta.total_seconds() > 0 else f"{txt} ago"


def _when(l: dict, p: str) -> str:
    """'Thu 10/08 · 9:00 AM CT' for the pickup ('pu') or drop ('dr') stop."""
    day = l[f"{p}_day"] or (l["pickup_date"] if p == "pu" else l["drop_date"])
    if not day:
        return "no date"
    if not l[f"{p}_time"]:
        return f"{day:%a %m/%d} · no time"
    appt = timezones.local_dt(day, l[f"{p}_time"], l[f"{p}_tz"] or None, OFFICE)
    return f"{day:%a %m/%d} · {timezones.fmt_time(l[p + '_time'])} {timezones.short_name(appt)}"


def _stop_when(st: dict) -> str:
    """'Tue 10/06 · 3:00 PM CT' for one stop (from the stops json)."""
    if not st.get("day"):
        return "no date"
    day = date.fromisoformat(str(st["day"])[:10])
    if not st.get("time"):
        return f"{day:%a %m/%d} · no time"
    t = time.fromisoformat(str(st["time"])[:8])
    appt = timezones.local_dt(day, t, st.get("tz") or None, OFFICE)
    return f"{day:%a %m/%d} · {timezones.fmt_time(t)} {timezones.short_name(appt)}"


def _stops(l: dict, kind: str) -> tuple[list, str]:
    """Every stop for the open panel (P1, P2… D1…, the row's own stop marked) and the '+1 pick' tag."""
    raw = l.get("stop_list") or []
    out, np_, nd = [], 0, 0
    for st in raw:
        if st["kind"] == "pickup":
            np_ += 1
            lbl = f"P{np_}"
        else:
            nd += 1
            lbl = f"D{nd}"
        out.append({"kind": st["kind"], "label": lbl,
                    "place": st.get("fixed") or _place(st.get("city"), st.get("state"), st.get("address")),
                    "when": _stop_when(st), "handoff": bool(st.get("fixed"))})
    if len(out) <= 2:
        for x in out:
            x["label"] = x["label"][0]
    if out:
        mine = next((x for x in out if x["kind"] == "pickup"), None) if kind == "pickup" else \
            next((x for x in reversed(out) if x["kind"] == "drop"), None)
        if mine and len(out) > 2:
            mine["here"] = True
    extra = ((l.get("n_pick") or 0) if kind == "pickup" else (l.get("n_drop") or 0)) - 1
    tag = "" if extra < 1 else f"+{extra} " + (("pick" if extra == 1 else "picks") if kind == "pickup" else ("drop" if extra == 1 else "drops"))
    return out, tag


def hook_day(l: dict) -> date | None:
    """A preloaded load waits until its driver drops the load before it: that drop day is when he hooks
    the trailer. None when the driver is free on the pickup day anyway (or it isn't a waiting preload)."""
    if not (l.get("preloaded_trailer_id") and l["status"] == "booked" and l["driver_id"]):
        return None
    pu = l.get("pu_day") or l.get("pickup_date")
    prev = l.get("prev_drop")
    return prev if (pu and prev and prev > pu) else None


def _event(l: dict, kind: str, now: datetime) -> dict | None:
    p = "pu" if kind == "pickup" else "dr"
    day = l[f"{p}_day"] or (l["pickup_date"] if kind == "pickup" else l["drop_date"])
    if not day:
        return None
    zone = l[f"{p}_tz"] or None
    appt = timezones.local_dt(day, l[f"{p}_time"], zone, OFFICE)
    # v4.5.4: a preload stays on its scheduled day (no more moving it to the day the driver hooks it). It isn't late
    # while it waits for its driver - only after the day he should have hooked it (the day of his earlier drop).
    hook = hook_day(l) if kind == "pickup" else None
    # v4.2.5: a stop with an appointment time turns red only 2 hours after it (a stop with no time: after its day ends)
    grace = GRACE if l[f"{p}_time"] else timedelta(0)
    # v4.5: an appointment window ("08:00-14:00") is late only after its end
    w_end = timezones.window_end_dt(appt, l.get(f"{p}_end")) if l[f"{p}_time"] else None
    due = w_end or appt
    passed = due is not None and now >= due + grace
    if hook:
        passed = now >= timezones.local_dt(hook + timedelta(days=1), None, zone, OFFICE)
    if kind == "pickup":
        problem = l["status"] == "booked" and passed and l["driver_id"] is not None
        alert = "Pickup time passed, not loaded" if problem else ""
    else:
        problem = l["status"] == "loaded" and passed
        alert = "Drop time passed, not delivered" if problem else ""
    local_now = now.astimezone(appt.tzinfo) if appt else None
    if hook:
        time_label = (f"{timezones.fmt_time(l[p + '_time'])} {timezones.short_name(appt)}" if l[f"{p}_time"] else "No time")
        note = f"preloaded · hooked {hook.strftime('%a')} after his drop"
        if problem:
            note = "preloaded · hook day passed, not loaded"
    elif l[f"{p}_time"]:
        time_label = (f"{timezones.fmt_time(l[p + '_time'])}–{timezones.fmt_time(l[p + '_end'])} {timezones.short_name(appt)}" if w_end
                      else f"{timezones.fmt_time(l[p + '_time'])} {timezones.short_name(appt)}")
        note = _rel(appt - now) if not (w_end and appt <= now < w_end) else f"window open · ends {_rel(w_end - now)}"
        if problem:
            note = f"{note} · now {local_now.strftime('%I:%M %p').lstrip('0')} there"
        elif now >= due and not ((kind == "pickup" and l["status"] != "booked") or (kind == "drop" and l["status"] == "delivered")):
            red_at = due + grace
            note = f"{note} · turns red at {red_at.strftime('%I:%M %p').lstrip('0')} {timezones.short_name(red_at)}"
    else:
        time_label, note = "No time", ""
    done = (kind == "pickup" and l["status"] in ("loaded", "delivered")) or (kind == "drop" and l["status"] == "delivered")
    if done:
        when = l["loaded_at"] if kind == "pickup" else l["delivered_at"]
        if when and appt:
            note = f"marked {when.astimezone(appt.tzinfo).strftime('%a %I:%M %p').replace(' 0', ' ')}"
    return {
        **l, "kind": kind, "day": day, "appt": appt, "time_label": time_label, "note": note,
        "problem": problem, "alert": alert, "done": done,
        "place": _pl(l, p),
        "facility": l[f"{p}_name"],
        "pu_place": _pl(l, "pu"), "pu_when": _when(l, "pu"),
        "dr_place": _pl(l, "dr"), "dr_when": _when(l, "dr"),
        "preloaded": bool(l.get("preloaded_trailer_id") or l.get("leg_pre")) and l["status"] == "booked",
        "stops_all": _stops(l, kind)[0], "more_tag": _stops(l, kind)[1],
        "hook": hook, "today_iso": today().isoformat(),
        "route": f"{_pl(l, 'pu')} → {_pl(l, 'dr')}",
        "action": ("loaded" if l["status"] == "booked" else "delivered" if l["status"] == "loaded" else "booked"),
        "primary": (kind == "pickup" and l["status"] == "booked") or (kind == "drop" and l["status"] == "loaded"),
    }


def events(start: date, end: date, driver_id: int | None = None, mode: str = "one") -> list[dict]:
    """Pickups and drops with a date in [start, end), sorted by day and time.
    mode "one": each load once (Booked on its pickup day, Loaded / Delivered on its drop day);
    "pickup" / "drop": every load on its pickup / drop day (calendar)."""
    now = datetime.now(timezone.utc)
    where = """WHERE ((COALESCE(pu.stop_date, l.pickup_date) >= %(s)s AND COALESCE(pu.stop_date, l.pickup_date) < %(e)s)
                   OR (COALESCE(dr.stop_date, l.drop_date) >= %(s)s AND COALESCE(dr.stop_date, l.drop_date) < %(e)s))"""
    where += " AND " + ON_BOARD
    args = {"s": start, "e": end}
    # a split load's legs lie inside the load's own pickup..drop, and leg 2 can belong to another driver
    where = f"""WHERE ({where[6:]} OR (sp.load_id IS NOT NULL
                   AND COALESCE(pu.stop_date, l.pickup_date) < %(e)s AND COALESCE(dr.stop_date, l.drop_date) >= %(s)s
                   AND {ON_BOARD}))"""
    if driver_id:
        where += " AND (l.driver_id = %(d)s OR sp.leg2_driver_id = %(d)s)"
        args["d"] = driver_id
    with db.conn() as c:
        loads = expand(c.execute(_LOADS + where, args).fetchall())
    out = []
    for l in loads:
        if driver_id and l["driver_id"] != driver_id:
            continue
        # One load, one place. v4.6.3: it stays on its pickup day even after it's marked Loaded / Delivered (the Show
        # filter picks what you see); the row then shows the delivery (where, the drop day and time, late or not).
        kind = mode if mode in ("pickup", "drop") else ("pickup" if l["status"] in ("booked", "old") else "drop")
        ev = _event(l, kind, now)
        if ev and mode == "one" and kind == "drop":
            pu = _event(l, "pickup", now)
            if pu and pu["day"] != ev["day"] and pu["day"] >= start:   # (a pickup before the window: keep the drop day)
                ev["time_label"] = f"{ev['day']:%a %m/%d} · {ev['time_label']}"
                ev["drop_day"], ev["day"], ev["sort_appt"] = ev["day"], pu["day"], pu["appt"]
        if ev and start <= ev["day"] < end:
            out.append(ev)
    far = datetime(9999, 1, 1, tzinfo=timezone.utc)
    out.sort(key=lambda e: (e["day"], e.get("sort_appt") or e["appt"] or far, e["kind"] != "drop", e["driver"] or ""))
    return out


CAL_COLORS = ("#7c3aed", "#0891b2", "#16a34a", "#ea580c", "#db2777", "#ca8a04", "#2563eb", "#dc2626", "#0d9488",
              "#9333ea", "#65a30d", "#c2410c", "#475569")


def calendar(month: date, driver_id: int | None = None, mode: str = "one") -> dict:
    """Month calendar (weeks Monday-Sunday): days with their pickups / drops, and a color per driver."""
    first = month.replace(day=1)
    nxt = (first + timedelta(days=32)).replace(day=1)
    start = first - timedelta(days=first.weekday())
    end = nxt + timedelta(days=(7 - nxt.weekday()) % 7)
    evs = events(start, end, driver_id, mode)
    with db.conn() as c:
        drivers = c.execute("SELECT id, name FROM drivers WHERE active ORDER BY name").fetchall()
    color = {d["id"]: CAL_COLORS[i % len(CAL_COLORS)] for i, d in enumerate(drivers)}
    by_day: dict = {}
    for e in evs:
        by_day.setdefault(e["day"], []).append({**e, "color": color.get(e["driver_id"], "#9ca3af")})
    t = today()
    days = []
    d = start
    while d < end:
        days.append({"date": d, "in_month": first <= d < nxt, "today": d == t, "past": d < t, "events": by_day.get(d, [])})
        d += timedelta(days=1)
    month_loads = {e["key"] for e in evs if first <= e["day"] < nxt}
    money = sum((e["total_usd"] or 0) for e in evs if first <= e["day"] < nxt and e["key"] in month_loads and e.get("leg") != 2)
    return {"first": first, "prev": (first - timedelta(days=1)).replace(day=1), "next": nxt, "days": days,
            "drivers": [{**d, "color": color[d["id"]]} for d in drivers], "loads": len(month_loads), "money": money}


def problems() -> list[dict]:
    """Late pickups and overdue drops from the last 14 days (anything not marked yet)."""
    t = today()
    return [e for e in events(t - timedelta(days=14), t + timedelta(days=1)) if e["problem"]]


AWAY_REASONS = ("Vacation", "Home time", "Truck in shop", "Other")


def away_text(a: dict) -> str:
    """'Vacation · back Mon 10/26' / 'Away · back: not sure yet'."""
    back = f"back {a['back_on']:%a %m/%d}" if a.get("back_on") else "back: not sure yet"
    return f"{a.get('reason') or 'Away'} · {back}"


def away_on(day: date) -> dict:
    """Drivers away on `day` -> {driver_id: away row (+ name, text)}."""
    with db.conn() as c:
        rows = c.execute("""SELECT a.*, d.name FROM driver_away a JOIN drivers d ON d.id = a.driver_id
                             WHERE a.start_date <= %(d)s AND (a.back_on IS NULL OR a.back_on > %(d)s)
                             ORDER BY a.start_date""", {"d": day}).fetchall()
    return {r["driver_id"]: {**r, "text": away_text(r)} for r in rows}


def away_between(start: date, end: date) -> dict:
    """Away periods touching [start, end) -> {driver_id: [rows]}."""
    with db.conn() as c:
        rows = c.execute("""SELECT * FROM driver_away WHERE start_date < %(e)s AND (back_on IS NULL OR back_on > %(s)s)
                             ORDER BY start_date""", {"s": start, "e": end}).fetchall()
    out: dict = {}
    for r in rows:
        out.setdefault(r["driver_id"], []).append({**r, "text": away_text(r)})
    return out


def driver_away(driver_id: int) -> dict | None:
    """The driver's current or next away period (for his page)."""
    with db.conn() as c:
        r = c.execute("""SELECT * FROM driver_away WHERE driver_id = %s AND (back_on IS NULL OR back_on > %s)
                          ORDER BY start_date LIMIT 1""", (driver_id, today())).fetchone()
    return {**r, "text": away_text(r), "now": r["start_date"] <= today()} if r else None


def needs() -> list[dict]:
    """Per active driver: when and where they become empty, worst first."""
    t = today()
    away = away_on(t)
    with db.conn() as c:
        drivers = [d for d in c.execute("SELECT id, name FROM drivers WHERE active ORDER BY name").fetchall()
                   if d["id"] not in away]      # drivers who are away don't need a load
        last = {r["driver_id"]: {**r, "key": str(r["id"])} for r in c.execute(
            _LOADS.replace("SELECT l.id,", "SELECT DISTINCT ON (l.driver_id) l.id,", 1)
            + " WHERE l.driver_id IS NOT NULL AND COALESCE(dr.stop_date, l.drop_date) IS NOT NULL AND sp.load_id IS NULL"
            + " ORDER BY l.driver_id, COALESCE(dr.stop_date, l.drop_date) DESC, l.id DESC").fetchall()}
        # legs of split loads: leg 1 ends at the handoff, leg 2 at the delivery
        for g in expand(c.execute(_LOADS + " WHERE sp.load_id IS NOT NULL").fetchall()):
            day = g["dr_day"] or g["drop_date"]
            if g["driver_id"] is None or not day:
                continue
            cur = last.get(g["driver_id"])
            cday = cur and (cur["dr_day"] or cur["drop_date"])
            if not cur or day > cday or (day == cday and g["id"] > cur["id"]):
                last[g["driver_id"]] = g
    out = []
    for d in drivers:
        l = last.get(d["id"])
        if not l:
            out.append({"driver_id": d["id"], "name": d["name"], "level": "red", "tag": "No loads yet",
                        "text": "No loads in the app", "truck": None, "sort": (0, date.min)})
            continue
        day = l["dr_day"] or l["drop_date"]
        where = _pl(l, "dr")
        if day < t:
            level, tag, text = "red", "No load booked", f"Empty since {day:%a %m/%d} in {where}"
        elif day <= t + timedelta(days=1):
            label = "today" if day == t else "tomorrow"
            level, tag, text = "amber", "Needs a load", f"Empty {label} ({day:%a}) in {where}"
        else:
            level, tag, text = "ok", f"Booked thru {day:%a}", f"Empty {day:%a %m/%d} in {where}"
        out.append({"driver_id": d["id"], "name": d["name"], "level": level, "tag": tag, "text": text,
                    "truck": l["truck_number"], "load_id": l["id"], "key": l["key"], "sort": ({"red": 0, "amber": 1, "ok": 2}[level], day)})
    out.sort(key=lambda x: x["sort"])
    return out


def driver_week(driver_id: int, monday: date) -> list[dict]:
    """A driver's loads picked up in the week starting on `monday`, with first city → last city."""
    with db.conn() as c:
        rows = expand(c.execute(_LOADS + """ WHERE (l.driver_id = %(d)s OR sp.leg2_driver_id = %(d)s)
                                             AND l.pickup_date < %(e)s AND COALESCE(l.drop_date, l.pickup_date) >= %(s)s
                                           ORDER BY l.pickup_date, l.id""",
                                {"d": driver_id, "s": monday, "e": monday + timedelta(days=7)}).fetchall())
    rows = [r for r in rows if r["driver_id"] == driver_id and r["pickup_date"]
            and monday <= r["pickup_date"] < monday + timedelta(days=7)]
    rows.sort(key=lambda r: (r["pickup_date"], r["id"], r["leg"] or 0))
    # money stays with the load's driver (leg 1), like in Reports
    return [{**r, "route": f"{_pl(r, 'pu')} → {_pl(r, 'dr')}",
             **({"total_usd": None, "route_miles": None} if r["leg"] == 2 else {})} for r in rows]


def driver_loads(driver_id: int) -> list[dict]:
    """Every load of a driver (both legs he drives of split loads), newest pickup first."""
    with db.conn() as c:
        rows = expand(c.execute(_LOADS + " WHERE l.driver_id = %(d)s OR sp.leg2_driver_id = %(d)s",
                                {"d": driver_id}).fetchall())
    rows = [r for r in rows if r["driver_id"] == driver_id]
    rows.sort(key=lambda r: (r["pickup_date"] or date.min, r["id"], r["leg"] or 0), reverse=True)
    return [{**r, "route": f"{_pl(r, 'pu')} → {_pl(r, 'dr')}",
             **({"total_usd": None, "route_miles": None} if r["leg"] == 2 else {})} for r in rows]


def unassigned(limit: int = 8) -> list[dict]:
    with db.conn() as c:
        rows = expand(c.execute(_LOADS + " WHERE l.driver_id IS NULL OR (sp.load_id IS NOT NULL AND sp.leg2_driver_id IS NULL)"
                                " ORDER BY COALESCE(pu.stop_date, l.pickup_date) NULLS LAST, l.id LIMIT %s", (limit,)).fetchall())
    rows = [r for r in rows if r["driver_id"] is None]
    rows.sort(key=lambda r: (r["pu_day"] or r["pickup_date"] or date.max, r["id"]))
    return [{**r, "pu_place": _pcity(r, "pu"), "dr_place": _pcity(r, "dr")} for r in rows[:limit]]


def week_days(anchor: date) -> list[date]:
    start = anchor - timedelta(days=anchor.weekday())
    return [start + timedelta(days=i) for i in range(7)]


def _day(d: date, start: date, end: date) -> str:
    """'Thu' inside the shown week, 'Thu 10/01' outside it (so last week's Thu isn't mistaken for this one)."""
    return f"{d:%a}" if start <= d < end else f"{d:%a %m/%d}"


def lanes(days: list[date]) -> list[dict]:
    """Week by driver: one lane per active driver (+ Unassigned), bars from pickup day to drop day."""
    start, end = days[0], days[-1] + timedelta(days=1)
    now = datetime.now(timezone.utc)
    with db.conn() as c:
        drivers = c.execute("SELECT id, name FROM drivers WHERE active ORDER BY name").fetchall()
        loads = c.execute(_LOADS + """ WHERE COALESCE(pu.stop_date, l.pickup_date) < %(e)s
                                         AND COALESCE(dr.stop_date, l.drop_date, pu.stop_date, l.pickup_date) >= %(s)s
                                         AND """ + ON_BOARD + """
                                       ORDER BY COALESCE(pu.stop_date, l.pickup_date)""",
                          {"s": start, "e": end}).fetchall()
    loads = [l for l in expand(loads) if (l["pu_day"] or l["pickup_date"]) and (l["pu_day"] or l["pickup_date"]) < end
             and (l["dr_day"] or l["drop_date"] or l["pu_day"] or l["pickup_date"]) >= start]
    need = {n["driver_id"]: n for n in needs()}
    # drivers away (vacation...): hidden unless they still have a load this week; grey block over their days off
    ref_day = today() if start <= today() < end else start
    away_now = away_on(ref_day)
    away_periods = away_between(start, end)
    with db.conn() as c:
        cur = c.execute("""SELECT d.id,
               (SELECT t.unit_number FROM truck_assignments a JOIN trucks t ON t.id = a.truck_id
                 WHERE a.driver_id = d.id AND a.end_date IS NULL ORDER BY a.start_date DESC LIMIT 1) AS truck,
               (SELECT t.trailer_number FROM trailer_assignments a JOIN trailers t ON t.id = a.trailer_id
                 WHERE a.driver_id = d.id AND a.end_date IS NULL ORDER BY a.start_date DESC LIMIT 1) AS trailer
            FROM drivers d WHERE d.active""").fetchall()
    equip = {r["id"]: f"{r['truck'] or '—'} / {r['trailer'] or '—'}" for r in cur if r["truck"] or r["trailer"]}
    by_driver: dict = {}
    for l in loads:
        by_driver.setdefault(l["driver_id"], []).append(l)
    rows = [(d["id"], d["name"]) for d in drivers]
    if by_driver.get(None):
        rows.append((None, "Unassigned"))
    out = []
    SPD = SLOTS_PER_DAY
    last_half = 7 * SPD - 1                 # last slot of the week (the name is kept from the half-day layout)
    office = ZoneInfo(OFFICE)
    def slot(dt):
        """Slot (4 hours each, office time) of a datetime; -1 = before the week, last+1 = after it."""
        d = dt.astimezone(office)
        if d.date() < start:
            return -1
        if d.date() >= end:
            return last_half + 1
        return (d.date() - start).days * SPD + d.hour // (24 // SPD)
    def at(d, t, tz):
        return timezones.local_dt(d, t, tz or None, OFFICE).astimezone(office)
    def morning(d):
        return datetime.combine(d, time(8, 0), office)
    for did, name in rows:
        # Bars are placed by their real pickup and delivery times (office time), in 4-hour slots. A load that
        # picks up after the previous one delivers goes on the same line - even on the same day; the day is
        # cut where the times are. Stops with no time: a drop counts as the morning, a pickup as the morning
        # too, or right after the previous drop on that day. Loads that really overlap go on another line.
        bars, ends, waits = [], [], []    # ends[row] = last slot used on that line
        row_end: dict = {}                # row -> real end (datetime) of its last bar
        row_last: dict = {}               # row -> its last bar
        def real_start(x):
            sw_ = x.get("trailer_swap") or {}
            if sw_.get("on_pickup") and x["status"] != "booked":
                return date.fromisoformat(sw_["start"])
            return x["pu_day"] or x["pickup_date"] or date.max
        def start_key(x):
            d = real_start(x)
            t = x["pu_time"] if (d == (x["pu_day"] or x["pickup_date"]) and x["pu_time"]) else time(12, 0)
            return (d, t, x["id"], x["leg"] or 0)
        mine = sorted(by_driver.get(did, []), key=start_key)
        for l in mine:
            a = l["pu_day"] or l["pickup_date"]
            b = l["dr_day"] or l["drop_date"] or a
            if not a:
                continue
            # v4.5.4: a preload keeps its scheduled pickup day - it simply overlaps the load the driver is still on
            hook = hook_day(l)
            is_pre = bool(l.get("preloaded_trailer_id")) and l["status"] == "booked"
            sw = l.get("trailer_swap") or {}
            picked = None
            if not hook and sw.get("on_pickup") and l["status"] != "booked":
                picked = date.fromisoformat(sw["start"])      # preloaded: the bar starts when it was really picked up
                a = picked
            if a >= end:
                continue    # starts after this week (e.g. a preload hooked next Monday): only its waiting strip shows
            # real start: the pickup time; a hooked preload / a pickup with no time starts after his drop that day
            prev_same_day = [x["_re"] for x in bars if x["_re"].date() == a]
            if (picked or not l["pu_time"]) and prev_same_day and not is_pre:
                rs = max(prev_same_day)
            elif picked:
                rs = datetime.combine(a, time(12, 0), office)
            elif l["pu_time"]:
                rs = at(a, l["pu_time"], l["pu_tz"])
                # v4.3: a pickup window ("7:00 AM-2:00 PM") starts after the driver's earlier delivery when that
                # delivery is still inside the window - not an overlap
                w_end = timezones.window_end_dt(timezones.local_dt(a, l["pu_time"], l["pu_tz"] or None, OFFICE), l.get("pu_end"),
                                                l.get("pu_end_date"))
                busy_until = max((x["_re"] for x in bars if x["_re"] > rs), default=None)
                if w_end and busy_until and busy_until <= w_end:
                    rs = busy_until
            else:
                rs = morning(a)
            re_ = at(b, l["dr_time"], l["dr_tz"]) if l["dr_time"] else morning(b)
            if re_ < rs:
                re_ = rs + timedelta(hours=4)
            h_a = min(max(slot(rs), 0), last_half)
            h_b = min(slot(re_), last_half)
            h_b = max(h_b, h_a)                         # never wider than the week, never backwards
            if slot(rs) >= 0 and slot(re_) <= last_half and h_b - h_a + 1 < MIN_SLOTS:
                h_b = min(h_a + MIN_SLOTS - 1, last_half)   # wide enough to read
            # a line where the last load is delivered before this one is picked up
            row = next((r for r in range(len(ends)) if row_end[r] <= rs), None)
            overlap = None
            if row is not None:
                prev = row_last[row]
                if prev["_h_b"] >= h_a:                 # same slot area: shorten the earlier bar, else start a bit later
                    if h_a - 1 >= prev["_h_a"] + 1:
                        prev["_h_b"] = h_a - 1
                    else:
                        h_a = prev["_h_b"] + 1
                        h_b = max(h_b, min(h_a + 1, last_half))
                if h_a > last_half:
                    row = None
            if row is None:
                clash = [x for x in bars if x["_rs"] < re_ and rs < x["_re"]]
                if clash and not is_pre and not any(x.get("_pre") for x in clash):
                    overlap = clash[0]["route"]     # a preload overlapping is expected: not flagged
                ends.append(h_b)
                row = len(ends) - 1
            else:
                ends[row] = h_b
            row_end[row] = re_
            pu, dr = _event(l, "pickup", now), _event(l, "drop", now)
            ev = _event(l, "pickup" if l["status"] in ("booked", "old") else "drop", now)

            def short(e, d):
                t = e["time_label"] if e and e["time_label"] != "No time" else ""
                return f"{_day(d, start, end)}{(' ' + t) if t else ''}"
            bar = {**l, "_h_a": h_a, "_h_b": h_b, "_rs": rs, "_re": re_, "row": row + 1, "ev": ev, "overlap": overlap, "_pre": is_pre, "pre": is_pre,
                   "hook": hook,
                   "when": f"P {short(pu, a)} · D {short(dr, b)}" + (f" · hooked {_day(hook, start, end)}" if hook else ""),
                   "more_tag": ev["more_tag"] if ev else "",
                   "route": f"{_pcity(l, 'pu')} → {_pcity(l, 'dr')}",
                   "pu_label": f"{_day(a, start, end)} {pu['time_label']}" if pu else "",
                   "dr_label": f"{_day(b, start, end)} {dr['time_label']}" if dr else "",
                   "problem": bool((pu and pu["problem"]) or (dr and dr["problem"])),
                   "alert": (pu and pu["alert"]) or (dr and dr["alert"]) or "",
                   "action": pu["action"] if pu else "loaded"}
            bars.append(bar)
            row_last[row] = bar
        if overlap_marks := [x for x in bars if x["overlap"]]:
            for x in overlap_marks:      # mark the other load of the pair too
                for y in bars:
                    if y is not x and y["route"] == x["overlap"] and not y["overlap"] and y["_rs"] < x["_re"] and x["_rs"] < y["_re"]:
                        y["overlap"] = x["route"]
        for x in bars:
            x["col"], x["span"], x["h_b"] = x["_h_a"] + 2, x["_h_b"] - x["_h_a"] + 1, x["_h_b"]
        def busy_any(r, h0, h1):
            return any(x["row"] == r and not (x["col"] - 2 + x["span"] - 1 < h0 or x["col"] - 2 > h1) for x in bars + strips)
        strips = []
        for w in waits:
            hb = next((x for x in bars if x["key"] == w["load"]["key"]), None)
            w["to"] = min(hb["col"] - 3 if hb else ((w["hook"] - start).days * SPD + SPD - 1), last_half)
            if w["to"] < w["from"]:
                continue
            bar_row = hb["row"] if hb else 1
            cands = [bar_row + 1] + list(range(1, len(ends) + 2))
            r = next(r for r in cands if r >= 1 and not busy_any(r, w["from"], w["to"]))
            if r > len(ends):
                ends.append(w["to"])
            strips.append({"col": w["from"] + 2, "span": max(1, w["to"] - w["from"] + 1), "row": r,
                           "trailer": w["load"]["preloaded_trailer_number"],
                           "day": _day(w["load"]["pu_day"] or w["load"]["pickup_date"], start, end)})
        # split loads: leg 1 left the loaded trailer at the handoff - it waits there until leg 2 hooks it
        for x in [b for b in bars if b["leg"] == 1 and not b["leg2_moving"]]:
            f = x["h_b"] + 1
            last_drop = x["sp_last_drop"]
            t_ = last_half if not last_drop or last_drop >= end else (last_drop - start).days * SPD + 2
            if f > last_half or t_ < f:
                continue
            t_ = max(f, min(t_, f + 3 * SPD - 1))
            r = next(r for r in [x["row"]] + list(range(1, len(ends) + 2)) if r >= 1 and not busy_any(r, f, t_))
            if r > len(ends):
                ends.append(t_)
            strips.append({"col": f + 2, "span": t_ - f + 1, "row": r, "relay": True,
                           "trailer": x["sp_loaded_trl"] or x["trailer_number"] or "Trailer",
                           "text": f"loaded · waiting at {x['split_handoff']} for leg 2"
                                   + (f" ({x['other_driver']})" if x["other_driver"] else "")})
        for ap in (away_periods.get(did, []) if bars else []):
            fa = max((ap["start_date"] - start).days * SPD, 0)
            ta = last_half if not ap["back_on"] or ap["back_on"] >= end else (ap["back_on"] - start).days * SPD - 1
            if ta < fa:
                continue
            r = next(r for r in range(1, len(ends) + 2) if not busy_any(r, fa, ta))
            if r > len(ends):
                ends.append(ta)
            strips.append({"col": fa + 2, "span": ta - fa + 1, "row": r, "away": True, "text": ap["text"]})
        n = need.get(did)
        empty = None
        if SHOW_EMPTY_TAGS and n:
            last = n["sort"][1]
            last_bar = next((x for x in bars if x["key"] == n.get("key")), None)
            if last == date.min:
                free_h = ((today() - start).days * SPD) if start <= today() < end else 0
            elif last < start:
                free_h = 0
            elif last_bar:
                free_h = last_bar["col"] - 2 + last_bar["span"]     # right after the drop (that afternoon)
            else:
                free_h = (last - start).days * SPD + SPD // 2
            if free_h <= last_half:
                def busy(r, h):
                    return any(x["row"] == r and x["col"] - 2 <= h <= x["col"] - 2 + x["span"] - 1 for x in bars + strips)
                near = [last_bar["row"], last_bar["row"] + 1, last_bar["row"] - 1] if last_bar else []
                row = next(r for r in [r for r in near if r >= 1] + list(range(1, len(ends) + 2)) if not busy(r, free_h))
                span = 1
                while span < 2 * SPD and free_h + span <= last_half and not busy(row, free_h + span):
                    span += 1
                if row > len(ends):
                    ends.append(free_h + span - 1)
                empty = {"col": free_h + 2, "span": span, "row": row,
                         "level": n["level"], "tag": n["tag"], "text": n["text"]}
        aw = away_now.get(did) if did else None
        out.append({"driver_id": did, "name": name, "bars": bars, "strips": strips, "rows": max(1, len(ends)), "empty": empty,
                    "equip": equip.get(did, ""), "away": aw,
                    # v4.5: away and nothing left to do this week (no loads, or only delivered ones) -> hidden
                    "hidden": bool(aw and not any(b["status"] != "delivered" for b in bars))})
    return out


def counts() -> dict:
    """Numbers for the menu badges and the Today cards."""
    with db.conn() as c:
        row = c.execute("""SELECT (SELECT count(*) FROM loads WHERE driver_id IS NULL) AS unassigned,
                                  (SELECT count(*) FROM loads WHERE review_reasons <> '{}') AS review,
                                  (SELECT count(*) FROM files WHERE status = 'failed' AND attempts >= %s) AS failed,
                                  (SELECT count(*) FROM files WHERE drive_error IS NOT NULL) AS drive_errors""",
                        (config.MAX_ATTEMPTS,)).fetchone()
    out = dict(row)
    try:                                       # v5.3.19: same load # on 2 loads -> Needs review too
        from . import loadstore
        out["twins"] = len(loadstore.review_twins())
    except Exception:  # noqa: BLE001
        out["twins"] = 0
    return out


# --------------------------------------------------------------------------- v4.6.9: the week sheet (like the Excel)

def week_start(d: date) -> date:
    """v4.6.11: the Monday on or before d - the Week sheet and the Today lists use Mon-Sun weeks (like Week by driver).
    (Pay weeks for factoring / settlements stay Tue-Mon - see money.week_start.)"""
    return d - timedelta(days=d.weekday())


def week_sheet(ws: date) -> dict:
    """One card per active driver (A-Z): every load he picks up in the week starting on `ws` (Monday) with
    PU / AMOUNT / DEL and the total. Loads with no driver get their own card at the end."""
    we = ws + timedelta(days=7)
    t = today()
    with db.conn() as c:
        drivers = c.execute("SELECT id, name FROM drivers WHERE active ORDER BY lower(name)").fetchall()
        equip = {r["driver_id"]: r for r in c.execute(
            """SELECT d.id AS driver_id,
                      (SELECT t.unit_number FROM truck_assignments a JOIN trucks t ON t.id = a.truck_id
                        WHERE a.driver_id = d.id AND a.start_date < %(e)s AND (a.end_date IS NULL OR a.end_date >= %(s)s)
                        ORDER BY a.start_date DESC LIMIT 1) AS truck,
                      (SELECT t.trailer_number FROM trailer_assignments a JOIN trailers t ON t.id = a.trailer_id
                        WHERE a.driver_id = d.id AND a.start_date < %(e)s AND (a.end_date IS NULL OR a.end_date >= %(s)s)
                        ORDER BY a.start_date DESC LIMIT 1) AS trailer
                 FROM drivers d WHERE d.active""", {"s": ws, "e": we}).fetchall()}
        rows = expand(c.execute(_LOADS + """ WHERE COALESCE(pu.stop_date, l.pickup_date) >= %(s)s
                                               AND COALESCE(pu.stop_date, l.pickup_date) < %(e)s AND """ + ON_BOARD,
                                {"s": ws, "e": we}).fetchall())
    away = away_between(ws, we)
    need = {n["driver_id"]: n for n in needs()} if ws <= t < we else {}
    by: dict = {}
    for r in rows:
        if r.get("leg") == 2 and not r.get("driver_id"):
            continue
        day = r["pu_day"] or r["pickup_date"]
        if not day or not (ws <= day < we):
            continue
        amt = None if r.get("leg") == 2 else (r.get("total_usd") or 0)
        by.setdefault(r.get("driver_id"), []).append({
            "id": r["id"], "key": r["key"], "kind": "pickup", "status": r["status"], "driver_id": r.get("driver_id"),
            "driver": r.get("driver"), "bill_number": r.get("bill_number"), "leg": r.get("leg"),
            "pu_day": day, "pu": _pl(r, "pu"), "dr_day": r["dr_day"] or r["drop_date"], "dr": _pl(r, "dr"),
            "amount": amt, "preload": bool(r.get("preloaded_trailer_id") or r.get("leg_pre")) and r["status"] == "booked",
            "trailer": r.get("preloaded_trailer_number") if r.get("preloaded_trailer_id") else None})
    cards, total, n = [], 0, 0
    for d in drivers:
        loads = sorted(by.get(d["id"], []), key=lambda x: (x["pu_day"], x["id"]))
        e = equip.get(d["id"]) or {}
        aw = away.get(d["id"]) or []
        note, cls = "", ""
        if aw and not loads:
            note, cls = aw[0]["text"], "away"
        elif d["id"] in need and need[d["id"]]["level"] in ("red", "amber"):
            note, cls = need[d["id"]]["tag"].lower(), "need"
        s = sum((x["amount"] or 0) for x in loads)
        total += s
        n += len(loads)
        cards.append({"driver_id": d["id"], "name": d["name"], "truck": e.get("truck"), "trailer": e.get("trailer"),
                      "loads": loads, "total": s, "note": note, "cls": cls})
    if by.get(None):
        loads = sorted(by[None], key=lambda x: (x["pu_day"], x["id"]))
        s = sum((x["amount"] or 0) for x in loads)
        total += s
        n += len(loads)
        cards.append({"driver_id": None, "name": "No driver yet", "truck": None, "trailer": None, "loads": loads,
                      "total": s, "note": "assign a driver", "cls": "need"})
    return {"start": ws, "end": we - timedelta(days=1), "cards": cards, "total": total, "n": n,
            "this_week": ws <= t < we, "prev": ws - timedelta(days=7), "next": we}


def sent_week_sheet(ws: date) -> dict:
    """v5.3.7 Reports → Week sheet: the week sheet with only the loads sent to their driver (or already Loaded /
    Delivered). A driver with none of those that week has no card (so drivers away all week aren't there); a driver
    away part of the week keeps his sent loads."""
    from . import dispatch
    sh = week_sheet(ws)
    ids = [x["id"] for cd in sh["cards"] for x in cd["loads"]]
    state = dispatch.sent_state(ids)

    def sent(x):
        if x["status"] in ("loaded", "delivered"):
            return True
        st = state.get(x["id"])
        return bool(st and st.get("at") and st.get("driver_id") == x.get("driver_id") and x.get("driver_id"))
    cards, total, n = [], 0, 0
    for cd in sh["cards"]:
        if not cd["driver_id"]:
            continue                                   # loads with no driver were never sent
        loads = [x for x in cd["loads"] if sent(x)]
        if not loads:
            continue
        s = sum((x["amount"] or 0) for x in loads)
        total += s
        n += len(loads)
        cards.append({**cd, "loads": loads, "total": s, "note": "", "cls": ""})
    return {**sh, "cards": cards, "total": total, "n": n}
