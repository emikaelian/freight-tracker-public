"""
v5.3.0 Push notifications to the driver app (Web Push - works in the web app; iPhone: only when opened from the Home
Screen icon). The phone gives us a private delivery address (push_subs); we send a short encrypted message through
Apple's / Google's push service - they can't read it - and the phone shows a banner even when the app is closed.

What sends one (Settings -> Driver app -> Notifications, for the whole company; each driver can turn kinds off for himself):
    new         a load he can now see in the app (dispatch sent it / assigned, as the "when a driver sees a load" setting)
    changed     a pickup / drop time or address changed after he saw the load
    bol_missing N hours (default 2) after the load is delivered and still no BOL from him
    retake      the office rejected his BOL (with the reason)
Quiet hours (off by default): nothing but new loads at night; the rest waits until the morning (push_out.not_before).
The text never has the rate, broker pay or money - only load #, times and cities.
collector.py calls tick() every minute: find what to tell -> push_out -> send what's due.
"""
import json
import logging
from datetime import datetime, time, timedelta

from . import db, driverapp, loadstore, money, vault

log = logging.getLogger("push")
TZ = money.TZ
KINDS = {"new": "New load for you", "changed": "Load changed (time, address)", "bol_missing": "BOL missing after delivery",
         "retake": "BOL needs a retake"}
DEFAULTS = {"kinds": {k: True for k in KINDS}, "bol_hours": 2, "quiet": False, "quiet_from": "22:00", "quiet_to": "05:00"}


# --------------------------------------------------------------------------- settings

def _get(key):
    with db.conn() as c:
        r = c.execute("SELECT value FROM settings WHERE key = %s", (key,)).fetchone()
    return r["value"] if r else None


def _put(key, value):
    with db.conn() as c:
        c.execute("""INSERT INTO settings (key, value) VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""",
                  (key, value))


def settings() -> dict:
    try:
        s = json.loads(_get("push:settings") or "{}")
    except ValueError:
        s = {}
    out = {**DEFAULTS, **{k: v for k, v in s.items() if k in DEFAULTS}}
    out["kinds"] = {**DEFAULTS["kinds"], **(s.get("kinds") or {})}
    out["bol_hours"] = max(1, min(48, int(out["bol_hours"] or 2)))
    return out


def save_settings(kinds: dict, bol_hours, quiet: bool, quiet_from: str, quiet_to: str) -> None:
    def hm(v, d):
        try:
            return datetime.strptime((v or "").strip(), "%H:%M").strftime("%H:%M")
        except ValueError:
            return d
    try:
        h = int(bol_hours)
    except (TypeError, ValueError):
        h = 2
    _put("push:settings", json.dumps({"kinds": {k: bool(kinds.get(k)) for k in KINDS}, "bol_hours": max(1, min(48, h)),
                                      "quiet": bool(quiet), "quiet_from": hm(quiet_from, "22:00"), "quiet_to": hm(quiet_to, "05:00")}))


def prefs(driver_id: int) -> dict:
    with db.conn() as c:
        rows = c.execute("SELECT kind, on_ FROM push_prefs WHERE driver_id = %s", (driver_id,)).fetchall()
    p = {k: True for k in KINDS}
    p.update({r["kind"]: r["on_"] for r in rows if r["kind"] in KINDS})
    return p


def set_prefs(driver_id: int, on: dict) -> None:
    with db.conn() as c:
        for k in KINDS:
            c.execute("""INSERT INTO push_prefs (driver_id, kind, on_) VALUES (%s, %s, %s)
                         ON CONFLICT (driver_id, kind) DO UPDATE SET on_ = EXCLUDED.on_""", (driver_id, k, bool(on.get(k))))


# --------------------------------------------------------------------------- the server's push keys (VAPID)

