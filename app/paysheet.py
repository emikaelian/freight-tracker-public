"""
v4.6.13 The printed weekly settlement - PDF and Excel laid out like the driver's sheet:
company at the top, NAME / CODE, Date (Monday) · Date (the day the settlement was made) · Pay Date (Wednesday),
Revenues (at least 8 lines), Fuel Adjustments (at least 8), every deduction of the list, boxed totals, Escrow with YTD.
The settlement page in the app is for looking and adjusting; this is what goes to the driver.
"""
import io
from datetime import date, datetime
from decimal import Decimal

MIN_ROWS = 8


def _m(v) -> str:
    v = Decimal(v or 0)
    return ("-" if v < 0 else "") + f"${abs(v):,.2f}"


def _pct(v) -> str:
    return f"{Decimal(v or 0):.1f}%"


def _d(v, fmt="%m/%d/%y") -> str:
    return v.strftime(fmt) if isinstance(v, date) else ""


def _addr(a: str | None) -> tuple[str, str]:
    """Street on the Address line, city / state / zip on the line under it."""
    a = (a or "").strip()
    if "\n" in a:
        x, _, y = a.partition("\n")
        return x.strip(), " ".join(y.split())
    if "," in a:
        x, _, y = a.partition(",")
        return x.strip(), y.strip()
    return a, ""


def layout(sh: dict) -> dict:
    """Everything the PDF and the Excel print, in the sheet's order."""
    from . import money
    w, t, d = sh["week"], sh["t"], sh["driver"]
    trl = bool(t["trailer"]) or any(Decimal(r.get("tpct") or 0) for r in sh["rev"])
    rev = [{"load": r["bill"], "broker": r.get("broker") or r.get("note") or "", "pu": r.get("pickup"), "del": r.get("delivery"),
            "amount": r["amount"], "pct": r["pct"], "fee": r["fee"], "tpct": r["tpct"], "tfee": r["tfee"], "driver": r["driver"]}
           for r in sh["rev"]]
    fuel = [{"day": x.get("day"), "fuel": Decimal(x.get("amount") or 0), "def": Decimal(x.get("def_amt") or 0),
             "ca": Decimal(x.get("cash_adv") or 0), "dh": Decimal(x.get("dead_head") or 0), "fe": Decimal(x.get("fee") or 0)}
            for x in sh["fuel"]]
    by: dict = {}
    for x in sh["ded"]:
        by.setdefault(x.get("label") or "Miscellaneous", []).append(x)
    ded = []
    for name in money.DEDUCTIONS + [k for k in by if k not in money.DEDUCTIONS]:
        for x in by.get(name) or [None]:
            ded.append({"name": name, "day": x.get("day") if x else None, "amount": Decimal(x["amount"]) if x else None,
                        "reason": (x.get("reason") or "") if x else ""})
    a1, a2 = _addr(d.get("address"))
    return {"company": sh.get("company") or {}, "name": sh.get("name_line") or d["name"].upper(),
            "email": (d.get("email") or "").split(",")[0].strip(), "addr1": a1, "addr2": a2, "unit": sh.get("unit") or "",
            "dates": (w["start"], sh.get("made_on") or w["start"], w["paid_on"]),
            "trl": trl, "rev": rev, "fuel": fuel, "ded": ded, "t": t,
            # v4.8.1: Escrow row = what this check puts in (weekly + extra), YTD = taken this year; paid out / sent = rows under it
            "esc_in": Decimal(t.get("escrow_week", t.get("escrow", 0))) + Decimal(t.get("escrow_in", 0)),
            "esc_out": Decimal(t.get("escrow_out", 0)),
            "esc_sent": [(m["day"], m.get("how") or "", Decimal(m["amount"])) for m in (sh.get("esc_sent") or [])],
            # v5.2.7: YTD under Escrow = his total saved as of this check (saved before the app included), not just this year
            "ytd_escrow": Decimal(sh["esc_total"]) if sh.get("esc_total") is not None else
                          Decimal(sh["ytd"].get("escrow", 0)) + (Decimal(t.get("escrow", 0)) if sh.get("live") else Decimal(0)),
            "paid": bool(sh.get("s") and sh["s"].get("paid_at"))}


def file_name(sh: dict, ext: str) -> str:
    name = sh["driver"]["name"].replace("/", "-")
    return f"{name} settlement {sh['week']['start']:%m.%d.%y}-{sh['week']['end']:%m.%d.%y}.{ext}"


