"""
v5.3.3: the appointment window of a stop, worked out by code from what the rate con printed, and checks that a load's
times make sense (pickup before the drops, enough time to drive the miles, a window that ends after it starts...).

The reader (Gemini) copies the printed date/time text of each stop (`date_text`) and its own reading (date, time,
end_date, end_time, appt_type). Code reads the printed text first: dates month first, a year from the nearest date when
none is printed, two stacked date/time lines = the start and the end of a window (even overnight / over several days).
The reader's values are only used for what the printed text doesn't hold.
"""
import hashlib
import json
import re
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from . import checks, config, timezones

KINDS = ("appointment", "window", "fcfs", "call")
KIND_LABEL = {"appointment": "Appointment", "window": "Window", "fcfs": "FCFS", "call": "Call to schedule"}
MAX_MPH = 60            # faster than this between two stops = the times can't be right
LONG_WINDOW_DAYS = 5    # a window longer than this is probably a misread

_MON = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}
_MONTH = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
_DATE_RX = [
    ("iso", re.compile(r"(?<!\d)(20\d\d)-(\d{1,2})-(\d{1,2})(?!\d)")),
    ("mdy", re.compile(r"(?<![\d/])(\d{1,2})/(\d{1,2})(?:/(\d{4}|\d{2}))?(?![\d/])")),
    ("mdy", re.compile(r"(?<![\d.-])(\d{1,2})[-.](\d{1,2})[-.](\d{4}|\d{2})(?![\d.-])")),
    ("mon", re.compile(r"\b" + _MONTH + r"\s+(\d{1,2})(?:st|nd|rd|th)?\b(?:,?\s+(\d{4}))?", re.I)),
    ("dmon", re.compile(r"(?<!\d)(\d{1,2})[-\s]" + _MONTH + r"(?:[-\s,]+(\d{4}|\d{2}))?(?![\d:])", re.I)),
]
_TIME_RX = re.compile(
    r"(?P<hm>(?<![\d:])(\d{1,2}):(\d{2})(?::\d{2})?(?:\s*([ap])\.?\s*m\b\.?)?)"
    r"|(?P<h>(?<![\d:])(\d{1,2})\s*([ap])\.?\s*m\b\.?)"
    r"|(?P<mil>(?<![\d.:])([01]\d|2[0-3])([0-5]\d)(?![\d:])(?:\s*(?:hrs|hr|h|hours)\b\.?)?)"
    r"|(?P<noon>\bnoon\b)|(?P<mid>\bmidnight\b)", re.I)
_FCFS = re.compile(r"\bFCFS\b|first[\s-]*come", re.I)
_CALL = re.compile(r"\bcall\b|\bTBD\b|\bTBA\b|to be (?:scheduled|determined|set)|\bneeds? (?:an )?appo?i?n?t", re.I)
_APPT = re.compile(r"\bappt\b|\bappointment\b", re.I)
# v5.3.16: "Appointment Required: No", "Appt Req: N", "No appointment", "No appt needed" = first come first served
_NO_APPT = re.compile(r"\b(?:no|without)\s+(?:appt|appointment)s?\b"
                      r"|\b(?:appt|appointment)s?\s*(?:required|needed|req(?:'?d)?)?\s*[:?=-]?\s*(?:no|n|none|not required|not needed)\b",
                      re.I)


def _year(m: int, d: int, y: int | None, near: date | None) -> date | None:
    try:
        if y is not None:
            return date(2000 + y if y < 100 else y, m, d)
        near = near or date.today()
        best = None
        for yy in (near.year - 1, near.year, near.year + 1):
            try:
                c = date(yy, m, d)
            except ValueError:
                continue
            if best is None or abs((c - near).days) < abs((best - near).days):
                best = c
        return best
    except ValueError:
        return None


def _dates(text: str, near: date | None) -> list[tuple[int, int, date]]:
    out, taken = [], []
    for kind, rx in _DATE_RX:
        for m in rx.finditer(text):
            if any(a < m.end() and m.start() < b for a, b in taken):
                continue
            g = m.groups()
            if kind == "iso":
                y, mo, d = int(g[0]), int(g[1]), int(g[2])
            elif kind == "mdy":
                mo, d, y = int(g[0]), int(g[1]), (int(g[2]) if g[2] else None)
            elif kind == "mon":
                mo, d, y = _MON[g[0][:3].lower()], int(g[1]), (int(g[2]) if g[2] else None)
            else:
                d, mo, y = int(g[0]), _MON[g[1][:3].lower()], (int(g[2]) if g[2] else None)
            if not (1 <= mo <= 12 and 1 <= d <= 31):
                continue
            v = _year(mo, d, y, near)
            if v:
                out.append((m.start(), m.end(), v))
                taken.append((m.start(), m.end()))
    return sorted(out)


