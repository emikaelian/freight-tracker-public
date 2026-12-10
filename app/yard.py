"""
v4.3: the Preloads page.
 - preloads(): preloads by the day the shipper loads them (they never move with the driver's earlier load),
   plus "Waiting in yard" for the ones loaded earlier and not hooked yet.
 - trailer_places(): every active trailer's last known place, grouped by yard / on the road / elsewhere.
   There is no trailer GPS: the place comes from loads, drops, hooks, splits - or "Set location" by hand.
"""
from datetime import date, timedelta

from . import board, db

DAYS = 7                    # today + 6 days
WAIT_BACK = 30              # "Waiting in yard" looks back this many days
OLD_DAYS = 10               # not seen for this many days -> orange
STATES = ("Empty", "Loaded", "In shop", "Out of service")
PRELOAD_STATES = ("scheduled", "yard", "hooked")


# --------------------------------------------------------------------------- yards & places

def yards() -> list[dict]:
    with db.conn() as c:
        return c.execute("SELECT * FROM yards ORDER BY kind <> 'home', sort, id").fetchall()


def _norm(city, state) -> tuple:
    return ((city or "").strip().lower(), (state or "").strip().upper())


def split_place(text: str | None) -> tuple:
    """'Nampa, ID' -> ('Nampa', 'ID'); 'YARD' -> ('YARD', '')."""
    if not text:
        return "", ""
    if "," in text:
        city, _, st = text.rpartition(",")
        return city.strip(), st.strip()[:2]
    return text.strip(), ""


def match_yard(ys: list[dict], city=None, state=None, text=None) -> dict | None:
    """The yard a place belongs to: 'YARD…' is our own yard; otherwise city + state must match."""
    if text is not None:
        if text.strip().upper().startswith("YARD") or text.strip().lower() == "our yard":
            return next((y for y in ys if y["kind"] == "home"), None)
        for y in ys:
            if text.strip().lower() == (y["name"] or "").strip().lower():
                return y
        city, state = split_place(text)
    c_, s_ = _norm(city, state)
    if not c_:
        return None
    for y in ys:
        yc, ysn = _norm(y["city"], y["state"])
        if yc and yc == c_ and (not ysn or not s_ or ysn == s_):
            return y
    return None


def yard_label(y: dict) -> str:
    if y["kind"] == "home":
        return y["name"] or "Our yard"
    return y["name"] if (y["name"] or "").lower().endswith("yard") else f"{y['name']} yard"


def _age(d: date | None, t: date) -> tuple[str, int | None]:
    if not d:
        return "", None
    n = (t - d).days
    if n <= 0:
        return "today", 0
    return ("1 day" if n == 1 else f"{n} days"), n


def _short(name: str | None) -> str:
    """'Alex/Ariel Griffin' -> 'Alex/Ariel'; 'Allen Usher' -> 'Allen U.'"""
    if not name:
        return "?"
    parts = name.split()
    if "/" in parts[0] or len(parts) == 1:
        return parts[0]
    return f"{parts[0]} {parts[-1][0]}."


# --------------------------------------------------------------------------- preloads

def preload_state(l: dict, t: date) -> str:
    """hooked = a driver took it (Loaded); yard = the shipper loaded it, it waits; scheduled = not loaded yet."""
    if l["status"] in ("loaded", "delivered"):
        return "hooked"
    if l.get("yard_state") in ("scheduled", "yard"):
        return l["yard_state"]
    day = l["pu_day"] or l["pickup_date"]
    return "yard" if day and day < t else "scheduled"


def _shipper_of(l: dict, ys: list[dict]) -> dict | None:
    city, state = board._city(l["pu_city"], l["pu_state"], l["pu_address"])
    return match_yard([y for y in ys if y["kind"] == "shipper"], city, state)