# --------------------------------------------------------------------------- PDF

def pdf(sh: dict) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER, TA_RIGHT
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import inch
    from reportlab.platypus import KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    from xml.sax.saxutils import escape as x

    L = layout(sh)
    t = L["t"]
    BLUE, RED, GREY, YEL = colors.HexColor("#1d4ed8"), colors.HexColor("#c00000"), colors.HexColor("#d9d9d9"), colors.HexColor("#ffff00")
    base = ParagraphStyle("b", fontName="Helvetica", fontSize=8.5, leading=10.5)
    small = ParagraphStyle("s", parent=base, fontSize=8.5)
    right = ParagraphStyle("r", parent=base, alignment=TA_RIGHT)
    title = ParagraphStyle("t", parent=base, fontName="Helvetica-Bold", fontSize=13, alignment=TA_CENTER, leading=16)
    head = ParagraphStyle("h", parent=base, fontName="Helvetica-Bold", fontSize=11.5, textColor=RED, spaceBefore=7, spaceAfter=2)
    W = letter[0] - 0.9 * inch
    out = []
    co = L["company"]
    left = "<br/>".join([f"<b><font size=10>{x(co.get('name') or '')}</font></b>"] + [x(s_) for s_ in (co.get("address") or "").splitlines() if s_.strip()])
    rgt = "<br/>".join(s_ for s_ in (f"PH {x(co['phone'])}" if co.get("phone") else "", x(co.get("email") or "")) if s_)
    ttl = "Weekly Settlement" + ('<br/><font color="#c00000" size="10">CORRECTED</font>' if sh.get("corrected") else "")
    hdr = Table([[Paragraph(left, small), Paragraph(ttl, title), Paragraph(rgt, ParagraphStyle("rr", parent=small, alignment=TA_RIGHT))]],
                colWidths=[W * 0.38, W * 0.24, W * 0.38])
    hdr.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0)]))
    out += [hdr, Spacer(1, 6)]

    def lab(s_):
        return Paragraph(f"<b><u>{x(s_)}</u></b>", base)

    def blue(s_, size=8.5, bold=False, align=None):
        st = ParagraphStyle("bl", parent=base, textColor=BLUE, fontSize=size, leading=size + 2.5,
                            fontName="Helvetica-Bold" if bold else "Helvetica", alignment=align if align is not None else 0)
        return Paragraph(x(s_ or ""), st)
    d1, d2, d3 = L["dates"]
    info = Table([
        [lab("Name:"), blue(L["name"], 13, True), lab("Date"), lab("Date"), lab("Pay Date")],
        [lab("Email:"), blue(L["email"], 10), blue(_d(d1, "%m/%d/%Y"), align=TA_CENTER), blue(_d(d2, "%m/%d/%Y"), align=TA_CENTER),
         blue(_d(d3, "%m/%d/%Y"), align=TA_CENTER)],
        [lab("Address:"), blue(L["addr1"]), "", "", ""],
        [lab(f"Unit # {L['unit']}"), blue(L["addr2"]), "", "", ""],
    ], colWidths=[W * 0.13, W * 0.45, W * 0.14, W * 0.14, W * 0.14])
    info.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "BOTTOM"), ("ALIGN", (2, 0), (-1, 0), "CENTER"),
                              ("BACKGROUND", (4, 0), (4, 0), YEL), ("TOPPADDING", (0, 0), (-1, -1), 1), ("BOTTOMPADDING", (0, 0), (-1, -1), 1)]))
    out.append(info)

    def grid(rows, widths, money_cols=(), tot_row=True, tot_cols=(), blue_cols=()):
        tb = Table(rows, colWidths=[W * f for f in widths], repeatRows=1)
        st = [("FONT", (0, 0), (-1, -1), "Helvetica", 8.3), ("FONT", (0, 0), (-1, 0), "Helvetica-Bold", 8.3),
              ("LINEBELOW", (0, 0), (-1, 0), 1.1, colors.black), ("ALIGN", (0, 0), (-1, 0), "CENTER"),
              ("ALIGN", (0, 1), (-1, -1), "CENTER"), ("TOPPADDING", (0, 0), (-1, -1), 0.6), ("BOTTOMPADDING", (0, 0), (-1, -1), 0.9)]
        for cidx in money_cols:
            st.append(("ALIGN", (cidx, 1), (cidx, -1), "RIGHT"))
        for cidx in blue_cols:
            st.append(("TEXTCOLOR", (cidx, 1), (cidx, -2 if tot_row else -1), BLUE))
        if tot_row:
            st.append(("FONT", (0, -1), (-1, -1), "Helvetica-Bold", 8.3))
            st.append(("ALIGN", (0, -1), (0, -1), "LEFT"))
            for cidx in tot_cols:
                st.append(("LINEABOVE", (cidx, -1), (cidx, -1), 1.1, colors.black))
        tb.setStyle(TableStyle(st))
        return tb

    # Revenues
    out.append(Paragraph("<u>Revenues</u>", head))
    trl = L["trl"]
    hdr_r = ["Load#", "Broker", "Pick-up", "Drop-off", "Amount", "%", "Dispatch"] + (["Trailer %", "Trailer"] if trl else []) + ["Driver pay"]
    rows = [hdr_r]
    for r in L["rev"]:
        rows.append([r["load"], r["broker"][:22], _d(r["pu"]), _d(r["del"]), _m(r["amount"]), _pct(r["pct"]), _m(r["fee"])]
                    + ([_pct(r["tpct"]) if r["tpct"] else "", _m(r["tfee"])] if trl else []) + [_m(r["driver"])])
    for _ in range(MIN_ROWS - len(L["rev"])):
        rows.append(["", "", "", "", "", "", _m(0)] + (["", _m(0)] if trl else []) + [_m(0)])
    rows.append(["Total Revenues", "", "", "", _m(t["gross"]), "", _m(t["dispatch"])] + (["", _m(t["trailer"])] if trl else []) + [_m(t["driver_rev"])])
    wr = [0.11, 0.13, 0.08, 0.08, 0.11, 0.06, 0.1, 0.07, 0.1, 0.16] if trl else [0.12, 0.17, 0.09, 0.09, 0.12, 0.08, 0.13, 0.20]
    n = len(hdr_r)
    out.append(grid(rows, wr, money_cols=(4, 6, n - 1) + ((8,) if trl else ()), tot_cols=(4, 6, n - 1) + ((8,) if trl else ()),
                    blue_cols=(0, 1, 2, 3, 4, 5) + ((7,) if trl else ())))

    # Fuel
    out.append(Paragraph("<u>Fuel Adjustments</u>", head))
    # v4.8.1: one line per purchase; the report's fees in the Fee column, inside the last column (they come off the check there)
    rows = [["", "Date", "Fuel Amt", "DEF", "Cash Advance", "Dead Head", "Fee", "Fuel Amt + DEF + Fee"]]
    for f in L["fuel"]:
        rows.append(["", _d(f["day"]), _m(f["fuel"]) if f["fuel"] else "", _m(f["def"]) if f["def"] else "",
                     _m(f["ca"]) if f["ca"] else "", _m(f["dh"]) if f["dh"] else "", _m(f["fe"]) if f["fe"] else "",
                     _m(f["fuel"] + f["def"] + f["fe"])])
    for _ in range(MIN_ROWS - len(L["fuel"])):
        rows.append(["", "", "", "", "", "", "", _m(0)])
    rows.append(["Total Fuel", "", _m(t["fuel"]), _m(t["def"]), _m(t["cash_adv"]), _m(t["dead_head"]), _m(t.get("fees", 0)), _m(t["fuel_def"])])
    fg = grid(rows, [0.13, 0.11, 0.12, 0.1, 0.13, 0.12, 0.09, 0.2], money_cols=(7,), tot_cols=(2, 3, 4, 5, 6, 7), blue_cols=(1, 2, 3, 4, 5, 6))
    fg.setStyle(TableStyle([("LINEBELOW", (0, 0), (0, 0), 0, colors.white)]))
    out.append(fg)

    # Deductions
    out.append(Paragraph("<u>Other Adjustments/Deductions</u>", head))
    rows = [["Deduction", "Date", "Amount", "Reason", "", "Totals"]]
    for r in L["ded"]:
        rows.append([r["name"], _d(r["day"], "%m/%d/%Y"), _m(r["amount"]) if r["amount"] is not None else "", (r["reason"] or "")[:40], "",
                     _m(r["amount"] or 0)])
    rows.append(["Total Deductions", "", "", "", "", _m(t["deductions"])])
    dg = grid(rows, [0.17, 0.12, 0.12, 0.3, 0.14, 0.15], money_cols=(5,), tot_cols=(5,), blue_cols=(1, 2, 3))
    dg.setStyle(TableStyle([("ALIGN", (0, 1), (0, -1), "LEFT"), ("ALIGN", (3, 1), (3, -1), "LEFT"), ("LINEBELOW", (4, 0), (4, 0), 0, colors.white)]))
    out.append(dg)

    # Totals
    out.append(Spacer(1, 6))
    rows = [["Total After All Deductions", _m(t["after_deductions"])], ["", ""],
            ["Dead Head Adjustment", _m(t["dead_head"])], ["Cash Advance Adjustment", _m(-t["cash_adv"])],
            ["Total Net Pay Before Escrow", _m(t["before_escrow"])]]
    tt = Table(rows, colWidths=[W * 0.82, W * 0.18])
    tt.setStyle(TableStyle([("FONT", (0, 0), (-1, -1), "Helvetica-Bold", 9), ("ALIGN", (1, 0), (1, -1), "RIGHT"),
                            ("BOX", (1, 0), (1, 0), 1.1, colors.black), ("BOX", (1, 4), (1, 4), 1.1, colors.black),
                            ("TOPPADDING", (0, 0), (-1, -1), 1), ("BOTTOMPADDING", (0, 0), (-1, -1), 1.5)]))
    out.append(tt)
    out.append(Spacer(1, 3))
    erows = [["", "Amount", "YTD", "", ""], ["Escrow", _m(L["esc_in"]), _m(L["ytd_escrow"]), "", _m(-L["esc_in"])]]
    if L["esc_out"]:
        erows.append(["Escrow paid out on this check", _m(L["esc_out"]), "", "", _m(L["esc_out"])])
    for day, how, amt in L["esc_sent"]:
        erows.append([f"Escrow sent {_d(day, '%m/%d')}" + (f" ({how})" if how else ""), _m(amt), "", "", "already paid"])
    esc = Table(erows, colWidths=[W * 0.4, W * 0.14, W * 0.14, W * 0.14, W * 0.18])
    est = [("FONT", (0, 0), (-1, -1), "Helvetica-Bold", 9), ("ALIGN", (0, 0), (-1, -1), "CENTER"),
           ("ALIGN", (0, 1), (0, -1), "RIGHT"), ("ALIGN", (4, 1), (4, -1), "RIGHT"),
           ("BACKGROUND", (1, 1), (2, 1), GREY), ("BACKGROUND", (4, 1), (4, 1), GREY),
           ("BOX", (4, 1), (4, 1), 1.1, colors.black)]
    if L["esc_out"]:
        est.append(("BOX", (4, 2), (4, 2), 1.1, colors.black))
    for i in range(len(erows) - len(L["esc_sent"]), len(erows)):
        est.append(("FONT", (4, i), (4, i), "Helvetica", 8.5))
    esc.setStyle(TableStyle(est))
    out.append(esc)
    out.append(Spacer(1, 5))
    ck = Table([["Total Check Paid", _m(t["check"])]], colWidths=[W * 0.82, W * 0.18])
    ck.setStyle(TableStyle([("FONT", (0, 0), (-1, -1), "Helvetica-Bold", 10.5), ("ALIGN", (1, 0), (1, 0), "RIGHT"),
                            ("BOX", (1, 0), (1, 0), 1.4, colors.black)]))
    out.append(ck)
    k = next(i for i, f in enumerate(out) if f is tt) - 1          # the totals never split across pages
    out[k:] = [KeepTogether(out[k:])]

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=letter, leftMargin=0.45 * inch, rightMargin=0.45 * inch, topMargin=0.4 * inch,
                            bottomMargin=0.35 * inch, title=f"Weekly Settlement {L['name']}", author=co.get("name") or "")
    doc.build(out)
    return buf.getvalue()


