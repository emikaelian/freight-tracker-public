"""
Appointment times and the time zone of a stop.

Rate cons print appointment times in the stop's local time ("08:00 CST", "8:00 AM"). We keep that
local time and work out the stop's IANA time zone so "late" is judged by the clock in that city.

Zone, in order: the zone printed on the rate con (CST, EDT, MT...) -> a city exception for states
split between two zones -> the state's main zone.
"""
import re
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

ET, CT, MT, PT = "America/New_York", "America/Chicago", "America/Denver", "America/Los_Angeles"

STATE_TZ = {
    # Eastern
    **{s: ET for s in ("CT", "DE", "DC", "GA", "ME", "MD", "MA", "NH", "NJ", "NY", "NC", "OH", "PA", "RI",
                       "SC", "VT", "VA", "WV", "MI", "IN", "KY", "FL")},
    # Central
    **{s: CT for s in ("AL", "AR", "IL", "IA", "LA", "MN", "MS", "MO", "OK", "WI", "TX", "TN", "KS", "NE",
                       "ND", "SD")},
    # Mountain
    **{s: MT for s in ("CO", "MT", "NM", "UT", "WY", "ID")},
    "AZ": "America/Phoenix",     # no daylight saving
    # Pacific
    **{s: PT for s in ("CA", "NV", "OR", "WA")},
    "AK": "America/Anchorage", "HI": "Pacific/Honolulu",
    # Canada (border runs)
    "ON": "America/Toronto", "QC": "America/Toronto", "MB": "America/Winnipeg", "SK": "America/Regina",
    "AB": "America/Edmonton", "BC": "America/Vancouver",
}

# Cities in states split between two zones that are NOT in the state's main zone (above).
CITY_TZ = {
    "TX": ({"EL PASO", "HORIZON CITY", "SOCORRO", "SAN ELIZARIO", "CANUTILLO", "ANTHONY", "VAN HORN",
            "SIERRA BLANCA", "FABENS", "CLINT"}, MT),
    "FL": ({"PENSACOLA", "PANAMA CITY", "PANAMA CITY BEACH", "FORT WALTON BEACH", "DESTIN", "CRESTVIEW",
            "NICEVILLE", "MILTON", "NAVARRE", "MARIANNA", "CHIPLEY", "DEFUNIAK SPRINGS", "GULF BREEZE",
            "LYNN HAVEN", "CANTONMENT", "BONIFAY", "GRACEVILLE"}, CT),
    "TN": ({"KNOXVILLE", "CHATTANOOGA", "JOHNSON CITY", "KINGSPORT", "BRISTOL", "CLEVELAND", "MORRISTOWN",
            "OAK RIDGE", "MARYVILLE", "ALCOA", "SEVIERVILLE", "PIGEON FORGE", "GREENEVILLE", "ATHENS",
            "LENOIR CITY", "ELIZABETHTON", "DAYTON", "CROSSVILLE", "LOUDON", "KNOX"}, ET),
    "KY": ({"PADUCAH", "BOWLING GREEN", "OWENSBORO", "HOPKINSVILLE", "MADISONVILLE", "HENDERSON", "MURRAY",
            "MAYFIELD", "FRANKLIN", "GLASGOW", "RUSSELLVILLE", "PRINCETON", "CALVERT CITY", "CENTRAL CITY",
            "OAK GROVE", "FORT CAMPBELL", "SCOTTSVILLE", "BEAVER DAM"}, CT),
    "IN": ({"GARY", "HAMMOND", "EVANSVILLE", "MERRILLVILLE", "VALPARAISO", "MICHIGAN CITY", "PORTAGE",
            "CROWN POINT", "EAST CHICAGO", "HOBART", "SCHERERVILLE", "MUNSTER", "HIGHLAND", "LA PORTE",
            "LAPORTE", "CHESTERTON", "MOUNT VERNON", "BOONVILLE", "NEWBURGH", "TELL CITY"}, CT),
    "MI": ({"IRON MOUNTAIN", "MENOMINEE", "IRONWOOD", "KINGSFORD", "NORWAY"}, CT),
    "ND": ({"DICKINSON", "BOWMAN", "BEACH", "MOTT", "HETTINGER", "BELFIELD"}, MT),
    "SD": ({"RAPID CITY", "SPEARFISH", "STURGIS", "BELLE FOURCHE", "BOX ELDER", "HOT SPRINGS", "LEAD",
            "DEADWOOD", "CUSTER", "LEMMON"}, MT),
    "NE": ({"SCOTTSBLUFF", "GERING", "SIDNEY", "ALLIANCE", "OGALLALA", "CHADRON", "KIMBALL", "BRIDGEPORT",
            "MITCHELL", "HARRISBURG", "RUSHVILLE", "GORDON", "CHAPPELL", "OSHKOSH"}, MT),
    "KS": ({"GOODLAND", "SHARON SPRINGS", "TRIBUNE", "SYRACUSE"}, MT),
    "OR": ({"ONTARIO", "NYSSA", "VALE"}, MT),
    "ID": ({"COEUR D'ALENE", "COEUR D ALENE", "LEWISTON", "MOSCOW", "SANDPOINT", "POST FALLS", "HAYDEN",
            "RATHDRUM", "BONNERS FERRY", "KELLOGG", "GRANGEVILLE", "OROFINO"}, PT),
}

