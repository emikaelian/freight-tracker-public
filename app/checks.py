"""Cleaning and sanity checks for the values Gemini returns."""
import re
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

from . import config

_EMPTY = {"", "n/a", "na", "none", "null", "-", "unknown"}


def clean_text(v) -> str | None:
    if v is None:
        return None
    s = re.sub(r"\s+", " ", str(v)).strip()
    return None if s.lower() in _EMPTY else s


def clean_bill(v) -> str | None:
    s = clean_text(v)
    return s.upper().replace(" ", "") if s else None


def parse_date(v) -> date | None:
    """Accepts YYYY-MM-DD or MM/DD/YYYY. Rejects impossible dates like 02/31."""
    s = clean_text(v)
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def to_number(v) -> Decimal | None:
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return Decimal(str(v))
    s = re.sub(r"[^0-9.\-]", "", str(v))
    try:
        return Decimal(s) if s else None
    except InvalidOperation:
        return None


def review_reasons(pickup: date | None, drop: date | None, rate, uploaded: date | None,
                   bill: str | None = "x") -> list[str]:
    """Why a load needs a human look. Empty list = looks fine."""
    reasons = []
    if not bill:
        reasons.append("Freight bill # missing (duplicates can't be detected)")
    if pickup is None:
        reasons.append("Pickup date missing or unreadable")
    if drop is None:
        reasons.append("Drop date missing or unreadable")
    if pickup and drop:
        transit = (drop - pickup).days
        if transit < 0:
            reasons.append("Drop date is before pickup date")
        elif transit > config.MAX_TRANSIT_DAYS:
            reasons.append(f"Drop is {transit} days after pickup")
    if pickup and uploaded:
        diff = (pickup - uploaded).days
        if diff < -config.MAX_DAYS_BEFORE_UPLOAD:
            reasons.append(f"Pickup is {-diff} days before the PDF was uploaded")
        elif diff > config.MAX_DAYS_AFTER_UPLOAD:
            reasons.append(f"Pickup is {diff} days after the PDF was uploaded")
    if rate is None:
        reasons.append("Rate missing")
    return reasons


def period_bounds(period: str, anchor: date) -> tuple[date | None, date | None, str]:
    """(start inclusive, end exclusive, label) for a week (Mon–Sun) or month containing anchor."""
    if period == "week":
        start = anchor - timedelta(days=anchor.weekday())
        end = start + timedelta(days=7)
        return start, end, f"{start:%m/%d/%Y} – {end - timedelta(days=1):%m/%d/%Y}"
    if period == "month":
        start = anchor.replace(day=1)
        end = (start + timedelta(days=32)).replace(day=1)
        return start, end, f"{start:%B %Y}"
    return None, None, "All dates"


FOLDER_ID_RE = re.compile(r"(?:folders/|[?&]id=)([A-Za-z0-9_-]+)")


def folder_id_from_input(s: str) -> str:
    """Accepts a bare folder ID or a full Drive folder URL."""
    s = (s or "").strip()
    m = FOLDER_ID_RE.search(s)
    return m.group(1) if m else s.split("?")[0].strip("/")