def _times(text: str) -> list[tuple[int, int, time, str]]:
    """(start, end, time, am/pm letter or '') of every time in the text."""
    out = []
    for m in _TIME_RX.finditer(text):
        ap = ""
        if m.group("hm"):
            h, mi, ap = int(m.group(2)), int(m.group(3)), (m.group(4) or "")
        elif m.group("h"):
            h, mi, ap = int(m.group(6)), 0, m.group(7)
        elif m.group("mil"):
            h, mi = int(m.group(9)), int(m.group(10))
        elif m.group("noon"):
            h, mi = 12, 0
        else:
            h, mi = 0, 0
        ap = ap.upper()
        if ap and not 1 <= h <= 12:
            continue
        if ap == "P" and h < 12:
            h += 12
        elif ap == "A" and h == 12:
            h = 0
        if 0 <= h <= 23 and 0 <= mi <= 59:
            out.append((m.start(), m.end(), time(h, mi), ap))
    # "6:00-9:00 PM": the start takes the end's PM when that keeps the window in order
    for i in range(len(out) - 1):
        a, b = out[i], out[i + 1]
        if not a[3] and b[3] == "P" and a[2].hour < 12 and time(a[2].hour + 12, a[2].minute) <= b[2]:
            out[i] = (a[0], a[1], time(a[2].hour + 12, a[2].minute), "P")
    return out


def points(text: str | None, near: date | None = None) -> tuple[list[tuple[date | None, time | None]], str | None]:
    pts, hint, _ = _points(text, near)
    return pts, hint


def _points(text, near):
    """The (date, time) points printed in a stop's date text, in order, and a hint of the kind (fcfs / call / appointment).
    '11/02/2026 1600 11/03/2026 0700' -> [(11/02, 16:00), (11/03, 07:00)]; '10/13/2026 FCFS 10:00-17:00' ->
    [(10/13, 10:00), (10/13, 17:00)], 'fcfs'."""
    s = str(text or "")
    if not s.strip():
        return [], None, 0
    ds = _dates(s, near)
    blank = list(s)
    for a, b, _ in ds:
        blank[a:b] = " " * (b - a)
    ts = _times("".join(blank))
    toks = sorted([(a, "d", v) for a, _, v in ds] + [(a, "t", v) for a, _, v, _ in ts], key=lambda x: x[0])
    first_date = ds[0][2] if ds else None
    pts, cur, open_ = [], None, False
    for _, k, v in toks:
        if k == "d":
            if cur is None and pts:            # "6:00-9:00 PM 11/05": the times before the first date belong to it
                cur = v
                continue
            if open_ and v != cur:             # "11/04/2026 | 11/4/26 @ 11 AM": the same date twice = one point
                pts.append((cur, None))
            cur, open_ = v, True
        else:
            pts.append((cur or first_date, v))
            open_ = False
    if open_:
        pts.append((cur, None))
    hint = ("fcfs" if _FCFS.search(s) or _NO_APPT.search(s) else "call" if _CALL.search(s)
            else "appointment" if _APPT.search(s) else None)
    return pts, hint, len(ds)


def _t(v) -> time | None:
    if isinstance(v, time):
        return v
    return timezones.parse_time(v) if v else None