def preloads(at: str = "", t: date | None = None) -> dict:
    """
    -> {"cols": [waiting column, 7 day columns], "later": [...], "at": chosen filter, "places": filter buttons,
        "suggest": loads picking up at a shipper yard that aren't marked as preloads, "count": waiting count}
    at: a shipper yard id, 'other' or 'all' ('' = the first shipper yard).
    """
    t = t or board.today()
    ys = yards()
    shippers = [y for y in ys if y["kind"] == "shipper"]
    last = t + timedelta(days=DAYS - 1)
    with db.conn() as c:
        rows = c.execute(board._LOADS + """
             WHERE (l.preload OR l.preloaded_trailer_id IS NOT NULL) AND sp.load_id IS NULL
               AND COALESCE(pu.stop_date, l.pickup_date) >= %(from)s AND l.delivered_at IS NULL
               AND """ + board.ON_BOARD + """
             ORDER BY COALESCE(pu.stop_date, l.pickup_date), pu.appt_time NULLS LAST, l.id""",
                         {"from": t - timedelta(days=WAIT_BACK)}).fetchall()
        sug = c.execute(board._LOADS + """
             WHERE NOT l.preload AND l.preloaded_trailer_id IS NULL AND sp.load_id IS NULL AND l.loaded_at IS NULL
               AND COALESCE(pu.stop_date, l.pickup_date) BETWEEN %(t)s AND %(last)s AND """ + board.ON_BOARD + """
             ORDER BY COALESCE(pu.stop_date, l.pickup_date), l.id""", {"t": t, "last": last}).fetchall()
    if at not in ("all", "other") and not any(str(y["id"]) == at for y in shippers):
        at = str(shippers[0]["id"]) if shippers else "all"

    def keep(l):
        y = _shipper_of(l, ys)
        return at == "all" or (at == "other" and y is None) or (y is not None and str(y["id"]) == at)

    def card(l):
        st = preload_state(l, t)
        day = l["pu_day"] or l["pickup_date"]
        hook = board.hook_day(l)
        drv = l["driver"] if l["driver_id"] else None
        return {**l, "state": st, "day": day, "pu_short": board._pcity(l, "pu"), "dr_place": board._pl(l, "dr"),
                "pu_place": board._pl(l, "pu"), "trailer": l["preloaded_trailer_number"], "drv": drv,
                "hook": hook, "pu_when": board._when(l, "pu"), "dr_when": board._when(l, "dr"),
                "key": str(l["id"])}

    mine = [card(l) for l in rows if keep(l)]
    waiting = [x for x in mine if x["day"] and x["day"] < t and x["state"] != "hooked"]
    cols = [{"key": "yard", "title": "Waiting in yard", "sub": "loaded earlier, not hooked yet", "cards": waiting,
             "count": len(waiting), "yard": True}]
    for i in range(DAYS):
        d = t + timedelta(days=i)
        cs = [x for x in mine if x["day"] == d]
        cols.append({"key": d.isoformat(), "title": f"{d:%a %m/%d}" + (" · today" if i == 0 else ""),
                     "sub": "loading today" if i == 0 else "", "cards": cs,
                     "count": sum(1 for x in cs if x["state"] != "hooked"), "today": i == 0})
    later = [x for x in mine if x["day"] and x["day"] > last]
    places = [{"key": str(y["id"]), "label": y["name"]} for y in shippers] + \
             [{"key": "other", "label": "Other shippers"}, {"key": "all", "label": "All"}]
    suggest = [{**l, "pu_place": board._pl(l, "pu"), "dr_place": board._pl(l, "dr"), "day": l["pu_day"] or l["pickup_date"]}
               for l in sug if _shipper_of(l, ys)]
    return {"cols": cols, "later": later, "at": at, "places": places, "suggest": suggest,
            "count": len(waiting) + sum(1 for x in mine if x["day"] == t and x["state"] != "hooked"),
            "shown": sum(len(c_["cards"]) for c_ in cols) + len(later)}