_STATES = {
    "AL": "ALABAMA", "AK": "ALASKA", "AZ": "ARIZONA", "AR": "ARKANSAS", "CA": "CALIFORNIA", "CO": "COLORADO",
    "CT": "CONNECTICUT", "DE": "DELAWARE", "DC": "DISTRICT OF COLUMBIA", "FL": "FLORIDA", "GA": "GEORGIA",
    "HI": "HAWAII", "ID": "IDAHO", "IL": "ILLINOIS", "IN": "INDIANA", "IA": "IOWA", "KS": "KANSAS",
    "KY": "KENTUCKY", "LA": "LOUISIANA", "ME": "MAINE", "MD": "MARYLAND", "MA": "MASSACHUSETTS",
    "MI": "MICHIGAN", "MN": "MINNESOTA", "MS": "MISSISSIPPI", "MO": "MISSOURI", "MT": "MONTANA",
    "NE": "NEBRASKA", "NV": "NEVADA", "NH": "NEW HAMPSHIRE", "NJ": "NEW JERSEY", "NM": "NEW MEXICO",
    "NY": "NEW YORK", "NC": "NORTH CAROLINA", "ND": "NORTH DAKOTA", "OH": "OHIO", "OK": "OKLAHOMA",
    "OR": "OREGON", "PA": "PENNSYLVANIA", "RI": "RHODE ISLAND", "SC": "SOUTH CAROLINA", "SD": "SOUTH DAKOTA",
    "TN": "TENNESSEE", "TX": "TEXAS", "UT": "UTAH", "VT": "VERMONT", "VA": "VIRGINIA", "WA": "WASHINGTON",
    "WV": "WEST VIRGINIA", "WI": "WISCONSIN", "WY": "WYOMING",
    "AB": "ALBERTA", "BC": "BRITISH COLUMBIA", "MB": "MANITOBA", "NB": "NEW BRUNSWICK", "NS": "NOVA SCOTIA",
    "ON": "ONTARIO", "QC": "QUEBEC", "SK": "SASKATCHEWAN",
}
_STATE_BY_NAME = {v: k for k, v in _STATES.items()}
_TAIL = re.compile(r"[\s,.]*(?:U\.?S\.?A?\.?|UNITED STATES(?: OF AMERICA)?|CANADA)?[\s,.]*$", re.I)
_ZIP = re.compile(r"[\s,]*(?:\d{5}(?:[-\s]\d{4})?|[A-Z]\d[A-Z]\s?\d[A-Z]\d)[\s,.]*$", re.I)
_STREET = {"ST", "STREET", "AVE", "AVENUE", "AV", "RD", "ROAD", "DR", "DRIVE", "BLVD", "BOULEVARD", "HWY", "HIGHWAY",
           "LN", "LANE", "WAY", "PKWY", "PARKWAY", "CT", "COURT", "PL", "PLACE", "CIR", "CIRCLE", "TRL", "TRAIL",
           "TER", "TERRACE", "LOOP", "PIKE", "FWY", "EXPY", "STE", "SUITE", "UNIT", "BLDG", "DOCK", "N", "S", "E", "W",
           "NE", "NW", "SE", "SW", "#"}


def city_state(address: str | None) -> tuple[str | None, str | None]:
    """City and state from an address however it is written:
    '123 Main St, Springfield, IL 62701', '… Springfield IL 62701', '…, Springfield, IL, 62701',
    '… Springfield, Illinois 62701', '123 Main St Springfield IL' -> ('Springfield', 'IL')"""
    if not address:
        return None, None
    s = re.sub(r"\s*[\r\n]+\s*", ", ", address.strip())
    s = _TAIL.sub("", s)
    s = _ZIP.sub("", s)
    s = _TAIL.sub("", s).strip(" ,.")
    if not s:
        return None, None
    up = s.upper()
    state, rest = None, None
    for name, code in sorted(_STATE_BY_NAME.items(), key=lambda x: -len(x[0])):   # full names, longest first
        if re.search(r"(?:^|[\s,])" + name + r"$", up):
            state, rest = code, s[: len(s) - len(name)]
            break
    if not state:
        m = re.search(r"(?:^|[\s,])([A-Za-z]{2})\.?$", s)
        if m and m.group(1).upper() in _STATES:
            state, rest = m.group(1).upper(), s[: m.start(1)]
    if not state:
        return None, None
    rest = rest.rstrip(" ,.")
    if "," in rest:
        city = rest.rsplit(",", 1)[1].strip()
    else:
        # no comma: the city is the words after the street ("2450 Commerce Ave North Platte")
        words = rest.split()
        cut = 0
        for i, w in enumerate(words):
            if any(ch.isdigit() for ch in w) or w.upper().strip(".#") in _STREET or w.startswith("#"):
                cut = i + 1
        city = " ".join(words[cut:]) if cut else (" ".join(words) if len(words) <= 3 else "")
    city = city.strip(" .")
    if not city or any(ch.isdigit() for ch in city) or len(city) < 2 or len(city.split()) > 4:
        return None, None
    return city, state


_BAD_NAME_CHARS = re.compile(r'[\\/:*?"<>|#%\r\n\t]+')


def file_name_part(s: str) -> str:
    """Upper-case, Drive/Windows-safe piece of a file name."""
    return re.sub(r"\s+", " ", _BAD_NAME_CHARS.sub(" ", s)).strip().upper()
