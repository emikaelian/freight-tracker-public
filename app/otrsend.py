"""v5.4.0 (owner, 11/24): Factoring → 📤 Send to OTR. The box under a load (every field filled in from the load, all
editable; each file listed with 👁 Open) and the send itself:
  broker check (Not Approved / Call Office stop it) → create the invoice (or find it by PO # when OTR already has it)
  → upload each ticked file by itself (rate con = 3, each BOL = 1 POD, receipts = 7 Other; PDF only, photos made into PDFs)
  → the load is marked Uploaded. A file already sent (otr_docs) is never sent again; a load that already has its OTR
  invoice only gets the files not sent yet (Retry / documents that came later).
PO # = the broker's load # + space + the driver's short code ("4412873 BOB") - owner 11/24.
Invoice # = the driver's short code + space + the broker's load # ("BOB 4412873") - owner 11/28 (v5.4.1)."""
import io
import re
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

from . import auth, bols, brokers, checks, config, db, loaddocs, loadstore, money, otr

CHECK_HOURS = 12                     # a broker check is reused this long
TICK_DOCS = ("lumper", "receipt")    # ticked by themselves; other documents can be ticked by hand
_ZIP = re.compile(r"\b(\d{5})(?:-\d{4})?\b")
_STATE = re.compile(r"^[A-Z]{2}$")


def zip_of(address: str | None) -> str:
    found = _ZIP.findall(address or "")
    return found[-1] if found else ""


def to_pdf(data: bytes, name: str) -> tuple[bytes, str]:
    """OTR takes PDF only: a photo (JPG / PNG…) becomes a one-page PDF; a PDF stays as it is."""
    base = re.sub(r"\.[A-Za-z0-9]{2,5}$", "", name or "document") or "document"
    if data[:5] == b"%PDF-":
        return data, base + ".pdf"
    from PIL import Image
    img = Image.open(io.BytesIO(data))
    img.load()
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    out = io.BytesIO()
    img.save(out, "PDF", resolution=200.0)
    return out.getvalue(), base + ".pdf"


# --------------------------------------------------------------------------- the files of a load

def files_of(c, load_id: int) -> list[dict]:
    """Every file that could go to OTR: rate con, each accepted BOL, the load's other documents."""
    ld = c.execute("SELECT id, ratecon_file, own_load, bill_number FROM loads WHERE id = %s", (load_id,)).fetchone()
    out = []
    rc = c.execute(f"""SELECT drive_file_id, name FROM files f WHERE f.load_id = %s AND f.status = 'done'
                         AND NOT {loadstore.SUPERSEDED} ORDER BY f.uploaded_at DESC NULLS LAST LIMIT 1""", (load_id,)).fetchone()
    if rc:
        out.append({"key": "rc", "label": "Rate con", "sub": rc["name"], "type": otr.DOC_RC, "tick": True,
                    "open": f"https://drive.google.com/file/d/{rc['drive_file_id']}/view", "icon": "📄"})
    elif ld and (ld["ratecon_file"] or ld["own_load"]):
        out.append({"key": "rc", "label": "Rate con", "sub": "kept in the app" if ld["ratecon_file"] else "our own RC",
                    "type": otr.DOC_RC, "tick": True, "icon": "📄",
                    "open": f"/loads/{load_id}/ratecon" if ld["ratecon_file"] else f"/loads/{load_id}/own/rc.pdf"})
    for b in c.execute(f"SELECT {bols._COLS} FROM {bols._FROM} WHERE b.load_id = %s AND b.status = 'accepted' "
                       f"ORDER BY s.seq NULLS LAST, b.id", (load_id,)).fetchall():
        if b["source"] == "manual":
            continue
        n = "all" if b.get("all_stops") else (b.get("drop_no") or 1)
        place = ", ".join(x for x in ((b["stop_city"] or "").title(), b["stop_state"] or "") if x)
        out.append({"key": f"bol:{b['id']}", "label": "BOL (all stops)" if n == "all" else f"BOL D{n}",
                    "sub": place, "type": otr.DOC_POD, "tick": True, "open": f"/bols/{b['id']}/file", "icon": "📄"})
    for d in loaddocs.for_load(load_id):
        amt = f" · ${d['amount']:,.2f}" if d.get("amount") else ""
        out.append({"key": f"doc:{d['id']}", "label": d["name"], "sub": amt.strip(" ·"), "type": otr.DOC_OTHER,
                    "tick": d["kind"] in TICK_DOCS, "open": f"/loads/{load_id}/docs/{d['id']}", "icon": d["icon"]})
    return out


