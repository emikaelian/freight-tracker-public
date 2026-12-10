"""
v5.3.22 (owner, 11/14): documents for our own loads - a load created in the app where we are the broker and the carrier.
The app makes them from the load's data, every time they're opened (always up to date):
  - Rate Confirmation (the company as broker and carrier) - it is the load's rate con (load page, Send to driver, driver app,
    the factoring zip);
  - Bill of Lading - one per drop (shipper = the pickup before it, consignee = that drop), sent with the load to print;
  - Invoice to the customer (remit to: the factoring company when the load is factored, else our address).
Company details, payment terms, remit to, RC terms and the BOL wording come from Settings → Company.
"""
from __future__ import annotations

import io
from decimal import Decimal
from xml.sax.saxutils import escape

from . import apptimes, db

RC_TERMS_DEFAULT = """1. Agreement. This Rate Confirmation is part of the agreement between Broker and Carrier for this load. If it conflicts with any other agreement between them, this Rate Confirmation controls for this load. Carrier accepts these terms by signing it or by picking up the freight.
2. Rate. The rate shown is the full agreed price for this load. Any other charge (detention, layover, extra stop, lumper, TONU, driver assist) is paid only if it is listed above or approved by Broker in writing before it happens.
3. Detention. [2] hours free at each stop, counted from the appointment time (or arrival, if FCFS) to departure, as shown on the signed BOL or facility in/out times. After that, $[50] per hour, up to $[500] per stop. Carrier must notify Broker before detention starts. Detention is not paid if the driver was late for the appointment.
4. Layover. $[250] per day when the driver is held overnight through no fault of Carrier, if approved by Broker.
5. Truck ordered not used (TONU). $[150] if the load is cancelled after the truck was dispatched, with proof of dispatch.
6. Lumper / unloading. Lumper fees are paid back only with the original receipt, sent with the paperwork.
7. Pickup and delivery. Carrier must arrive on time for appointments and notify Broker right away of any delay, breakdown, accident, or problem with the freight. Carrier must follow all hours-of-service and safety rules; no appointment requires breaking them.
8. Equipment and freight. The trailer must be clean, dry, odor-free and in good condition, and must match the equipment listed. Driver must check the seal number and piece count at pickup; any shortage, overage, or damage must be written on the BOL before leaving and reported to Broker. For temperature-controlled loads, the temperature on the BOL controls.
9. No re-brokering. Carrier must haul this load with its own trucks and drivers. Re-brokering, assigning, or co-brokering this load to another carrier is not allowed without Broker's written consent, and voids payment.
10. No direct contact. Carrier will not solicit or contact Broker's customer about this load or for direct business.
11. Cargo liability. Carrier is responsible for the freight from pickup until delivery, as provided by federal law (49 U.S.C. § 14706), and must carry cargo insurance of at least $[100,000] and auto liability of at least $[1,000,000]. Claims must be reported within [24] hours of delivery.
12. Paperwork. Carrier must send the signed BOL / proof of delivery within [24] hours of delivery, and the invoice within [7] days. Payment terms start when Broker receives complete paperwork.
13. Payment. Broker will pay within [30] days of receiving complete paperwork. Quick pay: [2]% fee, if requested. Payment may be made to Carrier's factoring company if Carrier gives written notice of assignment.
14. Governing law. This Rate Confirmation is governed by the laws of the State of [Colorado]."""

BOL_TEXT_DEFAULT = ("Received, subject to the classifications and tariffs in effect on the date of issue, the property described "
                    "above in apparent good order, except as noted.")


class DocError(ValueError):
    pass


# --------------------------------------------------------------------------- the load's data

def company() -> dict:
    from . import money
    return money.company()


def _money(v) -> str:
    return f"{Decimal(v or 0):,.2f}"


def _time_text(s: dict) -> str:
    t, e = s.get("appt_time"), s.get("appt_end")
    if t and e:
        return f"{t:%H:%M}–{e:%H:%M}" + (f" ({s['appt_end_date']:%m/%d})" if s.get("appt_end_date") else "")
    return f"{t:%H:%M}" if t else ""


def _place(s: dict) -> str:
    a = (s.get("address") or "").strip()
    if a:
        return a
    return ", ".join(x for x in ((s.get("city") or "").title(), s.get("state") or "") if x)