# --------------------------------------------------------------------------- Excel

def excel(sh: dict) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    L = layout(sh)
    t = L["t"]
    wb = Workbook()
    ws = wb.active
    ws.title = f"{sh['week']['start']:%m-%d}"
    blue = Font(color="1D4ED8")
    bold = Font(bold=True)
    red = Font(bold=True, color="C00000", size=12, underline="single")
    line = Side(style="medium", color="000000")
    under, over = Border(bottom=line), Border(top=line)
    box = Border(top=line, bottom=line, left=line, right=line)
    MON, DT = '"$"#,##0.00', "mm/dd/yy"
    cols = "ABCDEFGHIJK"
    for col, wd in zip(cols, (13, 18, 10, 10, 12, 8, 12, 9, 11, 4, 14)):
        ws.column_dimensions[col].width = wd
    if not L["trl"]:
        ws.column_dimensions["H"].hidden = ws.column_dimensions["I"].hidden = True
    co = L["company"]
    ws["A1"] = co.get("name") or ""
    ws["A1"].font = Font(bold=True, size=12)
    for i, s_ in enumerate([s_ for s_ in (co.get("address") or "").splitlines() if s_.strip()][:3]):
        ws.cell(2 + i, 1, s_.strip())
    ws["E1"] = "Weekly Settlement"
    ws["E1"].font = Font(bold=True, size=14)
    ws["K1"] = f"PH {co['phone']}" if co.get("phone") else ""
    ws["K2"] = co.get("email") or ""
    ws["K1"].alignment = ws["K2"].alignment = Alignment(horizontal="right")
    r = 6
    u = Font(bold=True, underline="single")
    for row, (lb, val) in enumerate((("Name:", L["name"]), ("Email:", L["email"]), ("Address:", L["addr1"]), (f"Unit # {L['unit']}", L["addr2"]))):
        ws.cell(r + row, 1, lb).font = u
        c = ws.cell(r + row, 2, val)
        c.font = Font(color="1D4ED8", bold=row == 0, size=14 if row == 0 else 11)
    for i, (lb, dv) in enumerate(zip(("Date", "Date", "Pay Date"), L["dates"])):
        col = (5, 7, 11)[i]                     # E, G, K (H / I hide when there's no trailer %)
        c = ws.cell(r, col, lb)
        c.font, c.alignment = u, Alignment(horizontal="center")
        v = ws.cell(r + 1, col, dv)
        v.number_format, v.font, v.alignment = "mm/dd/yyyy", blue, Alignment(horizontal="center")
    ws.cell(r, 11).fill = PatternFill("solid", fgColor="FFFF00")
    r = 11
    ws.cell(r, 1, "Revenues").font = red
    r += 1
    hdr = {1: "Load#", 2: "Broker", 3: "Pick-up", 4: "Drop-off", 5: "Amount", 6: "%", 7: "Dispatch", 8: "Trailer %", 9: "Trailer", 11: "Driver pay"}
    for ci, h in hdr.items():
        c = ws.cell(r, ci, h)
        c.font, c.border, c.alignment = bold, under, Alignment(horizontal="center")
    rows = L["rev"] + [None] * max(0, MIN_ROWS - len(L["rev"]))
    for x in rows:
        r += 1
        if x:
            for ci, v in ((1, x["load"]), (2, x["broker"]), (3, x["pu"]), (4, x["del"]), (5, float(x["amount"])), (6, float(x["pct"]) / 100),
                          (7, float(x["fee"])), (8, float(x["tpct"]) / 100 if x["tpct"] else None), (9, float(x["tfee"])), (11, float(x["driver"]))):
                c = ws.cell(r, ci, v)
                c.alignment = Alignment(horizontal="center" if ci < 5 or ci in (6, 8) else "right")
                if ci <= 6 or ci == 8:
                    c.font = blue
                c.number_format = DT if ci in (3, 4) else ("0.0%" if ci in (6, 8) else (MON if ci in (5, 7, 9, 11) else "General"))
        else:
            for ci in (7, 9, 11):
                ws.cell(r, ci, 0).number_format = MON
    r += 1
    ws.cell(r, 1, "Total Revenues").font = bold
    for ci, v in ((5, t["gross"]), (7, t["dispatch"]), (9, t["trailer"]), (11, t["driver_rev"])):
        c = ws.cell(r, ci, float(v))
        c.number_format, c.font, c.border = MON, bold, over
    r += 2
    ws.cell(r, 1, "Fuel Adjustments").font = red
    r += 1
    for ci, h in ((2, "Date"), (3, "Fuel Amt"), (4, "DEF"), (5, "Cash Advance"), (6, "Dead Head"), (7, "Fee"), (11, "Fuel Amt + DEF + Fee")):
        c = ws.cell(r, ci, h)
        c.font, c.border, c.alignment = bold, under, Alignment(horizontal="center")
    rows = L["fuel"] + [None] * max(0, MIN_ROWS - len(L["fuel"]))
    for f in rows:
        r += 1
        if f:
            ws.cell(r, 2, f["day"]).number_format = DT
            ws.cell(r, 2).font = blue
            for ci, v in ((3, f["fuel"]), (4, f["def"]), (5, f["ca"]), (6, f["dh"]), (7, f["fe"])):
                if v:
                    c = ws.cell(r, ci, float(v))
                    c.number_format, c.font = MON, blue
            ws.cell(r, 11, float(f["fuel"] + f["def"] + f["fe"])).number_format = MON
        else:
            ws.cell(r, 11, 0).number_format = MON
    r += 1
    ws.cell(r, 1, "Total Fuel").font = bold
    for ci, v in ((3, t["fuel"]), (4, t["def"]), (5, t["cash_adv"]), (6, t["dead_head"]), (7, t.get("fees", 0)), (11, t["fuel_def"])):
        c = ws.cell(r, ci, float(v))
        c.number_format, c.font, c.border = MON, bold, over
    r += 2
    ws.cell(r, 1, "Other Adjustments/Deductions").font = red
    r += 1
    for ci, h in ((1, "Deduction"), (2, "Date"), (3, "Amount"), (4, "Reason"), (11, "Totals")):
        c = ws.cell(r, ci, h)
        c.font, c.border = bold, under
    for x in L["ded"]:
        r += 1
        ws.cell(r, 1, x["name"])
        if x["day"]:
            c = ws.cell(r, 2, x["day"])
            c.number_format, c.font = "mm/dd/yyyy", blue
        if x["amount"] is not None:
            c = ws.cell(r, 3, float(x["amount"]))
            c.number_format, c.font = MON, blue
        if x["reason"]:
            ws.cell(r, 4, x["reason"]).font = blue
        ws.cell(r, 11, float(x["amount"] or 0)).number_format = MON
    r += 1
    ws.cell(r, 1, "Total Deductions").font = bold
    c = ws.cell(r, 11, float(t["deductions"]))
    c.number_format, c.font, c.border = MON, bold, over
    r += 2
    for label, v, boxed in (("Total After All Deductions", t["after_deductions"], True), (None, None, False),
                            ("Dead Head Adjustment", t["dead_head"], False), ("Cash Advance Adjustment", -t["cash_adv"], False),
                            ("Total Net Pay Before Escrow", t["before_escrow"], True)):
        if label:
            ws.cell(r, 1, label).font = bold
            c = ws.cell(r, 11, float(v))
            c.number_format, c.font = MON, bold
            if boxed:
                c.border = box
        r += 1
    r += 1
    grey = PatternFill("solid", fgColor="D9D9D9")
    ws.cell(r, 7, "Amount").font = bold
    ws.cell(r, 8, "YTD").font = bold
    r += 1
    ws.cell(r, 6, "Escrow").font = bold
    for ci, v in ((7, L["esc_in"]), (8, L["ytd_escrow"]), (11, -L["esc_in"])):
        c = ws.cell(r, ci, float(v))
        c.number_format, c.fill = MON, grey
    ws.cell(r, 11).border = box
    if L["esc_out"]:
        r += 1
        ws.cell(r, 6, "Escrow paid out on this check").font = bold
        for ci in (7, 11):
            ws.cell(r, ci, float(L["esc_out"])).number_format = MON
        ws.cell(r, 11).border = box
    for day, how, amt in L["esc_sent"]:
        r += 1
        ws.cell(r, 6, f"Escrow sent {_d(day, '%m/%d')}" + (f" ({how})" if how else "")).font = bold
        ws.cell(r, 7, float(amt)).number_format = MON
        ws.cell(r, 11, "already paid")
    r += 2
    ws.cell(r, 1, "Total Check Paid").font = Font(bold=True, size=12)
    c = ws.cell(r, 11, float(t["check"]))
    c.number_format, c.font, c.border = MON, Font(bold=True, size=12), box
    ws.cell(r + 2, 1, "Paid" if L["paid"] else "Not paid yet").font = Font(italic=True, color="6B7280")
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