def file_bytes(c, load_id: int, key: str) -> tuple[bytes, str]:
    from . import drive, newload
    if key == "rc":
        rc = c.execute(f"""SELECT drive_file_id, name FROM files f WHERE f.load_id = %s AND f.status = 'done'
                             AND NOT {loadstore.SUPERSEDED} ORDER BY f.uploaded_at DESC NULLS LAST LIMIT 1""", (load_id,)).fetchone()
        if rc:
            return to_pdf(drive.download(rc["drive_file_id"]), rc["name"] or "rate con.pdf")
        mine = newload.ratecon(load_id)
        if not mine:
            raise otr.OtrError("The rate con file isn't there.")
        return to_pdf(*mine)
    kind, _, sid = key.partition(":")
    if kind == "bol" and sid.isdigit():
        b = c.execute(f"SELECT {bols._COLS} FROM {bols._FROM} WHERE b.id = %s AND b.load_id = %s", (int(sid), load_id)).fetchone()
        if not b:
            raise otr.OtrError("That BOL isn't on this load any more.")
        p = bols.pdf_path(b["id"])
        if p.exists():
            return to_pdf(p.read_bytes(), bols.file_name(b))
        if bols.drive_url(b):
            return to_pdf(drive.download(b["drive_file_id"]), bols.file_name(b))
        raise otr.OtrError("The BOL's file isn't on the server or in Drive.")
    if kind == "doc" and sid.isdigit():
        d = loaddocs.get(int(sid))
        if not d or d["load_id"] != load_id:
            raise otr.OtrError("That document isn't on this load any more.")
        return to_pdf(loaddocs.pdf_path(d["id"]).read_bytes(), checks.file_name_part(f"{loaddocs.name_of(d)} {d['id']}"))
    raise otr.OtrError("Unknown file.")


def sent_keys(c, load_id: int, env: str) -> dict:
    return {r["file_key"]: r for r in c.execute("SELECT * FROM otr_docs WHERE load_id = %s AND env = %s", (load_id, env)).fetchall()}


# --------------------------------------------------------------------------- the box

def po_number(bill: str | None, short: str | None) -> str:
    return " ".join(x for x in ((bill or "").strip(), (short or "").strip().upper()) if x)


def invoice_number(bill: str | None, short: str | None) -> str:
    """v5.4.1 (owner 11/28): short code first - "BOB 4412873"."""
    return " ".join(x for x in ((short or "").strip().upper(), (bill or "").strip()) if x)


def defaults(c, load_id: int) -> tuple[dict, list[str]]:
    """The fields as they'd be sent, from the load. -> (fields, what's missing)."""
    l = c.execute("""SELECT l.*, d.short_code, d.name AS dname FROM loads_ext l LEFT JOIN drivers d ON d.id = l.driver_id
                      WHERE l.id = %s""", (load_id,)).fetchone()
    stops = c.execute("SELECT * FROM stops WHERE load_id = %s ORDER BY seq", (load_id,)).fetchall()
    pu = next((s for s in stops if s["kind"] == "pickup"), stops[0] if stops else {})
    dr = next((s for s in reversed(stops) if s["kind"] == "drop"), stops[-1] if stops else {})
    b = brokers.ensure(c, l["broker_name"]) if l["broker_name"] else None
    missing = []
    if not l["bill_number"]:
        missing.append("The load has no load # (the broker's load # goes into the PO #).")
    if l["driver_id"] and not l["short_code"]:
        missing.append(f"{l['dname']} has no short code - add it on his page (the PO # is load # + short code).")
    same_env = l["otr_env"] == otr.env()          # v5.4.1: numbers saved on stage are not reused on live
    po = (l["otr_po"] if same_env else None) or po_number(l["bill_number"], l["short_code"])
    inv_no = (l["otr_invoice_no"] if same_env else None) or invoice_number(l["bill_number"], l["short_code"])
    deliv = l["delivered_at"].astimezone(money.TZ).date() if l["delivered_at"] else (dr.get("stop_date") if dr else None)
    f = {"InvoiceNo": inv_no, "PoNumber": po, "BrokerMC": (b or {}).get("mc") or "",
         "InvoiceAmount": f"{(l['total_usd'] or 0):.2f}", "InvoiceDate": money.today().isoformat(),
         "ShipDate": pu["stop_date"].isoformat() if pu and pu.get("stop_date") else "",
         "DeliveryDate": deliv.isoformat() if deliv else "",
         "FromCity": (pu.get("city") or "").title(), "FromState": (pu.get("state") or "").upper(), "FromZip": zip_of(pu.get("address")),
         "ToCity": (dr.get("city") or "").title(), "ToState": (dr.get("state") or "").upper(), "ToZip": zip_of(dr.get("address"))}
    return f, missing


