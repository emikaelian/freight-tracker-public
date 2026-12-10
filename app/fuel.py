"""
v4.7.0 The weekly NASTC fuel report -> each driver's settlement.

Upload (Settlements → ⛽ Upload fuel report): the report's lines are read and checked against its own totals, each line
is matched to a driver (unit # + date = who had that truck, the name prompt on the card as a check), and nothing is
saved on the checks until "Put on the settlements". Then, per driver, one fuel line per station a day (v5.2.8), like the
driver's sheet:
    Fuel = diesel at the gross pump price + the line's fees · DEF (+ fee) · Cash advance + its fee
    Dead head = that day's fuel discount, given back (the sheet's "Dead Head Adjustment" - no dispatch %)
The company's monthly account fee and payments are skipped. Lines on a check already marked paid wait.
Every imported line can be edited on the settlement (the report's numbers stay to go back to) or removed;
"Undo this report" takes off what it added (unpaid checks only) and puts back fuel lines it replaced.
The PDF isn't stored: only its lines, card numbers cut to the last 4.
"""
import csv
import hashlib
import io
import json
import re
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

from . import db, money

D, c2 = money.D, money.c2


class FuelError(Exception):
    def __init__(self, msg: str, report_id: int | None = None):
        super().__init__(msg)
        self.report_id = report_id


# --------------------------------------------------------------------------- reading the report

def _num(s) -> Decimal:
    s = str(s or "").replace("$", "").replace(",", "").strip()
    neg = s.startswith("(") and s.endswith(")")
    s = s.strip("()")
    if s.endswith("-"):
        neg, s = True, s[:-1]
    try:
        v = Decimal(s) if s else Decimal(0)
    except InvalidOperation:
        return Decimal(0)
    return -v if neg else v


def _date(s) -> date | None:
    if isinstance(s, datetime):
        return s.date()
    if isinstance(s, date):
        return s
    s = str(s or "").strip()
    for fmt in ("%m/%d/%Y", "%m/%d/%y", "%Y-%m-%d", "%m-%d-%Y", "%m-%d-%y"):
        try:
            return datetime.strptime(s[:10].strip(), fmt).date()
        except ValueError:
            continue
    return None


def kind_of(item: str, unit: str = "", card: str = "") -> str:
    """Diesel / DEF / Cash advance / fee / skip (payments, the company's monthly fee)."""
    t = (item or "").upper()
    if "PMT" in t or "PAYMENT" in t or "REMIT" in t:
        return "skip"
    if "DEF" in t or "EXHAUST" in t:
        return "def"
    if "CASH" in t or "ADV" in t:
        return "cash"
    if any(k in t for k in ("DIESEL", "ULSD", "FUEL", "DSL", "RFR", "REEFER")):
        return "fuel"
    if "MONTH" in t or "ACCOUNT" in t or (not (unit or "").strip() and set((card or "").strip()) <= {"0"}):
        return "skip"
    return "fee"


HEADERS = {        # a CSV / Excel export of the report: column name -> field
    "date": ("transaction date", "tran date", "trans date", "date"),
    "item": ("item", "product", "type", "description", "category"),
    "card": ("card", "card #", "card number", "card no"),
    "unit": ("unit", "unit #", "unit number", "truck", "vehicle"),
    "name": ("driver", "driver name", "name", "prompt", "info"),
    "location": ("location", "truck stop", "site", "merchant", "city"),
    "state": ("state", "st"),
    "gallons": ("gallons", "qty", "quantity", "units"),
    "price": ("price", "ppu", "unit price", "retail price"),
    "discount": ("discount", "disc", "savings"),
    "fees": ("fee", "fees", "trans fee", "transaction fee"),
    "gross": ("amount", "gross", "retail amount", "total amount", "total"),
}