_ABBR = {"E": ET, "C": CT, "M": MT, "P": PT}
_TZ_TEXT = re.compile(r"\b([ECMP])(?:S|D)?T\b|\b(EASTERN|CENTRAL|MOUNTAIN|PACIFIC)\b", re.I)


def zone_for(state: str | None, city: str | None = None, printed: str | None = None) -> str | None:
    """IANA zone for a stop. printed = any text from the rate con that may hold 'CST', 'EDT', 'Mountain'..."""
    st = (state or "").strip().upper()[:2]
    if printed:
        m = _TZ_TEXT.search(printed)
        if m:
            key = (m.group(1) or m.group(2)[0]).upper()
            if key == "M" and st == "AZ":
                return "America/Phoenix"
            return _ABBR[key]
    if not st:
        return None
    special = CITY_TZ.get(st)
    if special and city and city.strip().upper() in special[0]:
        return special[1]
    return STATE_TZ.get(st)


_HM = re.compile(r"(?<![\d/])(\d{1,2}):(\d{2})(?::\d{2})?\s*([AaPp])?\.?\s*[Mm]?\.?(?![\d/])")
_H_AMPM = re.compile(r"(?<![\d:/])(\d{1,2})\s*([AaPp])\.?\s*[Mm]\.?\b")
_HHMM = re.compile(r"(?<![\d/:])([01]\d|2[0-3])([0-5]\d)\s*(?:H|HR|HRS|HOURS)\b", re.I)
# military time right after a date: "10/09/2026 1500" (4 digits on their own, so ZIP codes and years don't match)
_DATE_HHMM = re.compile(r"\b\d{1,2}/\d{1,2}(?:/\d{2,4})?,?\s+(?:@\s*)?([01]\d|2[0-3])([0-5]\d)(?![\d:])")


def parse_time(*texts: str | None) -> time | None:
    """First appointment time in the text: '08:00', '8:00 AM', '8 AM', '0800 hrs'. Windows -> the start."""
    for t in texts:
        if not t:
            continue
        s = str(t)
        for rx in (_HM, _H_AMPM, _HHMM, _DATE_HHMM):
            m = rx.search(s)
            if not m:
                continue
            h = int(m.group(1))
            mi = int(m.group(2)) if rx is not _H_AMPM and m.group(2) and m.group(2).isdigit() else 0
            ampm = (m.group(3) if rx is _HM else m.group(2) if rx is _H_AMPM else None) or ""
            if ampm.upper() == "P" and h < 12:
                h += 12
            elif ampm.upper() == "A" and h == 12:
                h = 0
            if 0 <= h <= 23 and 0 <= mi <= 59:
                return time(h, mi)
    for t in texts:                       # v4.5: a window of military times with no colon, "0800-1400"
        m = _RANGE.search(str(t or ""))
        if m and re.fullmatch(r"(?:[01]\d|2[0-3])[0-5]\d", m.group(1).strip()):
            return time(int(m.group(1)[:2]), int(m.group(1)[2:4]))
    return None


