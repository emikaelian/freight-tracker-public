"""Reads one rate confirmation PDF with Gemini and returns structured fields."""
import base64
import json
import time
from datetime import date

import httpx

from . import config


class ExtractError(Exception):
    pass


PROMPT = """You are reading a US freight rate confirmation. Extract the fields defined in the response schema.
Rules:
- freight_bill_number: the number that identifies THIS shipment (load #, order #, confirmation #,
  freight bill #, PRO #). It is different on every load. NEVER use the MC or DOT number, the carrier
  or broker ID, truck/trailer numbers, phone/fax numbers, or ZIP codes.
- broker_name: the company that issued this rate confirmation (the broker / shipper paying the carrier).
- broker_mc / broker_dot: the BROKER's own MC number and USDOT number, digits only, only when printed for the broker
  (often near its name or logo, "MC# 123456", "USDOT 1234567"). Not the carrier's MC / DOT. Null if not printed.
- broker_address / broker_phone: the broker's own office address (one line) and main phone, as printed. Null if not printed.
- customer_reference_number: the number printed as "Customer Reference Number" (or "Customer Ref #",
  "Customer Reference"), exactly as printed. Not the PO number, not the freight bill #. Null if not printed.
- truck_number / trailer_number: the carrier's truck (tractor/power unit) and trailer numbers if printed; else null.

STOPS - list EVERY pickup and EVERY delivery in the order the truck visits them:
- kind: "pickup" for a shipper/pickup/origin stop, "drop" for a consignee/delivery/destination stop.
- location_name: the facility or company name at that stop.
- address: full street address on one line, e.g. "123 Main St, Springfield, IL 62701".
- city / state: that stop's city and 2-letter state code (e.g. "Springfield" / "IL").
- date_text: the stop's appointment date(s) and time(s) COPIED exactly as printed, nothing added or worked out.
  Include every date/time line that belongs to this stop's appointment, in printed order, separated by " | "
  (e.g. "11/02/2026 1600 | 11/03/2026 0700", "10/13/2026 FCFS 10:00:00-17:00:00", "10/09/2026 1500").
  If the time or window is printed in a separate field of the same stop, include it too.
  Include words like FCFS, Appt, Call to schedule, TBD when they are printed with it.
- appt_type: "appointment" (one set time), "window" (a start and an end), "fcfs" (first come first served, with or
  without hours), "call" (call to schedule / TBD / to be set - no time yet).
- date / time: the START of the appointment or window: date as YYYY-MM-DD, time as 24-hour HH:MM in the stop's local
  time (null if no time is printed). Look at every time field of that stop: "Arrive between", "Appointment", "Date",
  "FCFS window", "Ready", "Pickup/Delivery time", "Early / Late", etc.
- end_date / end_time: the END of a window (YYYY-MM-DD / HH:MM), else null. A window can end on a LATER DAY:
  "11/02/2026 1600" and "11/03/2026 0700" = from Nov 2 16:00 to Nov 3 07:00.
  * TWO date/time lines stacked under one "Date" (or "Appt", "Window") label, with nothing between them, are the
    START and the END of one window - not two stops and not a typo.
  * "Early" / "Late", "From" / "To", "Open" / "Close" of the appointment = start / end.
  * Military times without a colon: "1500" = 15:00, "0500" = 05:00, "0730 hrs" = 07:30. "10:00:00" = 10:00.
  * Do NOT use the facility's regular opening hours (e.g. "M-F 07:00-16:00", "Hours: 6am-2pm") as the appointment,
    unless they are the only times printed for that stop and it says FCFS.
  * NO APPOINTMENT = FCFS: when the stop says no appointment is needed ("Appointment Required: No", "Appt Req: N",
    "No appointment", "No appt needed") and its only times are its hours ("Shipping/Receiving Hours: 08:00-12:00",
    "Receiving Hours", "Dock hours"), those hours ARE the stop's window: copy the date, the hours line and the
    appointment line into date_text (e.g. "Expected Date: 11/06/2026 | Shipping/Receiving Hours: 08:00-12:00 |
    Appointment Required: No"), appt_type "fcfs", time = the first hour, end_time = the last.
  * Never invent a time: if none is printed, time is null (not 00:00).
- timezone: the time zone printed for this appointment (e.g. "CST", "EDT", "Mountain"), else null.
- Do NOT use the date the confirmation was created, issued, printed, sent or signed,
  and do not use dates from terms, payment, detention or fine print.
- US documents write dates month first: 09/03/2026 means September 3, 2026.
- If the year is not printed, use the year that makes the date closest to {uploaded}
  (the day this document was uploaded).
- Stops come in the order the truck visits them: pickups before the deliveries they feed, times going forward.

- miles: the total trip miles printed on the confirmation (number only), else null.
- weight_lbs: total weight, number only (no units, no commas).
- total_rate_usd: the total amount payable to the carrier (line haul plus fuel/accessorials if listed), as a number.

CHARGES - list every money line that makes up the carrier pay (the lines that add up to the total):
- kind: "linehaul" (line haul / flat rate / base rate), "fuel" (fuel surcharge), "stop_off" (extra stop / stop-off),
  "lumper" (lumper / unloading fee), "detention", "layover", "tonu" (truck ordered not used), or "other".
- description: the line exactly as printed, e.g. "Stop Off Charge x2".
- amount: that line's total in USD as a number (quantity x rate if both are printed).
- Only include charges actually listed as payable to the carrier on this document. Do not include
  conditional terms like "detention $50/hr after 2 hours" unless an amount is actually added to the total.
- If the document only shows a single total, return one "linehaul" line with that amount.
- If a value is not present in the document, return null. Never guess."""