def validate(f: dict) -> tuple[dict, list[str]]:
    """Checks what's typed and makes it what OTR wants (amount a number, dates YYYY-MM-DD). -> (clean, problems)."""
    out, bad = {}, []
    for k in ("InvoiceNo", "PoNumber"):
        out[k] = re.sub(r"\s+", " ", str(f.get(k) or "")).strip()[:60]
        if not out[k]:
            bad.append(("Invoice #" if k == "InvoiceNo" else "PO #") + " is empty.")
    out["BrokerMC"] = brokers.digits(f.get("BrokerMC"))[:8]
    if not out["BrokerMC"]:
        bad.append("Broker MC is empty - find it with 🔎 Find MC or type it.")
    try:
        amt = Decimal(str(f.get("InvoiceAmount") or "").replace(",", "").replace("$", "").strip())
        if amt <= 0:
            raise InvalidOperation
        out["InvoiceAmount"] = float(round(amt, 2))
    except (InvalidOperation, ValueError):
        bad.append("Amount must be a number above 0.")
    dates = {}
    for k, label, need in (("InvoiceDate", "Invoice date", True), ("ShipDate", "Ship date", False), ("DeliveryDate", "Delivery date", False)):
        v = (f.get(k) or "").strip()
        d = checks.parse_date(v) if v else None
        if v and not d:
            bad.append(f"{label}: not a date.")
        elif need and not d:
            bad.append(f"{label} is empty.")
        if d:
            out[k] = d.isoformat()
            dates[k] = d
    if dates.get("ShipDate") and dates.get("DeliveryDate") and dates["DeliveryDate"] < dates["ShipDate"]:
        bad.append("Delivery date can't be before the ship date.")
    for side, word in (("From", "Pickup"), ("To", "Delivery")):
        city = re.sub(r"\s+", " ", str(f.get(side + "City") or "")).strip()[:60]
        st = str(f.get(side + "State") or "").strip().upper()
        zp = str(f.get(side + "Zip") or "").strip()
        out[side + "City"], out[side + "State"], out[side + "Zip"] = city, st, zp
        if not city:
            bad.append(f"{word} city is empty.")
        if not _STATE.match(st):
            bad.append(f"{word} state must be 2 letters (e.g. CO).")
        if not re.fullmatch(r"\d{5}", zp):
            bad.append(f"{word} ZIP must be 5 digits.")
    return out, bad


def broker_state(c, b: dict | None, mc: str, *, load_id: int | None = None, fresh: bool = False) -> dict:
    """OTR's broker check for this MC (saved on the broker; asked again after CHECK_HOURS or when the MC changed)."""
    if not mc:
        return {"status": None, "message": "No broker MC yet."}
    if b and not fresh and b["mc"] == mc and b["otr_status"] and b["otr_checked_at"] and \
            b["otr_checked_at"] > datetime.now(money.TZ) - timedelta(hours=CHECK_HOURS):
        return {"status": b["otr_status"], "message": b["otr_message"] or "", "at": b["otr_checked_at"]}
    if not otr.enabled():
        return {"status": None, "message": "OTR isn't set up yet (Settings → Connections → OTR)."}
    try:
        res = otr.broker_check(mc=mc, load_id=load_id, by=auth.current_id())
    except otr.OtrError as e:
        return {"status": "error", "message": str(e)}
    if b and b["mc"] == mc:
        brokers.set_otr(c, b["id"], res)
    return {**res, "at": datetime.now(money.TZ)}