def _keys() -> tuple[str, str]:
    """(private key PEM, public key for the phones). Made once; the private key is kept encrypted (APP_ENCRYPTION_KEY)."""
    from py_vapid import Vapid02, b64urlencode
    from cryptography.hazmat.primitives import serialization
    raw = _get("push:vapid")
    pem = None
    if raw:
        pem = vault.decrypt(raw[2:]) if raw.startswith("e:") else raw[2:] if raw.startswith("p:") else None
    if not pem:
        v = Vapid02()
        v.generate_keys()
        pem = v.private_pem().decode()
        _put("push:vapid", ("e:" + vault.encrypt(pem)) if vault.available() else ("p:" + pem))
    v = Vapid02.from_pem(pem.encode())
    pub = v.public_key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    return pem, b64urlencode(pub)


def public_key() -> str:
    return _keys()[1]


def _claims() -> dict:
    from . import config
    host = (config.PASSKEY_DOMAIN or _get("push:host") or "localhost").strip()
    return {"sub": f"https://{host}"}


# --------------------------------------------------------------------------- phones

def save_sub(user: dict, sub: dict, platform: str | None) -> int:
    ep, keys = (sub or {}).get("endpoint") or "", (sub or {}).get("keys") or {}
    if not ep.startswith("https://") or not keys.get("p256dh") or not keys.get("auth"):
        raise ValueError("Not a push subscription")
    with db.conn() as c:
        sid = c.execute("""INSERT INTO push_subs (user_id, driver_id, endpoint, p256dh, auth, platform) VALUES (%s, %s, %s, %s, %s, %s)
                           ON CONFLICT (endpoint) DO UPDATE SET user_id = EXCLUDED.user_id, driver_id = EXCLUDED.driver_id,
                               p256dh = EXCLUDED.p256dh, auth = EXCLUDED.auth, platform = EXCLUDED.platform, gone_at = NULL,
                               last_error = NULL
                           RETURNING id""",
                        (user["id"], user.get("driver_id"), ep[:1000], keys["p256dh"][:200], keys["auth"][:100], (platform or "")[:20] or None)
                        ).fetchone()["id"]
        c.execute("UPDATE users SET push_perm = 'granted', push_remind = FALSE WHERE id = %s", (user["id"],))
    if user.get("driver_id"):
        baseline(user["driver_id"])          # what he can see now is "known": no burst of old news
    return sid


def drop_sub(user: dict, endpoint: str) -> None:
    with db.conn() as c:
        c.execute("UPDATE push_subs SET gone_at = now() WHERE user_id = %s AND endpoint = %s", (user["id"], endpoint or ""))


def report_state(user: dict, mode: str, platform: str, perm: str) -> None:
    with db.conn() as c:
        c.execute("""UPDATE users SET app_mode = %s, app_platform = %s, push_perm = %s, app_seen_at = now() WHERE id = %s""",
                  (mode if mode in ("home", "browser") else None, (platform or "")[:20] or None,
                   perm if perm in ("granted", "denied", "default", "unsupported") else None, user["id"]))


def active_subs(driver_id: int) -> list[dict]:
    with db.conn() as c:
        return c.execute("SELECT * FROM push_subs WHERE driver_id = %s AND gone_at IS NULL ORDER BY id", (driver_id,)).fetchall()


def overview() -> list[dict]:
    """Settings -> Driver app -> Notifications: every driver with the app."""
    with db.conn() as c:
        rows = c.execute("""SELECT d.id AS driver_id, d.name, u.id AS user_id, u.app_mode, u.app_platform, u.app_seen_at, u.push_perm,
                                   u.push_remind, u.app_off_at,
                                   (SELECT count(*) FROM push_subs s WHERE s.driver_id = d.id AND s.gone_at IS NULL) AS subs,
                                   (SELECT max(last_ok_at) FROM push_subs s WHERE s.driver_id = d.id) AS last_ok
                              FROM drivers d JOIN users u ON u.driver_id = d.id
                             WHERE d.active ORDER BY d.name""").fetchall()
    out = []
    for r in rows:
        p = prefs(r["driver_id"])
        if r["subs"]:
            state = "on"
        elif r["push_perm"] == "denied":
            state = "blocked"
        elif r["app_mode"] == "browser" and r["app_platform"] == "iPhone":
            state = "cant"
        elif r["push_perm"] == "unsupported":
            state = "unsupported"
        else:
            state = "off"
        out.append({**r, "state": state, "kinds_on": sum(1 for v in p.values() if v), "kinds_all": len(KINDS)})
    return out