def data(load_id: int) -> dict:
    with db.conn() as c:
        ld = c.execute("SELECT * FROM loads_ext WHERE id = %s", (load_id,)).fetchone()
        if not ld:
            raise DocError("Load not found.")
        stops = c.execute("SELECT * FROM stops WHERE load_id = %s ORDER BY seq", (load_id,)).fetchall()
        ch = c.execute("SELECT kind, description, amount FROM load_charges WHERE load_id = %s ORDER BY id", (load_id,)).fetchall()
        d = c.execute("SELECT name, phone FROM drivers WHERE id = %s", (ld["driver_id"],)).fetchone() if ld["driver_id"] else None
    from . import loadstore
    total = Decimal(ld["total_usd"] or ld["rate_usd"] or 0)
    lines = [(loadstore.CHARGE_LABELS.get(x["kind"], "Other") + (f" - {x['description']}" if x["description"] and
              x["description"].strip().lower() != x["kind"] else ""), Decimal(x["amount"])) for x in ch]
    if not lines or abs(sum((a for _, a in lines), Decimal(0)) - total) > Decimal("0.5"):
        lines = [("Linehaul", total)]
    n_pu = n_dr = 0
    out = []
    for s in stops:
        s = dict(s)
        if s["kind"] == "pickup":
            n_pu += 1
            s["label"] = f"P{n_pu}"
        else:
            n_dr += 1
            s["label"] = f"D{n_dr}"
        s["place"] = _place(s)
        s["time_text"] = _time_text(s)
        s["kind_text"] = apptimes.KIND_LABEL.get(s.get("appt_kind") or "", "")
        out.append(s)
    return {"load": dict(ld), "stops": out, "lines": lines, "total": total, "co": company(),
            "driver": (d["name"] if d else ld.get("driver")) or "", "driver_phone": (d["phone"] if d else "") or "",
            "bill": ld["bill_number"] or f"#{load_id}"}


def drops(load_id: int) -> list[dict]:
    with db.conn() as c:
        rows = c.execute("SELECT id, seq, location_name, city, state FROM stops WHERE load_id = %s AND kind = 'drop' ORDER BY seq",
                         (load_id,)).fetchall()
    return [dict(r, label=f"D{i}") for i, r in enumerate(rows, start=1)]


def is_own(load_id: int) -> bool:
    with db.conn() as c:
        r = c.execute("SELECT own_load FROM loads WHERE id = %s", (load_id,)).fetchone()
    return bool(r and r["own_load"])


# --------------------------------------------------------------------------- PDF parts (reportlab)

def _kit():
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_RIGHT
    from reportlab.lib.styles import ParagraphStyle
    ink, grey, line, soft = colors.HexColor("#111827"), colors.HexColor("#4b5563"), colors.HexColor("#9ca3af"), colors.HexColor("#f3f4f6")

    def st(name, **k):
        return ParagraphStyle(name, fontName=k.pop("font", "Helvetica"), fontSize=k.pop("size", 9), leading=k.pop("lead", 11.5),
                              textColor=k.pop("color", ink), **k)
    return {"ink": ink, "grey": grey, "line": line, "soft": soft, "P": st("p"), "SM": st("sm", size=7.5, lead=9.5, color=grey),
            "LB": st("lb", font="Helvetica-Bold", size=7, lead=9, color=grey), "R": st("r", alignment=TA_RIGHT),
            "LBR": st("lbr", font="Helvetica-Bold", size=7, lead=9, color=grey, alignment=TA_RIGHT),
            "HR": st("hr", alignment=TA_RIGHT, lead=12), "TERMS": st("terms", size=6.6, lead=8.2, color=grey)}


def _e(v) -> str:
    return escape(str(v or "")).replace("\n", "<br/>")


def _doc(title: str):
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.units import inch
    from reportlab.platypus import SimpleDocTemplate
    buf = io.BytesIO()
    d = SimpleDocTemplate(buf, pagesize=letter, leftMargin=0.5 * inch, rightMargin=0.5 * inch, topMargin=0.5 * inch,
                          bottomMargin=0.5 * inch, title=title)
    return buf, d


