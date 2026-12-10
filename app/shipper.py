"""
v4.3.5: the shipper list - every load picking up at one shipper yard (North Platte) on one day, for the email to
the yard: #, Load #, Ref #, stops (city names), driver, phone, truck / trailer, Preload/ETA.

Preload/ETA: the preloaded trailer's number; otherwise the ETA to the yard from the ELD as a whole hour in the
yard's time ("8 PM", "Thu 8 AM" when it's another day), "In yard", "Picked up", or blank.
"""
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import board, config, db, eld, timezones, yard

IN_YARD_MI = 3.0            # the truck within this distance of the pickup = "In yard"


def _hour_text(dt: datetime, zone: str, day: date) -> str:
    """Rounded to the whole hour, in the yard's time: '8 PM', 'Thu 8 AM' (another day than the list)."""
    x = dt.astimezone(ZoneInfo(zone))
    x = (x + timedelta(minutes=30)).replace(minute=0, second=0, microsecond=0)
    h = x.strftime("%I %p").lstrip("0")
    return h if x.date() == day else f"{x:%a} {h}"


def _yard_pickup(stops: list[dict], y: dict) -> dict | None:
    for s in stops:
        if s["kind"] == "pickup" and yard.match_yard([y], s.get("city"), s.get("state")):
            return s
    return None