def window(s: dict, near: date | None = None) -> dict:
    """{start_date, start_time, end_date, end_time, kind} of one stop.
    s: a normalized stop (date_text, stop_date, time_text, end_date_m, end_time_m, appt_type) or, typed by hand,
    {manual: True, stop_date, appt_time, appt_end, appt_end_date}."""
    if s.get("manual"):
        sd, st, et = s.get("stop_date"), s.get("appt_time"), s.get("appt_end")
        ed = s.get("appt_end_date") or (sd if et else None)
        if ed and st and et and ed == sd and et <= st:
            ed = sd + timedelta(days=1)
        return {"start_date": sd, "start_time": st, "end_date": ed, "end_time": et,
                "kind": s.get("appt_kind") or ("window" if et or (ed and ed != sd) else ("appointment" if st else None))}

    model_date = s.get("stop_date")
    pts, hint, n_dates = _points(s.get("date_text"), near or model_date)
    sd = pts[0][0] if pts and pts[0][0] else model_date
    st = pts[0][1] if pts else None
    if st is None:
        st = _t(s.get("time_text")) or timezones.parse_time(s.get("date_text"))
    ed = et = None
    explicit = False
    if len(pts) > 1:
        e_d, e_t = pts[-1]
        e_d = e_d or sd
        if (e_d, e_t) != (sd, st) and (e_t or e_d != sd):
            ed, et = e_d, e_t
            explicit = n_dates > 1            # both ends have a printed date: kept as printed (even when it's broken)
    if ed is None and et is None:
        md, mt = checks.parse_date(s.get("end_date_m")), _t(s.get("end_time_m"))
        if mt or (md and md != sd):
            ed, et, explicit = md or sd, mt, bool(md)
        else:
            et = timezones.parse_window_end(s.get("time_text"), s.get("date_text"))
            ed = sd if et else None
    if et and st and sd and ed == sd and et <= st and not explicit:
        ed = sd + timedelta(days=1)                              # "22:00-06:00": overnight
    kind = (s.get("appt_type") or "").lower()
    kind = kind if kind in KINDS else None
    if hint in ("fcfs", "call"):
        kind = hint
    if not kind:
        kind = "window" if (et or (ed and ed != sd)) else ("appointment" if st else None)
    elif kind == "appointment" and (et or (ed and ed != sd)):
        kind = "window"
    return {"start_date": sd, "start_time": st, "end_date": ed, "end_time": et, "kind": kind}


def stored(s: dict, near: date | None = None) -> dict:
    """What goes into the stops table: stop_date, appt_time, appt_end, appt_end_date (only when the window ends on
    another day), appt_kind."""
    w = window(s, near)
    st = w["start_time"]
    end_date = w["end_date"] if w["end_date"] and w["end_date"] != w["start_date"] else None
    return {"stop_date": w["start_date"], "appt_time": st, "appt_end": w["end_time"] if (st or end_date) else None,
            "appt_end_date": end_date, "appt_kind": w["kind"]}


# --------------------------------------------------------------------------- checks

def _zone(s: dict) -> str:
    return s.get("tz") or timezones.zone_for(s.get("state"), s.get("city")) or config.APP_TIMEZONE


def span(s: dict) -> tuple[datetime | None, datetime | None]:
    """(earliest, latest) the truck can be at the stop. No time = the whole day."""
    d = s.get("stop_date")
    if not d:
        return None, None
    z = ZoneInfo(_zone(s))
    t, e, ed = s.get("appt_time"), s.get("appt_end"), s.get("appt_end_date")
    first = datetime.combine(d, t or time(0, 0), z)
    if e or ed:
        end_day = ed or (d + timedelta(days=1) if (t and e and e <= t) else d)
        last = datetime.combine(end_day, e or time(23, 59), z)
    elif t:
        last = first
    else:
        last = datetime.combine(d, time(23, 59), z)
    return first, last


def _label(s: dict, n: dict) -> str:
    n[s["kind"]] = n.get(s["kind"], 0) + 1
    city = (s.get("city") or s.get("location_name") or "").strip()
    city = city.title() if city.isupper() else city
    return f"{'P' if s['kind'] == 'pickup' else 'D'}{n[s['kind']]}" + (f" {city}" if city else "")


_ZONE_NAME = {timezones.ET: "Eastern", timezones.CT: "Central", timezones.MT: "Mountain", timezones.PT: "Pacific",
              "America/Phoenix": "Arizona"}