def _from_rows(rows: list[list]) -> dict:
    head_i = next((i for i, r in enumerate(rows[:15]) if sum(1 for c in r if str(c or "").strip().lower() in
                                                           {h for v in HEADERS.values() for h in v}) >= 4), None)
    if head_i is None:
        raise FuelError("Couldn't find the column names (Date, Item, Unit, Amount…) in this file.")
    names = [str(c or "").strip().lower() for c in rows[head_i]]
    col = {}
    for f, opts in HEADERS.items():
        for o in opts:
            if o in names and f not in col and names.index(o) not in col.values():
                col[f] = names.index(o)
                break
    if "date" not in col or "gross" not in col:
        raise FuelError("The file needs at least a Date and an Amount column.")
    lines = []
    for r in rows[head_i + 1:]:
        g = lambda f: r[col[f]] if f in col and col[f] < len(r) else None   # noqa: E731
        d = _date(g("date"))
        if not d:
            continue
        card = re.sub(r"\D", "", str(g("card") or ""))
        lines.append({"tx_date": d, "item": str(g("item") or "").strip(), "unit": str(g("unit") or "").strip().lstrip("0") or "",
                      "card_last4": card[-4:] or None, "name_prompt": str(g("name") or "").strip() or None,
                      "location": str(g("location") or "").strip() or None, "state": str(g("state") or "").strip().upper()[:2] or None,
                      "gallons": _num(g("gallons")), "price": _num(g("price")), "discount": abs(_num(g("discount"))),
                      "fees": _num(g("fees")), "gross": _num(g("gross")), "_card": card})
    return {"lines": lines, "summary": None}


# The NASTC card statement (Fleet One / EFS) weekly PDF, as text. One transaction:
#   10/19/2026 Diesel ULTRA LOW SULFUR DIESEL 00111 501 N-SAMPLE 1000000001 100001 TA GRAND ISLAND NE
#              100.000 5.00 0.00 0.00 500.00 40.00 0.00 460.00      (qty, gross ppg, sales tax, fed tax, gross amt, disc, fees, total)
#   ANDERS                                                          <- the rest of the name prompt, on the next line(s)
#   ON
# Columns: DATE CATEGORY DESCRIPTION CARD(last 5) UNIT PROMPT DATA INVOICE# LOC# LOCATION NAME ST QTY GROSS PPG SALES TAX
#          FED TAX GROSS AMT DISC AMT FEES TOTAL AMT.  Statement Activity (page 1) has the totals per category (TOTAL AMT).
_N = r"-?[\d,]*\.\d+"
LINE = re.compile(r"^(?P<date>\d{1,2}/\d{1,2}/\d{2,4})\s+(?P<cat>Cash Adv|[A-Za-z]+)\s+(?P<desc>.+?)\s+(?P<card>\d{5})\s+(?P<unit>\S+)\s+"
                  r"(?P<prompt>.*?)\s*(?P<inv>\d{7,})\s+(?P<loc>\d{3,7})\s+(?P<locname>.+?)\s+(?P<st>[A-Z]{2})\s+"
                  r"(?P<nums>(?:" + _N + r"\s+){7}" + _N + r")$")
ACTIVITY = re.compile(r"^(Cash Adv|Diesel|DEF|Reefer|Unleaded|Other|Fees?)\s+(" + _N + r")$", re.I)
FUELSUM = re.compile(r"^(Diesel|DEF|Reefer)\s+(\d+)\s+(" + _N + r")\s+(" + _N + r")\s+(" + _N + r")\s+(" + _N + r")\s+(" + _N + r")\s+(" + _N + r")$")
PERIOD = re.compile(r"Statement Period\s+(\d{1,2}/\d{1,2}/\d{2,4})\s*-\s*(\d{1,2}/\d{1,2}/\d{2,4})", re.I)
CAT = {"diesel": "fuel", "reefer": "fuel", "def": "def", "cash adv": "cash"}