# --------------------------------------------------------------------------- 📨 Send to driver

def summary_line(sh: dict) -> str:
    w = sh["week"]
    return f"Settlement {w['start']:%m/%d}–{w['end']:%m/%d} · paid Wed {w['paid_on']:%m/%d} · {_m(sh['t']['check'])}"


def is_correction(s: dict | None) -> bool:
    """v5.3.1: he got this check before, then 'paid' was undone -> the next send is the CORRECTED one."""
    return bool(s and s.get("sent_at") and s.get("reopened_at") and s["reopened_at"] > s["sent_at"])


def send_and_pay(driver_id: int, ws: date) -> list[tuple[bool, str]]:
    """v5.3.1 📨 Send to driver & mark paid: an open check is marked paid first (its numbers frozen), then exactly that PDF
    goes out. Nothing could be sent -> it isn't marked paid. A paid check: Send again (the same PDF)."""
    from . import money
    newly = not money.is_paid(driver_id, ws)
    if newly:
        sh = money.sheet(driver_id, ws)
        if not sh["rev"] and not sh["fuel"] and not sh["ded"]:
            return [(False, "Nothing on this check yet.")]
        money.mark_paid(driver_id, ws)
    out = send(driver_id, ws)
    if newly:
        if any(ok for ok, _m_ in out):
            t = money.sheet(driver_id, ws)["t"]
            out.append((True, f"Check marked paid: {_m(t['check'])}."))
        else:
            money.unmark_paid(driver_id, ws, reopen=False)
            out.append((False, "Not marked paid - nothing could be sent. Fix it and press Send again, or Mark paid without sending."))
    return out