def waiting_count(t: date | None = None) -> int:
    """For the tab badge: preloads waiting in a yard or loading today, not hooked (all shippers)."""
    t = t or board.today()
    with db.conn() as c:
        rows = c.execute("""
            SELECT l.loaded_at, l.yard_state, COALESCE(pu.stop_date, l.pickup_date) AS day
              FROM loads l
              LEFT JOIN load_splits sp ON sp.load_id = l.id
              LEFT JOIN LATERAL (SELECT stop_date FROM stops s WHERE s.load_id = l.id
                                  ORDER BY (s.kind <> 'pickup'), s.seq LIMIT 1) pu ON TRUE
             WHERE (l.preload OR l.preloaded_trailer_id IS NOT NULL) AND sp.load_id IS NULL
               AND l.loaded_at IS NULL AND l.delivered_at IS NULL
               AND COALESCE(pu.stop_date, l.pickup_date) BETWEEN %s AND %s AND """ + board.ON_BOARD,
                         (t - timedelta(days=WAIT_BACK), t)).fetchall()
    return len(rows)


# --------------------------------------------------------------------------- trailers: last known place

def trailer_places(t: date | None = None, show: str = "all") -> dict:
    """
    -> {"groups": [{key, title, kind, rows, n, n_empty}], "counts": {...}}
    Each row: id, number, place, state, how, since, age, old, group.
    Which fact wins (newest knowledge first):
      1. left loaded for leg 2 of a split            5. left somewhere when the driver swapped (parked_at)
      2. set by hand ("Set location")                6. where the last driver left it (assignment left_at)
      3. with a driver now                           7. where its last load delivered
      4. preloaded on a load that isn't hooked yet   8. unknown
    """
    t = t or board.today()
    ys = yards()
    with db.conn() as c:
        trailers = c.execute("""
            SELECT t.*, pl.bill_number AS parked_bill,
                   (SELECT d.name FROM trailer_assignments a JOIN drivers d ON d.id = a.driver_id
                     WHERE a.trailer_id = t.id AND a.end_date IS NOT NULL AND a.end_date < %(t)s
                     ORDER BY a.end_date DESC LIMIT 1) AS parked_by
              FROM trailers t LEFT JOIN loads pl ON pl.id = t.parked_load_id
             WHERE t.active ORDER BY t.trailer_number""", {"t": t}).fetchall()
        now = {r["trailer_id"]: r for r in c.execute("""
            SELECT DISTINCT ON (a.trailer_id) a.trailer_id, a.driver_id, a.start_date, d.name,
                   (SELECT tk.unit_number FROM truck_assignments x JOIN trucks tk ON tk.id = x.truck_id
                     WHERE x.driver_id = a.driver_id AND x.start_date <= %(t)s AND (x.end_date IS NULL OR x.end_date >= %(t)s)
                     ORDER BY x.start_date DESC LIMIT 1) AS truck
              FROM trailer_assignments a JOIN drivers d ON d.id = a.driver_id
             WHERE a.start_date <= %(t)s AND (a.end_date IS NULL OR a.end_date >= %(t)s)
             ORDER BY a.trailer_id, a.start_date DESC""", {"t": t}).fetchall()}
        ended = {r["trailer_id"]: r for r in c.execute("""
            SELECT DISTINCT ON (a.trailer_id) a.trailer_id, a.end_date, a.left_at, d.name
              FROM trailer_assignments a JOIN drivers d ON d.id = a.driver_id
             WHERE a.end_date IS NOT NULL AND a.end_date < %(t)s
             ORDER BY a.trailer_id, a.end_date DESC""", {"t": t}).fetchall()}
        pre = {}
        for l in c.execute(board._LOADS + """
                 WHERE l.preloaded_trailer_id IS NOT NULL AND l.loaded_at IS NULL AND l.delivered_at IS NULL
                   AND sp.load_id IS NULL AND """ + board.ON_BOARD + """
                 ORDER BY COALESCE(pu.stop_date, l.pickup_date) DESC NULLS LAST, l.id DESC""").fetchall():
            pre.setdefault(l["preloaded_trailer_id"], l)
        # what the driver who has it now is doing: his loaded load, else his next booked load
        driving = {}
        for l in c.execute(board._LOADS + """
                 WHERE l.driver_id IS NOT NULL AND l.delivered_at IS NULL AND sp.load_id IS NULL
                   AND COALESCE(pu.stop_date, l.pickup_date) >= %(f)s AND """ + board.ON_BOARD + """
                 ORDER BY l.loaded_at IS NULL, COALESCE(pu.stop_date, l.pickup_date), l.id""",
                           {"f": t - timedelta(days=WAIT_BACK)}).fetchall():
            driving.setdefault(l["driver_id"], l)
        lastload = {r["tid"]: r for r in c.execute("""
            SELECT DISTINCT ON (l.eff_trailer_id) l.eff_trailer_id AS tid, l.id, l.bill_number, l.driver,
                   COALESCE(dr.stop_date, l.drop_date) AS day, dr.city, dr.state, dr.address
              FROM loads_ext l
              LEFT JOIN LATERAL (SELECT stop_date, city, state, address FROM stops s WHERE s.load_id = l.id
                                  ORDER BY (s.kind <> 'drop'), s.seq DESC LIMIT 1) dr ON TRUE
             WHERE l.eff_trailer_id IS NOT NULL AND COALESCE(dr.stop_date, l.drop_date) <= %(t)s
             ORDER BY l.eff_trailer_id, COALESCE(dr.stop_date, l.drop_date) DESC, l.id DESC""", {"t": t}).fetchall()}

    rows = []
    for tr in trailers:
        tid = tr["id"]
        r = {"id": tid, "number": tr["trailer_number"], "place": None, "state": None, "how": "", "since": None,
             "group": "unknown", "yard": None, "load_id": None, "manual": False, "note": tr["loc_note"]}
        a = now.get(tid)
        e = ended.get(tid)
        if tr["parked_load_id"]:
            r.update(place=tr["parked_at"], state="Loaded", since=tr["parked_since"], load_id=tr["parked_load_id"],
                     how=f"Leg 1 dropped{' by ' + _short(tr['parked_by']) if tr['parked_by'] else ''}"
                         f"{' on ' + format(tr['parked_since'], '%a %m/%d') if tr['parked_since'] else ''}"
                         f" · waiting for leg 2 of {tr['parked_bill'] or '#' + str(tr['parked_load_id'])}")
        elif tr["loc_place"] or tr["loc_state"]:
            d = tr["loc_set_at"].date() if tr["loc_set_at"] else None
            r.update(place=tr["loc_place"], state=tr["loc_state"], since=d, manual=True,
                     how=(f"Set by hand: \"{tr['loc_note']}\"" if tr["loc_note"] else "Set by hand")
                         + (f" on {d:%a %m/%d}" if d else ""))
        elif a:
            l = driving.get(a["driver_id"])
            loaded = bool(l and l["status"] == "loaded")
            truck = f" · truck {a['truck']}" if a["truck"] else ""
            if l:
                how = f"{board._pcity(l, 'pu')} → {board._pl(l, 'dr')}" if loaded else \
                      f"Next: {board._pcity(l, 'pu')} → {board._pl(l, 'dr')} ({(l['pu_day'] or l['pickup_date']):%a %m/%d})" \
                      if (l['pu_day'] or l['pickup_date']) else f"Next: {board._pl(l, 'pu')}"
            else:
                how = "No load booked"
            r.update(place=f"With {a['name']}{truck}", state="Loaded" if loaded else "Empty", since=t, how=how,
                     group="road", load_id=l["id"] if l else None, driver_id=a["driver_id"])
        elif tid in pre:
            l = pre[tid]
            day = l["pu_day"] or l["pickup_date"]
            st = preload_state(l, t)
            dest = board._pl(l, "dr")
            bill = l["bill_number"] or f"#{l['id']}"
            if st == "yard":
                how = f"Loaded with {bill} ({dest})" + (f" on {day:%a %m/%d}" if day else "")
            else:
                how = f"For {bill} ({dest})" + (f", loads {day:%a %m/%d}" if day else "")
            r.update(place=board._pl(l, "pu"), state="Loaded" if st == "yard" else "Empty",
                     since=min(day, t) if day and st == "yard" else None,      # waiting to be loaded: no age
                     how=how, load_id=l["id"], pre_bill=bill)
        elif tr["parked_at"]:
            r.update(place=tr["parked_at"], state="Empty", since=tr["parked_since"],
                     how=f"Left{' by ' + _short(tr['parked_by']) if tr['parked_by'] else ''}"
                         f"{' on ' + format(tr['parked_since'], '%a %m/%d') if tr['parked_since'] else ''}")
        elif e and e["left_at"]:
            r.update(place=e["left_at"], state="Empty", since=e["end_date"],
                     how=f"Left by {_short(e['name'])} on {e['end_date']:%a %m/%d}")
        elif tid in lastload:
            ll = lastload[tid]
            r.update(place=board._place(ll["city"], ll["state"], ll["address"]), state="Empty", since=ll["day"],
                     how=f"Last load {ll['bill_number'] or '#' + str(ll['id'])} delivered here"
                         + (f" by {_short(ll['driver'])}" if ll["driver"] and ll["driver"] != "Unassigned" else "")
                         + f" on {ll['day']:%a %m/%d}", load_id=ll["id"])
        else:
            r.update(how="No loads or drops with this trailer yet")
        if r["group"] != "road" and r["place"]:
            y = match_yard(ys, text=r["place"])
            if y:
                r["group"], r["yard"] = f"y{y['id']}", y
                r["place"] = yard_label(y)
            else:
                r["group"] = "else"
        r["age"], n = _age(r["since"], t) if r["group"] != "road" else ("", None)
        r["old"] = r["group"] != "road" and n is not None and n >= OLD_DAYS
        rows.append(r)

    keep = {"all": lambda x: True, "empty": lambda x: x["state"] == "Empty",
            "loaded": lambda x: x["state"] == "Loaded", "old": lambda x: x["old"] or x["group"] == "unknown"}
    show = show if show in keep else "all"
    groups = []
    for y in ys:
        groups.append({"key": f"y{y['id']}", "title": yard_label(y), "kind": y["kind"], "yard": y})
    groups += [{"key": "road", "title": "On the road (with a driver)", "kind": "road"},
               {"key": "else", "title": "Dropped somewhere else", "kind": "else"},
               {"key": "unknown", "title": "Not known yet", "kind": "unknown"}]
    for g in groups:
        mine = [x for x in rows if x["group"] == g["key"]]
        g["n"], g["n_empty"] = len(mine), sum(1 for x in mine if x["state"] == "Empty")
        g["rows"] = sorted([x for x in mine if keep[show](x)],
                           key=lambda x: (x["state"] != "Empty", -(x["since"] or date.min).toordinal(), x["number"]))
    groups = [g for g in groups if g["n"] or g["kind"] in ("home", "shipper")]
    return {"groups": groups, "show": show, "total": len(rows),
            "n_old": sum(1 for x in rows if x["old"]), "rows": rows}


def empty_trailer_ids_near(place_city: str | None, place_state: str | None) -> list[int]:
    """Empty trailers at a place (a shipper yard), then empty ones in our yard - for the preload trailer picker."""
    ys = yards()
    target = match_yard(ys, place_city, place_state)
    rows = trailer_places()["rows"]
    first = [x["id"] for x in rows if x["state"] == "Empty" and target and x["yard"] and x["yard"]["id"] == target["id"]]
    home = [x["id"] for x in rows if x["state"] == "Empty" and x["yard"] and x["yard"]["kind"] == "home" and x["id"] not in first]
    return first + home