def issues(stops: list[dict], miles: float | None = None, printed: list[str] | set[str] | None = None) -> list[str]:
    """What doesn't add up in a load's times (short, plain sentences). stops: kind, city, state, stop_date, appt_time,
    appt_end, appt_end_date, tz, date_text, leg_miles. miles: the total printed on the rate con (used for a load with
    one pickup and one drop when the route isn't calculated). printed: v5.3.24 - every time in the PDF's own text
    ("HH:MM"; None = no text, a scan) - a time the reader copied that isn't in it was misread."""
    out, n, prev = [], {}, None
    have = set(printed) if printed is not None else None
    for i, s in enumerate(stops):
        lbl = _label(s, n)
        if have is not None:
            missing = [t for t in _stop_times(s) if t.strftime("%H:%M") not in have]
            if missing:
                out.append(f"{lbl}: {', '.join(timezones.fmt_time(t) for t in missing)} "
                           f"{'is' if len(missing) == 1 else 'are'} not printed on the rate con")
        first, last = span(s)
        if not first:
            prev = None
            continue
        if last < first:
            out.append(f"{lbl}: the window ends before it starts")
        elif (last - first).days > LONG_WINDOW_DAYS:
            out.append(f"{lbl}: the window is {(last - first).days} days long")
        t = s.get("appt_time")
        if t == time(0, 0) and not any(p[1] for p in points(s.get("date_text"))[0]):
            out.append(f"{lbl}: 00:00 but no time is printed")
        printed = timezones._TZ_TEXT.search(" ".join(x for x in (s.get("tz_text"), s.get("date_text")) if x) or "")
        if printed and s.get("state"):
            own = timezones.zone_for(s.get("state"), s.get("city"))
            said = timezones.zone_for(s.get("state"), s.get("city"), printed.group(0))
            if own and said and own != said:
                out.append(f"{lbl}: printed {printed.group(0).upper()} but {s['state']} there is {_ZONE_NAME.get(own, own)} time")
        if prev:
            p_lbl, p_first, p_last = prev
            if last < p_first:
                out.append(f"{lbl} is before {p_lbl}")
            else:
                leg = s.get("leg_miles")
                if leg is None and miles and len(stops) == 2 and i == 1:
                    leg = miles
                if leg and float(leg) > 30:
                    hours = (last - p_first).total_seconds() / 3600
                    need = float(leg) / MAX_MPH
                    if hours < need:
                        out.append(f"Only {hours:.0f} h from {p_lbl} to {lbl} for {float(leg):,.0f} mi")
        prev = (lbl, first, last)
    return out


# --------------------------------------------------------------------------- v5.3.24: the times printed in the PDF itself
MIN_TEXT = 200          # less text than this = a scan (pictures) - nothing to compare with


def _stop_times(s: dict) -> list[time]:
    """The times the reader says are printed for a stop: in its copied date text, plus the saved start / end."""
    seen: list[time] = []
    for _, t in points(s.get("date_text"))[0]:
        if t and t not in seen:
            seen.append(t)
    for k in ("appt_time", "appt_end"):
        t = _t(s.get(k))
        if t and t not in seen:
            seen.append(t)
    return seen


def text_times(text: str | None) -> list[str] | None:
    """Every time in a rate con's own text as "HH:MM" (sorted). None when there's (almost) no text - a scan.
    Read twice: as it is, and with spaces inside numbers taken out ("1 7:00" -> "17:00", some PDFs space their letters)."""
    text = text or ""
    if len(text.strip()) < MIN_TEXT:
        return None
    text = _no_dates(text)
    tight = re.sub(r"(?<!\d)(\d)[ \t]+(\d)(?=[ \t]*:)", r"\1\2", text)       # "1 7:00" -> "17:00" (not "2026 17:00")
    tight = re.sub(r"(?<=\d)[ \t]*:[ \t]*(?=\d)", ":", tight)                   # "17 : 00" -> "17:00"
    return sorted({t.strftime("%H:%M") for src in (text, tight) for _, _, t, _ in _times(src)})


# v5.4.7: a date with its time glued on in the PDF's text ("12/01/20261200" - the page shows a space, the text has none)
_GLUED = re.compile(r"(?<![\d/.-])(\d{1,2}([/.-])\d{1,2}\2(?:\d{4}|\d{2}))(?=(?:[01]\d|2[0-3])[0-5]\d(?!\d))")
_ANY_DATE = re.compile(r"(?<![\d/.-])(?:\d{1,2}([/.-])\d{1,2}\1(?:\d{4}|\d{2})|20\d\d-\d{1,2}-\d{1,2})(?![\d/.-])")


def _no_dates(text: str) -> str:
    """v5.4.7: the time stuck to a date is split off, then the dates are blanked - a year (2026) is not a time (20:26)."""
    text = _GLUED.sub(r"\1 ", text)
    return _ANY_DATE.sub(lambda m: " " * len(m.group(0)), text)