def remind(driver_id: int) -> None:
    with db.conn() as c:
        c.execute("UPDATE users SET push_remind = TRUE WHERE driver_id = %s", (driver_id,))


# --------------------------------------------------------------------------- queue + send

def _quiet_until(now: datetime, s: dict) -> datetime | None:
    if not s["quiet"]:
        return None
    a, b = time.fromisoformat(s["quiet_from"]), time.fromisoformat(s["quiet_to"])
    loc = now.astimezone(TZ)
    t = loc.time()
    inside = (a <= t or t < b) if a > b else (a <= t < b)
    if not inside:
        return None
    end = datetime.combine(loc.date(), b, TZ)
    return end if end > loc else end + timedelta(days=1)


def queue(driver_id: int, kind: str, title: str, body: str = "", url: str = "/d/today", load_id: int | None = None,
          force: bool = False) -> int | None:
    """-> push_out id, or None when this kind is off (company or driver) or he has no phone with notifications."""
    s = settings()
    if not force:
        if kind in KINDS and (not s["kinds"].get(kind) or not prefs(driver_id).get(kind)):
            return None
        if not active_subs(driver_id):
            return None
    now = datetime.now(TZ)
    nb = None if (kind in ("new", "test") or force) else _quiet_until(now, s)
    with db.conn() as c:
        return c.execute("""INSERT INTO push_out (driver_id, kind, load_id, title, body, url, not_before)
                            VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id""",
                         (driver_id, kind, load_id, title[:120], (body or "")[:300], url, nb or now)).fetchone()["id"]