def rows(yard_id: int | None, day: date, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    ys = yard.yards()
    shippers = [y for y in ys if y["kind"] == "shipper"]
    y = next((x for x in shippers if x["id"] == yard_id), shippers[0] if shippers else None)
    out = {"yard": y, "yards": shippers, "day": day, "rows": [], "as_of": now}
    if not y:
        return out
    with db.conn() as c:
        cand = [r["load_id"] for r in c.execute(
            "SELECT DISTINCT load_id FROM stops WHERE kind = 'pickup' AND stop_date = %s", (day,)).fetchall()]
        if not cand:
            return out
        stops: dict = {}
        for s in c.execute("SELECT * FROM stops WHERE load_id = ANY(%s) ORDER BY load_id, seq", (cand,)).fetchall():
            stops.setdefault(s["load_id"], []).append(s)
        ids = [i for i in cand if (pu := _yard_pickup(stops.get(i, []), y)) and pu["stop_date"] == day]
        if not ids:
            return out
        loads = board.expand(c.execute(board._LOADS + " WHERE l.id = ANY(%s)", (ids,)).fetchall())
        ext = {r["id"]: r for r in c.execute(
            """SELECT id, eff_truck_id, status, loaded_at, delivered_at, route_geometry, driver_id
                 FROM loads_ext WHERE id = ANY(%s)""", (ids,)).fetchall()}
        phones = {r["id"]: r["phone"] for r in c.execute("SELECT id, phone FROM drivers").fetchall()}
    loads = [l for l in loads if not l.get("leg") or l["leg"] == 1]
    eld_on = bool(eld.connections())
    hos = eld.hos_by_driver([l["driver_id"] for l in loads if l.get("driver_id")], now) if eld_on else {}
    zone_y = None
    res = []
    for l in loads:
        sts = stops.get(l["id"], [])
        pu = _yard_pickup(sts, y)
        zone = pu.get("tz") or timezones.zone_for(pu.get("state"), pu.get("city")) or config.APP_TIMEZONE
        zone_y = zone_y or zone
        cities, last = [], None
        for s in sts:
            if s is pu or (s["kind"] == "pickup" and yard.match_yard([y], s.get("city"), s.get("state"))):
                continue
            name = board.nice_city(s.get("city")) or (s.get("location_name") or "").strip()
            if name and name != last:
                cities.append(name)
                last = name
        pe, sub, cls = "", "", "none"
        pre = l.get("preloaded_trailer_number")
        if pre:
            pe, sub, cls = pre, "preloaded trailer", "pre"
        elif eld_on and l.get("driver_id"):
            pe, sub, cls = _eta_cell(ext.get(l["id"]), sts, pu, zone, day, now, hos.get(l["driver_id"]))
        res.append({
            "id": l["id"], "load_no": l.get("bill_number") or f"#{l['id']}", "ref": l.get("customer_ref") or "",
            "stops": ", ".join(cities), "driver": l.get("driver") or "", "phone": phones.get(l.get("driver_id")) or "",
            "equip": f"{l.get('truck_number') or '—'} / {l.get('trailer_number') or '—'}",
            "pe": pe, "pe_sub": sub, "pe_cls": cls,
            "_sort": (pu.get("appt_time") is None, pu.get("appt_time") or datetime.min.time(), l["id"])})
    res.sort(key=lambda r: r["_sort"])
    for i, r in enumerate(res, 1):
        r["n"] = i
    out["rows"], out["zone"] = res, zone_y
    return out


def _eta_cell(ld: dict | None, sts: list, pu: dict, zone: str, day: date, now: datetime, hz: dict | None):
    """-> (text, note for the app only, color class)"""
    if not ld or not ld.get("eff_truck_id"):
        return "", "", "none"
    if ld["status"] in ("loaded", "delivered") or ld.get("loaded_at"):
        return "Picked up", "", "done"
    pos = eld.last_position(ld["eff_truck_id"])
    if not pos or now - pos["at"] > eld.STALE:
        return "", ("no ELD data" + (" · last seen " + eld._ago(pos["at"], now) if pos else "")), "none"
    if pu.get("lat") is not None and eld._miles((pos["lat"], pos["lng"]), (float(pu["lat"]), float(pu["lng"]))) <= IN_YARD_MI:
        return "In yard", "", "yard"
    opts = eld.eta_settings()
    # still on another load: that delivery + the drive back to the yard
    with db.conn() as c:
        other = c.execute("""SELECT id, eff_truck_id, status, loaded_at, delivered_at, route_geometry, driver_id
                               FROM loads_ext WHERE driver_id = %s AND id <> %s AND loaded_at IS NOT NULL
                                AND delivered_at IS NULL ORDER BY loaded_at DESC LIMIT 1""",
                          (ld["driver_id"], ld["id"])).fetchone()
        o_stops = c.execute("SELECT * FROM stops WHERE load_id = %s ORDER BY seq", (other["id"],)).fetchall() if other else []
    if other and o_stops:
        ev = eld.eta({**other, "_no_hos": True}, o_stops, None, now=now, pos=pos, opts=opts, hos=hz)
        last = ev["rows"][-1] if ev and ev["rows"] else None
        if last and last.get("eta") and o_stops[-1].get("lat") is not None and pu.get("lat") is not None:
            back = eld._miles((float(o_stops[-1]["lat"]), float(o_stops[-1]["lng"])), (float(pu["lat"]), float(pu["lng"]))) * eld.ROAD_FACTOR
            at = last["eta"] + timedelta(hours=opts["dwell_h"] + back / opts["mph"])
            city = board.nice_city(o_stops[-1].get("city")) or "his"
            return _hour_text(at, zone, day), f"after his {city} drop + {round(back):,} mi back", "after"
    ev = eld.eta({**ld, "_no_hos": True}, sts, None, now=now, pos=pos, opts=opts, hos=hz)
    i = next((k for k, s in enumerate(sts) if s is pu), None)
    r = ev["rows"][i] if ev and i is not None and i < len(ev["rows"]) else None
    if not r or not r.get("eta"):
        return "", "no ETA (stop not on the map)", "none"
    note = f"{r['miles']:,} mi" + (" · " + ev["place"] if ev.get("place") else "") + (" · " + r["breaks"] if r.get("breaks") else "")
    return _hour_text(r["eta"], zone, day), note, ("late" if r.get("out_of_hours") else "eta")


# --------------------------------------------------------------------------- v4.6.6: email the list to the shipper

HEAD = ["#", "Load #", "Ref #", "Stops", "Driver", "Phone", "Truck / Trailer", "Preload/ETA"]
DEFAULT_MESSAGE = "Hello, here are our trucks for {day}. Please let us know if anything changes.\nThank you!"


def clean_rows(data) -> list[list[str]]:
    """The table as typed on the page (JSON list of rows) -> rows of 8 short strings."""
    out = []
    for r in data if isinstance(data, list) else []:
        if isinstance(r, list):
            out.append([str(x)[:200] for x in r[:len(HEAD)]] + [""] * (len(HEAD) - min(len(r), len(HEAD))))
    return out[:200]


def xlsx_bytes(rows: list[list[str]]) -> bytes:
    import io
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    wb = Workbook()
    ws = wb.active
    ws.title = "Loads"
    ws.append(HEAD)
    for cell in ws[1]:
        cell.font = Font(bold=True)
        cell.fill = PatternFill("solid", fgColor="E5E7EB")
    for r in rows:
        ws.append(r)
    for col, w in zip("ABCDEFGH", (5, 12, 16, 34, 22, 16, 16, 14)):
        ws.column_dimensions[col].width = w
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _esc(s) -> str:
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def html_email(message: str, rows: list[list[str]], title: str) -> str:
    td = 'style="border:1px solid #9ca3af;padding:4px 8px;font-family:Arial,sans-serif;font-size:13px"'
    th = 'style="border:1px solid #9ca3af;padding:4px 8px;background:#e5e7eb;text-align:left;font-family:Arial,sans-serif;font-size:13px"'
    msg = "<br>".join(_esc(x) for x in (message or "").splitlines())
    table = ('<table style="border-collapse:collapse"><tr>' + "".join(f"<th {th}>{_esc(h)}</th>" for h in HEAD) + "</tr>"
             + "".join("<tr>" + "".join(f"<td {td}>{_esc(c)}</td>" for c in r) + "</tr>" for r in rows) + "</table>")
    sign = _esc(config.MAIL_FROM_NAME or "")
    return (f'<div style="font-family:Arial,sans-serif;font-size:14px">'
            f'{"<p>" + msg + "</p>" if msg else ""}<p style="font-weight:bold">{_esc(title)}</p>{table}'
            f'{"<p>— " + sign + "</p>" if sign else ""}</div>')


def text_email(message: str, rows: list[list[str]], title: str) -> str:
    lines = [message.strip(), "", title, ""] if message and message.strip() else [title, ""]
    lines += [" | ".join(HEAD)] + [" | ".join(r) for r in rows]
    if config.MAIL_FROM_NAME:
        lines += ["", "— " + config.MAIL_FROM_NAME]
    return "\n".join(lines)


def sig_of(rows: list[dict]) -> dict:
    """What matters to the shipper per load (ETAs move every hour, so only a preloaded trailer counts there)."""
    return {r["load_no"]: {"ref": r["ref"], "stops": r["stops"], "driver": r["driver"], "phone": r["phone"],
                           "equip": r["equip"], "pre": r["pe"] if r.get("pe_cls") == "pre" else ""} for r in rows}


FIELD_NAMES = {"ref": "Ref #", "stops": "stops", "driver": "driver", "phone": "phone", "equip": "truck/trailer", "pre": "preload"}


def last_send(yard_id: int, day: date) -> dict | None:
    with db.conn() as c:
        return c.execute("""SELECT * FROM shipper_list_sends WHERE yard_id = %s AND day = %s AND ok
                             ORDER BY sent_at DESC LIMIT 1""", (yard_id, day)).fetchone()


def changes(last: dict | None, rows: list[dict]) -> dict:
    """-> {"loads": {load_no: "new" / "driver changed" ...}, "gone": [load_no], "text": "+1 load (9007) · 9002 truck/trailer changed"}"""
    if not last:
        return {"loads": {}, "gone": [], "text": ""}
    old, now = last.get("sig") or {}, sig_of(rows)
    per, parts = {}, []
    new = [k for k in now if k not in old]
    if new:
        parts.append(f"+{len(new)} load{'s' if len(new) > 1 else ''} ({', '.join(new)})")
        per.update({k: "new" for k in new})
    gone = [k for k in old if k not in now]
    if gone:
        parts.append(f"{len(gone)} not on the list any more ({', '.join(gone)})")
    for k in now:
        if k in old:
            diff = [FIELD_NAMES[f] for f in FIELD_NAMES if (old[k].get(f) or "") != (now[k].get(f) or "")]
            if diff:
                per[k] = " & ".join(diff) + " changed"
                parts.append(f"{k} {per[k]}")
    return {"loads": per, "gone": gone, "text": " · ".join(parts)}


def subject(y: dict, day: date, n: int, update: bool) -> str:
    return ("UPDATED " if update else "") + f"{y['name']} · our loads for {day:%a %m/%d} · {n} truck{'s' if n != 1 else ''}"


def send_email(y: dict, day: date, to: str, subj: str, message: str, page_rows: list[list[str]],
               server_rows: list[dict], attach_xlsx: bool, cc: str = "", bcc: str = "") -> tuple[bool, str]:
    """Emails the list (the table as on the page) to the shipper. -> (ok, message for you)"""
    from . import mailer
    tos = mailer.addresses(to or "")
    if not tos:
        return False, "Type the shipper's email address."
    if not page_rows:
        return False, "No loads on the list."
    ccs, bccs = mailer.addresses(cc), mailer.addresses(bcc)
    who = ", ".join(tos) + (f" · Cc {', '.join(ccs)}" if ccs else "") + (f" · Bcc {', '.join(bccs)}" if bccs else "")
    title = f"{y['name']} · loads for {day:%a %m/%d/%Y}"
    files = None
    if attach_xlsx:
        name = "".join(ch if ch.isalnum() or ch in " -_" else "_" for ch in f"{y['name']} {day.isoformat()}").strip().replace(" ", "_")
        files = [(xlsx_bytes(page_rows), f"{name}.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")]
    import json
    try:
        _, note = mailer.send(", ".join(tos), subj, text_email(message, page_rows, title), files,
                              html=html_email(message, page_rows, title), cc=", ".join(ccs) or None, bcc=", ".join(bccs) or None)
    except mailer.MailError as e:
        with db.conn() as c:
            c.execute("""INSERT INTO shipper_list_sends (yard_id, day, to_addrs, subject, n_loads, ok, detail)
                         VALUES (%s, %s, %s, %s, %s, FALSE, %s)""", (y["id"], day, who, subj, len(page_rows), str(e)[:300]))
        return False, f"Email: {e}"
    with db.conn() as c:
        c.execute("""INSERT INTO shipper_list_sends (yard_id, day, to_addrs, subject, n_loads, sig, detail)
                     VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                  (y["id"], day, who, subj, len(page_rows), json.dumps(sig_of(server_rows)), note or None))
    return True, (f"Sent to {who} · {len(page_rows)} load{'s' if len(page_rows) != 1 else ''}"
                  + (" + Excel" if attach_xlsx else "") + (f" ({note})" if note else "") + ".")