_T = r"(?:\d{1,2}:\d{2}(?::\d{2})?(?:\s*[AaPp]\.?\s*[Mm]\.?)?|\d{1,2}\s*[AaPp]\.?\s*[Mm]\.?|(?:[01]\d|2[0-3])[0-5]\d)"
_RANGE = re.compile(r"(?<![\d/:])(" + _T + r")\s*(?:-|–|—|~|\bto\b|\bthru\b|\bthrough\b|\buntil\b|\btill\b)\s*(?:\d{1,2}/\d{1,2}(?:/\d{2,4})?,?\s+)?(" + _T + r")(?![\d/:])", re.I)
_AMPM = re.compile(r"([AaPp])\.?\s*[Mm]", re.I)


_D = r"(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?"
_DATED = re.compile(r"\b" + _D + r",?\s+(?:@\s*)?(" + _T + r")\s*(?:-|–|—|~|\bto\b|\bthru\b|\bthrough\b|\buntil\b)?\s*"
                    + _D + r",?\s+(?:@\s*)?(" + _T + r")(?![\d/:])", re.I)


def _one_time(x: str) -> time | None:
    x = x.strip()
    if re.fullmatch(r"(?:[01]\d|2[0-3])[0-5]\d", x):
        return time(int(x[:2]), int(x[2:4]))
    return parse_time(x)


def parse_window_end(*texts: str | None) -> time | None:
    """End of an appointment window: '08:00-14:00', '8:00 AM - 2:00 PM', '0800-1400', '10:00:00-17:00:00',
    '8 AM to 2 PM'. None when only one time is printed."""
    for t in texts:
        if not t:
            continue
        # "10/14/2026 0730 10/14/2026 1530": the same date twice with two times (a window on that day)
        for m in _DATED.finditer(str(t)):
            same_day = (int(m.group(1)), int(m.group(2))) == (int(m.group(5)), int(m.group(6)))
            a, b = _one_time(m.group(4)), _one_time(m.group(8))
            if same_day and a and b and b > a:
                return b
        for m in _RANGE.finditer(str(t)):
            a_txt, b_txt = m.group(1), m.group(2)
            def one(x):
                if re.fullmatch(r"(?:[01]\d|2[0-3])[0-5]\d", x.strip()):
                    return time(int(x[:2]), int(x[2:4]))
                return parse_time(x)
            a, b = one(a_txt), one(b_txt)
            if not (a and b):
                continue
            # "8:00-2:00 PM": the start takes the end's AM/PM when that keeps the window in order
            if not _AMPM.search(a_txt) and _AMPM.search(b_txt) and ":" in a_txt:
                bm = _AMPM.search(b_txt).group(1).upper()
                if bm == "P" and a.hour < 12 and time(a.hour + 12, a.minute) <= b:
                    a = time(a.hour + 12, a.minute)
            if b != a:
                return b
    return None


def window_end_dt(start: datetime | None, end: time | None, end_date: date | None = None) -> datetime | None:
    """The window's end as a datetime (next day when it ends before it starts, e.g. 22:00-06:00).
    v5.3.3: end_date = a window that ends on another day ("11/02 16:00 - 11/03 07:00", or several days)."""
    if not start or not (end or end_date):
        return None
    if end_date:
        return datetime.combine(end_date, end or time(23, 59), start.tzinfo)
    e = start.replace(hour=end.hour, minute=end.minute, second=0, microsecond=0)
    return e if e > start else e + timedelta(days=1)


def local_dt(d: date | None, t: time | None, zone: str | None, office_zone: str) -> datetime | None:
    """The appointment as an aware datetime in the stop's zone. No time -> end of that day."""
    if not d:
        return None
    tz = ZoneInfo(zone or office_zone)
    return datetime.combine(d, t or time(23, 59), tz)


def short_name(dt: datetime | None) -> str:
    """'CT', 'MT', 'ET', 'PT' (or the tz abbreviation as is, e.g. 'AKST')."""
    if not dt:
        return ""
    n = dt.tzname() or ""
    return n[0] + n[-1] if len(n) == 3 and n[1] in "SD" and n[2] == "T" else n


def fmt_time(t: time | None) -> str:
    if not t:
        return ""
    return t.strftime("%I:%M %p").lstrip("0")
