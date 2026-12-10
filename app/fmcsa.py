"""v5.4.0 (owner, 11/24): find a broker's MC # in the FMCSA registry (QCMobile API, free webKey from
mobile.fmcsa.dot.gov/QCDevsite → Login.gov → My WebKeys). Settings → Connections → FMCSA. Read only.
    /carriers/name/{name}             legal or DBA name (first 50)
    /carriers/{dot}/docket-numbers    MC / FF / MX numbers of a DOT #
Answers come as {"content": ...} with each carrier under "carrier"; fields only when they have a value.
Tests replace _http."""
import re
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote

import httpx

from . import config

BASE = "https://mobile.fmcsa.dot.gov/qc/services"
_client = httpx.Client(timeout=httpx.Timeout(25.0, connect=10.0))


class FmcsaError(Exception):
    pass


def enabled() -> bool:
    return bool(config.FMCSA_WEBKEY)


def _http(url: str, params: dict) -> httpx.Response:
    return _client.get(url, params=params)


def _get(path: str, **params):
    if not enabled():
        raise FmcsaError("The FMCSA key isn't set yet - add it in Settings → Connections → FMCSA (free from "
                         "mobile.fmcsa.dot.gov/QCDevsite). Until then type the MC # by hand.")
    try:
        r = _http(BASE + path, {**params, "webKey": config.FMCSA_WEBKEY})
    except httpx.HTTPError as e:
        raise FmcsaError(f"Couldn't reach FMCSA ({e.__class__.__name__}) - try again.") from e
    try:
        data = r.json()
    except ValueError:
        data = None
    if r.status_code in (401, 403) or (isinstance(data, dict) and "authentication" in str(data.get("content", "")).lower()):
        raise FmcsaError("FMCSA didn't accept the key - check it in Settings → Connections → FMCSA.")
    if r.status_code >= 400:
        raise FmcsaError(f"FMCSA lookup didn't work (error {r.status_code}).")
    return data


def _items(data) -> list[dict]:
    c = data.get("content") if isinstance(data, dict) else data
    if isinstance(c, dict):
        c = [c]
    out = []
    for x in c or []:
        if isinstance(x, dict):
            out.append(x.get("carrier") if isinstance(x.get("carrier"), dict) else x)
    return out


def digits(s) -> str:
    return re.sub(r"\D", "", str(s or ""))


def mc_numbers(dot: str) -> list[str]:
    """MC #s of a DOT # (digits only)."""
    out = []
    for x in _items(_get(f"/carriers/{digits(dot)}/docket-numbers")):
        if str(x.get("prefix") or "MC").upper() == "MC" and digits(x.get("docketNumber")):
            out.append(digits(x.get("docketNumber")))
    return out


def _row(x: dict) -> dict:
    addr = ", ".join(p for p in (x.get("phyStreet"), x.get("phyCity"),
                                 " ".join(q for q in (x.get("phyState"), x.get("phyZip") or x.get("phyZipcode")) if q)) if p)
    return {"legal_name": x.get("legalName") or "", "dba": x.get("dbaName") or "", "dot": digits(x.get("dotNumber")),
            "mc": digits(x.get("mcNumber")), "address": addr, "city": x.get("phyCity") or "", "state": x.get("phyState") or "",
            "phone": x.get("telephone") or "", "allowed": str(x.get("allowToOperate") or x.get("allowedToOperate") or "").upper() in ("Y", "YES", "TRUE")}


def search(name: str, limit: int = 12) -> list[dict]:
    """Registry entries for a name, with their MC # (looked up by DOT when the answer has none)."""
    name = re.sub(r"\s+", " ", (name or "").strip())
    if len(name) < 2:
        raise FmcsaError("Type at least 2 letters of the broker's name.")
    rows = [_row(x) for x in _items(_get(f"/carriers/name/{quote(name, safe='')}", size=str(limit)))][:limit]
    need = [r for r in rows if not r["mc"] and r["dot"]]
    if need:
        with ThreadPoolExecutor(max_workers=6) as pool:
            for r, mcs in zip(need, pool.map(lambda r: _safe_mcs(r["dot"]), need)):
                r["mc"] = mcs[0] if mcs else ""
    return rows


def _safe_mcs(dot: str) -> list[str]:
    try:
        return mc_numbers(dot)
    except FmcsaError:
        return []


def by_dot(dot: str) -> dict | None:
    items = _items(_get(f"/carriers/{digits(dot)}"))
    if not items:
        return None
    r = _row(items[0])
    if not r["mc"]:
        mcs = _safe_mcs(r["dot"] or dot)
        r["mc"] = mcs[0] if mcs else ""
    return r