def box(load_id: int, mode: str = "send") -> dict:
    """Everything the Send to OTR box shows."""
    env = otr.env()
    with db.conn() as c:
        l = c.execute("SELECT id, bill_number, broker_name, driver_id, otr_invoice_id, otr_env, otr_sent_at, factored_at "
                      "FROM loads WHERE id = %s", (load_id,)).fetchone()
        if not l:
            return {}
        f, missing = defaults(c, load_id)
        b = brokers.ensure(c, l["broker_name"]) if l["broker_name"] else None
        files = files_of(c, load_id)
        sent = sent_keys(c, load_id, env)
        inv = l["otr_invoice_id"] if l["otr_env"] == env else None
        for x in files:
            x["sent"] = sent.get(x["key"])
            if x["sent"]:
                x["tick"] = False
        bc = broker_state(c, b, f["BrokerMC"], load_id=load_id) if not inv and otr.enabled() else {"status": None, "message": ""}
        from . import otrwatch
        ok = otrwatch.call_ok(c, load_id) if bc.get("status") == "call" else None   # v5.4.4: we called OTR - OK
    if not any(x["key"] == "rc" for x in files):
        missing.append("No rate con file on this load.")
    if not any(x["key"].startswith("bol:") for x in files):
        missing.append("No BOL file on this load (a BOL marked received without a file can't be sent).")
    _, bad = validate(f)
    return {"load": l, "fields": f, "broker": b, "files": files, "inv": inv, "env": env, "missing": missing, "bad": bad,
            "bc": bc, "call_ok": ok, "call_ok_text": otrwatch.ok_text(ok) if ok else "",
            "enabled": otr.enabled(), "check_files": otr.check_files(), "send_email": otr.send_email(),
            "mode": mode, "unsent": [x for x in files if not x["sent"]]}


# --------------------------------------------------------------------------- sending

def send(load_id: int, form: dict, keys: list[str]) -> tuple[str, str]:
    """-> (message, kind ok | warn | error)."""
    by = auth.current_id()
    env = otr.env()
    if not otr.enabled():
        return "OTR isn't set up yet - add the username, password and subscription key in Settings → Connections → OTR.", "error"
    with db.conn() as c:
        l = c.execute("SELECT * FROM loads WHERE id = %s", (load_id,)).fetchone()
        if not l:
            return "Load not found.", "error"
        bill = l["bill_number"] or f"#{load_id}"
        inv = l["otr_invoice_id"] if l["otr_env"] == env else None
        b = brokers.ensure(c, l["broker_name"]) if l["broker_name"] else None
        if not inv:
            f, bad = validate(form)
            if bad:
                return "Not sent - " + " ".join(bad), "error"
            if b and f["BrokerMC"] != (b["mc"] or ""):
                brokers.set_mc(c, b["id"], f["BrokerMC"])            # remembered for this broker's next loads
                b = brokers.get(c, b["id"])
            bc = broker_state(c, b, f["BrokerMC"], load_id=load_id)
            from . import otrwatch
            if bc.get("status") == "not" or (bc.get("status") == "call" and not otrwatch.call_ok(c, load_id)):
                return (f"Not sent - OTR broker check: {brokers.OTR_WORDS[bc['status']]}. {bc.get('message') or ''}").strip(), "error"
            fields = {k: f[k] for k in ("InvoiceNo", "BrokerMC", "PoNumber", "InvoiceAmount", "InvoiceDate",
                                        "FromZip", "ToZip", "FromCity", "ToCity", "FromState", "ToState")}
            for k in ("ShipDate", "DeliveryDate"):
                if f.get(k):
                    fields[k] = f[k]
            try:
                res = otr.create_invoice(fields, load_id=load_id, by=by)
            except otr.OtrError as e:
                return f"Load {bill}: not sent - {e}", "error"
            inv = res["invoice_id"]
            c.execute("""UPDATE loads SET otr_invoice_id = %s, otr_invoice_no = %s, otr_po = %s, otr_env = %s,
                                otr_sent_at = now() WHERE id = %s""", (inv, f["InvoiceNo"], f["PoNumber"], env, load_id))
        sent = sent_keys(c, load_id, env)
        known = {x["key"]: x for x in files_of(c, load_id)}
        todo = [k for k in dict.fromkeys(keys) if k in known and k not in sent]
        ok, failed = [], []
        for k in todo:
            x = known[k]
            try:
                data, name = file_bytes(c, load_id, k)
                otr.upload(inv, data, f"{bill} {x['label']}{(' ' + x['sub']) if x['sub'] and x['type'] != otr.DOC_RC else ''}.pdf"
                           .replace("/", "-").replace(",", "")[:120], x["type"], load_id=load_id, by=by)
            except Exception as e:  # noqa: BLE001 - one file failing doesn't stop the others
                failed.append(f"{x['label']}: {e}")
                continue
            c.execute("""INSERT INTO otr_docs (load_id, env, file_key, label, doc_type, sent_by) VALUES (%s, %s, %s, %s, %s, %s)
                         ON CONFLICT (load_id, env, file_key) DO NOTHING""", (load_id, env, k, x["label"], x["type"], by))
            ok.append(x["label"])
        sent = sent_keys(c, load_id, env)
        has_rc = "rc" in sent
        has_bol = any(k.startswith("bol:") for k in sent)
        if not failed and has_rc and has_bol:
            c.execute("UPDATE loads SET factored_at = COALESCE(factored_at, now()) WHERE id = %s", (load_id,))
    where = "OTR stage (test)" if env == "stage" else "OTR"
    if failed:
        return (f"Load {bill}: invoice #{inv} is at {where}" + (f", sent: {', '.join(ok)}" if ok else "")
                + f". Not sent: {'; '.join(failed)}. Press Send to OTR again to send only what's missing."), "warn"
    if not ok:
        return f"Load {bill}: invoice #{inv} is at {where} - nothing new to send.", "ok"
    tail = " Marked uploaded." if has_rc and has_bol else (" Still needs " + " and ".join(
        w for w, h in (("the rate con", has_rc), ("a BOL", has_bol)) if not h) + " before it counts as uploaded.")
    return f"Load {bill} sent to {where} (invoice #{inv}): {', '.join(ok)}.{tail}", "ok" if has_rc and has_bol else "warn"