def _grid(rows, widths, k, head=True, pad=4):
    from reportlab.platypus import Table, TableStyle
    t = Table(rows, colWidths=widths)
    s = [("VALIGN", (0, 0), (-1, -1), "TOP"), ("BOX", (0, 0), (-1, -1), 0.6, k["line"]), ("INNERGRID", (0, 0), (-1, -1), 0.3, k["line"]),
         ("TOPPADDING", (0, 0), (-1, -1), pad), ("BOTTOMPADDING", (0, 0), (-1, -1), pad), ("LEFTPADDING", (0, 0), (-1, -1), 5)]
    if head:
        s.append(("BACKGROUND", (0, 0), (-1, 0), k["soft"]))
    t.setStyle(TableStyle(s))
    return t


def _box(title, lines, w, k):
    from reportlab.platypus import Paragraph
    return _grid([[Paragraph(_e(title), k["LB"])], [Paragraph("<br/>".join(x for x in lines if x), k["P"])]], [w], k)


def _row(cells, W, k):
    from reportlab.platypus import Table
    n = len(cells)
    return Table([cells], colWidths=[W / n] * n, style=[("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 4),
                                                        ("VALIGN", (0, 0), (-1, -1), "TOP")])


def _co_lines(co: dict) -> list[str]:
    ids = " · ".join(x for x in (co.get("mc"), co.get("dot")) if x)
    return [f"<b>{_e(co.get('name') or '[Company name - Settings → Company]')}</b>", _e(co.get("address")),
            " · ".join(_e(x) for x in (co.get("phone"), co.get("email")) if x), _e(ids)]


def _header(title: str, right: str, co: dict, k):
    from reportlab.lib.units import inch
    from reportlab.platypus import Paragraph, Table, TableStyle
    left = Paragraph("<br/>".join(x for x in _co_lines(co) if x), k["P"])
    r = Paragraph(f"<font size=17><b>{_e(title)}</b></font><br/><br/>{right}", k["HR"])
    t = Table([[left, r]], colWidths=[3.6 * inch, 3.9 * inch])
    t.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LINEBELOW", (0, 0), (-1, 0), 1.2, k["ink"]),
                           ("BOTTOMPADDING", (0, 0), (-1, -1), 8)]))
    return t


def _sign(cells, W, k):
    from reportlab.platypus import Paragraph
    rows = [[Paragraph(_e(c), k["LB"]) for c in cells],
            [Paragraph("<br/><br/>Signature ______________________<br/>Name ____________  Date ________", k["P"]) for _ in cells]]
    return _grid(rows, [W / len(cells)] * len(cells), k, head=False, pad=5)


def _cust_lines(ld: dict) -> list[str]:
    return [f"<b>{_e(ld.get('cust_name'))}</b>" if ld.get("cust_name") else "", _e(ld.get("cust_addr")), _e(ld.get("cust_phone"))]


def _today_txt() -> str:
    from . import money
    return f"{money.today():%m/%d/%Y}"


# --------------------------------------------------------------------------- the documents