def pdf_times(pdf: bytes) -> list[str] | None:
    """text_times() of a PDF (pypdf). None = no text in it (a scan) or it can't be read."""
    try:
        import io

        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(pdf))
        text = "\n".join((pg.extract_text() or "") for pg in reader.pages[:20])
    except Exception:  # noqa: BLE001 - a check must never stop a rate con from being read
        return None
    return text_times(text)


def result_stops(result: dict, uploaded: date | None = None) -> list[dict]:
    """The stops of a reader's answer, as they would be saved (for the checks before anything is saved)."""
    from . import loadstore
    _, stops, _ = loadstore.normalize(result)
    out = []
    for s in stops:
        city, state = s.get("city"), s.get("state")
        if not (city and state):
            city, state = checks.city_state(s.get("address"))
        v = stored(s, uploaded)
        tz = timezones.zone_for(state, city, " ".join(x for x in (s.get("tz_text"), s.get("date_text")) if x))
        out.append({**s, **v, "city": city, "state": state, "tz": tz})
    return out


def result_issues(result: dict, uploaded: date | None = None) -> list[str]:
    return issues(result_stops(result, uploaded), checks.to_number(result.get("miles")), result.get("_printed"))


TIME_FIELDS = ("date_text", "date", "time", "end_date", "end_time", "appt_type", "timezone")


def merge_times(result: dict, again: dict) -> dict | None:
    """The first answer with the stops' dates/times of the second look. None = the second look saw other stops."""
    a = [x for x in (again or {}).get("stops") or [] if isinstance(x, dict)]
    b = [x for x in result.get("stops") or [] if isinstance(x, dict)]
    if not a or len(a) != len(b):
        return None
    if any(x.get("kind") and y.get("kind") and x["kind"] != y["kind"] for x, y in zip(a, b)):
        return None
    out = json.loads(json.dumps(result))
    stops = [x for x in out["stops"] if isinstance(x, dict)]
    for dst, src in zip(stops, a):
        for k in TIME_FIELDS:
            if k in src:
                dst[k] = src[k]
    return out


# --------------------------------------------------------------------------- a load's "Check times"

PREFIX = "Check times: "


def signature(stops: list[dict]) -> str:
    raw = json.dumps([[str(s.get(k) or "") for k in ("seq", "stop_date", "appt_time", "appt_end", "appt_end_date")] for s in stops])
    return hashlib.sha1(raw.encode()).hexdigest()[:16]


def _printed_miles(c, load_id: int):
    r = c.execute("""SELECT raw_result->>'miles' AS m FROM files WHERE load_id = %s AND status = 'done'
                       AND raw_result IS NOT NULL ORDER BY uploaded_at DESC NULLS LAST LIMIT 1""", (load_id,)).fetchone()
    return checks.to_number(r["m"]) if r and r["m"] else None


def _printed_times(c, load_id: int) -> list[str] | None:
    """v5.3.24: the times printed in the load's rate con PDFs (all of them - stops can come from an older one).
    None when none of its PDFs has text (scans, or read before 5.3.24)."""
    rows = c.execute("""SELECT raw_result->'_printed' AS p FROM files WHERE load_id = %s AND status = 'done'
                          AND raw_result ? '_printed'""", (load_id,)).fetchall()
    lists = [r["p"] for r in rows if isinstance(r["p"], list)]
    if not lists:
        return None
    return sorted({t for p in lists for t in p})


def reread_printed(download=None, days: int = 30) -> int:
    """v5.4.7, once: loads picked up in the last `days` days that say a time "is not printed on the rate con" - the
    printed times are read again from their rate con PDFs (Drive, read only) with the 5.4.7 reading, and the load's
    "Check times" lines are worked out again. -> how many PDFs were read again."""
    from . import db, drive
    download = download or drive.download
    with db.conn() as c:
        rows = c.execute("""SELECT f.drive_file_id, f.load_id FROM files f JOIN loads l ON l.id = f.load_id
                             WHERE f.status = 'done' AND f.raw_result ? '_printed'
                               AND l.pickup_date >= CURRENT_DATE - %s::int
                               AND EXISTS (SELECT 1 FROM unnest(l.review_reasons) r
                                            WHERE r LIKE 'Check times: %%not printed on the rate con%%')""", (days,)).fetchall()
    n, loads = 0, set()
    for r in rows:
        try:
            printed = pdf_times(download(r["drive_file_id"]))
        except Exception as e:  # noqa: BLE001 - one PDF that can't be read never stops the others
            import logging
            logging.getLogger(__name__).warning("5.4.7 re-read of %s: %s", r["drive_file_id"], e)
            continue
        if printed is None:
            continue
        with db.conn() as c:
            c.execute("UPDATE files SET raw_result = jsonb_set(raw_result, '{_printed}', %s::jsonb) WHERE drive_file_id = %s",
                      (json.dumps(printed), r["drive_file_id"]))
        n += 1
        loads.add(r["load_id"])
    for lid in loads:
        with db.conn() as c:
            set_reasons(c, lid)
    return n


