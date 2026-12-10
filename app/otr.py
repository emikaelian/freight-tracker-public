"""v5.4.0 (owner, 11/24): OTR Solutions (factoring) - the Carrier TMS API v3.

Settings → Connections → OTR: username, password, subscription key (encrypted), Stage / Live.
    POST /auth/token             username + password (form) + Ocp-Apim-Subscription-Key  -> a bearer token
    GET  /broker-check           ?brokerMc= | ?brokerDot=      -> Approved / Call Office / Not Approved
    POST /invoices               InvoiceNo, BrokerMC, PoNumber, InvoiceAmount, InvoiceDate, From/To City/State/Zip,
                                 ShipDate, DeliveryDate        -> invoiceId (201) | 402 bad broker MC | 409 duplicate
    GET  /invoices?poNumber=     our invoices with that PO #   -> invoiceId(s)
    POST /documents/upload       multipart: file (PDF only), SendEmail, DocumentType=invoice-file-upload,
                                 itemPkey=<invoiceId>, InvoiceDocTypes (1 POD, 3 rate con, 7 other)
Every call goes in otr_log (never the password, the key or the token). Tests replace _http.
"""
import json
import logging
import threading
import time

import httpx

from . import config, db

log = logging.getLogger("otr")

STAGE_URL = "https://servicesstg.otrsolutions.com/CarrierTmsV3"
DOC_POD, DOC_RC, DOC_OTHER = 1, 3, 7
DOC_NAMES = {DOC_POD: "Proof of Delivery", DOC_RC: "Rate Confirmation", DOC_OTHER: "Other"}
_TOKEN: dict = {}
_LOCK = threading.Lock()
_client = httpx.Client(timeout=httpx.Timeout(60.0, connect=15.0))


class OtrError(Exception):
    def __init__(self, msg: str, status: int | None = None):
        super().__init__(msg)
        self.status = status


def env() -> str:
    """stage | live. The test copy (TEST_MODE) always uses stage."""
    if config.TEST_MODE:
        return "stage"
    return "live" if (config.OTR_ENV or "").strip().lower() == "live" else "stage"


def base_url() -> str:
    if env() == "stage":
        return STAGE_URL
    url = (config.OTR_LIVE_URL or "").strip().rstrip("/")
    if not url:
        raise OtrError("Live is picked, but OTR's live address isn't set - type it in Settings → Connections → OTR "
                       "(OTR gives it when you go live).")
    return url


def enabled() -> bool:
    return bool(config.OTR_USERNAME and config.OTR_PASSWORD and config.OTR_SUBSCRIPTION_KEY)


def check_files() -> bool:
    return (config.OTR_CHECK_FILES or "1") != "0"


def send_email() -> bool:
    return (config.OTR_SEND_EMAIL or "1") != "0"


def _http(method: str, url: str, **kw) -> httpx.Response:
    return _client.request(method, url, **kw)


