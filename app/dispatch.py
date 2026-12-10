"""
v4.4.0 Sending a load to its driver (Telegram and/or email) and telling him what happened to his BOL.
Everything sent is written to driver_messages, which the load page shows ("Sent 9:42 PM · Got it 9:45 PM").
"""
import logging

from . import auth, bols, checks, config, db, drive, loadstore, mailer, sms, telegram
from .telegram import esc

log = logging.getLogger("dispatch")


def _record(driver_id, load_id, channel, kind, ok=True, detail=None, ext_id=None) -> int:
    with db.conn() as c:
        return c.execute("""INSERT INTO driver_messages (driver_id, load_id, channel, kind, ok, detail, ext_id, user_id)
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
                         (driver_id, load_id, channel, kind, ok, detail, ext_id, auth.current_id())).fetchone()["id"]


def channels(d: dict) -> dict:
    """What this driver can get, and what's on by default."""
    tg = telegram.enabled() and telegram.may_message(d)
    em = mailer.enabled() and bool((d.get("email") or "").strip())
    pref = d.get("send_via")
    return {"telegram": tg, "email": em,
            "default_telegram": tg and pref in (None, "", "telegram", "both"),
            "default_email": em and (pref in ("email", "both") or (pref in (None, "") and not tg)),
            "tg_ready": telegram.enabled(), "mail_ready": mailer.enabled(),
            "tg_linked": bool(d.get("tg_chat_id")), "tg_other_mode": bool(d.get("tg_chat_id")) and not telegram.may_message(d)}


# --------------------------------------------------------------------------- the load, in words

def _when(s: dict) -> str:
    if s.get("date_text"):
        return s["date_text"]
    if s.get("stop_date"):
        return s["stop_date"].strftime("%a %m/%d")
    return "date not set"


def summary(load_id: int) -> dict:
    with db.conn() as c:
        l = c.execute("SELECT * FROM loads_ext WHERE id = %s", (load_id,)).fetchone()
        stops = c.execute("SELECT * FROM stops WHERE load_id = %s ORDER BY seq", (load_id,)).fetchall()
        rc = c.execute(f"""SELECT drive_file_id, name FROM files f WHERE f.load_id = %s AND f.status = 'done'
                             AND NOT {loadstore.SUPERSEDED} ORDER BY f.uploaded_at DESC NULLS LAST LIMIT 1""",
                       (load_id,)).fetchone()
        # v4.6.4: every PDF on the load (not the ones removed in the app), oldest first - all go to the driver
        pdfs = c.execute("""SELECT drive_file_id, name FROM files WHERE load_id = %s AND hidden_at IS NULL
                             ORDER BY uploaded_at NULLS LAST, created_at""", (load_id,)).fetchall()
    if not l:
        raise ValueError("Load not found")
    np, nd = sum(1 for s in stops if s["kind"] == "pickup"), sum(1 for s in stops if s["kind"] == "drop")
    lines, cp, cd = [], 0, 0
    for s in stops:
        if s["kind"] == "pickup":
            cp += 1
            tag = "PICKUP" + (f" {cp}" if np > 1 else "")
        else:
            cd += 1
            tag = "DELIVERY" + (f" {cd}" if nd > 1 else "")
        addr = loadstore.full_address(dict(s))
        lines.append({"tag": tag, "when": _when(s), "name": s["location_name"] or "", "addr": addr})
    first = next((s for s in stops if s["kind"] == "pickup"), None)
    last = next((s for s in reversed(stops) if s["kind"] == "drop"), None)
    route = " → ".join(x for x in (
        ", ".join(y for y in ((first or {}).get("city", "") and first["city"].title(), (first or {}).get("state")) if y) if first else "",
        ", ".join(y for y in ((last or {}).get("city", "") and last["city"].title(), (last or {}).get("state")) if y) if last else "") if x)
    extra = []
    if l["truck_number"]:
        extra.append(f"Truck {l['truck_number']}")
    if l["trailer_number"]:
        extra.append(f"Trailer {l['trailer_number']}")
    if l["weight_lbs"]:
        extra.append(f"{float(l['weight_lbs']):,.0f} lbs")
    if l.get("customer_ref"):
        extra.append(f"Ref # {l['customer_ref']}")
    pu_day = (first or {}).get("stop_date") or l["pickup_date"]
    # v4.6.2: email subject like the rate con's file name, without the truck: "DENVER CO-CERRITOS CA PU 10/22"
    rc_like = ""
    if first and last and first.get("city") and last.get("city"):
        rc_like = checks.file_name_part(f"{first['city']} {first.get('state') or ''}-{last['city']} {last.get('state') or ''}".upper()
                                        .replace(" -", "-"))
    preload = l.get("preloaded_trailer_number") if l.get("preloaded_trailer_id") else None
    return {"load": l, "bill": l["bill_number"] or f"#{load_id}", "broker": l["broker_name"] or "", "route": route,
            "stops": lines, "extra": extra, "rc": rc, "rc_like": rc_like, "pu_day": pu_day, "preload": preload,
            "note": (l.get("driver_note") or "").strip() or None, "pdfs": pdfs}


def text_telegram(s: dict, resend: bool = False) -> str:
    out = ([f"📝 <b>Note:</b> {esc(s['note'])}", ""] if s.get("note") else [])
    out += [f"{'🔄 <b>UPDATED</b> · ' if resend else '🚚 '}<b>Load {esc(s['bill'])}</b>"
            + (f" · {esc(s['broker'])}" if s["broker"] else "")]
    if s["route"]:
        out.append(esc(s["route"]))
    for x in s["stops"]:
        out.append("")
        out.append(f"<b>{x['tag']}</b> · {esc(x['when'])}")
        if x["name"]:
            out.append(esc(x["name"]))
        if x["addr"]:
            out.append(f'<a href="https://www.google.com/maps/search/?api=1&amp;query={esc(x["addr"]).replace(" ", "+")}">{esc(x["addr"])}</a>')
    if s["extra"]:
        out += ["", esc(" · ".join(s["extra"]))]
    out += ["", "Press <b>Got it</b>, then <b>Loaded</b> when you're loaded. When you deliver, send the <b>BOL as a PDF scan</b> here."]
    return "\n".join(out)


def text_email(s: dict, resend: bool = False) -> str:
    out = ([f"PRELOAD # {s['preload']}", ""] if s.get("preload") else [])
    out += ([f"NOTE: {s['note']}", ""] if s.get("note") else [])
    out += [("UPDATED - " if resend else "") + f"Load {s['bill']}" + (f" ({s['broker']})" if s["broker"] else "")]
    if s["route"]:
        out.append(s["route"])
    for x in s["stops"]:
        out += ["", f"{x['tag']} - {x['when']}"]
        out += [y for y in (x["name"], x["addr"]) if y]
    if s["extra"]:
        out += ["", " · ".join(s["extra"])]
    out += ["", ("The rate con is attached." if len(s.get("pdfs") or []) <= 1 else f"The {len(s['pdfs'])} PDFs of this load are attached."),
            "When you deliver, reply to this email with the BOL as a PDF scan (keep the subject as it is).",
            "", config.MAIL_FROM_NAME]
    return "\n".join(out)


def html_email(text: str, s: dict) -> str:
    """The same email as HTML, so a preload stands out: a big yellow "PRELOAD # A2824" on top."""
    import html as _h
    body = _h.escape(text).replace("\n", "<br>\n")
    if s.get("preload"):
        first = _h.escape(f"PRELOAD # {s['preload']}")
        body = body.replace(first + "<br>\n<br>\n", "", 1)
        body = (f'<div style="display:inline-block;background:#fde047;color:#111;font-size:34px;font-weight:800;'
                f'letter-spacing:.02em;padding:8px 18px;border-radius:6px;margin:4px 0 14px">{first}</div><br>\n' + body)
    if s.get("note"):
        n = _h.escape(f"NOTE: {s['note']}").replace("\n", "<br>\n")
        body = body.replace(n + "<br>\n<br>\n", f'<div style="border-left:4px solid #f59e0b;background:#fffbeb;padding:8px 12px;'
                                                   f'margin:0 0 12px;font-size:16px"><b>Note:</b> {n[6:]}</div>', 1)
    return f'<div style="font-family:Arial,Helvetica,sans-serif;font-size:15px;line-height:1.5;color:#111">{body}</div>'


def subject(s: dict, resend: bool = False) -> str:
    """v4.6.2: "DENVER CO-CERRITOS CA PU 10/22" (like the rate con's name in Drive, without the truck, with the pickup day).
    Replies are matched to the load by the email they answer, so no load number is needed in the subject."""
    if s.get("rc_like"):
        base = s["rc_like"] + (f" PU {s['pu_day']:%m/%d}" if s.get("pu_day") else "")
    else:
        base = f"Load {s['bill']}{' · ' + s['route'] if s['route'] else ''}"
    return ("UPDATED " if resend else "") + base


# --------------------------------------------------------------------------- send

def send_load(load_id: int, via: list[str], attach_rc: bool = True, text_driver: bool = False,
              attach_bol: bool = False) -> list[tuple[bool, str]]:
    """Sends the load to its driver. -> [(ok, message for you), ...] one per channel.
    text_driver (v4.5.2): also text him "RC sent" through the office phone (now, or only if no Got it in 15 min)."""
    s = summary(load_id)
    l = s["load"]
    if not l["driver_id"]:
        return [(False, "Assign a driver first.")]
    with db.conn() as c:
        d = c.execute("SELECT * FROM drivers WHERE id = %s", (l["driver_id"],)).fetchone()
        sent_before = c.execute("SELECT 1 FROM driver_messages WHERE load_id = %s AND kind IN ('load', 'resend') AND ok LIMIT 1",
                                (load_id,)).fetchone()
    resend = bool(sent_before)
    kind = "resend" if resend else "load"
    files, missing = [], 0          # v4.6.4: every PDF of the load, not just the newest rate con
    if attach_rc:
        for f in s["pdfs"]:
            try:
                name = f["name"] if f["name"].lower().endswith(".pdf") else f["name"] + ".pdf"
                files.append((drive.download(f["drive_file_id"]), name))
            except Exception as e:  # noqa: BLE001
                missing += 1
                log.warning("PDF download failed for load %s: %s", load_id, e)
    if attach_rc:                   # v5.1.1: a rate con attached in the app (kept on the server)
        from . import newload
        mine = newload.ratecon(load_id)
        if mine:
            files.append(mine)
    if attach_bol:                  # v5.3.22: our own load - a BOL for each drop, for the driver to print
        from . import owndocs
        if owndocs.is_own(load_id):
            for dr in owndocs.drops(load_id):
                try:
                    files.append(owndocs.bol(load_id, dr["id"]))
                except Exception as e:  # noqa: BLE001
                    log.warning("own BOL for load %s: %s", load_id, e)
    pdf = bool(files)
    pdf_note = (f"{missing} PDF{'s' if missing != 1 else ''} not attached (Drive)" if missing else
                ("no PDF on this load" if attach_rc and not files else None))
    out = []
    if "telegram" in via:
        if not telegram.enabled():
            out.append((False, "Telegram isn't set up (Settings → Connections)."))
        elif not d["tg_chat_id"]:
            out.append((False, f"{d['name']} hasn't connected to the bot yet (driver page → Telegram)."))
        elif not telegram.may_message(d):
            out.append((False, f"TEST_MODE: {d['name']} is linked to the real bot, not this test copy - not sent."))
        else:
            mid = _record(d["id"], load_id, "telegram", kind)
            try:
                text = text_telegram(s, resend)
                if files:
                    telegram.send_text(d["tg_chat_id"], text)
                    for i, (data, name) in enumerate(files, 1):
                        last = i == len(files)
                        cap = f"{'Rate con' if len(files) == 1 else f'PDF {i} of {len(files)}'} · load {esc(s['bill'])}"
                        r = telegram.send_document(d["tg_chat_id"], data, name, caption=cap,
                                                   buttons=telegram.load_buttons(mid, load_id) if last else None)
                else:
                    r = telegram.send_text(d["tg_chat_id"], text, telegram.load_buttons(mid, load_id))
                with db.conn() as c:
                    c.execute("UPDATE driver_messages SET ext_id = %s, detail = %s WHERE id = %s",
                              (str(r.get("message_id", "")), pdf_note or (f"{len(files)} PDFs" if len(files) > 1 else None), mid))
                out.append((True, f"Sent to {d['name']} by Telegram" + (f" with {len(files)} PDFs" if len(files) > 1 else "")
                            + (f" ({pdf_note})" if pdf_note else "") + "."))
            except telegram.TgError as e:
                with db.conn() as c:
                    c.execute("UPDATE driver_messages SET ok = FALSE, detail = %s WHERE id = %s", (str(e)[:300], mid))
                out.append((False, f"Telegram: {e}"))
    if "email" in via:
        if not mailer.enabled():
            out.append((False, "Email isn't set up (Settings → Connections)."))
        elif not (d["email"] or "").strip():
            out.append((False, f"{d['name']} has no email address (driver page)."))
        else:
            try:
                body = text_email(s, resend)
                msgid, note = mailer.send(d["email"].strip(), subject(s, resend), body,
                                          [(data, name, "application/pdf") for data, name in files] or None, html=html_email(body, s))
                _record(d["id"], load_id, "email", kind, True, note or None, msgid)
                out.append((True, f"Emailed to {d['name']}" + (f" ({note})" if note else "") + "."))
            except mailer.MailError as e:
                _record(d["id"], load_id, "email", kind, False, str(e)[:300])
                out.append((False, f"Email: {e}"))
    if not out:
        return [(False, "Pick Telegram or Email.")]
    if text_driver:
        went = [w for w, (ok, m) in zip([v for v in ("telegram", "email") if v in via], out) if ok]
        if went:
            where = " and ".join({"telegram": "Telegram", "email": "email"}[w] for w in went)
            ok, m = sms.rc_sent(d, load_id, s["bill"], where)
            if m:
                out.append((ok, m))
    return out


def ask_bol(load_id: int) -> list[tuple[bool, str]]:
    """v4.6.3: asks the driver for the BOL of a delivered load (Telegram with a "Send BOL" button, and/or email)."""
    s = summary(load_id)
    l = s["load"]
    if not l["driver_id"]:
        return [(False, "The load has no driver.")]
    with db.conn() as c:
        d = c.execute("SELECT * FROM drivers WHERE id = %s", (l["driver_id"],)).fetchone()
    ch = channels(d)
    via = [v for v in ("telegram", "email") if ch[v] and (ch["default_" + v] or not (ch["default_telegram"] or ch["default_email"]))]
    if not via:
        return [(False, f"{d['name']} can't be reached here: no Telegram and no email (driver page).")]
    what = f"load {s['bill']}" + (f" ({s['route']})" if s["route"] else "")
    out = []
    if "telegram" in via:
        try:
            r = telegram.send_text(d["tg_chat_id"], f"📄 Please send the <b>BOL</b> (PDF scan) for {esc(what)}.",
                                   [[{"text": "📄 Send BOL", "callback_data": f"bol:{load_id}"}]])
            _record(d["id"], load_id, "telegram", "ask", True, None, str(r.get("message_id", "")))
            out.append((True, f"Asked {d['name']} for the BOL by Telegram."))
        except telegram.TgError as e:
            _record(d["id"], load_id, "telegram", "ask", False, str(e)[:300])
            out.append((False, f"Telegram: {e}"))
    if "email" in via:
        try:
            body = (f"Please send the BOL for {what} as a PDF scan: reply to this email with it attached.\n\n"
                    + config.MAIL_FROM_NAME)
            msgid, note = mailer.send(d["email"].strip(), "BOL please - " + subject(s), body)
            _record(d["id"], load_id, "email", "ask", True, note or None, msgid)
            out.append((True, f"Asked {d['name']} for the BOL by email."))
        except mailer.MailError as e:
            _record(d["id"], load_id, "email", "ask", False, str(e)[:300])
            out.append((False, f"Email: {e}"))
    return out


# --------------------------------------------------------------------------- v4.6.6: send many loads in one click

def default_via(d: dict) -> list[str]:
    """The way this driver gets loads (driver page → "Send loads by"), like the Send card's ticks."""
    ch = channels(d)
    return [k for k in ("telegram", "email") if ch[f"default_{k}"]]


def sent_state(load_ids: list[int]) -> dict:
    """-> {load_id: {"at": last good send, "driver_id": who got it, "changed": a new PDF or another driver since}}"""
    ids = [int(i) for i in set(load_ids) if i]
    if not ids:
        return {}
    with db.conn() as c:
        rows = c.execute("""SELECT DISTINCT ON (m.load_id) m.load_id, m.sent_at, m.driver_id,
                                   l.driver_id AS now_driver,
                                   (SELECT max(COALESCE(f.uploaded_at, f.created_at)) FROM files f
                                     WHERE f.load_id = m.load_id AND f.hidden_at IS NULL) AS pdf_at
                              FROM driver_messages m JOIN loads l ON l.id = m.load_id
                             WHERE m.load_id = ANY(%s) AND m.kind IN ('load', 'resend') AND m.ok
                             ORDER BY m.load_id, m.sent_at DESC""", (ids,)).fetchall()
    out = {}
    for r in rows:
        why = None
        if r["now_driver"] != r["driver_id"]:
            why = "driver changed"
        elif r["pdf_at"] and r["pdf_at"] > r["sent_at"]:
            why = "new PDF"
        out[r["load_id"]] = {"at": r["sent_at"], "driver_id": r["driver_id"], "changed": why}
    # v4.6.9: the last try failed (after the last good send) -> "📨 failed" on the row, with why
    with db.conn() as c:
        bad = c.execute("""SELECT DISTINCT ON (m.load_id) m.load_id, m.sent_at, m.detail, m.channel
                             FROM driver_messages m
                            WHERE m.load_id = ANY(%s) AND m.kind IN ('load', 'resend') AND NOT m.ok AND m.channel <> 'sms'
                            ORDER BY m.load_id, m.sent_at DESC""", (ids,)).fetchall()
    for r in bad:
        ok = out.get(r["load_id"])
        if not ok or ok["at"] < r["sent_at"]:
            out.setdefault(r["load_id"], {"at": None, "driver_id": None, "changed": None})
            out[r["load_id"]]["failed"] = f"{r['channel']}: {r['detail'] or 'failed'}"[:200]
    return out


def send_many(load_ids: list[int], text_driver: bool = False, progress=None) -> dict:
    """Sends each load to its driver the way he gets loads. -> {"sent": n, "problems": [(load_id, text)]}
    progress(load_id, ok, text) is called after each load (v4.6.9: the background send)."""
    sent, problems = 0, []
    for lid in load_ids:
        n_before = len(problems)
        _one(lid, text_driver, problems)
        ok = len(problems) == n_before
        sent += ok or any(p[0] == lid and p[1].endswith("(partly)") for p in problems[n_before:])
        if progress:
            progress(lid, ok, problems[-1][1] if not ok else "")
    return {"sent": sent, "problems": problems}


def _one(lid: int, text_driver: bool, problems: list) -> None:
    """One load of a send-many; a problem is added to `problems` as (load_id, text)."""
    with db.conn() as c:
        l = c.execute("SELECT id, bill_number, driver_id FROM loads WHERE id = %s", (lid,)).fetchone()
        d = c.execute("SELECT * FROM drivers WHERE id = %s", (l["driver_id"],)).fetchone() if l and l["driver_id"] else None
    if not l:
        problems.append((lid, f"#{lid}: load not found"))
        return
    name = l["bill_number"] or f"#{lid}"
    if not d:
        problems.append((lid, f"{name}: no driver"))
        return
    via = default_via(d)
    if not via:
        problems.append((lid, f"{name}: {d['name']} has no Telegram or email"))
        return
    try:
        res = send_load(lid, via, True, text_driver)
    except Exception as e:  # noqa: BLE001 - one bad load doesn't stop the rest
        log.warning("send_many: load %s failed: %s", lid, e)
        res = [(False, str(e)[:200])]
    bad = [m for ok, m in res if not ok]
    if bad:
        partly = any(ok for ok, _ in res[:len(via)])
        problems.append((lid, f"{name}: " + " ".join(bad) + (" (partly)" if partly else "")))


# --------------------------------------------------------------------------- v4.6.9: send many in the background

import threading  # noqa: E402
import time  # noqa: E402
import uuid  # noqa: E402

_JOBS: dict = {}
_JOBS_LOCK = threading.Lock()


def busy_ids() -> set:
    """Loads being sent right now (in a running background send)."""
    with _JOBS_LOCK:
        return {i for j in _JOBS.values() if not j["done"] for i in j["ids"] if i not in j["finished"]}


def start_send_many(load_ids: list[int], text_driver: bool = False) -> dict:
    """Starts sending in the background (the page doesn't wait). -> the job (id, ids, skipped = already being sent)."""
    busy = busy_ids()
    ids = [i for i in dict.fromkeys(load_ids) if i not in busy]
    job = {"id": uuid.uuid4().hex[:12], "ids": ids, "skipped": [i for i in load_ids if i in busy], "finished": {},
           "sent": 0, "problems": [], "done": not ids, "started": time.time()}
    with _JOBS_LOCK:
        for k in [k for k, j in _JOBS.items() if j["done"] and time.time() - j["started"] > 3600]:
            del _JOBS[k]                     # forget jobs older than an hour
        _JOBS[job["id"]] = job

    def progress(lid, ok, text):
        with _JOBS_LOCK:
            job["finished"][lid] = {"ok": ok, "text": text}

    def run():
        try:
            res = send_many(ids, text_driver, progress)
            with _JOBS_LOCK:
                job["sent"], job["problems"] = res["sent"], res["problems"]
        except Exception as e:  # noqa: BLE001
            log.warning("background send failed: %s", e)
            with _JOBS_LOCK:
                job["problems"].append((0, f"Stopped: {e}"[:200]))
        finally:
            with _JOBS_LOCK:
                job["done"] = True

    if ids:
        import contextvars                       # v5.0: keeps who pressed Send (driver_messages.user_id)
        threading.Thread(target=contextvars.copy_context().run, args=(run,), name=f"send-many-{job['id']}", daemon=True).start()
    return job_view(job["id"])


def job_view(job_id: str) -> dict | None:
    with _JOBS_LOCK:
        j = _JOBS.get(job_id)
        if not j:
            return None
        return {"id": j["id"], "total": len(j["ids"]), "ids": list(j["ids"]), "skipped": list(j["skipped"]),
                "finished": {str(k): v for k, v in j["finished"].items()}, "done": j["done"], "sent": j["sent"],
                "problems": [p[1] for p in j["problems"]]}


def history(load_id: int) -> list[dict]:
    with db.conn() as c:
        return c.execute("""SELECT m.*, d.name AS driver FROM driver_messages m LEFT JOIN drivers d ON d.id = m.driver_id
                             WHERE m.load_id = %s ORDER BY m.sent_at DESC LIMIT 20""", (load_id,)).fetchall()


# --------------------------------------------------------------------------- BOL accepted / rejected -> the driver

def tell_driver(bol_id: int, accepted: bool, delivered: bool = False) -> str | None:
    """Tells the driver, the way he sent it. -> a note for you if it couldn't be sent."""
    b = bols.get(bol_id)
    if not b or b["source"] in ("upload", "manual") or not b["driver_id"]:
        return None
    with db.conn() as c:
        d = c.execute("SELECT * FROM drivers WHERE id = %s", (b["driver_id"],)).fetchone()
    what = f"load {b['bill_number'] or b['load_id'] or ''}".strip()
    stop = ""
    if b.get("all_stops"):
        stop = " (all stops)"
    elif b["stop_id"] and (b["drop_count"] or 0) > 1:
        stop = f" ({bols.stop_label({'city': b['stop_city'], 'state': b['stop_state'], 'location_name': b['stop_name']})})"
    kind = "bol_ok" if accepted else "bol_reject"
    if accepted:
        msg = f"✅ BOL accepted — {what}{stop}." + (" Load delivered. Thank you!" if delivered else "")
    else:
        msg = f"⚠ Please send the BOL for {what}{stop} again: {b['reject_reason']}."
    if b["source"] == "telegram":
        if not telegram.enabled() or not telegram.may_message(d):
            return "Driver not told: Telegram isn't linked."
        try:
            html_msg = esc(msg) if accepted else (f"⚠ Please send the BOL for {esc(what + stop)} again: "
                                                  f"<b>{esc(b['reject_reason'])}</b>.")
            telegram.send_text(d["tg_chat_id"], html_msg)
            _record(d["id"], b["load_id"], "telegram", kind)
        except telegram.TgError as e:
            _record(d["id"], b["load_id"], "telegram", kind, False, str(e)[:300])
            return f"Driver not told: {e}"
    elif b["source"] == "email":
        if not mailer.enabled():
            return "Driver not told: email isn't set up."
        try:
            body = msg + ("" if accepted else "\n\nReply to this email with the new BOL as a PDF scan.") + f"\n\n{config.MAIL_FROM_NAME}"
            subj = f"{'BOL accepted' if accepted else 'Please resend the BOL'} - {what}" + (f" [FT-{b['load_id']}]" if b["load_id"] else "")
            mid, note = mailer.send(b["sender"], subj, body, in_reply_to=b["reply_to"])
            _record(d["id"], b["load_id"], "email", kind, True, note or None, mid)
        except mailer.MailError as e:
            _record(d["id"], b["load_id"], "email", kind, False, str(e)[:300])
            return f"Driver not told: {e}"
    return None