def _webpush(sub: dict, data: str) -> None:
    """One message to one phone (tests replace this)."""
    from pywebpush import webpush
    pem, _pub = _keys()
    webpush({"endpoint": sub["endpoint"], "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]}}, data=data,
            vapid_private_key=pem, vapid_claims=dict(_claims()), ttl=24 * 3600, timeout=15)


def flush(limit: int = 50) -> int:
    """Sends what's due. -> how many went to at least one phone."""
    with db.conn() as c:
        due = c.execute("""SELECT * FROM push_out WHERE sent_at IS NULL AND not_before <= now() ORDER BY id LIMIT %s""", (limit,)).fetchall()
    sent = 0
    for m in due:
        subs = active_subs(m["driver_id"])
        ok, errs = 0, []
        data = json.dumps({"title": m["title"], "body": m["body"] or "", "url": m["url"] or "/d/today", "tag": f"ft-{m['kind']}-{m['load_id'] or m['id']}"})
        for s_ in subs:
            try:
                _webpush(s_, data)
                ok += 1
                with db.conn() as c:
                    c.execute("UPDATE push_subs SET last_ok_at = now(), last_error = NULL WHERE id = %s", (s_["id"],))
            except Exception as e:  # noqa: BLE001
                code = getattr(getattr(e, "response", None), "status_code", None)
                msg = f"{code or ''} {e.__class__.__name__}".strip()
                errs.append(msg)
                with db.conn() as c:
                    if code in (404, 410):         # the phone removed the app or turned notifications off
                        c.execute("UPDATE push_subs SET gone_at = now(), last_error = %s WHERE id = %s", (msg[:200], s_["id"]))
                    else:
                        c.execute("UPDATE push_subs SET last_error = %s WHERE id = %s", (msg[:200], s_["id"]))
        with db.conn() as c:
            c.execute("UPDATE push_out SET sent_at = now(), result = %s WHERE id = %s",
                      (f"{ok} phone(s)" + (f"; {', '.join(errs)}" if errs else "") if subs else "no phone", m["id"]))
        sent += 1 if ok else 0
    return sent


def test(driver_id: int) -> int | None:
    return queue(driver_id, "test", "Test notification ✓", "Notifications work on this phone.", "/d/settings", force=True)


# --------------------------------------------------------------------------- what to tell

def _bill(ld: dict) -> str:
    return ld.get("bill_number") or f"#{ld['id']}"


def _stops(load_id: int) -> list[dict]:
    with db.conn() as c:
        return c.execute("SELECT * FROM stops WHERE load_id = %s ORDER BY seq", (load_id,)).fetchall()


def _when(s: dict) -> str:
    d = s.get("stop_date")
    t = s.get("appt_time")
    out = d.strftime("%a %m/%d") if d else (s.get("date_text") or "")
    if t:
        out += " " + t.strftime("%I:%M %p").lstrip("0")
    return out.strip()


def _place(s: dict) -> str:
    city, st = (s.get("city") or "").strip(), (s.get("state") or "").strip()
    return ", ".join(x for x in (city.title() if city.isupper() else city, st) if x) or (s.get("location_name") or "")


def _sig(stops: list[dict]) -> str:
    return json.dumps([[s["seq"], s["kind"], str(s.get("stop_date") or ""), str(s.get("appt_time") or ""), str(s.get("appt_end") or "") + (f"|{s['appt_end_date']}" if s.get("appt_end_date") else ""),
                        (s.get("date_text") or "").strip(), loadstore.full_address(dict(s)).strip().lower()] for s in stops])


def _labels(stops: list[dict]) -> list[str]:
    np_, nd = sum(1 for s in stops if s["kind"] == "pickup"), sum(1 for s in stops if s["kind"] == "drop")
    out, cp, cd = [], 0, 0
    for s in stops:
        if s["kind"] == "pickup":
            cp += 1
            out.append(f"Pickup {cp}" if np_ > 1 else "Pickup")
        else:
            cd += 1
            out.append(f"Drop {cd}" if nd > 1 else "Drop")
    return out


def new_text(ld: dict, stops: list[dict]) -> tuple[str, str]:
    pu = next((s for s in stops if s["kind"] == "pickup"), None)
    dr = [s for s in stops if s["kind"] == "drop"]
    body = ""
    if pu:
        body = f"Pickup {_when(pu)}".strip() + (f" · {_place(pu)}" if _place(pu) else "")
    if dr:
        body += f" → {_place(dr[-1])}" if _place(dr[-1]) else ""
    return f"New load · {_bill(ld)}", body


def changed_text(ld: dict, old_sig: str | None, stops: list[dict]) -> tuple[str, str]:
    try:
        old = json.loads(old_sig or "[]")
    except ValueError:
        old = []
    oldm = {o[0]: o for o in old}
    labels = _labels(stops)
    new = json.loads(_sig(stops))
    for s, n, lab in zip(stops, new, labels):
        o = oldm.get(n[0])
        if o is None:
            return f"Load changed · {_bill(ld)}", f"New stop: {lab} {_when(s)} · {_place(s)}".strip()
        if o[2:6] != n[2:6]:
            return f"{'Pickup' if s['kind'] == 'pickup' else 'Delivery'} time changed · {_bill(ld)}", f"{lab} now {_when(s)}".strip()
        if o[6] != n[6]:
            return f"Address changed · {_bill(ld)}", f"{lab}: {loadstore.full_address(dict(s))}"
    return f"Load changed · {_bill(ld)}", "A stop was taken off. Open the load to check."


def _drivers_with_phones() -> list[int]:
    with db.conn() as c:
        return [r["driver_id"] for r in c.execute("SELECT DISTINCT driver_id FROM push_subs WHERE gone_at IS NULL AND driver_id IS NOT NULL")]


def _visible(driver_id: int) -> list[dict]:
    t = money.today()
    return driverapp.my_loads(driver_id, t - timedelta(days=21), t + timedelta(days=60))


def baseline(driver_id: int) -> None:
    """Everything he can see now counts as told (when he turns notifications on)."""
    with db.conn() as c:
        for ld in _visible(driver_id):
            rej = c.execute("SELECT COALESCE(max(id), 0) AS m FROM bols WHERE load_id = %s AND status = 'rejected'", (ld["id"],)).fetchone()["m"]
            c.execute("""INSERT INTO push_seen (driver_id, load_id, sig, last_reject, bol_nag_at) VALUES (%s, %s, %s, %s,
                             CASE WHEN %s THEN now() END) ON CONFLICT DO NOTHING""",
                      (driver_id, ld["id"], _sig(_stops(ld["id"])), rej, ld.get("status") == "delivered"))


def scan(now: datetime | None = None) -> int:
    """Finds what to tell each driver who has a phone with notifications. -> how many queued."""
    now = now or datetime.now(TZ)
    s = settings()
    n = 0
    for did in _drivers_with_phones():
        with db.conn() as c:
            seen = {r["load_id"]: r for r in c.execute("SELECT * FROM push_seen WHERE driver_id = %s", (did,)).fetchall()}
        for ld in _visible(did):
            lid = ld["id"]
            stops = _stops(lid)
            sig = _sig(stops)
            row = seen.get(lid)
            url = f"/d/loads/{lid}"
            if row is None:
                title, body = new_text(ld, stops)
                n += 1 if queue(did, "new", title, body, url, lid) else 0
                with db.conn() as c:
                    rej = c.execute("SELECT COALESCE(max(id), 0) AS m FROM bols WHERE load_id = %s AND status = 'rejected'", (lid,)).fetchone()["m"]
                    c.execute("""INSERT INTO push_seen (driver_id, load_id, sig, last_reject) VALUES (%s, %s, %s, %s)
                                 ON CONFLICT DO NOTHING""", (did, lid, sig, rej))
                continue
            if ld.get("status") != "delivered" and row["sig"] != sig:
                title, body = changed_text(ld, row["sig"], stops)
                n += 1 if queue(did, "changed", title, body, url, lid) else 0
            with db.conn() as c:
                if row["sig"] != sig:
                    c.execute("UPDATE push_seen SET sig = %s WHERE driver_id = %s AND load_id = %s", (sig, did, lid))
                # BOL retake: a BOL of this load rejected since the last one told about
                rj = c.execute("""SELECT id, reject_reason FROM bols WHERE load_id = %s AND status = 'rejected' AND id > %s
                                  ORDER BY id DESC LIMIT 1""", (lid, row["last_reject"])).fetchone()
                if rj:
                    c.execute("UPDATE push_seen SET last_reject = %s WHERE driver_id = %s AND load_id = %s", (rj["id"], did, lid))
            if rj:
                n += 1 if queue(did, "retake", f"BOL needs a retake · {_bill(ld)}", (rj["reject_reason"] or "Please send it again")[:200],
                                f"/d/loads/{lid}/scan?what=bol", lid) else 0
            # BOL missing: delivered N hours ago, still no BOL in (accepted or waiting for review)
            if not row["bol_nag_at"]:
                with db.conn() as c:
                    l2 = c.execute("SELECT delivered_at, bol_skip_at FROM loads WHERE id = %s", (lid,)).fetchone()
                    have = c.execute("SELECT 1 FROM bols WHERE load_id = %s AND status IN ('accepted', 'review') LIMIT 1", (lid,)).fetchone()
                if l2 and l2["delivered_at"] and not l2["bol_skip_at"] and not have \
                        and l2["delivered_at"] <= now - timedelta(hours=s["bol_hours"]) and l2["delivered_at"] > row["seen_at"] - timedelta(days=2):
                    n += 1 if queue(did, "bol_missing", f"BOL missing · {_bill(ld)}", "Delivered - tap to scan the BOL.",
                                    f"/d/loads/{lid}/scan?what=bol", lid) else 0
                    with db.conn() as c:
                        c.execute("UPDATE push_seen SET bol_nag_at = now() WHERE driver_id = %s AND load_id = %s", (did, lid))
    return n


def tick() -> dict:
    q = scan()
    return {"queued": q, "sent": flush()}