def _log(action: str, status: int | None, ok: bool, sent: dict | None, answer: str, load_id: int | None, by: int | None):
    try:
        with db.conn() as c:
            c.execute("""INSERT INTO otr_log (load_id, env, action, status, ok, sent, answer, by_user)
                         VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                      (load_id, env(), action, status, ok, json.dumps(sent or {}, default=str), (answer or "")[:2000], by))
    except Exception:  # noqa: BLE001 - the log must never stop a send
        log.exception("otr log")


def _body(r: httpx.Response):
    try:
        return r.json()
    except ValueError:
        return r.text


def _say(data) -> str:
    """OTR's own words from an answer (message / title / errors), short."""
    if isinstance(data, dict):
        for k in ("message", "Message", "detail", "title", "error", "error_description"):
            v = data.get(k)
            if isinstance(v, str) and v.strip():
                out = v.strip()
                break
        else:
            out = ""
        errs = data.get("errors") or data.get("Errors")
        if isinstance(errs, dict):
            parts = [f"{k}: {' '.join(v) if isinstance(v, list) else v}" for k, v in errs.items()]
            out = (out + " - " if out else "") + "; ".join(parts)
        elif isinstance(errs, list):
            out = (out + " - " if out else "") + "; ".join(str(e) for e in errs)
        return out[:400] or json.dumps(data)[:300]
    return str(data or "").strip()[:400]


def _find(data, *names):
    """The first value of one of these keys anywhere in the answer (any case)."""
    want = {n.lower() for n in names}
    if isinstance(data, dict):
        for k, v in data.items():
            if k.lower() in want and v not in (None, ""):
                return v
        for v in data.values():
            got = _find(v, *names)
            if got not in (None, ""):
                return got
    elif isinstance(data, list):
        for v in data:
            got = _find(v, *names)
            if got not in (None, ""):
                return got
    return None


# --------------------------------------------------------------------------- login

def _token(force: bool = False, by: int | None = None) -> str:
    if not enabled():
        raise OtrError("OTR isn't set up - add the username, password and subscription key in Settings → Connections → OTR.")
    key = (env(), config.OTR_USERNAME)
    with _LOCK:
        t = _TOKEN.get(key)
        if t and not force and t["until"] > time.time() + 60:
            return t["token"]
        url = base_url() + "/auth/token"
        try:
            r = _http("POST", url, data={"username": config.OTR_USERNAME, "password": config.OTR_PASSWORD},
                      headers={"Ocp-Apim-Subscription-Key": config.OTR_SUBSCRIPTION_KEY, "Accept": "application/json"})
        except httpx.HTTPError as e:
            _log("token", None, False, {"username": config.OTR_USERNAME}, str(e), None, by)
            raise OtrError(f"Couldn't reach OTR ({e.__class__.__name__}) - try again in a minute.") from e
        data = _body(r)
        tok = _find(data, "access_token", "accessToken", "token", "bearerToken") if r.status_code < 300 else None
        _log("token", r.status_code, bool(tok), {"username": config.OTR_USERNAME}, "token received" if tok else _say(data), None, by)
        if not tok:
            if r.status_code in (400, 401, 403):
                raise OtrError("OTR didn't accept the login - check the username, password and subscription key "
                               f"({'stage' if env() == 'stage' else 'live'}). OTR said: {_say(data)}", r.status_code)
            raise OtrError(f"OTR login didn't work (error {r.status_code}): {_say(data)}", r.status_code)
        try:
            secs = int(_find(data, "expires_in", "expiresIn") or 3600)
        except (TypeError, ValueError):
            secs = 3600
        _TOKEN[key] = {"token": str(tok), "until": time.time() + max(120, secs)}
        return str(tok)


def _call(action: str, method: str, path: str, *, load_id: int | None = None, by: int | None = None,
          sent: dict | None = None, **kw) -> tuple[int, object]:
    """One API call with the token (a new token once if OTR says it ran out). -> (status, answer)."""
    for attempt in (1, 2):
        headers = {"Ocp-Apim-Subscription-Key": config.OTR_SUBSCRIPTION_KEY, "Accept": "application/json",
                   "Authorization": "Bearer " + _token(force=attempt == 2, by=by)}
        try:
            r = _http(method, base_url() + path, headers=headers, **kw)
        except httpx.HTTPError as e:
            _log(action, None, False, sent, str(e), load_id, by)
            raise OtrError(f"Couldn't reach OTR ({e.__class__.__name__}) - nothing was changed there. Try again.") from e
        data = _body(r)
        if r.status_code == 401 and attempt == 1:
            continue
        _log(action, r.status_code, r.status_code < 300, sent, data if isinstance(data, str) else json.dumps(data), load_id, by)
        return r.status_code, data
    return 401, None


def test(by: int | None = None) -> str:
    _token(force=True, by=by)
    return f"Signed in to OTR ({'stage - their test system' if env() == 'stage' else 'LIVE'}) as {config.OTR_USERNAME}."


# --------------------------------------------------------------------------- broker check

def broker_check(mc: str | None = None, dot: str | None = None, *, load_id: int | None = None, by: int | None = None) -> dict:
    """-> {status: approved | call | not | unknown, message}."""
    params = {"brokerMc": mc} if mc else {"brokerDot": dot}
    st, data = _call("broker", "GET", "/broker-check", params=params, load_id=load_id, by=by, sent=params)
    msg = _say(data)
    if st == 402:
        return {"status": "not", "message": f"OTR doesn't know broker MC {mc or dot}: {msg}"}
    if st >= 400:
        raise OtrError(f"OTR broker check didn't work (error {st}): {msg}", st)
    text = (json.dumps(data) if not isinstance(data, str) else data).lower()
    if "not approved" in text or "not_approved" in text:
        status = "not"
    elif "call office" in text or "call the office" in text:
        status = "call"
    elif "approved" in text:
        status = "approved"
    else:
        status = "unknown"
    return {"status": status, "message": msg}


# --------------------------------------------------------------------------- invoices

def search_po(po: str, *, load_id: int | None = None, by: int | None = None) -> list[str]:
    """Our invoices at OTR with exactly this PO # -> their invoiceIds."""
    params = {"poNumber": po, "puNumber": po}            # the page names it both ways
    st, data = _call("search", "GET", "/invoices", params=params, load_id=load_id, by=by, sent=params)
    if st >= 400:
        raise OtrError(f"OTR search by PO # didn't work (error {st}): {_say(data)}", st)
    ids: list[str] = []
    rows = data.get("invoices") if isinstance(data, dict) and isinstance(data.get("invoices"), list) else (
        data if isinstance(data, list) else [data])
    for x in rows:
        v = x.get("invoiceId") if isinstance(x, dict) else (x if isinstance(x, (int, str)) else None)
        if v not in (None, "") and str(v) not in ids:
            ids.append(str(v))
    return ids


def create_invoice(fields: dict, *, load_id: int | None = None, by: int | None = None) -> dict:
    """-> {invoice_id, exists, answer}. Raises OtrError with OTR's reason when it refuses."""
    st, data = _call("create", "POST", "/invoices", json=fields, load_id=load_id, by=by, sent=fields)
    if st == 402:
        raise OtrError(f"OTR doesn't accept broker MC {fields.get('BrokerMC')} - check the MC (or run Broker check). "
                       f"OTR said: {_say(data)}", st)
    exists = bool(_find(data, "invoiceExists")) if isinstance(data, (dict, list)) else False
    if st == 409:
        exists = True
    elif st >= 400:
        raise OtrError(f"OTR didn't take the invoice (error {st}): {_say(data)}", st)
    inv = _find(data, "invoiceId") if isinstance(data, (dict, list)) else None
    if exists and not inv:
        found = search_po(fields["PoNumber"], load_id=load_id, by=by)
        inv = found[0] if len(found) == 1 else None
        if not inv:
            raise OtrError(f"OTR already has invoice / PO # {fields['PoNumber']}"
                           + (f" ({len(found)} invoices with it)" if found else "")
                           + " - check it on OTR's website; nothing new was sent.", st)
    if not inv:
        raise OtrError(f"OTR answered without an invoice ID (error {st}): {_say(data)}", st)
    return {"invoice_id": str(inv), "exists": exists, "answer": data}


def upload(invoice_id: str, pdf: bytes, filename: str, doc_type: int, *, load_id: int | None = None,
           by: int | None = None) -> None:
    form = {"SendEmail": "True" if send_email() else "False", "DocumentType": "invoice-file-upload",
            "itemPkey": str(invoice_id), "InvoiceDocTypes": str(doc_type)}
    st, data = _call("upload", "POST", "/documents/upload", data=form,
                     files={"file": (filename, pdf, "application/pdf")}, load_id=load_id, by=by,
                     sent={**form, "file": filename, "bytes": len(pdf)})
    if st == 413:
        raise OtrError(f"{filename} is too big for OTR - make the PDF smaller.", st)
    if st >= 400:
        raise OtrError(f"OTR didn't take {filename} (error {st}): {_say(data)}", st)
