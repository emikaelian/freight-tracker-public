"""
v4.4: ELDs - GTG ELD (through Logitex) and Sharp ELD. Read only: nothing is ever sent back to an ELD.

Every few minutes (Settings -> ELD -> check interval) the collector asks each ELD where its trucks are and
saves a position (odometer in MILES, speed in MPH). GTG also has a history request, fetched every 15 minutes;
Sharp has none, so its saved positions are the history. From the positions:
  - Fleet -> Map (live), moving / stopped, last seen
  - actual miles, arrival and departure on a load (suggestions only - statuses are never set by themselves)
  - IFTA miles by state per truck
Hours of service are not collected (for now).

Tokens: stored encrypted (vault.py); a token in .env (LOGITEX_TOKEN / SHARP_TOKEN) wins. Tokens never go
into log lines or error messages (Sharp's token travels in the web address - errors only keep the path).
"""
import logging
import math
import re
from datetime import date, datetime, timedelta, timezone

import httpx

from . import config, db, vault

log = logging.getLogger("eld")

LOGITEX_BASE = "https://connect.logitex.us/rest"
SHARP_BASE = "https://sharpeld.com/extapi"
KM_TO_MI = 0.621371192
PROVIDERS = {"logitex": "GTG ELD (via Logitex)", "sharp": "Sharp ELD", "motive": "Motive"}
WORKING = ("logitex", "sharp")              # Motive comes later
LISTS_EVERY = timedelta(hours=24)           # truck + driver lists
HIST_EVERY = timedelta(minutes=15)          # Logitex mileage history
HIST_FIRST = timedelta(days=2)              # how far back the first history fetch goes
STALE = timedelta(hours=3)                  # older positions are greyed out
MOVING_MPH = 3
NEAR_MI = 0.75                              # "at the stop": within this distance of its map point
DEFAULT_INTERVAL = 2                        # minutes between checks
HOS_FRESH = timedelta(minutes=20)           # hours of service older than this aren't used
HOS_STATUS = {1: "Off duty", 2: "Sleeper", 3: "Driving", 4: "On duty"}
LOW_DRIVE_H = 2.0                           # under this much driving / shift left = "low"
LOW_CYCLE_H = 10.0                          # under this much of the 70 h cycle left = "low on cycle"

_client = httpx.Client(timeout=30, follow_redirects=True)


class EldError(Exception):
    """A problem talking to an ELD - message safe to show (never contains the token)."""


# --------------------------------------------------------------------------- connections & secrets

def connections(enabled_only: bool = False) -> list[dict]:
    with db.conn() as c:
        rows = c.execute("SELECT * FROM eld_connections" + (" WHERE enabled" if enabled_only else "")
                         + " ORDER BY id").fetchall()
    return rows


def env_secret(provider: str) -> str:
    return {"logitex": config.LOGITEX_TOKEN, "sharp": config.SHARP_TOKEN}.get(provider, "")


def secret(conn: dict) -> str | None:
    """The token: .env wins, else the encrypted one from Settings."""
    return env_secret(conn["provider"]) or vault.decrypt(conn.get("secret_enc"))


def company(conn: dict) -> str | None:
    if conn.get("_token"):          # a test of new values: use exactly what was typed
        return conn.get("company_id")
    return (config.LOGITEX_COMPANY_ID if conn["provider"] == "logitex" and config.LOGITEX_COMPANY_ID else None) \
        or conn.get("company_id")


def account(conn: dict) -> str | None:
    return (config.LOGITEX_ACCOUNT_ID if conn["provider"] == "logitex" and config.LOGITEX_ACCOUNT_ID else None) \
        or conn.get("account_id")


def ensure_env_connections() -> None:
    """A token in .env gets its Settings card (so it shows up and can be linked)."""
    with db.conn() as c:
        for prov in WORKING:
            if env_secret(prov) and not c.execute("SELECT 1 FROM eld_connections WHERE provider = %s", (prov,)).fetchone():
                c.execute("INSERT INTO eld_connections (provider, name, secret_last4) VALUES (%s, %s, %s)",
                          (prov, PROVIDERS[prov], vault.last4(env_secret(prov))))


def interval_minutes() -> int:
    with db.conn() as c:
        r = c.execute("SELECT value FROM settings WHERE key = 'eld_interval_min'").fetchone()
    try:
        return max(1, min(60, int(r["value"]))) if r else DEFAULT_INTERVAL
    except ValueError:
        return DEFAULT_INTERVAL


def requests_per_hour(conns: list[dict] | None = None) -> int:
    """Rough number of requests an hour at the current interval (shown in Settings)."""
    per = 60 / interval_minutes()
    n = 0
    for cn in conns if conns is not None else connections(True):
        if cn["provider"] == "logitex":
            n += per + 4 * _n_vehicles(cn["id"])        # positions + history every 15 min per truck
        elif cn["provider"] == "sharp":
            n += 2 * per                                 # positions + hours of service
    return int(round(n))


def _n_vehicles(conn_id: int) -> int:
    with db.conn() as c:
        return c.execute("""SELECT count(*) AS n FROM eld_vehicles v LEFT JOIN trucks t ON t.id = v.truck_id
                             WHERE v.conn_id = %s AND NOT v.ignored AND v.truck_id IS NOT NULL AND t.active""",
                         (conn_id,)).fetchone()["n"]


# --------------------------------------------------------------------------- HTTP (no token in any message)

def _count(conn: dict) -> None:
    if not conn.get("id"):
        return                      # a test before saving: nothing to count
    with db.conn() as c:
        c.execute("""UPDATE eld_connections SET req_count = CASE WHEN req_day = current_date THEN req_count + 1 ELSE 1 END,
                                                req_day = current_date WHERE id = %s""", (conn["id"],))


def _request(conn: dict, method: str, path: str, params: dict | None = None, body: dict | None = None):
    tok = conn.get("_token") or secret(conn)
    if not tok:
        raise EldError("No token saved")
    params = dict(params or {})
    headers = {"accept": "application/json"}
    if conn["provider"] == "logitex":
        url = LOGITEX_BASE + path
        headers["Authorization"] = f"Bearer {tok}"
        if account(conn):
            headers["Eld-Account-Id"] = account(conn)
    elif conn["provider"] == "sharp":
        url = SHARP_BASE + path
        params["token"] = tok
    else:
        raise EldError("Not supported yet")
    for attempt in range(4):
        _count(conn)
        try:
            r = _client.request(method, url, params=params, json=body, headers=headers)
        except httpx.HTTPError as e:
            raise EldError(f"Could not reach {conn['provider']} ({type(e).__name__})") from None
        if r.status_code == 429 and attempt < 3:
            import time
            time.sleep(2 ** attempt)
            continue
        break
    if r.status_code in (401, 403):
        raise EldError(f"HTTP {r.status_code} on {path} - the token was not accepted")
    if r.status_code >= 400:
        raise EldError(f"HTTP {r.status_code} on {path}")
    try:
        return r.json()
    except ValueError:
        raise EldError(f"Not JSON from {path} (HTTP {r.status_code}, {len(r.content)} bytes)") from None


def _logitex_list(conn: dict, path: str, select: str) -> list[dict]:
    cid = company(conn)
    if not cid:
        raise EldError("Company ID missing - every Logitex request must be filtered to your company")
    out, off = [], 0
    while True:
        page = _request(conn, "GET", path, {"company_id": f"eq.{cid}", "select": select, "limit": 1000, "offset": off})
        if not isinstance(page, list):
            raise EldError(f"Unexpected answer from {path}")
        # belt and braces: the token can see other companies - keep only ours
        out += [x for x in page if x.get("company_id") in (None, cid)]
        if len(page) < 1000:
            return out
        off += 1000


# --------------------------------------------------------------------------- parsing (pure, tested)

def _utc(v) -> datetime | None:
    """'2026-10-12T00:23:11.498406' (Logitex, UTC without a zone) / epoch ms (Sharp) -> aware UTC datetime."""
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return datetime.fromtimestamp(v / 1000, tz=timezone.utc)
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _num(v) -> float | None:
    try:
        return float(v) if v not in (None, "", "N/A") else None
    except (TypeError, ValueError):
        m = re.search(r"-?\d+(\.\d+)?", str(v))
        return float(m.group()) if m else None


def _state(v) -> str | None:
    v = (v or "").strip().upper()
    return v[:2] if len(v) >= 2 and v[:2].isalpha() else None