def parse_text(text: str) -> dict:
    lines, summary, last, in_head, prev = [], {}, None, False, ""
    section = None
    for raw in text.splitlines():
        s_ = " ".join(raw.split())
        if not s_:
            continue
        if s_.startswith("Statement Activity"):
            section = "activity"
        elif s_.startswith("Fuel Transaction Summary"):
            section = "fuelsum"
        elif s_.startswith(("Balance Summary", "Statement Detail Legend")):
            section = None
        if section == "activity" and (m := ACTIVITY.match(s_)):
            k = CAT.get(m.group(1).lower())
            if k:
                summary[k] = str(_num(m.group(2)) + _num(summary.get(k, 0)))
            continue
        if section == "fuelsum" and (m := FUELSUM.match(s_)):
            k = CAT.get(m.group(1).lower())
            if k == "fuel":
                summary["fuel_gross"] = str(_num(summary.get("fuel_gross", 0)) + _num(m.group(5)))
                summary["discount"] = str(_num(summary.get("discount", 0)) + _num(m.group(6)))
            continue
        if "Page:" in s_ or s_.startswith(("p/As-", "Invoice Date")):
            in_head = True                     # a page header / footer: skip until the column names end
            last_head = s_
            continue
        if in_head:
            if s_ == "AMT" and prev == "TOTAL":
                in_head = False
            prev = s_
            continue
        m = LINE.match(s_)
        if m:
            n = [_num(x) for x in m.group("nums").split()]
            qty, ppg, _st, _ft, gross, disc, fees, total = n
            cat = m.group("cat")
            lines.append({"tx_date": _date(m.group("date")), "item": cat, "unit": m.group("unit"), "card_last4": m.group("card")[-4:],
                          "name_prompt": m.group("prompt").strip() or None, "location": m.group("locname").strip(), "state": m.group("st"),
                          "gallons": qty, "price": ppg, "gross": gross, "discount": abs(disc), "fees": fees, "total": total,
                          "_card": m.group("card"), "_cat": cat})
            last = lines[-1]
            continue
        if last is not None and re.fullmatch(r"[A-Za-z][A-Za-z .'-]*", s_) and s_ not in ("UNITED STATES",):
            # the rest of the name prompt ("ANDERS" + "ON" = ANDERSON: a word cut in two)
            p_ = last["name_prompt"] or ""
            last["name_prompt"] = (p_ + ("" if last.get("_cont") else " ") + s_).strip()
            last["_cont"] = True
            continue
        if re.match(r"^\d{1,2}/\d{1,2}/\d{2,4}\s", s_):
            last = None                        # beginning / ending balance, payment
    for x in lines:
        x.pop("_cont", None)
    p = PERIOD.search(text)
    return {"lines": lines, "summary": summary or None,
            "period": (_date(p.group(1)), _date(p.group(2))) if p else None}


def parse(data: bytes, filename: str = "") -> dict:
    """The report's lines (PDF, or a CSV / Excel export of it)."""
    name = (filename or "").lower()
    if data[:5] == b"%PDF-":
        from pypdf import PdfReader
        try:
            text = "\n".join((p.extract_text() or "") for p in PdfReader(io.BytesIO(data)).pages)
        except Exception as e:  # noqa: BLE001
            raise FuelError(f"This PDF can't be read ({e.__class__.__name__}).") from e
        out = parse_text(text)
    elif data[:2] == b"PK" or name.endswith(".xlsx"):
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        out = _from_rows([list(r) for r in wb.active.iter_rows(values_only=True)])
    else:
        text = data.decode("utf-8-sig", errors="replace")
        out = _from_rows(list(csv.reader(io.StringIO(text))))
    if not out["lines"]:
        raise FuelError("No fuel lines found in this file. If it's the NASTC weekly report, send it to the developer - "
                        "its layout may be new.")
    for x in out["lines"]:
        cat = (x.pop("_cat", "") or "").lower()
        x["kind"] = CAT.get(cat) or kind_of(x["item"], x["unit"], x.pop("_card", ""))
        x.pop("_card", None)
    days = [x["tx_date"] for x in out["lines"] if x["tx_date"]]
    if not out.get("period") and days:
        out["period"] = (min(days), max(days))
    return out


# --------------------------------------------------------------------------- matching

def _words(s: str) -> list[str]:
    s = re.sub(r"^N-", "", (s or "").upper().strip())
    return [w for w in re.split(r"[^A-Z]+", s) if w]


def by_name(prompt: str | None, drivers: list[dict]) -> list[dict]:
    """Drivers whose name fits the card's name prompt ("N-DAVID K" -> David K...)."""
    ws = _words(prompt or "")
    if not ws:
        return []
    out = []
    for d in drivers:
        nw = _words(d["name"])
        if all(any(n.startswith(w) for n in nw) for w in ws):
            out.append(d)
    return out


def truck_driver(unit: str, day: date) -> dict | None:
    if not unit or not day:
        return None
    with db.conn() as c:
        return c.execute("""SELECT d.id, d.name FROM truck_assignments a JOIN trucks t ON t.id = a.truck_id
                             JOIN drivers d ON d.id = a.driver_id
                            WHERE ltrim(t.unit_number, '0') = %s AND a.start_date <= %s AND (a.end_date IS NULL OR a.end_date >= %s)
                            ORDER BY a.start_date DESC LIMIT 1""", (unit.lstrip("0"), day, day)).fetchone()