def send(driver_id: int, ws: date) -> list[tuple[bool, str]]:
    """The PDF to the driver the way he gets his loads (driver page → Send loads by: Telegram and/or email).
    -> [(ok, message for you)]; a good send is written on the settlement (Sent ... by ...)."""
    from . import db, dispatch, mailer, money, telegram
    sh = money.sheet(driver_id, ws)
    d = sh["driver"]
    corrected = is_correction(sh.get("s"))
    sh["corrected"] = corrected
    if not sh["rev"] and not sh["fuel"] and not sh["ded"]:
        return [(False, "Nothing on this check yet.")]
    via = dispatch.default_via(d)
    if not via:
        ch = dispatch.channels(d)
        why = ("connect him to the Telegram bot or add his email (driver page)" if (ch["tg_ready"] or ch["mail_ready"])
               else "set up Telegram or email first (Settings → Connections)")
        return [(False, f"No way to reach {d['name']}: {why}.")]
    data, name, line = pdf(sh), file_name(sh, "pdf"), summary_line(sh)
    if corrected:                         # v5.3.1: he knows which one counts
        name = name.replace(" settlement ", " settlement CORRECTED ")
        line = f"CORRECTED - replaces the one sent {sh['s']['sent_at'].astimezone(money.TZ):%a %m/%d %I:%M %p}. " + line
    out, went = [], []
    if "telegram" in via:
        try:
            telegram.send_document(d["tg_chat_id"], data, name, caption=telegram.esc(line))
            out.append((True, f"Sent to {d['name']} by Telegram."))
            went.append("Telegram")
        except telegram.TgError as e:
            out.append((False, f"Telegram: {e}"))
    if "email" in via:
        co = sh.get("company") or {}
        body = (f"Hi {d['name'].split(' ')[0]},\n\nYour settlement is attached.\n{line}\n\n"
                + (co.get("name") or "Dispatch") + ("\n" + co["phone"] if co.get("phone") else ""))
        try:
            _mid, note = mailer.send(d["email"].strip(), line, body, [(data, name, "application/pdf")])
            out.append((True, f"Emailed to {d['name']}" + (f" ({note})" if note else "") + "."))
            went.append("email")
        except mailer.MailError as e:
            out.append((False, f"Email: {e}"))
    if went:
        s = money.get_settlement(driver_id, ws, create=True)
        import json
        now = datetime.now(money.TZ)
        entry = {"at": now.isoformat(), "when": now.strftime("%a %m/%d %I:%M %p"), "via": " + ".join(went), "check": str(sh["t"]["check"]),
                 "corrected": corrected}
        with db.conn() as c:
            c.execute("""UPDATE settlements SET sent_at = now(), sent_via = %s, sent_note = %s,
                                send_log = COALESCE(send_log, '[]'::jsonb) || %s::jsonb WHERE id = %s""",
                      (" + ".join(went), line, json.dumps([entry]), s["id"]))
    return out