def parse_logitex_state(x: dict) -> dict | None:
    veh = x.get("vehicle") or {}
    ext = veh.get("id") or x.get("vehicle_id") or x.get("id")
    if not ext:
        return None
    odo, spd = _num(x.get("odometer")), _num(x.get("speed"))
    return {"ext_id": str(ext), "name": (veh.get("name") or "").strip() or None, "vin": veh.get("vin"),
            "at": _utc(x.get("updated_at")), "lat": _num(x.get("location_lat")), "lng": _num(x.get("location_lon")),
            "odometer_mi": round(odo * KM_TO_MI, 2) if odo else None,
            "speed_mph": round(spd * KM_TO_MI, 1) if spd is not None else None,
            "state": _state(x.get("location_state")), "place": x.get("location_text"),
            "fuel_pct": _num(x.get("fuel_level")), "driver_ext": None}


def parse_logitex_event(x: dict) -> dict | None:
    if x.get("location_valid") is False:
        return None
    odo, spd = _num(x.get("odometer")), _num(x.get("speed"))
    return {"at": _utc(x.get("created_at")), "lat": _num(x.get("location_lat")), "lng": _num(x.get("location_lon")),
            "odometer_mi": round(odo * KM_TO_MI, 2) if odo else None,
            "speed_mph": round(spd * KM_TO_MI, 1) if spd is not None else None,
            "state": _state(x.get("location_state")), "place": x.get("location_text"), "fuel_pct": None,
            "driver_ext": None}


def parse_sharp_truck(x: dict) -> dict | None:
    if x.get("truckId") is None:
        return None
    city, st = (x.get("address") or "").strip(), _state(x.get("locality"))
    return {"ext_id": str(x["truckId"]), "name": (x.get("truckNumber") or "").strip() or None, "vin": x.get("vin"),
            "at": _utc(x.get("signalTime")), "lat": _num(x.get("lat")), "lng": _num(x.get("lng")),
            "odometer_mi": _num(x.get("odometer")), "speed_mph": _num(x.get("speed")),
            "state": st, "place": ", ".join(p for p in (city, st) if p) or None, "fuel_pct": None,
            "driver_ext": str(x["driverId"]) if x.get("driverId") is not None else None}


# --------------------------------------------------------------------------- lists & linking

def refresh_lists(conn: dict) -> None:
    """Trucks and drivers as the ELD knows them; new ones get linked automatically where it's certain."""
    if conn["provider"] == "logitex":
        vehicles = [{"ext_id": str(v["id"]), "name": (v.get("name") or "").strip(), "vin": v.get("vin"),
                     "active": v.get("is_active", True) is not False}
                    for v in _logitex_list(conn, "/vehicle", "id,name,vin,is_active,company_id")]
        drivers = [{"ext_id": str(d["id"]), "name": " ".join(p for p in ((d.get("first_name") or "").strip(),
                                                                           (d.get("last_name") or "").strip()) if p),
                    "active": d.get("is_active", True) is not False}
                   for d in _logitex_list(conn, "/driver", "id,first_name,last_name,is_active,company_id")]
    else:
        trucks = _request(conn, "GET", "/asset/trucks") or []
        vehicles = [{"ext_id": str(t["truckId"]), "name": (t.get("truckNumber") or "").strip(), "vin": t.get("vin"),
                     "active": (t.get("status") or "").upper() != "INACTIVE"} for t in trucks if t.get("truckId") is not None]
        drivers = [{"ext_id": str(d["driverId"]), "name": " ".join(p for p in ((d.get("firstName") or "").strip(),
                                                                                 (d.get("lastName") or "").strip()) if p),
                    "active": (d.get("status") or "").lower() == "active"}
                   for d in (_request(conn, "GET", "/drivers/") or []) if d.get("driverId") is not None]
    with db.conn() as c:
        for v in vehicles:
            c.execute("""INSERT INTO eld_vehicles (conn_id, ext_id, name, vin, active) VALUES (%s, %s, %s, %s, %s)
                         ON CONFLICT (conn_id, ext_id) DO UPDATE SET name = EXCLUDED.name,
                             vin = COALESCE(EXCLUDED.vin, eld_vehicles.vin), active = EXCLUDED.active""",
                      (conn["id"], v["ext_id"], v["name"], v["vin"], v["active"]))
        for d in drivers:
            c.execute("""INSERT INTO eld_drivers (conn_id, ext_id, name, active) VALUES (%s, %s, %s, %s)
                         ON CONFLICT (conn_id, ext_id) DO UPDATE SET name = EXCLUDED.name, active = EXCLUDED.active""",
                      (conn["id"], d["ext_id"], d["name"], d["active"]))
        c.execute("UPDATE eld_connections SET lists_at = now() WHERE id = %s", (conn["id"],))
    auto_link(conn["id"])


def _unit(s: str | None) -> str:
    s = re.sub(r"[^A-Za-z0-9]", "", (s or "").upper())
    return s.lstrip("0") or s


def _words(s: str | None) -> list[str]:
    return [w for w in re.split(r"[^a-z]+", (s or "").lower()) if w]


def auto_link(conn_id: int) -> None:
    """Unit # or VIN -> truck (sure). Same full name -> driver (sure); first + last name found inside a name
    like 'Alex/Ariel Griffin' -> a guess you confirm ('check'). Never overwrites a link set by hand."""
    with db.conn() as c:
        trucks = c.execute("SELECT id, unit_number, vin FROM trucks").fetchall()
        drivers = c.execute("SELECT id, name FROM drivers").fetchall()
        for v in c.execute("SELECT * FROM eld_vehicles WHERE conn_id = %s AND truck_id IS NULL AND NOT ignored",
                           (conn_id,)).fetchall():
            by_vin = [t for t in trucks if v["vin"] and t["vin"] and t["vin"].strip().upper() == v["vin"].strip().upper()]
            by_unit = [t for t in trucks if v["name"] and _unit(t["unit_number"]) == _unit(v["name"])]
            hit, how = (by_vin[0], "vin") if len(by_vin) == 1 else ((by_unit[0], "unit") if len(by_unit) == 1 else (None, None))
            if hit:
                c.execute("UPDATE eld_vehicles SET truck_id = %s, match_how = %s WHERE id = %s", (hit["id"], how, v["id"]))
        for d in c.execute("""SELECT * FROM eld_drivers WHERE conn_id = %s AND driver_id IS NULL AND NOT ignored
                               AND active""", (conn_id,)).fetchall():
            w = _words(d["name"])
            if len(w) < 2:
                continue
            same = [x for x in drivers if _words(x["name"]) == w]
            inside = [x for x in drivers if set(w) <= set(_words(x["name"]))]
            hit, how = (same[0], "name") if len(same) == 1 else ((inside[0], "check") if len(inside) == 1 else (None, None))
            if hit:
                c.execute("UPDATE eld_drivers SET driver_id = %s, match_how = %s WHERE id = %s", (hit["id"], how, d["id"]))
        # positions saved before a truck was linked get it now
        c.execute("""UPDATE truck_positions p SET truck_id = v.truck_id FROM eld_vehicles v
                      WHERE p.eld_vehicle_id = v.id AND v.conn_id = %s AND p.truck_id IS DISTINCT FROM v.truck_id
                        AND v.truck_id IS NOT NULL""", (conn_id,))


def link_vehicle(vid: int, truck_id: int | None, ignore: bool = False) -> None:
    with db.conn() as c:
        c.execute("UPDATE eld_vehicles SET truck_id = %s, ignored = %s, match_how = %s WHERE id = %s",
                  (truck_id, ignore, "hand" if truck_id else None, vid))
        c.execute("UPDATE truck_positions SET truck_id = %s WHERE eld_vehicle_id = %s", (truck_id, vid))


def link_driver(did: int, driver_id: int | None, ignore: bool = False) -> None:
    with db.conn() as c:
        c.execute("UPDATE eld_drivers SET driver_id = %s, ignored = %s, match_how = %s WHERE id = %s",
                  (driver_id, ignore, "hand" if driver_id else None, did))


# --------------------------------------------------------------------------- positions & history