def match_line(x: dict, drivers: list[dict]) -> tuple[int | None, str, str | None]:
    """-> (driver id, how, problem)."""
    if x["kind"] == "skip":
        return None, "none", None
    t = truck_driver(x.get("unit") or "", x.get("tx_date"))
    names = by_name(x.get("name_prompt"), drivers)
    if t and (not names or any(n["id"] == t["id"] for n in names)):
        return t["id"], "truck", None
    if t:
        return None, "none", f"The truck says {t['name']}, the card name says \"{x['name_prompt']}\"."
    if len(names) == 1:                    # nobody had that truck in the app, but the card name fits one driver
        return names[0]["id"], "name", None
    if x.get("unit"):
        return None, "none", f"Nobody had truck {x['unit']} that day in the app" + (", and the card name fits nobody." if not names else
                                                                                  f", and the card name fits {len(names)} drivers.")
    return None, "none", "No unit # and no driver name that fits."


# --------------------------------------------------------------------------- upload, check, apply, undo

def upload(data: bytes, filename: str) -> int:
    """Reads the report and keeps its lines (draft - nothing on the checks yet). -> report id."""
    h = hashlib.sha256(data).hexdigest()
    with db.conn() as c:
        old = c.execute("SELECT id, status FROM fuel_reports WHERE file_hash = %s AND status <> 'undone'", (h,)).fetchone()
    if old:
        raise FuelError(f"This report was uploaded already (#{old['id']}).", old["id"])
    rep = parse(data, filename)
    ps, pe = rep.get("period") or (None, None)
    with db.conn() as c:
        same = c.execute("""SELECT id FROM fuel_reports WHERE status = 'applied' AND period_start = %s AND period_end = %s""",
                         (ps, pe)).fetchone() if ps else None
    if same:
        raise FuelError(f"A report for {ps:%m/%d}–{pe:%m/%d} is on the settlements already (#{same['id']}). "
                        "Undo it first to upload another one for that week.", same["id"])
    with db.conn() as c:
        drivers = c.execute("SELECT id, name FROM drivers ORDER BY active DESC, name").fetchall()
        rid = c.execute("""INSERT INTO fuel_reports (file_hash, file_name, period_start, period_end, summary)
                           VALUES (%s, %s, %s, %s, %s) RETURNING id""",
                        (h, (filename or "")[:200], ps, pe, json.dumps(rep["summary"]) if rep["summary"] else None)).fetchone()["id"]
        for i, x in enumerate(rep["lines"], 1):
            did, how, problem = match_line(x, drivers)
            c.execute("""INSERT INTO fuel_report_lines (report_id, seq, tx_date, kind, item, unit, card_last4, name_prompt, location,
                                                        state, gallons, price, gross, discount, fees, driver_id, match, problem)
                         VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                      (rid, i, x["tx_date"], x["kind"], x["item"][:60], x["unit"][:20] or None, x["card_last4"], x["name_prompt"],
                       (x["location"] or "")[:120] or None, x["state"], x["gallons"], x["price"], c2(x["gross"]),
                       c2(x["discount"]), c2(x["fees"]), did, how, problem))
    return rid


def get(report_id: int) -> dict | None:
    with db.conn() as c:
        return c.execute("SELECT * FROM fuel_reports WHERE id = %s", (report_id,)).fetchone()


def lines_of(report_id: int) -> list[dict]:
    with db.conn() as c:
        return c.execute("""SELECT x.*, d.name AS driver FROM fuel_report_lines x LEFT JOIN drivers d ON d.id = x.driver_id
                             WHERE x.report_id = %s ORDER BY x.seq""", (report_id,)).fetchall()


def set_driver(report_id: int, line_ids: list[int], driver_id: int | None) -> int:
    with db.conn() as c:
        return c.execute("""UPDATE fuel_report_lines SET driver_id = %s, match = %s, problem = CASE WHEN %s IS NULL THEN problem END
                             WHERE report_id = %s AND id = ANY(%s) AND applied_at IS NULL""",
                         (driver_id, "hand" if driver_id else "none", driver_id, report_id, list(line_ids))).rowcount


def _hand_fuel(driver_id: int, ws: date) -> list[dict]:
    s = money.get_settlement(driver_id, ws)
    if not s:
        return []
    with db.conn() as c:
        return c.execute("""SELECT * FROM settlement_lines WHERE settlement_id = %s AND kind = 'fuel' AND source = 'hand'""",
                         (s["id"],)).fetchall()


def check(report_id: int) -> dict:
    """Everything the check page shows."""
    rep = get(report_id)
    rows = lines_of(report_id)
    # the report's totals: per category what's charged (gross - discount + fees), diesel at the gross price, discount
    tot = {k: Decimal(0) for k in ("fuel", "def", "cash", "fuel_gross", "discount", "fees", "skip", "def_gross", "cash_gross")}
    for x in rows:
        if x["kind"] == "skip":
            tot["skip"] += x["gross"]
            continue
        tot["discount"] += x["discount"]
        tot["fees"] += x["fees"]
        k = x["kind"] if x["kind"] in ("def", "cash") else "fuel"
        tot[k] += x["gross"] - x["discount"] + x["fees"]
        tot[{"fuel": "fuel_gross", "def": "def_gross", "cash": "cash_gross"}[k]] += x["gross"]
    summ = rep["summary"] or {}
    diffs = {k: (Decimal(v), tot[k]) for k, v in summ.items() if k in tot and c2(Decimal(v)) != c2(tot[k])}
    groups: dict = {}
    for x in rows:
        if x["kind"] == "skip" or not x["driver_id"]:
            continue
        ws = money.week_start(x["tx_date"])
        g = groups.setdefault((x["driver_id"], ws), {"driver_id": x["driver_id"], "driver": x["driver"], "week": ws, "unit": set(),
                                                    "fuel": Decimal(0), "def": Decimal(0), "cash": Decimal(0), "disc": Decimal(0),
                                                    "n": 0, "applied": 0, "by_name": False})
        g["unit"].add(x["unit"] or "")
        g["by_name"] = g["by_name"] or x["match"] == "name"
        g["n"] += 1
        g["applied"] += 1 if x["applied_at"] else 0
        g["disc"] += x["discount"]
        if x["kind"] == "def":
            g["def"] += x["gross"] + x["fees"]
        elif x["kind"] == "cash":
            g["cash"] += x["gross"] + x["fees"]
        else:
            g["fuel"] += x["gross"] + x["fees"]
    out = []
    for g in sorted(groups.values(), key=lambda g: (g["driver"] or "", g["week"])):
        g["unit"] = ", ".join(sorted(u for u in g["unit"] if u))
        g["paid"] = money.is_paid(g["driver_id"], g["week"])
        g["hand"] = len(_hand_fuel(g["driver_id"], g["week"])) if not g["paid"] else 0
        g["state"] = ("done" if g["applied"] == g["n"] else "paid" if g["paid"] else "hand" if g["hand"] else "new")
        out.append(g)
    with db.conn() as c:
        drivers = c.execute("SELECT id, name FROM drivers WHERE active ORDER BY name").fetchall()
    # lines that need you, grouped by unit + card name: one pick covers all of them
    needs_by: dict = {}
    for x in rows:
        if x["kind"] == "skip" or x["driver_id"]:
            continue
        n = needs_by.setdefault((x["unit"] or "", (x["name_prompt"] or "").upper()), {
            "unit": x["unit"], "name_prompt": x["name_prompt"], "problem": x["problem"], "ids": [], "total": Decimal(0),
            "days": set(), "first": x})
        n["ids"].append(x["id"])
        n["total"] += x["gross"] + x["fees"]
        n["days"].add(x["tx_date"])
    needs = []
    for n in needs_by.values():
        x = n["first"]
        t = truck_driver(x["unit"] or "", x["tx_date"])
        sug = by_name(x["name_prompt"], drivers)
        n["options"] = ([{"id": t["id"], "name": t["name"], "why": "truck"}] if t else []) + \
                       [{"id": d["id"], "name": d["name"], "why": "card name"} for d in sug if not t or d["id"] != t["id"]]
        n["days"] = sorted(n["days"])
        needs.append(n)
    needs.sort(key=lambda n: -n["total"])
    return {"report": rep, "lines": rows, "totals": tot, "summary": summ, "diffs": diffs, "groups": out, "needs": needs,
            "skipped": [x for x in rows if x["kind"] == "skip"], "drivers": drivers,
            "n_ready": sum(1 for g in out if g["state"] in ("new", "hand")),
            "n_need_lines": sum(len(n["ids"]) for n in needs),
            "weeks": sorted({g["week"] for g in out})}


def _station(x: dict) -> str:
    return " ".join(" ".join(str(v or "").upper().split()) for v in (x.get("location"), x.get("state"))).strip()


def station_groups(xs: list[dict]) -> list[list[dict]]:
    """v5.2.8: one driver's purchases of one week -> groups of the same day + the same station (location name + state),
    in the report's order. A purchase with no station name stays on its own."""
    groups: dict = {}
    for x in sorted(xs, key=lambda x: (x["tx_date"], x["seq"])):
        st = _station(x)
        key = (x["tx_date"], st) if st else (x["tx_date"], f"#{x['seq']}")
        groups.setdefault(key, []).append(x)
    return list(groups.values())


def apply(report_id: int, modes: dict | None = None) -> dict:
    """Puts the matched lines on the settlements. modes {driver_id: 'replace' | 'keep'} for weeks that have fuel typed by
    hand (default replace: typed fuel lines go - a dead head typed on them stays). -> counts."""
    modes = modes or {}
    rep = get(report_id)
    if not rep or rep["status"] == "undone":
        raise FuelError("This report was undone - upload it again.")
    rows = [x for x in lines_of(report_id) if x["kind"] != "skip" and x["driver_id"] and not x["applied_at"]]
    by: dict = {}
    for x in rows:
        by.setdefault((x["driver_id"], money.week_start(x["tx_date"])), []).append(x)
    replaced = list(rep["replaced"] or [])
    res = {"drivers": 0, "lines": 0, "waits": 0}
    for (did, ws), xs in by.items():
        if money.is_paid(did, ws):
            res["waits"] += len(xs)
            continue
        s = money.get_settlement(did, ws, create=True)
        if modes.get(str(did), modes.get(did, "replace")) == "replace":
            for h in _hand_fuel(did, ws):         # typed from the same report by hand (dead head = discount too): replaced
                replaced.append({k: (str(v) if isinstance(v, (Decimal, date, datetime)) else v) for k, v in h.items()
                                 if k not in ("orig", "detail")})
                with db.conn() as c:
                    c.execute("DELETE FROM settlement_lines WHERE id = %s", (h["id"],))
        with db.conn() as c:
            # v4.8.1: the report's fees in their own Fee column (they still come off the check, with the fuel).
            # v5.2.8 (accounting): one line per STATION a day - fuel, DEF, cash advance, a second fuel purchase at the same
            # station (name + state) on the same day go on one line, each in its own column; another station = another line.
            for grp in station_groups(xs):
                f = dfe = ca = fe = dh = Decimal(0)
                detail = []
                for x in grp:
                    k = x["kind"]
                    f += x["gross"] if k == "fuel" else Decimal(0)
                    dfe += x["gross"] if k == "def" else Decimal(0)
                    ca += x["gross"] if k == "cash" else Decimal(0)
                    fe += x["fees"] + (x["gross"] if k == "fee" else Decimal(0))
                    dh += x["discount"]                                # the discount back = the sheet's Dead Head
                    detail.append({"item": x["item"], "where": " ".join(v for v in (x["location"], x["state"]) if v),
                                   "gal": str(x["gallons"] or ""), "price": str(x["price"] or ""), "gross": str(x["gross"]),
                                   "fee": str(x["fees"]), "disc": str(x["discount"]), "unit": x["unit"], "card": x["card_last4"]})
                orig = {"amount": str(c2(f)), "def_amt": str(c2(dfe)), "cash_adv": str(c2(ca)), "dead_head": str(c2(dh)), "fee": str(c2(fe))}
                c.execute("""INSERT INTO settlement_lines (settlement_id, kind, day, label, amount, def_amt, cash_adv, dead_head, fee, source,
                                                           fuel_report_id, orig, detail)
                             VALUES (%s, 'fuel', %s, 'NASTC', %s, %s, %s, %s, %s, 'nastc', %s, %s, %s)""",
                          (s["id"], grp[0]["tx_date"], c2(f), c2(dfe), c2(ca), c2(dh), c2(fe), report_id, json.dumps(orig), json.dumps(detail)))
                res["lines"] += 1
            c.execute("UPDATE fuel_report_lines SET applied_at = now() WHERE id = ANY(%s)", ([x["id"] for x in xs],))
        res["drivers"] += 1
    with db.conn() as c:
        c.execute("UPDATE fuel_reports SET status = 'applied', applied_at = COALESCE(applied_at, now()), replaced = %s WHERE id = %s",
                  (json.dumps(replaced) if replaced else None, report_id))
    return res


def undo(report_id: int) -> dict:
    """Takes off everything this report added (unpaid checks) and puts back the fuel lines it replaced."""
    rep = get(report_id)
    with db.conn() as c:
        mine = c.execute("""SELECT x.id, s.paid_at, s.driver_id, s.week_start FROM settlement_lines x
                              JOIN settlements s ON s.id = x.settlement_id WHERE x.fuel_report_id = %s""", (report_id,)).fetchall()
    stuck = [m for m in mine if m["paid_at"]]
    if stuck:
        raise FuelError(f"{len({(m['driver_id'], m['week_start']) for m in stuck})} check(s) with these lines are marked paid - "
                        "undo 'paid' there first.")
    with db.conn() as c:
        c.execute("DELETE FROM settlement_lines WHERE fuel_report_id = %s", (report_id,))
        back = 0
        for h in (rep["replaced"] or []):
            if not c.execute("SELECT 1 FROM settlement_lines WHERE id = %s", (h["id"],)).fetchone():
                c.execute("""INSERT INTO settlement_lines (settlement_id, kind, day, label, reason, amount, pct, def_amt, cash_adv, dead_head, source)
                             VALUES (%s, 'fuel', %s, %s, %s, %s, %s, %s, %s, %s, 'hand')""",
                          (h["settlement_id"], h["day"], h["label"], h["reason"], h["amount"], h["pct"], h["def_amt"], h["cash_adv"],
                           h["dead_head"]))
            back += 1
        c.execute("UPDATE fuel_report_lines SET applied_at = NULL WHERE report_id = %s", (report_id,))
        c.execute("UPDATE fuel_reports SET status = 'undone', replaced = NULL WHERE id = %s", (report_id,))
    return {"removed": len(mine), "back": back}


def recent(limit: int = 12) -> list[dict]:
    with db.conn() as c:
        return c.execute("""SELECT r.*, (SELECT count(*) FROM fuel_report_lines x WHERE x.report_id = r.id) AS n
                              FROM fuel_reports r ORDER BY r.uploaded_at DESC LIMIT %s""", (limit,)).fetchall()


def week_report(ws: date) -> dict | None:
    """The applied report covering this week (for "⛽ Fuel report in" on the week list)."""
    with db.conn() as c:
        return c.execute("""SELECT r.* FROM fuel_reports r WHERE r.status = 'applied' AND EXISTS (
                               SELECT 1 FROM fuel_report_lines x WHERE x.report_id = r.id AND x.tx_date >= %s AND x.tx_date < %s)
                             ORDER BY r.applied_at DESC LIMIT 1""", (ws, ws + timedelta(days=7))).fetchone()


# --------------------------------------------------------------------------- editing a line on the settlement

def _line_locked(line_id: int) -> dict:
    with db.conn() as c:
        r = c.execute("""SELECT x.*, s.paid_at FROM settlement_lines x JOIN settlements s ON s.id = x.settlement_id WHERE x.id = %s""",
                      (line_id,)).fetchone()
    if not r:
        raise ValueError("That line is gone.")
    if r["paid_at"]:
        raise ValueError("This week is marked paid - undo it first.")
    return r


def edit_line(line_id: int, amount=None, def_amt=None, cash_adv=None, dead_head=None, note: str | None = None, fee=None) -> None:
    """⋮ → Edit on a fuel line (or the fuel discount line). None = leave as it is."""
    r = _line_locked(line_id)
    vals = {"amount": amount, "def_amt": def_amt, "cash_adv": cash_adv, "dead_head": dead_head, "fee": fee}
    sets, args = [], []
    for k, v in vals.items():
        if v is not None:
            sets.append(f"{k} = %s")
            args.append(c2(v))
    sets.append("note = %s")
    args.append((note or "").strip()[:200] or None)
    changed = any(v is not None and c2(v) != c2(r[k]) for k, v in vals.items())
    if changed and r["orig"]:
        sets.append("edited = TRUE")
    with db.conn() as c:
        c.execute(f"UPDATE settlement_lines SET {', '.join(sets)} WHERE id = %s", (*args, line_id))


def reset_line(line_id: int) -> None:
    """Back to the report's numbers."""
    r = _line_locked(line_id)
    o = r["orig"] or {}
    with db.conn() as c:
        c.execute("""UPDATE settlement_lines SET amount = %s, def_amt = %s, cash_adv = %s, dead_head = %s, fee = %s, edited = FALSE
                      WHERE id = %s""",
                  (D(o.get("amount", r["amount"])), D(o.get("def_amt", r["def_amt"])), D(o.get("cash_adv", r["cash_adv"])),
                   D(o.get("dead_head", r["dead_head"])), D(o.get("fee", r["fee"])), line_id))


# --------------------------------------------------------------------------- v4.8: the Fuel reports page, one week at a time

def week_view(ws: date) -> dict:
    """Every driver with fuel on this week's checks (from the settlement lines, so hand edits count), the report(s) of the week."""
    with db.conn() as c:
        rows = c.execute("""SELECT s.driver_id, d.name, s.paid_at, x.* FROM settlement_lines x JOIN settlements s ON s.id = x.settlement_id
                              JOIN drivers d ON d.id = s.driver_id
                             WHERE s.week_start = %s AND x.kind = 'fuel' ORDER BY d.name, x.day""", (ws,)).fetchall()
        drafts = c.execute("""SELECT r.* FROM fuel_reports r WHERE r.status = 'draft' AND EXISTS (
                                 SELECT 1 FROM fuel_report_lines x WHERE x.report_id = r.id AND x.tx_date >= %s AND x.tx_date < %s)
                               ORDER BY r.uploaded_at DESC""", (ws, ws + timedelta(days=7))).fetchall()
    drv: dict = {}
    tot = {k: Decimal(0) for k in ("fuel", "def", "cash", "dead_head", "fee")}
    for x in rows:
        g = drv.setdefault(x["driver_id"], {"id": x["driver_id"], "name": x["name"], "paid": bool(x["paid_at"]), "n": 0, "edited": False,
                                            "fuel": Decimal(0), "def": Decimal(0), "cash": Decimal(0), "dead_head": Decimal(0), "fee": Decimal(0),
                                            "units": set()})
        g["n"] += 1
        g["edited"] = g["edited"] or bool(x["edited"])
        for k, col in (("fuel", "amount"), ("def", "def_amt"), ("cash", "cash_adv"), ("dead_head", "dead_head"), ("fee", "fee")):
            g[k] += x[col] or 0
            tot[k] += x[col] or 0
        for y in (x["detail"] or []):
            if y.get("unit"):
                g["units"].add(y["unit"])
    for g in drv.values():
        g["units"] = ", ".join(sorted(g["units"]))
        g["total"] = g["fuel"] + g["def"] + g["cash"] + g["fee"]
    rep = week_report(ws)
    needs = []
    if rep:
        with db.conn() as c:
            needs = c.execute("""SELECT * FROM fuel_report_lines WHERE report_id = %s AND kind <> 'skip' AND driver_id IS NULL""",
                              (rep["id"],)).fetchall()
    return {"drivers": list(drv.values()), "totals": tot, "report": rep, "drafts": drafts, "needs": needs}


def week_series(weeks: int = 10, end: date | None = None) -> dict:
    """Fuel / dead head / DEF / cash per week on the checks, oldest first (the trend lines)."""
    end = end or money.default_week()
    first = end - timedelta(days=7 * (weeks - 1))
    with db.conn() as c:
        rows = c.execute("""SELECT s.week_start AS w, sum(x.amount) AS f, sum(x.dead_head) AS dh, sum(x.def_amt) AS de, sum(x.cash_adv) AS ca
                              FROM settlement_lines x JOIN settlements s ON s.id = x.settlement_id
                             WHERE x.kind = 'fuel' AND s.week_start >= %s AND s.week_start <= %s GROUP BY 1""", (first, end)).fetchall()
    got = {r["w"]: r for r in rows}
    out = {"fuel": [], "dead_head": [], "def": [], "cash": []}
    for i in range(weeks):
        r = got.get(first + timedelta(days=7 * i)) or {}
        out["fuel"].append(r.get("f") or 0)
        out["dead_head"].append(r.get("dh") or 0)
        out["def"].append(r.get("de") or 0)
        out["cash"].append(r.get("ca") or 0)
    return out


def move_line(line_id: int, driver_id: int) -> str:
    """⋮ → Move to another driver: the fuel line goes to his check of the same week. -> his name."""
    r = _line_locked(line_id)
    with db.conn() as c:
        s = c.execute("SELECT * FROM settlements WHERE id = %s", (r["settlement_id"],)).fetchone()
        d = c.execute("SELECT id, name FROM drivers WHERE id = %s", (driver_id,)).fetchone()
    if not d:
        raise ValueError("Pick the driver.")
    if d["id"] == s["driver_id"]:
        raise ValueError("It's his line already.")
    to = money.get_settlement(d["id"], s["week_start"], create=True)
    if to["paid_at"]:
        raise ValueError(f"{d['name']}'s check for that week is marked paid - undo it first.")
    with db.conn() as c:
        c.execute("UPDATE settlement_lines SET settlement_id = %s WHERE id = %s", (to["id"], line_id))
    return d["name"]