def ratecon(load_id: int) -> tuple[bytes, str]:
    from reportlab.lib.units import inch
    from reportlab.platypus import KeepTogether, Paragraph, Spacer, Table
    D = data(load_id)
    ld, co, k = D["load"], D["co"], _kit()
    W = 7.5 * inch
    buf, doc = _doc(f"Rate Confirmation {D['bill']}")
    trl = ld.get("trailer_number") or ld.get("preloaded_trailer_number") or ""
    st = [_header("RATE CONFIRMATION", f"Load # <b>{_e(D['bill'])}</b><br/>Date {_today_txt()}", co, k), Spacer(1, 8)]
    st.append(_row([_box("BROKER", [f"<b>{_e(co.get('name'))}</b>", _e(co.get("mc")), _e(co.get("phone"))], W / 3 - 4, k),
                    _box("CARRIER", [f"<b>{_e(co.get('name'))}</b>", _e(" · ".join(x for x in (co.get("mc"), co.get("dot")) if x)),
                                     _e(co.get("phone"))], W / 3 - 4, k),
                    _box("DRIVER / EQUIPMENT", [f"<b>{_e(D['driver'])}</b>" + (f" · {_e(D['driver_phone'])}" if D["driver_phone"] else ""),
                                                " · ".join(x for x in ((f"Truck {_e(ld.get('truck_number'))}" if ld.get("truck_number") else ""),
                                                                       (f"Trailer {_e(trl)}" if trl else "")) if x),
                                                _e(ld.get("equipment"))], W / 3 - 4, k)], W, k))
    st += [Spacer(1, 6), _box("CUSTOMER (BILL TO)", [" · ".join(x for x in _cust_lines(ld) if x) or "—"], W, k), Spacer(1, 8)]
    rows = [[Paragraph(h, k["LB"]) for h in ("#", "STOP", "FACILITY / ADDRESS", "DATE", "TIME", "TYPE", "REF / PO")]]
    for s in D["stops"]:
        rows.append([Paragraph(f"<b>{s['label']}</b>", k["P"]), Paragraph("Pickup" if s["kind"] == "pickup" else "Delivery", k["P"]),
                     Paragraph(f"<b>{_e(s.get('location_name'))}</b><br/>{_e(s['place'])}" + (f"<br/>{_e(s['phone'])}" if s.get("phone") else ""), k["P"]),
                     Paragraph(f"{s['stop_date']:%a %m/%d}" if s.get("stop_date") else "", k["P"]), Paragraph(s["time_text"], k["P"]),
                     Paragraph(s["kind_text"], k["P"]), Paragraph(_e(s.get("po_ref")), k["P"])])
    st += [_grid(rows, [0.35 * inch, 0.7 * inch, 2.65 * inch, 0.85 * inch, 0.9 * inch, 0.95 * inch, 1.1 * inch], k), Spacer(1, 8)]
    wt = f"{Decimal(ld['weight_lbs']):,.0f} lbs" if ld.get("weight_lbs") else ""
    det = [[Paragraph(h, k["LB"]) for h in ("COMMODITY", "WEIGHT", "PIECES", "EQUIPMENT", "TEMP")],
           [Paragraph(_e(v) or "—", k["P"]) for v in (ld.get("commodity"), wt, ld.get("pieces"), ld.get("equipment"), ld.get("temp_req"))]]
    st += [_grid(det, [2.5 * inch, 1.2 * inch, 1.2 * inch, 1.6 * inch, 1.0 * inch], k), Spacer(1, 8)]
    money = [[Paragraph("CHARGES", k["LB"]), Paragraph("USD", k["LBR"])]]
    money += [[Paragraph(_e(a), k["P"]), Paragraph(_money(b), k["R"])] for a, b in D["lines"]]
    money += [[Paragraph("<b>TOTAL</b>", k["P"]), Paragraph(f"<b>${_money(D['total'])}</b>", k["R"])]]
    notes = _box("NOTES / SPECIAL INSTRUCTIONS", [_e(ld.get("doc_note")) or "—"], 4.4 * inch, k)
    st.append(Table([[notes, _grid(money, [1.9 * inch, 1.1 * inch], k)]], colWidths=[4.5 * inch, 3.0 * inch],
                    style=[("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0)]))
    terms = (co.get("rc_terms") or RC_TERMS_DEFAULT).strip()
    st += [Spacer(1, 8), Paragraph("TERMS", k["LB"])]
    st += [Paragraph(_e(p), k["TERMS"]) for p in terms.split("\n") if p.strip()]
    st += [Spacer(1, 10), KeepTogether(_sign(["BROKER - " + (co.get("name") or ""), "CARRIER - " + (co.get("name") or "")], W, k))]
    doc.build(st)
    return buf.getvalue(), f"{_file(D['bill'])} rate con.pdf"


def bol(load_id: int, stop_id: int) -> tuple[bytes, str]:
    from reportlab.lib.units import inch
    from reportlab.platypus import KeepTogether, Paragraph, Spacer
    D = data(load_id)
    ld, co, k = D["load"], D["co"], _kit()
    dr = next((s for s in D["stops"] if s["id"] == stop_id and s["kind"] == "drop"), None)
    if not dr:
        raise DocError("That stop isn't a drop of this load.")
    pus = [s for s in D["stops"] if s["kind"] == "pickup" and s["seq"] < dr["seq"]] or [s for s in D["stops"] if s["kind"] == "pickup"]
    pu = pus[-1] if pus else {}
    W = 7.5 * inch
    no = f"{D['bill']}-{dr['label']}"
    buf, doc = _doc(f"Bill of Lading {no}")
    trl = ld.get("trailer_number") or ld.get("preloaded_trailer_number") or ""
    st = [_header("BILL OF LADING", f"BOL # <b>{_e(no)}</b><br/>Load # {_e(D['bill'])} · Date {_today_txt()}<br/>Straight bill of lading - not negotiable",
                  co, k), Spacer(1, 8)]

    def when(s, what):
        return (f"{what} {s['stop_date']:%a %m/%d} {s.get('time_text') or ''}".strip()) if s.get("stop_date") else ""
    st.append(_row([_box("SHIP FROM (SHIPPER)", [f"<b>{_e(pu.get('location_name'))}</b>", _e(pu.get("place")), _e(pu.get("phone")),
                                                 when(pu, "Pickup") if pu else ""], W / 2 - 4, k),
                    _box("SHIP TO (CONSIGNEE)", [f"<b>{_e(dr.get('location_name'))}</b>", _e(dr["place"]), _e(dr.get("phone")),
                                                 when(dr, "Delivery")], W / 2 - 4, k)], W, k))
    st.append(Spacer(1, 6))
    st.append(_row([_box("CARRIER", [f"<b>{_e(co.get('name'))}</b>", _e(" · ".join(x for x in (co.get("mc"), co.get("dot")) if x)),
                                     " · ".join(x for x in ((f"Driver {_e(D['driver'])}" if D["driver"] else ""),
                                                            (f"Truck {_e(ld.get('truck_number'))}" if ld.get("truck_number") else ""),
                                                            (f"Trailer {_e(trl)}" if trl else "")) if x)], W / 2 - 4, k),
                    _box("THIRD PARTY FREIGHT CHARGES BILL TO", _cust_lines(ld) if ld.get("cust_name") else ["—"], W / 2 - 4, k)], W, k))
    po = " / ".join(x for x in (pu.get("po_ref"), dr.get("po_ref")) if x)
    if pu.get("po_ref") and pu.get("po_ref") == dr.get("po_ref"):
        po = pu["po_ref"]
    st += [Spacer(1, 6), _grid([[Paragraph(h, k["LB"]) for h in ("PO / ORDER #", "SEAL #", "FREIGHT CHARGES")],
                                [Paragraph(_e(po or ld.get("customer_ref")) or "", k["P"]), Paragraph("________________", k["P"]),
                                 Paragraph("[  ] Prepaid   [  ] Collect   [X] 3rd party", k["P"])]],
                               [2.5 * inch, 2.5 * inch, 2.5 * inch], k), Spacer(1, 8)]
    wt = f"{Decimal(ld['weight_lbs']):,.0f} lbs" if ld.get("weight_lbs") else ""
    rows = [[Paragraph(h, k["LB"]) for h in ("HANDLING UNIT QTY / TYPE", "PACKAGE QTY / TYPE", "WEIGHT", "HM", "COMMODITY DESCRIPTION", "NMFC", "CLASS")],
            [Paragraph(_e(ld.get("pieces")), k["P"]), Paragraph("________", k["P"]), Paragraph(wt, k["P"]), Paragraph("", k["P"]),
             Paragraph(_e(ld.get("commodity")) + (f"<br/>Temp: {_e(ld['temp_req'])}" if ld.get("temp_req") else ""), k["P"]),
             Paragraph("", k["P"]), Paragraph("", k["P"])],
            [Paragraph("", k["P"])] * 7]
    st += [_grid(rows, [1.2 * inch, 1.1 * inch, 0.95 * inch, 0.4 * inch, 2.35 * inch, 0.75 * inch, 0.75 * inch], k, pad=6), Spacer(1, 6)]
    st += [_box("SPECIAL INSTRUCTIONS", [_e(ld.get("doc_note")) or "—"], W, k), Spacer(1, 6)]
    st += [Paragraph(_e((co.get("bol_text") or BOL_TEXT_DEFAULT).strip()), k["SM"]), Spacer(1, 8)]
    st.append(_grid([[Paragraph("TRAILER LOADED", k["LB"]), Paragraph("FREIGHT COUNTED", k["LB"])],
                     [Paragraph("[  ] By shipper<br/>[  ] By driver", k["P"]),
                      Paragraph("[  ] By shipper<br/>[  ] By driver / pallets<br/>[  ] By driver / pieces", k["P"])]],
                    [W / 2, W / 2], k, head=False))
    st += [Spacer(1, 8), KeepTogether(_sign(["SHIPPER", "CARRIER (DRIVER) - pickup", "CONSIGNEE - received in good order"], W, k)), Spacer(1, 4)]
    st.append(_grid([[Paragraph("CONSIGNEE: TIME IN ______  TIME OUT ______  [  ] Shortage  [  ] Damage  [  ] Refused - notes: ______________________________",
                                k["P"])]], [W], k, head=False))
    doc.build(st)
    return buf.getvalue(), f"{_file(no)} BOL.pdf"


def invoice(load_id: int) -> tuple[bytes, str]:
    from reportlab.lib.units import inch
    from reportlab.platypus import Paragraph, Spacer
    D = data(load_id)
    ld, co, k = D["load"], D["co"], _kit()
    W = 7.5 * inch
    buf, doc = _doc(f"Invoice {D['bill']}")
    factored = bool(ld.get("factored_at")) and bool((co.get("factor_remit") or "").strip())
    remit = (co.get("factor_remit") if factored else (co.get("remit") or "\n".join(x for x in (co.get("name"), co.get("address")) if x))) or ""
    terms = co.get("terms") or ""
    st = [_header("INVOICE", f"Invoice # <b>{_e(D['bill'])}</b><br/>Date {_today_txt()}" + (f"<br/>Terms {_e(terms)}" if terms else ""), co, k),
          Spacer(1, 8)]
    st.append(_row([_box("BILL TO", _cust_lines(ld) if ld.get("cust_name") else ["[Customer - fill it in on the load]"], W / 2 - 4, k),
                    _box("REMIT TO", [_e(remit)], W / 2 - 4, k)], W, k))
    st.append(Spacer(1, 8))
    pus = [s for s in D["stops"] if s["kind"] == "pickup"]
    drs = [s for s in D["stops"] if s["kind"] == "drop"]

    def stop_txt(s):
        city = ", ".join(x for x in ((s.get("city") or "").title(), s.get("state") or "") if x) or s["place"]
        return (f"{s['stop_date']:%a %m/%d}<br/>" if s.get("stop_date") else "") + _e(city)
    po = next((s["po_ref"] for s in D["stops"] if s.get("po_ref")), None) or ld.get("customer_ref") or ""
    rows = [[Paragraph(h, k["LB"]) for h in ("LOAD #", "PO / REF", "PICKUP", "DELIVERY", "EQUIPMENT")],
            [Paragraph(_e(D["bill"]), k["P"]), Paragraph(_e(po), k["P"]), Paragraph(stop_txt(pus[0]) if pus else "", k["P"]),
             Paragraph(stop_txt(drs[-1]) if drs else "", k["P"]), Paragraph(_e(ld.get("equipment")), k["P"])]]
    st += [_grid(rows, [1.2 * inch, 1.2 * inch, 2.0 * inch, 2.0 * inch, 1.1 * inch], k), Spacer(1, 8)]
    wt = f"{Decimal(ld['weight_lbs']):,.0f} lbs" if ld.get("weight_lbs") else ""
    what = ", ".join(x for x in (ld.get("commodity"), wt) if x)
    money = [[Paragraph("DESCRIPTION", k["LB"]), Paragraph("AMOUNT (USD)", k["LBR"])]]
    money += [[Paragraph(_e(a + (f" - {what}" if a == "Linehaul" and what else "")), k["P"]), Paragraph(_money(b), k["R"])] for a, b in D["lines"]]
    money += [[Paragraph("<b>TOTAL DUE</b>", k["P"]), Paragraph(f"<b>${_money(D['total'])}</b>", k["R"])]]
    st += [_grid(money, [5.9 * inch, 1.6 * inch], k, pad=6), Spacer(1, 10)]
    st.append(Paragraph("Attached: rate confirmation, signed BOL(s)." + (" Questions about this invoice: " +
                        " · ".join(_e(x) for x in (co.get("phone"), co.get("email")) if x) if (co.get("phone") or co.get("email")) else ""), k["SM"]))
    if factored and co.get("factor_notice"):
        st += [Spacer(1, 6), Paragraph(_e(co["factor_notice"]), k["P"])]
    doc.build(st)
    return buf.getvalue(), f"{_file(D['bill'])} invoice.pdf"


def _file(s: str) -> str:
    return "".join(ch if ch.isalnum() or ch in " -_#." else "-" for ch in s).strip() or "load"