def _save_positions(conn: dict, rows: list[dict], source: str, vehicle_id: int | None = None) -> int:
    """Insert positions (duplicates ignored). Skipped: ignored ELD trucks and trucks turned Off."""
    n = 0
    with db.conn() as c:
        for p in rows:
            if not p or not p.get("at"):
                continue
            if vehicle_id:
                v = c.execute("SELECT v.*, t.active AS t_active FROM eld_vehicles v LEFT JOIN trucks t ON t.id = v.truck_id "
                              "WHERE v.id = %s", (vehicle_id,)).fetchone()
            else:
                c.execute("""INSERT INTO eld_vehicles (conn_id, ext_id, name, vin) VALUES (%s, %s, %s, %s)
                             ON CONFLICT (conn_id, ext_id) DO UPDATE SET name = COALESCE(EXCLUDED.name, eld_vehicles.name),
                                 vin = COALESCE(EXCLUDED.vin, eld_vehicles.vin)""",
                          (conn["id"], p["ext_id"], p.get("name"), p.get("vin")))
                v = c.execute("SELECT v.*, t.active AS t_active FROM eld_vehicles v LEFT JOIN trucks t ON t.id = v.truck_id "
                              "WHERE v.conn_id = %s AND v.ext_id = %s", (conn["id"], p["ext_id"])).fetchone()
            if not v or v["ignored"] or v["t_active"] is False:
                continue
            r = c.execute("""INSERT INTO truck_positions (eld_vehicle_id, truck_id, at, lat, lng, odometer_mi, speed_mph,
                                                          state, place, fuel_pct, eld_driver_ext, source)
                             VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                             ON CONFLICT (eld_vehicle_id, at) DO NOTHING""",
                          (v["id"], v["truck_id"], p["at"], p.get("lat"), p.get("lng"), p.get("odometer_mi"),
                           p.get("speed_mph"), p.get("state"), p.get("place"), p.get("fuel_pct"),
                           p.get("driver_ext"), source))
            n += r.rowcount
            c.execute("UPDATE eld_vehicles SET last_at = GREATEST(last_at, %s) WHERE id = %s", (p["at"], v["id"]))
    return n


def poll_positions(conn: dict) -> int:
    if conn["provider"] == "logitex":
        rows = [parse_logitex_state(x) for x in _logitex_list(
            conn, "/vehicle_state",
            "company_id,location_lat,location_lon,location_text,location_state,speed,odometer,fuel_level,updated_at,"
            "vehicle(id,name,vin)")]
    else:
        rows = [parse_sharp_truck(x) for x in (_request(conn, "GET", "/asset-position/truck-list") or [])]
    return _save_positions(conn, [r for r in rows if r], "live")


def parse_sharp_hos(x: dict) -> dict | None:
    """One driver from Sharp /hos-status/ -> our row (clocks = time left, ms)."""
    if x.get("driverId") is None:
        return None
    cl = ((x.get("hosStatus") or {}).get("usDutyCycle") or {})
    ms = lambda k: int(cl[k]) if isinstance(cl.get(k), (int, float)) else None  # noqa: E731
    since = None
    if isinstance(x.get("eventTimestampMs"), (int, float)):
        since = datetime.fromtimestamp(x["eventTimestampMs"] / 1000, timezone.utc)
    code = x.get("eventCode") if x.get("eventType") in (1, None) else None
    return {"ext_id": str(x["driverId"]), "status": int(code) if isinstance(code, int) and code in HOS_STATUS else None,
            "since": since, "drive": ms("drivingClock"), "shift": ms("shiftClock"), "cycle": ms("cycleClock"),
            "brk": ms("breakClock"), "truck": (str(x["currentTruckNumber"]).strip() if x.get("currentTruckNumber") else None)}


def fetch_hos(conn: dict, now: datetime | None = None) -> int:
    """Sharp only: the hours of service of every active ELD driver (50 per request)."""
    if conn["provider"] != "sharp":
        return 0
    now = now or datetime.now(timezone.utc)
    with db.conn() as c:
        drv = {r["ext_id"]: r["id"] for r in c.execute(
            "SELECT id, ext_id FROM eld_drivers WHERE conn_id = %s AND active AND NOT ignored", (conn["id"],)).fetchall()}
    ids, n = list(drv), 0
    for i in range(0, len(ids), 50):
        res = _request(conn, "GET", "/hos-status/", {"by": "driver", "ids": ",".join(ids[i:i + 50])}) or {}
        rows = [parse_sharp_hos(x) for x in (res.get("result") if isinstance(res, dict) else res) or []]
        with db.conn() as c:
            for h in rows:
                if not h or h["ext_id"] not in drv:
                    continue
                c.execute("""INSERT INTO driver_hos (eld_driver_id, status, status_since, drive_ms, shift_ms, cycle_ms,
                                                     break_ms, truck_number, fetched_at)
                             VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                             ON CONFLICT (eld_driver_id) DO UPDATE SET status = EXCLUDED.status,
                                 status_since = EXCLUDED.status_since, drive_ms = EXCLUDED.drive_ms,
                                 shift_ms = EXCLUDED.shift_ms, cycle_ms = EXCLUDED.cycle_ms, break_ms = EXCLUDED.break_ms,
                                 truck_number = EXCLUDED.truck_number, fetched_at = EXCLUDED.fetched_at""",
                          (drv[h["ext_id"]], h["status"], h["since"], h["drive"], h["shift"], h["cycle"], h["brk"],
                           h["truck"], now))
                n += 1
    with db.conn() as c:
        c.execute("UPDATE eld_connections SET hos_at = %s, hos_error = NULL WHERE id = %s", (now, conn["id"]))
    return n