def send_many(ids: list[int]) -> tuple[list[str], list[str]]:
    """Bulk (only when "Check the files before sending" is off): each complete load with what's filled in."""
    done, skipped = [], []
    for lid in ids:
        bx = box(lid)
        if not bx:
            continue
        bill = bx["load"]["bill_number"] or f"#{lid}"
        if bx["missing"] or (bx["bad"] and not bx["inv"]):
            skipped.append(f"{bill}: {' '.join((bx['missing'] + bx['bad'])[:2])}")
            continue
        msg, kind = send(lid, bx["fields"], [x["key"] for x in bx["files"] if x["tick"]])
        (done if kind == "ok" else skipped).append(msg if kind != "ok" else bill)
    return done, skipped


def state(ids: list[int]) -> dict:
    """Per load: OTR invoice # (this env) and how many of its files aren't sent yet - for the Factoring rows."""
    if not ids:
        return {}
    env = otr.env()
    with db.conn() as c:
        rows = c.execute("""SELECT l.id, l.otr_invoice_id, l.otr_env, l.otr_sent_at,
                                   (SELECT count(*) FROM load_docs d WHERE d.load_id = l.id) AS n_docs,
                                   (SELECT count(*) FROM bols b WHERE b.load_id = l.id AND b.status = 'accepted' AND b.source <> 'manual') AS n_bols,
                                   (SELECT count(*) FROM otr_docs o WHERE o.load_id = l.id AND o.env = %s) AS n_sent,
                                   (SELECT count(*) FROM otr_docs o WHERE o.load_id = l.id AND o.env = %s AND o.file_key LIKE 'doc:%%') AS n_docs_sent
                              FROM loads l WHERE l.id = ANY(%s)""", (env, env, ids)).fetchall()
    return {r["id"]: {"inv": r["otr_invoice_id"] if r["otr_env"] == env else None, "at": r["otr_sent_at"],
                      "new_docs": max(0, (r["n_docs"] or 0) - (r["n_docs_sent"] or 0))} for r in rows}