_S = {"type": "STRING", "nullable": True}
_STOP_FIELDS = [
    ("kind", {"type": "STRING", "enum": ["pickup", "drop"]}),
    ("location_name", _S),
    ("address", _S),
    ("city", {**_S, "description": "City of this stop"}),
    ("state", {**_S, "description": "2-letter state code, e.g. CO"}),
    ("date_text", {**_S, "description": "Appointment date/time lines copied exactly as printed, joined with ' | '"}),
    ("appt_type", {"type": "STRING", "enum": ["appointment", "window", "fcfs", "call"], "nullable": True}),
    ("date", {**_S, "description": "Start date YYYY-MM-DD"}),
    ("time", {**_S, "description": "Start time, 24h HH:MM local, or null"}),
    ("end_date", {**_S, "description": "End date of a window YYYY-MM-DD, or null"}),
    ("end_time", {**_S, "description": "End time of a window, 24h HH:MM local, or null"}),
    ("timezone", {**_S, "description": "Time zone printed for the appointment, or null"}),
]
_TIME_KEYS = ("kind", "city", "date_text", "appt_type", "date", "time", "end_date", "end_time", "timezone")
CHARGE_KINDS = ["linehaul", "fuel", "stop_off", "lumper", "detention", "layover", "tonu", "other"]
_CHARGE_FIELDS = [
    ("kind", {"type": "STRING", "enum": CHARGE_KINDS}),
    ("description", _S),
    ("amount", {"type": "NUMBER", "nullable": True}),
]
_FIELDS = [
    ("freight_bill_number", _S),
    ("broker_name", _S),
    ("broker_mc", {**_S, "description": "The broker's MC number if printed (digits), else null"}),
    ("broker_dot", {**_S, "description": "The broker's USDOT number if printed (digits), else null"}),
    ("broker_address", {**_S, "description": "The broker's own address on one line, else null"}),
    ("broker_phone", {**_S, "description": "The broker's main phone number, else null"}),
    ("customer_reference_number", _S),
    ("truck_number", _S),
    ("trailer_number", _S),
    ("stops", {
        "type": "ARRAY",
        "items": {
            "type": "OBJECT",
            "properties": dict(_STOP_FIELDS),
            "required": [k for k, _ in _STOP_FIELDS],
            "propertyOrdering": [k for k, _ in _STOP_FIELDS],
        },
    }),
    ("weight_lbs", {"type": "NUMBER", "nullable": True}),
    ("miles", {"type": "NUMBER", "nullable": True}),
    ("total_rate_usd", {"type": "NUMBER", "nullable": True}),
    ("charges", {
        "type": "ARRAY",
        "items": {
            "type": "OBJECT",
            "properties": dict(_CHARGE_FIELDS),
            "required": [k for k, _ in _CHARGE_FIELDS],
            "propertyOrdering": [k for k, _ in _CHARGE_FIELDS],
        },
    }),
]
SCHEMA = {
    "type": "OBJECT",
    "properties": dict(_FIELDS),
    "required": [k for k, _ in _FIELDS],
    "propertyOrdering": [k for k, _ in _FIELDS],
}
# v5.3.3 second look: only the stops' dates and times
_STOP_TIME_FIELDS = [(k, v) for k, v in _STOP_FIELDS if k in _TIME_KEYS]
SCHEMA_TIMES = {
    "type": "OBJECT",
    "properties": {"stops": {"type": "ARRAY", "items": {
        "type": "OBJECT", "properties": dict(_STOP_TIME_FIELDS),
        "required": [k for k, _ in _STOP_TIME_FIELDS], "propertyOrdering": [k for k, _ in _STOP_TIME_FIELDS]}}},
    "required": ["stops"],
}

SECOND_PROMPT = """You are double-checking the appointment DATES and TIMES of every stop on this US freight rate
confirmation. A first reading gave the stops below, but their times don't add up:
{problems}

First reading (in visit order):
{first}

Look at the document again, slowly, and give the {n} stops again in the same order (same kinds) with their dates and
times as printed. Common traps: a window printed as two stacked date/time lines (start, then end - the end can be the
NEXT day), a delivery window that starts before the trip could possibly arrive (the end of the window is when the truck
really gets there), facility hours mistaken for the appointment (but when the stop says no appointment is needed - "Appointment Required:
No" - its Shipping/Receiving Hours ARE its window: fcfs, start = first hour, end = last hour), the confirmation's own date
used as a stop date,
pickup and delivery swapped, a time that is not printed anywhere on the document (copy only times you can see; look at
every page - a stop can be on page 2 or 3). Do not invent times - null when none is printed.

"""