def dur_short(td: timedelta) -> str:
    """'40 min', '1 h 10 min', '1 d 7 h'."""
    m = max(0, int(td.total_seconds() // 60))
    if m < 60:
        return f"{m} min"
    if m < 24 * 60:
        return f"{m // 60} h {m % 60:02d} min"
    return f"{m // 1440} d {m % 1440 // 60} h"


def same_truck(a: str | None, b: str | None) -> bool:
    """'023048' == '23048', 'E-168' == 'E168' (blank never matches)."""
    n = lambda x: re.sub(r"[\s\-_#]", "", str(x or "")).upper().lstrip("0")  # noqa: E731
    return bool(n(a)) and n(a) == n(b)


def hos_warnings(hos: dict | None, unit: str | None, moving: bool = False) -> list[tuple[str, str]]:
    """v4.3.4: things that don't add up between the truck and the driver's log -> [(level, text)]."""
    out = []
    if not hos or not hos.get("fresh"):
        return out
    if hos.get("truck") and unit and not same_truck(hos["truck"], unit):
        out.append(("amber", f"Logged in on truck {hos['truck']}"))
    if moving and hos.get("status") in (1, 2):
        out.append(("red", f"Truck is moving but his log says {hos['status_text']}"))
    return out


def short_names(names: dict) -> dict:
    """{key: 'Full Name'} -> {key: 'First L.'}; the same short name for 2 people gets more letters ('Ariel Gr.')."""
    parts = {k: (n or "").split() for k, n in names.items()}
    out = {}
    for k, p in parts.items():
        if not p:
            continue
        if len(p) == 1:
            out[k] = p[0]
            continue
        first, last = p[0], p[-1]
        others = [q for k2, q in parts.items() if k2 != k and len(q) > 1 and q[0].lower() == first.lower()]
        n = 1
        while n < len(last) and any(q[-1][:n].lower() == last[:n].lower() for q in others):
            n += 1
        out[k] = f"{first} {last[:n]}{'.' if n < len(last) else ''}"
    return out


def _hm(h: float | None) -> str:
    if h is None:
        return "—"
    m = max(0, int(round(h * 60)))
    return f"{m // 60}:{m % 60:02d}"


def hos_by_driver(driver_ids: list | None = None, now: datetime | None = None) -> dict:
    """Latest hours of service per app driver -> {driver_id: {...}} (only drivers linked in Settings -> ELD)."""
    now = now or datetime.now(timezone.utc)
    q = """SELECT DISTINCT ON (d.driver_id) d.driver_id, h.*
             FROM driver_hos h JOIN eld_drivers d ON d.id = h.eld_driver_id
            WHERE d.driver_id IS NOT NULL AND NOT d.ignored""" + (" AND d.driver_id = ANY(%s)" if driver_ids is not None else "") + \
        " ORDER BY d.driver_id, h.fetched_at DESC"
    with db.conn() as c:
        rows = c.execute(q, (list(driver_ids),) if driver_ids is not None else ()).fetchall()
    out = {}
    for r in rows:
        hr = lambda v: None if v is None else max(0.0, v / 3_600_000)  # noqa: E731
        drive, shift, cycle, brk = hr(r["drive_ms"]), hr(r["shift_ms"]), hr(r["cycle_ms"]), hr(r["break_ms"])
        fresh = now - r["fetched_at"] <= HOS_FRESH
        can = min(x for x in (drive, shift) if x is not None) if (drive is not None or shift is not None) else None
        status = HOS_STATUS.get(r["status"], "")
        if can is not None and (can <= 0.01 or (cycle is not None and cycle <= 0.01)):
            level = "out"
        elif can is not None and can < LOW_DRIVE_H:
            level = "low"
        elif r["status"] == 3 and brk is not None and brk <= 0.01:
            level = "break"
        else:
            level = "ok"
        short = (status + " · " if status else "") + (f"{_hm(drive)} driving left" if level != "out" else "out of hours")
        since_short = dur_short(now - r["status_since"]) if r["status_since"] else ""
        if r["status_since"]:
            from zoneinfo import ZoneInfo
            from . import timezones
            sl = r["status_since"].astimezone(ZoneInfo(config.APP_TIMEZONE))
            since_at = f"{sl:%a} {sl:%I:%M %p}".replace(" 0", " ") + " " + timezones.short_name(sl)
        else:
            since_at = ""
        log = ((status + (" " + since_short if since_short else "") + " · ") if status else "") + \
            (f"{_hm(drive)} driving left" if level != "out" else "out of hours")
        if level == "break":
            log += " · 30-min break due"
        if level == "break":
            short += " · 30-min break due"
        out[r["driver_id"]] = {
            "status": r["status"], "status_text": status, "since": r["status_since"], "drive_h": drive, "shift_h": shift,
            "cycle_h": cycle, "break_h": brk, "fresh": fresh,
            "drive_hm": _hm(drive), "shift_hm": _hm(shift), "cycle_hm": _hm(cycle), "break_hm": _hm(brk), "level": level, "fetched_at": r["fetched_at"],
            "low_cycle": cycle is not None and cycle < LOW_CYCLE_H,
            "short": short,
            "text": (status + " · " if status else "") + f"{_hm(drive)} left · shift {_hm(shift)} · cycle {_hm(cycle)}",
            "since_text": _dur(now - r["status_since"]) if r["status_since"] else "",
            "since_short": since_short, "since_at": since_at, "log": log, "truck": r["truck_number"],
            "as_of": _ago(r["fetched_at"], now)}
    return out


def fetch_history(conn: dict, now: datetime | None = None) -> int:
    """Logitex only: each linked truck's events since the last fetch (pages of 500)."""
    if conn["provider"] != "logitex":
        return 0
    now = now or datetime.now(timezone.utc)
    n = 0
    with db.conn() as c:
        vs = c.execute("""SELECT v.* FROM eld_vehicles v JOIN trucks t ON t.id = v.truck_id
                           WHERE v.conn_id = %s AND NOT v.ignored AND t.active""", (conn["id"],)).fetchall()
    fmt = lambda d: d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]  # noqa: E731  (UTC, no Z)
    for v in vs:
        start = max(v["hist_until"] or now - HIST_FIRST, now - timedelta(days=7))
        while start < now:
            end = min(start + timedelta(hours=24), now)
            off = 0
            while True:
                page = _request(conn, "POST", "/rpc/get_vehicle_events",
                                body={"vehicle_id": v["ext_id"], "start_time": fmt(start), "end_time": fmt(end),
                                      "offset": off, "limit": 500})
                page = page if isinstance(page, list) else []
                n += _save_positions(conn, [parse_logitex_event(e) for e in page], "history", vehicle_id=v["id"])
                if len(page) < 500:
                    break
                off += 500
            with db.conn() as c:
                c.execute("UPDATE eld_vehicles SET hist_until = %s WHERE id = %s", (end, v["id"]))
            start = end
    with db.conn() as c:
        c.execute("UPDATE eld_connections SET hist_at = now() WHERE id = %s", (conn["id"],))
    return n


def poll(force: bool = False, now: datetime | None = None) -> None:
    """Called by the collector every few seconds; does the work only when it's due."""
    now = now or datetime.now(timezone.utc)
    every = timedelta(minutes=interval_minutes())
    for cn in connections(enabled_only=True):
        if cn["provider"] not in WORKING or not secret(cn):
            continue
        if not force and cn["last_poll_at"] and now - cn["last_poll_at"] < every - timedelta(seconds=5):
            continue
        with db.conn() as c:
            c.execute("UPDATE eld_connections SET last_poll_at = %s WHERE id = %s", (now, cn["id"]))
        try:
            if force or not cn["lists_at"] or now - cn["lists_at"] > LISTS_EVERY:
                refresh_lists(cn)
            got = poll_positions(cn)
            if cn["provider"] == "logitex" and (force or not cn["hist_at"] or now - cn["hist_at"] > HIST_EVERY):
                got += fetch_history(cn, now)
            if cn["provider"] == "sharp":
                try:                                     # hours of service: a problem here never stops the positions
                    fetch_hos(cn, now)
                except EldError as e:
                    log.warning("ELD sharp hours of service: %s", e)
                    with db.conn() as c:
                        c.execute("UPDATE eld_connections SET hos_error = %s WHERE id = %s", (str(e)[:300], cn["id"]))
            with db.conn() as c:
                info = c.execute("""SELECT count(*) FILTER (WHERE NOT ignored AND truck_id IS NOT NULL) AS linked,
                                           count(*) FILTER (WHERE NOT ignored) AS seen FROM eld_vehicles WHERE conn_id = %s""",
                                 (cn["id"],)).fetchone()
                nd = c.execute("SELECT count(*) AS n FROM eld_drivers WHERE conn_id = %s AND active AND NOT ignored",
                               (cn["id"],)).fetchone()["n"]
                c.execute("""UPDATE eld_connections SET last_ok_at = now(), last_error = NULL, info = %s WHERE id = %s""",
                          (f"{info['seen']} trucks ({info['linked']} linked) · {nd} drivers", cn["id"]))
            log.info("ELD %s: %d new positions", cn["provider"], got)
        except EldError as e:
            log.warning("ELD %s: %s", cn["provider"], e)
            with db.conn() as c:
                c.execute("UPDATE eld_connections SET last_error = %s WHERE id = %s", (str(e)[:300], cn["id"]))
        except Exception as e:  # noqa: BLE001 - never let one ELD stop the collector
            log.exception("ELD %s failed", cn["provider"])
            with db.conn() as c:
                c.execute("UPDATE eld_connections SET last_error = %s WHERE id = %s",
                          (f"Unexpected error ({type(e).__name__})", cn["id"]))


def test(provider: str, token: str, company_id: str | None = None, account_id: str | None = None) -> tuple[bool, str]:
    """Try a token before saving it: (ok, message). Nothing is stored."""
    tmp = {"id": None, "provider": provider, "secret_enc": None, "company_id": company_id,
           "account_id": account_id, "_token": token}
    try:
        if provider == "logitex":
            if not company_id:
                return False, "Enter your company ID (UUID) - every request is filtered to it."
            comp = _request(tmp, "GET", "/company", {"id": f"eq.{company_id}", "select": "id,name"})
            if not comp:
                return False, "The token works, but no company with that ID is shared with it. Check the company ID."
            vs = _logitex_list(tmp, "/vehicle", "id,company_id")
            return True, f"Test OK — {comp[0].get('name') or 'your company'} found, {len(vs)} trucks."
        if provider == "sharp":
            trucks = _request(tmp, "GET", "/asset-position/truck-list") or []
            drivers = _request(tmp, "GET", "/drivers/") or []
            return True, f"Test OK — {len(trucks)} trucks with location, {len(drivers)} drivers."
        return False, "Motive comes in a later version."
    except EldError as e:
        return False, str(e)


# --------------------------------------------------------------------------- live view (Fleet -> Map)

def is_parked(t: dict, today: date) -> bool:
    return bool(t.get("park_since")) and (not t.get("park_until") or t["park_until"] > today)


def _ago(d: datetime, now: datetime) -> str:
    s = (now - d).total_seconds()
    if s < 90:
        return "just now"
    if s < 3600:
        return f"{int(s // 60)} min ago"
    if s < 86400:
        return f"{int(s // 3600)} h {int(s % 3600 // 60)} min ago"
    return f"{d.astimezone(timezone.utc):%b} {d.day}"


def _dur(td: timedelta) -> str:
    m = int(td.total_seconds() // 60)
    return f"{m} min" if m < 60 else (f"{m // 60} h {m % 60:02d} min" if m < 48 * 60 else f"{m // 1440} days")


def live(today: date | None = None, now: datetime | None = None) -> dict:
    """Every truck with its last known position. -> {"active": [...], "parked": [...], "off": [...], "unlinked": n}"""
    now = now or datetime.now(timezone.utc)
    from . import board
    today = today or board.today()
    with db.conn() as c:
        trucks = c.execute("""
            SELECT t.*, (SELECT d.name FROM truck_assignments a JOIN drivers d ON d.id = a.driver_id
                          WHERE a.truck_id = t.id AND a.start_date <= %(d)s AND (a.end_date IS NULL OR a.end_date >= %(d)s)
                          ORDER BY a.start_date DESC LIMIT 1) AS driver,
                   (SELECT a.driver_id FROM truck_assignments a
                     WHERE a.truck_id = t.id AND a.start_date <= %(d)s AND (a.end_date IS NULL OR a.end_date >= %(d)s)
                     ORDER BY a.start_date DESC LIMIT 1) AS driver_id
              FROM trucks t ORDER BY t.unit_number""", {"d": today}).fetchall()
        last = {r["truck_id"]: r for r in c.execute("""
            SELECT DISTINCT ON (p.truck_id) p.*, cn.provider, cn.name AS eld_name
              FROM truck_positions p JOIN eld_vehicles v ON v.id = p.eld_vehicle_id JOIN eld_connections cn ON cn.id = v.conn_id
             WHERE p.truck_id IS NOT NULL ORDER BY p.truck_id, p.at DESC""").fetchall()}
        moved = {r["truck_id"]: r["at"] for r in c.execute(f"""
            SELECT truck_id, max(at) AS at FROM truck_positions
             WHERE truck_id IS NOT NULL AND speed_mph > {MOVING_MPH} GROUP BY truck_id""").fetchall()}
        linked = {r["truck_id"]: r for r in c.execute("""
            SELECT DISTINCT ON (v.truck_id) v.truck_id, cn.provider FROM eld_vehicles v JOIN eld_connections cn ON cn.id = v.conn_id
             WHERE v.truck_id IS NOT NULL AND NOT v.ignored ORDER BY v.truck_id, v.last_at DESC NULLS LAST""").fetchall()}
        unlinked = c.execute("""SELECT count(*) AS n FROM eld_vehicles v JOIN eld_connections cn ON cn.id = v.conn_id
                                 WHERE v.truck_id IS NULL AND NOT v.ignored AND v.active AND cn.enabled""").fetchone()["n"]
    # the driver's current load (loaded) or next one (booked), for the truck card on the map
    dids = [t["driver_id"] for t in trucks if t["driver_id"]]
    loads = {}
    if dids:
        with db.conn() as c:
            for r in c.execute("""
                SELECT DISTINCT ON (l.driver_id) l.id, l.bill_number, l.driver_id, l.loaded_at, l.pickup_date, l.drop_date,
                       pu.city AS pu_city, pu.state AS pu_state, dr.city AS dr_city, dr.state AS dr_state
                  FROM loads l
                  LEFT JOIN LATERAL (SELECT city, state FROM stops s WHERE s.load_id = l.id ORDER BY (s.kind <> 'pickup'), s.seq LIMIT 1) pu ON TRUE
                  LEFT JOIN LATERAL (SELECT city, state FROM stops s WHERE s.load_id = l.id ORDER BY (s.kind <> 'drop'), s.seq DESC LIMIT 1) dr ON TRUE
                 WHERE l.driver_id = ANY(%s) AND l.delivered_at IS NULL
                   AND COALESCE(l.drop_date, l.pickup_date) >= %s
                 ORDER BY l.driver_id, (l.loaded_at IS NULL), l.pickup_date NULLS LAST, l.id""",
                               (dids, today - timedelta(days=3))).fetchall():
                pu = ", ".join(x for x in ((r["pu_city"] or "").title(), r["pu_state"] or "") if x) or "?"
                dr = ", ".join(x for x in ((r["dr_city"] or "").title(), r["dr_state"] or "") if x) or "?"
                bill = r["bill_number"] or f"#{r['id']}"
                if r["loaded_at"]:
                    txt = f"Load {bill} · {pu} → {dr}" + (f" · DEL {r['drop_date']:%a %m/%d}" if r["drop_date"] else "")
                else:
                    txt = f"Next: {bill} · {pu} → {dr}" + (f" · PU {r['pickup_date']:%a %m/%d}" if r["pickup_date"] else "")
                loads[r["driver_id"]] = {"id": r["id"], "text": txt}
    hos_all = hos_by_driver([t["driver_id"] for t in trucks if t["driver_id"]], now) if any(t["driver_id"] for t in trucks) else {}
    out = {"active": [], "parked": [], "off": [], "unlinked": unlinked}
    for t in trucks:
        p = last.get(t["id"])
        hz = hos_all.get(t["driver_id"])
        row = {**t, "pos": p, "load": loads.get(t["driver_id"]), "hos": hz if hz and hz["fresh"] else None, "eld": PROVIDERS.get((p or linked.get(t["id"]) or {}).get("provider"), "")
                                       .replace(" (via Logitex)", "").replace(" ELD", "") or None}
        if p:
            stale = now - p["at"] > STALE
            moving = (p["speed_mph"] or 0) > MOVING_MPH and not stale
            since = moved.get(t["id"])
            row.update(seen=_ago(p["at"], now), stale=stale, moving=moving,
                       status=(f"Moving · {int(p['speed_mph'])} mph" if moving else
                               ("No new data" if stale else
                                "Stopped" + (f" · {_dur(now - since)}" if since and since < p["at"] else ""))),
                       odo=f"{float(p['odometer_mi']):,.0f} mi" if p["odometer_mi"] is not None else "—",
                       fuel=f"{float(p['fuel_pct']):.0f}%" if p["fuel_pct"] is not None else "—",
                       low_fuel=p["fuel_pct"] is not None and float(p["fuel_pct"]) < 25)
        else:
            row.update(seen=None, stale=True, moving=False, status="No ELD data" if row["eld"] else "No ELD linked",
                       odo="—", fuel="—", low_fuel=False)
        row["hos_warn"] = hos_warnings(row["hos"], t["unit_number"], bool(row.get("moving")))
        row["warn_text"] = " · ".join(w for _, w in row["hos_warn"])
        row["warn_level"] = "red" if any(lv == "red" for lv, _ in row["hos_warn"]) else "amber"
        if not t["active"]:
            out["off"].append(row)
        elif is_parked(t, today):
            out["parked"].append(row)
        else:
            out["active"].append(row)
    out["active"].sort(key=lambda r: (r["pos"] is None, r["stale"], r["unit_number"]))
    allrows = out["active"] + out["parked"] + out["off"]
    sn = short_names({r["id"]: r["driver"] for r in allrows if r.get("driver")})
    for r in allrows:
        r["short"] = sn.get(r["id"]) or ""
    return out


# --------------------------------------------------------------------------- a load's trip (actual miles, arrivals)

def _miles(a, b) -> float:
    la1, lo1, la2, lo2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 3958.8 * 2 * math.asin(math.sqrt(h))


def _positions(truck_id: int, start: datetime, end: datetime) -> list[dict]:
    with db.conn() as c:
        return c.execute("""SELECT at, lat, lng, odometer_mi, speed_mph, state FROM truck_positions
                             WHERE truck_id = %s AND at >= %s AND at < %s ORDER BY at""", (truck_id, start, end)).fetchall()


def _odo_at(ps: list[dict], when: datetime) -> float | None:
    best = min((p for p in ps if p["odometer_mi"] is not None), key=lambda p: abs((p["at"] - when).total_seconds()), default=None)
    if best and abs((best["at"] - when).total_seconds()) <= 3 * 3600:
        return float(best["odometer_mi"])
    return None


def state_miles(ps: list[dict]) -> dict:
    """Miles per state between consecutive points (a state change splits that step half / half)."""
    out: dict = {}
    for a, b in zip(ps, ps[1:]):
        if a["odometer_mi"] is None or b["odometer_mi"] is None:
            continue
        d = float(b["odometer_mi"]) - float(a["odometer_mi"])
        hours = max((b["at"] - a["at"]).total_seconds() / 3600, 1 / 60)
        if d <= 0 or d > max(5.0, hours * 90):
            continue
        if a["state"] == b["state"] or not a["state"] or not b["state"]:
            st = b["state"] or a["state"] or "?"
            out[st] = out.get(st, 0) + d
        else:
            out[a["state"]] = out.get(a["state"], 0) + d / 2
            out[b["state"]] = out.get(b["state"], 0) + d / 2
    return {k: round(v, 1) for k, v in sorted(out.items(), key=lambda kv: -kv[1])}


def trip(load: dict, stops: list[dict]) -> dict | None:
    """Arrivals / departures at each stop with a map point, actual miles, miles by state, suggestions.
    load: needs id, eff_truck_id, pickup_date, drop_date, status, loaded_at, delivered_at."""
    tid = load.get("eff_truck_id")
    if not tid:
        return None
    first = load.get("pickup_date") or (stops[0]["stop_date"] if stops and stops[0].get("stop_date") else None)
    lastd = load.get("drop_date") or (stops[-1]["stop_date"] if stops and stops[-1].get("stop_date") else None)
    if not first:
        return None
    start = datetime.combine(first - timedelta(days=1), datetime.min.time(), timezone.utc)
    end = datetime.combine((lastd or first) + timedelta(days=3), datetime.min.time(), timezone.utc)
    ps = _positions(tid, start, end)
    if not ps:
        return {"none": True}
    visits, cursor = [], 0
    for s in stops:
        v = {"stop": s, "arrived": None, "left": None, "odo_in": None, "odo_out": None}
        if s.get("lat") is not None and s.get("lng") is not None:
            pt = (float(s["lat"]), float(s["lng"]))
            for i in range(cursor, len(ps)):
                p = ps[i]
                if p["lat"] is None:
                    continue
                near = _miles(pt, (p["lat"], p["lng"])) <= NEAR_MI
                if near and not v["arrived"]:
                    v["arrived"], v["odo_in"] = p["at"], p["odometer_mi"]
                elif v["arrived"] and not near:
                    v["left"], v["odo_out"] = ps[i - 1]["at"], ps[i - 1]["odometer_mi"]
                    cursor = i
                    break
        if v["arrived"] and v["left"]:
            v["waited"] = _dur(v["left"] - v["arrived"])
            v["wait_min"] = int((v["left"] - v["arrived"]).total_seconds() // 60)
        visits.append(v)
    picks = [v for v in visits if v["stop"]["kind"] == "pickup"]
    drops = [v for v in visits if v["stop"]["kind"] == "drop"]
    t0 = picks[0]["left"] if picks and picks[0]["left"] else load.get("loaded_at")
    t1 = drops[-1]["arrived"] if drops and drops[-1]["arrived"] else load.get("delivered_at")
    actual, how, by_state = None, None, {}
    if t0 and t1 and t1 > t0:
        o0, o1 = _odo_at(ps, t0), _odo_at(ps, t1)
        if o0 is not None and o1 is not None and o1 > o0:
            actual = round(o1 - o0)
            how = "from leaving the pickup to arriving at the delivery" if (picks and picks[0]["left"] and drops and drops[-1]["arrived"]) \
                else "from Loaded to Delivered times"
            by_state = state_miles([p for p in ps if t0 <= p["at"] <= t1])
    sugg = None
    if load.get("status") == "booked" and picks and picks[0]["left"]:
        sugg = {"status": "loaded", "at": picks[0]["left"], "text": "The truck left the pickup"}
    elif load.get("status") == "loaded" and drops and drops[-1]["left"]:
        sugg = {"status": "delivered", "at": drops[-1]["left"], "text": "The truck left the delivery"}
    return {"none": False, "visits": visits, "actual": actual, "how": how, "by_state": by_state, "suggest": sugg,
            "points": len(ps), "no_map_points": not any(s.get("lat") is not None for s in stops)}


# --------------------------------------------------------------------------- v4.4.2: live truck + ETA on the load page

ETA_MPH = 55.0              # average speed incl. traffic and fuel stops (setting eta_mph)
ETA_DWELL_H = 1.0           # time at each stop before the next one (setting eta_dwell_h)
DRIVE_LIMIT_H = 11.0        # after this much driving the driver takes ...
REST_H = 10.0               # ... a 10 h break
REST_IN_ETA = False         # v4.3.2: no 10 h break in the ETA for now (we don't know the driver's real hours)
ROAD_FACTOR = 1.2           # straight line -> road miles when the truck is off the planned route
OFF_ROUTE_MI = 15.0         # further than this from the route line = use the straight line
EARLY_H = 2.0               # more than this before the appointment = "Early"
LATE_GRACE_MIN = 15         # later than this = "Late"


def eta_settings() -> dict:
    out = {"mph": ETA_MPH, "dwell_h": ETA_DWELL_H}
    with db.conn() as c:
        for r in c.execute("SELECT key, value FROM settings WHERE key IN ('eta_mph', 'eta_dwell_h')").fetchall():
            try:
                v = float(r["value"])
            except (TypeError, ValueError):
                continue
            if r["key"] == "eta_mph" and 20 <= v <= 80:
                out["mph"] = v
            elif r["key"] == "eta_dwell_h" and 0 <= v <= 12:
                out["dwell_h"] = v
    return out


def hours_text(h: float) -> str:
    m = int(round(h * 60 / 10) * 10)          # to 10 minutes - it's an estimate
    if m < 60:
        return f"{max(m, 10)} min"
    return f"{m // 60} h" + (f" {m % 60:02d} min" if m % 60 else "")


def last_position(truck_id: int) -> dict | None:
    with db.conn() as c:
        return c.execute("""SELECT p.at, p.lat, p.lng, p.speed_mph, p.place, p.state, cn.provider
                              FROM truck_positions p JOIN eld_vehicles v ON v.id = p.eld_vehicle_id
                              JOIN eld_connections cn ON cn.id = v.conn_id
                             WHERE p.truck_id = %s AND p.lat IS NOT NULL ORDER BY p.at DESC LIMIT 1""", (truck_id,)).fetchone()


def _nearest(line: list, pt) -> tuple[int, float]:
    best, bd = 0, float("inf")
    for i, v in enumerate(line):
        d = _miles(pt, (v[0], v[1]))
        if d < bd:
            best, bd = i, d
    return best, bd


def _along(line: list, i: int, j: int) -> float:
    return sum(_miles(line[k], line[k + 1]) for k in range(i, j))


def _stop_zone(s: dict, office: str) -> str:
    from . import timezones
    return s.get("tz") or timezones.zone_for(s.get("state"), s.get("city")) or office


def _local_text(d: datetime, zone: str) -> str:
    from . import timezones
    from zoneinfo import ZoneInfo
    x = d.astimezone(ZoneInfo(zone))
    return f"{x:%a} {x:%I:%M %p}".replace(" 0", " ") + " " + timezones.short_name(x)


class _Hours:
    """v4.3.3: a driver's hours-of-service clocks while the ETA "drives" him to the stops (US property rules:
    11 h driving, 14 h shift, 30-min break after 8 h driving, 70 h / 8 days; 10 h reset, 34 h restart)."""

    def __init__(self, h: dict, now: datetime):
        self.drive, self.shift = h["drive_h"] or 0.0, h["shift_h"] or 0.0
        self.cycle = h["cycle_h"] if h["cycle_h"] is not None else 70.0
        self.brk = h["break_h"] if h["break_h"] is not None else 8.0
        self.events: list[str] = []
        self.start_rest = 0.0
        # resting right now with no hours left: only the rest of his 10 h break is still to come
        if h.get("status") in (1, 2) and min(self.drive, self.shift) <= 0.01 and h.get("since"):
            done = (now - h["since"]).total_seconds() / 3600
            self.start_rest = max(0.0, REST_H - done)
            self._reset()                               # after that rest his clocks are fresh

    def _reset(self):
        self.drive, self.shift, self.brk = 11.0, 14.0, 8.0

    def wall_for_drive(self, h: float) -> float:
        """Hours on the clock to drive h hours, with the breaks the rules need."""
        wall = 0.0
        if self.start_rest:
            wall, self.start_rest = self.start_rest, 0.0
            self.events.append("rest of his 10 h break")
        guard = 0
        while h > 1e-6 and guard < 100:
            guard += 1
            if self.cycle <= 1e-6:
                wall += 34.0
                self.cycle = 70.0
                self._reset()
                self.events.append("34 h restart")
                continue
            if min(self.drive, self.shift) <= 1e-6:
                wall += REST_H
                self._reset()
                self.events.append("10 h break")
                continue
            if self.brk <= 1e-6:
                wall += 0.5
                self.shift -= 0.5
                self.brk = 8.0
                self.events.append("30-min break")
                continue
            d = min(h, self.drive, self.shift, self.cycle, self.brk)
            h -= d
            wall += d
            self.drive -= d
            self.shift -= d
            self.cycle -= d
            self.brk -= d
        return wall

    def on_duty(self, h: float) -> None:
        """Time at a stop: counts toward the 14 h shift and the cycle; 30 min or more also clears the break."""
        self.shift -= h
        self.cycle -= h
        if h >= 0.5:
            self.brk = 8.0


def _breaks_text(events: list[str]) -> str:
    if not events:
        return ""
    parts = []
    for name in ("rest of his 10 h break", "34 h restart", "10 h break", "30-min break"):
        k = events.count(name)
        if k:
            parts.append(f"{k} × {name}" if k > 1 else name)
    return "incl. " + ", ".join(parts)


def eta(load: dict, stops: list[dict], trip_: dict | None, now: datetime | None = None,
        pos: dict | None = None, opts: dict | None = None, hos: dict | None = None) -> dict | None:
    """Where the load's truck is now and when it reaches each stop that's left.
    -> {"pos", "fresh", "place", "moving", "seen", "to_next", "rows": [...], "pin"} or None (no truck)."""
    from . import timezones
    tid = load.get("eff_truck_id")
    if not tid:
        return None
    now = now or datetime.now(timezone.utc)
    opts = opts or eta_settings()
    mph, dwell = opts["mph"], opts["dwell_h"]
    office = config.APP_TIMEZONE
    pos = pos if pos is not None else last_position(tid)
    delivered = bool(load.get("delivered_at")) or load.get("status") == "delivered"
    fresh = bool(pos) and now - pos["at"] <= STALE
    if hos is None and load.get("driver_id") and not load.get("_no_hos"):
        hos = hos_by_driver([load["driver_id"]], now).get(load["driver_id"])
    use_hos = bool(hos and hos.get("fresh") and hos.get("drive_h") is not None and hos.get("shift_h") is not None)
    out = {"hos": hos, "use_hos": use_hos,
           "pos": pos, "fresh": fresh, "delivered": delivered, "rows": [], "to_next": None, "pin": None,
           "seen": _ago(pos["at"], now) if pos else None,
           "moving": bool(pos) and fresh and (pos["speed_mph"] or 0) > MOVING_MPH,
           "speed": int(pos["speed_mph"] or 0) if pos else 0,
           "place": (pos.get("place") or "") if pos else "", "mph": mph, "dwell_h": dwell}
    if pos and fresh and not delivered:
        out["pin"] = {"lat": pos["lat"], "lng": pos["lng"], "moving": out["moving"]}
    visits = {id(v["stop"]): v for v in (trip_ or {}).get("visits", [])} if trip_ and not trip_.get("none") else {}
    loaded = load.get("status") in ("loaded", "delivered") or bool(load.get("loaded_at"))

    # which stops are done: left (ELD), or pickups once the load is Loaded, or everything once Delivered
    rows, nxt = [], None
    count = {"pickup": 0, "drop": 0}
    for i, s in enumerate(stops):
        count[s["kind"]] += 1
        v = visits.get(id(s)) or {}
        zone = _stop_zone(s, office)
        appt = timezones.local_dt(s.get("stop_date"), s.get("appt_time"), zone, office)
        r = {"stop": s, "label": ("P" if s["kind"] == "pickup" else "D") + str(count[s["kind"]]), "zone": zone,
             "appt": appt, "appt_end": timezones.window_end_dt(appt, s.get("appt_end"), s.get("appt_end_date")) if s.get("appt_time") else None,
             "appt_text": ((_local_text(appt, zone) if not (s.get("appt_end") or s.get("appt_end_date")) else
                            _local_text(appt, zone).rsplit(" ", 1)[0] + "–"
                            + (f"{s['appt_end_date']:%a} " if s.get("appt_end_date") else "")
                            + (timezones.fmt_time(s["appt_end"]) if s.get("appt_end") else "end of day") + " " + timezones.short_name(appt))
                           if s.get("appt_time") else
                                         (f"{s['stop_date']:%a %m/%d}" + " (no time)" if s.get("stop_date") else "—")),
             "arrived": v.get("arrived"), "left": v.get("left"), "eta": None, "eta_text": None, "vs": None, "state": "left"}
        if v.get("arrived"):
            from zoneinfo import ZoneInfo
            lt = v["left"].astimezone(ZoneInfo(zone)) if v.get("left") else None
            r["visit_text"] = _local_text(v["arrived"], zone) + " → " + \
                (f"{lt:%I:%M %p}".lstrip("0") if lt and lt.date() == v["arrived"].astimezone(ZoneInfo(zone)).date()
                 else (_local_text(v["left"], zone) if lt else "still there"))
            r["left_text"] = _local_text(v["left"], zone) if v.get("left") else None
            r["arrived_text"] = _local_text(v["arrived"], zone)
        if v.get("left") or delivered or (loaded and s["kind"] == "pickup" and not v.get("arrived")):
            r["state"] = "done"
        elif v.get("arrived"):
            r["state"] = "here"
        else:
            r["state"] = "ahead"
        if nxt is None and r["state"] in ("here", "ahead"):
            nxt = i
        rows.append(r)
    out["rows"] = rows
    if nxt is None or not out["pin"]:
        return out
    ns = stops[nxt]
    if rows[nxt]["state"] == "ahead" and not visits and ns.get("lat") is not None \
            and _miles((float(pos["lat"]), float(pos["lng"])), (float(ns["lat"]), float(ns["lng"]))) <= NEAR_MI:
        rows[nxt]["state"] = "here"             # no trip data (Today): close enough to the stop = there

    # miles from the truck to each stop that's left
    line = [(float(a), float(b)) for a, b in (load.get("route_geometry") or [])]
    here = (float(pos["lat"]), float(pos["lng"]))
    drive_h, clock, prev_pt = 0.0, now, here
    clk = _Hours(hos, now) if use_hos else None
    on_route = None
    if line:
        ti, td = _nearest(line, here)
        on_route = (ti, td) if td <= OFF_ROUTE_MI else None
    for k in range(nxt, len(stops)):
        s, r = stops[k], rows[k]
        pt = (float(s["lat"]), float(s["lng"])) if s.get("lat") is not None else None
        if r["state"] == "here":
            r["eta_text"] = "At the stop"
            clock += timedelta(hours=dwell)
            if clk:
                clk.on_duty(dwell)
            prev_pt = pt or prev_pt
            continue
        if k == nxt:
            mi = None
            if pt and on_route:
                si, sd = _nearest(line, pt)
                if si >= on_route[0] and sd <= OFF_ROUTE_MI:
                    mi = on_route[1] + _along(line, on_route[0], si) + sd
            if mi is None and pt:
                mi = _miles(here, pt) * ROAD_FACTOR
            out["to_next"] = round(mi) if mi is not None else None
        else:
            mi = float(s["leg_miles"]) if s.get("leg_miles") else (_miles(prev_pt, pt) * ROAD_FACTOR if pt and prev_pt else None)
        if mi is None:
            break                          # can't place this stop - stop guessing
        h = mi / mph
        if clk:                                     # v4.3.3: his real hours (Sharp)
            before = len(clk.events)
            clock += timedelta(hours=clk.wall_for_drive(h))
            ev_here = clk.events[before:]
            rests = sum(1 for e in ev_here if e in ("10 h break", "34 h restart", "rest of his 10 h break"))
            r["breaks"] = _breaks_text(ev_here)
            r["out_of_hours"] = rests > 0
        else:
            rests = (int((drive_h + h) // DRIVE_LIMIT_H) - int(drive_h // DRIVE_LIMIT_H)) if REST_IN_ETA else 0
            clock += timedelta(hours=h + rests * REST_H)
            r["breaks"], r["out_of_hours"] = "", False
        drive_h += h
        r["eta"], r["miles"], r["rests"] = clock, round(mi), rests
        r["eta_text"] = "about " + _local_text(clock, r["zone"])
        if r["appt"]:
            diff = (clock - (r["appt_end"] or r["appt"])).total_seconds() / 60     # late = after the window ends
            early = (r["appt"] - clock).total_seconds() / 60                       # early = long before it opens
            if not s.get("appt_time"):
                r["vs"] = ("late", "Late — after that day") if diff > 0 else ("ok", "On time")
            elif diff > LATE_GRACE_MIN:
                r["vs"] = ("late", "Late " + hours_text(diff / 60) + (" · out of hours" if r["out_of_hours"] else ""))
            elif early > EARLY_H * 60:
                r["vs"] = ("early", "Early " + hours_text(early / 60))
            else:
                r["vs"] = ("ok", "On time")
        clock += timedelta(hours=dwell)
        if clk:
            clk.on_duty(dwell)
        prev_pt = pt
    return out


def etas_for_events(evs: list[dict], now: datetime | None = None) -> dict:
    """v4.3.2: ETA for the rows on Today - Booked pickups and Loaded drops of trucks with a fresh ELD position.
    -> {(load_id, 'pickup'|'drop'): {"text", "cls", "sub", "late_min"}}"""
    want = {e["id"] for e in evs if not e.get("leg") and e.get("driver_id")
            and ((e["kind"] == "pickup" and e["status"] == "booked") or (e["kind"] == "drop" and e["status"] == "loaded"))}
    if not want or not connections():
        return {}
    now = now or datetime.now(timezone.utc)
    opts = eta_settings()
    with db.conn() as c:
        loads = c.execute("""SELECT id, eff_truck_id, status, loaded_at, delivered_at, route_geometry
                               FROM loads_ext WHERE id = ANY(%s) AND eff_truck_id IS NOT NULL""", (list(want),)).fetchall()
        if not loads:
            return {}
        stops: dict = {}
        for st in c.execute("SELECT * FROM stops WHERE load_id = ANY(%s) ORDER BY load_id, seq", ([l["id"] for l in loads],)).fetchall():
            stops.setdefault(st["load_id"], []).append(st)
        pos = {r["truck_id"]: r for r in c.execute("""
            SELECT DISTINCT ON (p.truck_id) p.truck_id, p.at, p.lat, p.lng, p.speed_mph, p.place, p.state
              FROM truck_positions p WHERE p.truck_id = ANY(%s) AND p.lat IS NOT NULL ORDER BY p.truck_id, p.at DESC""",
                                                            (list({l["eff_truck_id"] for l in loads}),)).fetchall()}
    hos_all = hos_by_driver(list({e["driver_id"] for e in evs if e.get("driver_id")}), now)
    drv_of = {e["id"]: e["driver_id"] for e in evs}
    out = {}
    for l in loads:
        p = pos.get(l["eff_truck_id"])
        hos_l = hos_all.get(drv_of.get(l["id"]))
        sts = stops.get(l["id"]) or []
        if not sts:
            continue
        for kind in ("pickup", "drop"):
            if not p:
                continue                               # no ELD on this truck: show nothing
            if now - p["at"] > STALE:
                out[(l["id"], kind)] = {"text": "no ELD data", "cls": "none", "sub": "last seen " + _ago(p["at"], now), "late_min": 0}
                continue
            ev = eta({**l, "_no_hos": True}, sts, None, now=now, pos=p, opts=opts, hos=hos_l)
            idx = [i for i, st in enumerate(sts) if st["kind"] == kind]
            if not idx:
                continue
            r = ev["rows"][idx[0] if kind == "pickup" else idx[-1]]
            if r["state"] == "here":
                out[(l["id"], kind)] = {"text": "At the stop", "cls": "here", "sub": "", "late_min": 0}
            elif r.get("eta"):
                vs = r.get("vs")
                cls = vs[0] if vs else "plain"
                late_min = int(((r["eta"] - (r.get("appt_end") or r["appt"])).total_seconds()) // 60) if (vs and vs[0] == "late") else 0
                out[(l["id"], kind)] = {"text": "ETA " + r["eta_text"].replace("about ", "") + (f" · {vs[1]}" if vs else ""),
                                        "cls": cls, "sub": f"{r['miles']:,} mi" + (" · " + ev["place"] if ev.get("place") else "")
                                        + (" · " + r["breaks"] if r.get("breaks") else ""),
                                        "late_min": late_min, "out_of_hours": bool(r.get("out_of_hours")) and cls == "late",
                                        "hours": ev["use_hos"]}
            else:
                out[(l["id"], kind)] = {"text": "no ETA", "cls": "none", "sub": "stop not on the map yet", "late_min": 0}
    return out


# --------------------------------------------------------------------------- IFTA

def quarter_bounds(key: str | None, today: date) -> tuple[str, date, date]:
    m = re.fullmatch(r"(\d{4})Q([1-4])", key or "")
    y, q = (int(m.group(1)), int(m.group(2))) if m else (today.year, (today.month - 1) // 3 + 1)
    start = date(y, 3 * q - 2, 1)
    end = date(y + (q == 4), 1 if q == 4 else 3 * q + 1, 1)
    return f"{y}Q{q}", start, end


def ifta(start: date, end: date) -> dict:
    """Miles per state per truck (from saved positions; each ELD device separately, then summed per truck)."""
    s = datetime.combine(start, datetime.min.time(), timezone.utc)
    e = datetime.combine(end, datetime.min.time(), timezone.utc)
    with db.conn() as c:
        rows = c.execute("""
            WITH p AS (
              SELECT truck_id, at, odometer_mi, state,
                     lag(at) OVER w AS pat, lag(odometer_mi) OVER w AS podo, lag(state) OVER w AS pstate
                FROM truck_positions
               WHERE at >= %(s)s - interval '1 day' AND at < %(e)s AND odometer_mi IS NOT NULL AND truck_id IS NOT NULL
              WINDOW w AS (PARTITION BY eld_vehicle_id ORDER BY at)),
            d AS (
              SELECT truck_id, state, pstate, odometer_mi - podo AS mi, at - pat AS gap FROM p
               WHERE podo IS NOT NULL AND at >= %(s)s AND odometer_mi - podo > 0
                 AND odometer_mi - podo <= GREATEST(5, EXTRACT(EPOCH FROM at - pat) / 3600 * 90))
            SELECT truck_id, st, round(sum(m)::numeric, 1) AS mi FROM (
              SELECT truck_id, COALESCE(state, pstate, '?') AS st,
                     CASE WHEN pstate IS NULL OR state IS NULL OR pstate = state THEN mi ELSE mi / 2 END AS m FROM d
              UNION ALL
              SELECT truck_id, pstate, mi / 2 FROM d WHERE pstate IS NOT NULL AND state IS NOT NULL AND pstate <> state) x
             GROUP BY truck_id, st""", {"s": s, "e": e}).fetchall()
        gaps = {r["truck_id"]: r["n"] for r in c.execute("""
            WITH p AS (SELECT truck_id, at, state, lag(at) OVER w AS pat, lag(state) OVER w AS pstate
                         FROM truck_positions WHERE at >= %(s)s AND at < %(e)s AND truck_id IS NOT NULL
                       WINDOW w AS (PARTITION BY eld_vehicle_id ORDER BY at))
            SELECT truck_id, count(*) AS n FROM p
             WHERE pat IS NOT NULL AND at - pat > interval '60 minutes' AND state IS DISTINCT FROM pstate GROUP BY truck_id""",
                                                           {"s": s, "e": e}).fetchall()}
        trucks = {t["id"]: t for t in c.execute("SELECT id, unit_number, active FROM trucks").fetchall()}
    by_truck: dict = {}
    for r in rows:
        by_truck.setdefault(r["truck_id"], {})[r["st"]] = float(r["mi"])
    states = sorted({st for d in by_truck.values() for st in d}, key=lambda st: -sum(d.get(st, 0) for d in by_truck.values()))
    out = []
    for tid, d in sorted(by_truck.items(), key=lambda kv: trucks.get(kv[0], {}).get("unit_number", "")):
        out.append({"truck_id": tid, "unit": trucks.get(tid, {}).get("unit_number", "?"), "cells": [d.get(st) for st in states],
                    "total": round(sum(d.values()), 1), "gaps": gaps.get(tid, 0)})
    totals = [round(sum((r["cells"][i] or 0) for r in out), 1) for i in range(len(states))]
    return {"states": states, "rows": out, "totals": totals, "total": round(sum(totals), 1)}