def load_issues(c, load_id: int) -> list[str]:
    """The load's time problems now (empty when you said the times are right and they haven't changed since)."""
    stops = c.execute("SELECT * FROM stops WHERE load_id = %s ORDER BY seq", (load_id,)).fetchall()
    ok = c.execute("SELECT times_ok_sig FROM loads WHERE id = %s", (load_id,)).fetchone()
    if not stops or (ok and ok["times_ok_sig"] and ok["times_ok_sig"] == signature(stops)):
        return []
    return issues([dict(s) for s in stops], _printed_miles(c, load_id), _printed_times(c, load_id))


def set_reasons(c, load_id: int) -> list[str]:
    """Puts the load's "Check times: …" lines into its review reasons (other reasons stay). Loads edited by hand: none."""
    row = c.execute("SELECT edited, review_reasons FROM loads WHERE id = %s", (load_id,)).fetchone()
    if not row:
        return []
    found = [] if row["edited"] else load_issues(c, load_id)
    keep = [r for r in (row["review_reasons"] or []) if not r.startswith(PREFIX)]
    new = keep + [PREFIX + x for x in found]
    if new != list(row["review_reasons"] or []):
        c.execute("UPDATE loads SET review_reasons = %s WHERE id = %s", (new, load_id))
    return found


def times_ok(c, load_id: int, by: int | None = None) -> None:
    """"✓ Times are right": the warning goes away until the times change."""
    stops = c.execute("SELECT * FROM stops WHERE load_id = %s ORDER BY seq", (load_id,)).fetchall()
    c.execute("UPDATE loads SET times_ok_sig = %s, times_ok_by = %s, times_ok_at = now() WHERE id = %s",
              (signature(stops), by, load_id))
    set_reasons(c, load_id)


# --------------------------------------------------------------------------- showing it

def fmt_point(d: date | None, t: time | None, with_day: bool = True) -> str:
    out = d.strftime("%a %m/%d") if (d and with_day) else ""
    if t:
        out += (" " if out else "") + timezones.fmt_time(t)
    return out


def fmt_window(s: dict) -> str:
    """'Mon 11/02 4:00 PM – Tue 11/03 7:00 AM', 'Mon 11/02 8:00 AM – 12:00 PM', 'Mon 11/02 (no time)'."""
    d, t, e, ed = s.get("stop_date"), s.get("appt_time"), s.get("appt_end"), s.get("appt_end_date")
    if not d:
        return "—"
    a = fmt_point(d, t) + ("" if t else " (no time)")
    if not (e or ed):
        return a
    if ed and ed != d:
        return f"{fmt_point(d, t)} – {fmt_point(ed, e)}"
    return f"{a} – {timezones.fmt_time(e)}"


def log_check(info: dict | None, file_id: str | None, load_id: int | None) -> None:
    """Keeps a line per rate con whose times didn't add up (Settings shows how often the second look helped)."""
    if not info or not info.get("first"):
        return
    from . import db
    with db.conn() as c:
        c.execute("""INSERT INTO time_checks (file_id, load_id, issues_first, model, issues_after, used, error)
                     VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                  (file_id, load_id, info.get("first") or [], info.get("model"), info.get("after"), bool(info.get("used")),
                   info.get("error")))


def stats(days: int = 30) -> dict:
    from . import db
    with db.conn() as c:
        r = c.execute("""SELECT count(*) AS n, count(*) FILTER (WHERE model IS NOT NULL) AS looked,
                                count(*) FILTER (WHERE used) AS used,
                                count(*) FILTER (WHERE used AND issues_after = '{}') AS fixed
                           FROM time_checks WHERE at > now() - make_interval(days => %s)""", (days,)).fetchone()
    return dict(r)