_client = httpx.Client(timeout=httpx.Timeout(120.0, connect=15.0))


def extract(pdf: bytes, uploaded: date | None) -> dict:
    prompt = PROMPT.format(uploaded=(uploaded or date.today()).isoformat())
    return _ask(pdf, prompt, SCHEMA, config.GEMINI_MODEL)


def _ask(pdf: bytes, prompt: str, schema: dict, model: str) -> dict:
    if not config.GEMINI_API_KEY:
        raise ExtractError("GEMINI_API_KEY is not set")
    size_mb = len(pdf) / (1024 * 1024)
    if size_mb > config.MAX_PDF_MB:
        raise ExtractError(f"PDF too large ({size_mb:.1f} MB)")

    body = {
        "contents": [{"parts": [
            {"text": prompt},
            {"inlineData": {"mimeType": "application/pdf", "data": base64.b64encode(pdf).decode()}},
        ]}],
        "generationConfig": {
            "temperature": 0,
            "responseMimeType": "application/json",
            "responseSchema": schema,
        },
    }
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    headers = {"x-goog-api-key": config.GEMINI_API_KEY}
    last = ""
    for attempt in range(1, 5):
        try:
            r = _client.post(url, json=body, headers=headers)
        except httpx.HTTPError as e:
            last = f"Network error: {e}"
            time.sleep(2 * attempt ** 2)
            continue

        if r.status_code == 429 or r.status_code >= 500:
            last = f"API {r.status_code} (busy / rate limited)"
            time.sleep(3 * attempt ** 2)
            continue

        try:
            data = r.json()
        except ValueError:
            raise ExtractError(f"API {r.status_code}: {r.text[:200]}")
        if r.status_code != 200 or "error" in data:
            msg = data.get("error", {}).get("message", r.text[:200])
            raise ExtractError(f"API {r.status_code}: {msg}")

        cand = (data.get("candidates") or [{}])[0]
        parts = (cand.get("content") or {}).get("parts") or []
        text = parts[0].get("text") if parts else None
        if not text:
            block = (data.get("promptFeedback") or {}).get("blockReason")
            raise ExtractError(f"Empty response (finishReason: {cand.get('finishReason')}"
                               f"{', blocked: ' + block if block else ''})")
        try:
            result = json.loads(text)
        except json.JSONDecodeError as e:
            raise ExtractError(f"Could not read Gemini's answer: {e}")
        if not isinstance(result, dict):
            raise ExtractError("Gemini's answer was not a JSON object")
        return result

    raise ExtractError(f"Gave up after retries: {last}")


def second_look(pdf: bytes, uploaded: date | None, result: dict, problems: list[str]) -> dict:
    """v5.3.3: the stronger model reads only the stops' dates and times again."""
    from . import apptimes
    stops = apptimes.result_stops(result, uploaded)
    first = "\n".join(f"{i}. {s['kind']} {s.get('city') or s.get('location_name') or ''}: printed \"{s.get('date_text') or ''}\""
                      f" -> {apptimes.fmt_window(s)}" for i, s in enumerate(stops, 1))
    prompt = (SECOND_PROMPT.format(problems="\n".join("- " + p for p in problems), first=first, n=len(stops))
              + PROMPT[PROMPT.index("STOPS - list"):PROMPT.index("- weight_lbs:")].format(uploaded=(uploaded or date.today()).isoformat()))
    return _ask(pdf, prompt, SCHEMA_TIMES, config.GEMINI_CHECK_MODEL)


def extract_checked(pdf: bytes, uploaded: date | None) -> dict:
    """extract() + the time checks. When the times don't add up, a second look with GEMINI_CHECK_MODEL; its dates/times
    are used when they have fewer problems. What happened is kept in the answer as "_times"."""
    from . import apptimes
    result = extract(pdf, uploaded)
    printed = apptimes.pdf_times(pdf)          # v5.3.24: a copied time must be in the PDF's own text (None = a scan)
    if printed is not None:
        result["_printed"] = printed
    try:
        first = apptimes.result_issues(result, uploaded)
    except Exception as e:  # noqa: BLE001 - a check must never stop a rate con from being read
        result["_times"] = {"first": [], "error": f"check failed: {e}"[:200]}
        return result
    info = {"first": first, "model": None, "after": None, "used": False, "error": None}
    model = (config.GEMINI_CHECK_MODEL or "").strip()
    if first and model:
        info["model"] = model
        try:
            merged = apptimes.merge_times(result, second_look(pdf, uploaded, result, first))
            if merged is None:
                info["error"] = "the second look saw different stops"
            else:
                info["after"] = apptimes.result_issues(merged, uploaded)
                if len(info["after"]) < len(first):
                    result, info["used"] = merged, True
        except Exception as e:  # noqa: BLE001
            info["error"] = str(e)[:200]
    result["_times"] = info
    return result
