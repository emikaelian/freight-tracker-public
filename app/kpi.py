"""
v4.8.0 The number cards at the top of the pages, with a small trend line (the last 10 weeks or days).
Every card: {"l": label, "v": value text, "d": change text, "dc": up / dn / mu, "s": small line, "pts": svg points, "href": link}.
"""
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from . import db, money

PU = money.PU
TZ = money.TZ


def short_money(v) -> str:
    v = float(v or 0)
    if abs(v) >= 100000:
        return f"${v / 1000:,.0f}k"
    if abs(v) >= 10000:
        return f"${v / 1000:,.1f}k"
    return f"${v:,.0f}"


def points(vals: list, w: int = 100, h: int = 34) -> str:
    """SVG polyline points for a small trend line (empty when there's nothing to draw)."""
    vals = [float(v or 0) for v in vals]
    if len(vals) < 2 or max(vals) == min(vals):
        return ""
    lo, hi = min(vals), max(vals)
    span = (hi - lo) or 1
    step = w / (len(vals) - 1)
    return " ".join(f"{i * step:.1f},{h - 3 - (v - lo) / span * (h - 8):.1f}" for i, v in enumerate(vals))


def change(vals: list, money_like: bool = False) -> tuple[str, str]:
    """This period vs the one before: ("↗ 12%", "up")."""
    if len(vals) < 2:
        return "", "mu"
    a, b = float(vals[-2] or 0), float(vals[-1] or 0)
    if a == 0:
        return ("", "mu") if b == 0 else ("new", "mu")
    p = (b - a) / abs(a) * 100
    if abs(p) < 0.5:
        return "", "mu"
    return (f"{'↗' if p > 0 else '↘'} {abs(p):.0f}%", "up" if p > 0 else "dn")


def card(label, value, sub="", series=None, href=None, delta=None, good_down=False) -> dict:
    d, dc = delta if delta is not None else change(series or [])
    if good_down and dc in ("up", "dn"):
        dc = "dn" if dc == "up" else "up"
    return {"l": label, "v": value, "d": d, "dc": dc, "s": sub, "pts": points(series or []), "href": href}


def by_week(expr: str, where: str = "TRUE", args: tuple = (), weeks: int = 10, col: str = PU, table: str = "loads_ext l") -> list:
    """expr summed per Mon-Sun week (by `col`, a date), oldest first, the current week last."""
    cur = money.week_start(money.today())
    first = cur - timedelta(days=7 * (weeks - 1))
    with db.conn() as c:
        rows = c.execute(f"""SELECT date_trunc('week', {col})::date AS w, {expr} AS v FROM {table}
                             WHERE {col} >= %s AND {col} < %s AND {where} GROUP BY 1""",
                         (first, cur + timedelta(days=7), *args)).fetchall()
    got = {r["w"]: r["v"] or 0 for r in rows}
    return [got.get(first + timedelta(days=7 * i), 0) for i in range(weeks)]


def by_day(expr: str, where: str = "TRUE", args: tuple = (), days: int = 10, col: str = PU, end: date | None = None) -> list:
    end = end or money.today()
    first = end - timedelta(days=days - 1)
    with db.conn() as c:
        rows = c.execute(f"""SELECT ({col})::date AS d, {expr} AS v FROM loads_ext l
                             WHERE ({col})::date >= %s AND ({col})::date <= %s AND {where} GROUP BY 1""",
                         (first, end, *args)).fetchall()
    got = {r["d"]: r["v"] or 0 for r in rows}
    return [got.get(first + timedelta(days=i), 0) for i in range(days)]


# --------------------------------------------------------------------------- pages

def today_cards(day: date) -> list[dict]:
    drop = "(SELECT max(s.stop_date) FROM stops s WHERE s.load_id = l.id AND s.kind = 'drop')"
    pu = by_day("count(*)", "l.status <> 'old'", end=day)
    dl = by_day("count(*)", "l.status <> 'old'", col=drop, end=day)
    with db.conn() as c:
        road = c.execute("SELECT count(*) AS n FROM loads WHERE loaded_at IS NOT NULL AND delivered_at IS NULL").fetchone()["n"]
        late_bol = c.execute(f"""SELECT count(*) AS n FROM loads_ext l WHERE l.status = 'loaded' AND {drop} < %s""", (day,)).fetchone()["n"]
        pu_done = c.execute(f"SELECT count(*) AS n FROM loads_ext l WHERE {PU} = %s AND l.status IN ('loaded', 'delivered')", (day,)).fetchone()["n"]
        dl_done = c.execute(f"SELECT count(*) AS n FROM loads_ext l WHERE {drop} = %s AND l.status = 'delivered'", (day,)).fetchone()["n"]
    return [card("Pickups today", str(pu[-1]), f"{pu_done} done · {max(0, pu[-1] - pu_done)} to go", pu, delta=("", "mu")),
            card("Deliveries today", str(dl[-1]), f"{dl_done} done · {max(0, dl[-1] - dl_done)} to go", dl, delta=("", "mu")),
            card("On the road", str(road), "loaded, not delivered yet", None, "/loads?tab=road"),
            card("Waiting for BOL", str(len(money.fact_waiting())), "delivered, BOL not in", None, "/bols?tab=waiting")]


def loads_cards() -> list[dict]:
    n = by_week("count(*)", "l.status <> 'old'")
    g = by_week("COALESCE(sum(l.total_usd), 0)", "l.status <> 'old'")
    mi = by_week("COALESCE(sum(l.route_miles), 0)", "l.status <> 'old' AND l.total_usd IS NOT NULL")
    gm = by_week("COALESCE(sum(l.total_usd) FILTER (WHERE l.route_miles > 0), 0)", "l.status <> 'old'")
    rpm = (float(gm[-1]) / float(mi[-1])) if mi[-1] else 0
    ready = money.fact_ready()
    nd = ("", "mu")      # the week isn't over: no "% down" on a Monday
    return [card("Loads this week", str(n[-1]), f"Mon {money.week_start(money.today()):%m/%d} – Sun", n, delta=nd),
            card("Gross this week", short_money(g[-1]), f"avg ${rpm:.2f} / mile" if rpm else "", g, delta=nd),
            card("Waiting for BOL", str(len(money.fact_waiting())), "due Tue 2:00 PM for the check", None, "/factoring?view=wait"),
            card("Ready to factor", str(len(ready)), short_money(sum((r["amount"] for r in ready), Decimal(0))) + " · BOL in", None, "/factoring")]


def factoring_cards(n_ready, tot_ready, n_up_today, up_today, n_up_week, up_week, n_wait, tot_wait, n_wait_up) -> list[dict]:
    upw = by_week("COALESCE(sum(l.total_usd), 0)", "l.factored_at IS NOT NULL", col="(l.factored_at AT TIME ZONE '%s')::date" % money.config.APP_TIMEZONE)
    return [card("Ready to upload", short_money(tot_ready), f"{n_ready} load{'s' if n_ready != 1 else ''} · BOL in, not uploaded", None),
            card("Uploaded today", short_money(up_today), f"{n_up_today} load{'s' if n_up_today != 1 else ''}", None),
            card("Uploaded this week", short_money(up_week), f"{n_up_week} load{'s' if n_up_week != 1 else ''}", upw, delta=("", "mu")),
            card("Waiting for BOL", str(n_wait), short_money(tot_wait) + " · delivered / paid up front, no BOL" + (f" · {n_wait_up} up front" if n_wait_up else ""),
                 None, "/factoring?view=wait")]


def settle_cards(ws: date, lst: list) -> list[dict]:
    with db.conn() as c:
        rows = c.execute("""SELECT week_start, paid_totals FROM settlements WHERE paid_at IS NOT NULL AND week_start >= %s AND week_start <= %s""",
                         (ws - timedelta(days=63), ws)).fetchall()
    per: dict = {}
    for r in rows:
        t = (r["paid_totals"] or {}).get("t", {})
        p = per.setdefault(r["week_start"], [0.0, 0.0, 0.0])
        p[0] += float(t.get("check", 0)); p[1] += float(t.get("gross", 0)); p[2] += float(t.get("fuel", 0)) + float(t.get("def", 0))
    weeks = [ws - timedelta(days=7 * i) for i in range(9, -1, -1)]
    total = sum((x["check"] for x in lst if x["status"] != "empty"), Decimal(0))
    n_all = sum(1 for x in lst if x["status"] != "empty")
    n_paid = sum(1 for x in lst if x["status"] == "paid")
    sent = 0
    with db.conn() as c:
        sent = c.execute("SELECT count(*) AS n FROM settlements WHERE week_start = %s AND sent_at IS NOT NULL", (ws,)).fetchone()["n"]
    gross = Decimal(0)
    fuel = Decimal(0)
    for x in lst:
        if x["status"] == "empty":
            continue
        gross += x.get("gross", Decimal(0))
        fuel += x.get("fuel", Decimal(0))
    checks = [per.get(w, [0, 0, 0])[0] for w in weeks[:-1]] + [float(total)]
    grosses = [per.get(w, [0, 0, 0])[1] for w in weeks[:-1]] + [float(gross)]
    fuels = [per.get(w, [0, 0, 0])[2] for w in weeks[:-1]] + [float(fuel)]
    waiting = money.waiting_loads(ws)
    return [card("Checks this week", short_money(total), f"{n_all} driver{'s' if n_all != 1 else ''} · {n_paid} paid · {sent} sent", checks),
            card("Gross", short_money(gross), "loads on this week's checks", grosses),
            card("Fuel + DEF", short_money(fuel), "from the fuel lines", fuels, good_down=True),
            card("Waiting for BOL", str(len(waiting)), "go to next week at Tue 2:00 PM" if waiting else "nothing waiting", None)]


def driver_cards(driver_id: int) -> list[dict]:
    w = "l.driver_id = %s AND l.status <> 'old'"
    n = by_week("count(*)", w, (driver_id,))
    g = by_week("COALESCE(sum(l.total_usd), 0)", w, (driver_id,))
    mi = by_week("COALESCE(sum(l.route_miles), 0)", w, (driver_id,))
    with db.conn() as c:
        last = c.execute("""SELECT week_start, paid_totals, sent_at FROM settlements WHERE driver_id = %s AND paid_at IS NOT NULL
                            ORDER BY week_start DESC LIMIT 10""", (driver_id,)).fetchall()
    checks = [float((r["paid_totals"] or {}).get("t", {}).get("check", 0)) for r in reversed(last)]
    lc = last[0] if last else None
    with db.conn() as c:
        st = c.execute(f"""SELECT count(*) FILTER (WHERE l.status = 'delivered') AS d, count(*) FILTER (WHERE l.status = 'loaded') AS lo,
                                  count(*) FILTER (WHERE l.status = 'booked') AS b FROM loads_ext l
                            WHERE l.driver_id = %s AND {PU} >= %s AND {PU} < %s""",
                       (driver_id, money.week_start(money.today()), money.week_start(money.today()) + timedelta(days=7))).fetchone()
    rpm = (float(g[-1]) / float(mi[-1])) if mi[-1] else 0
    nd = ("", "mu")
    return [card("Loads this week", str(n[-1]), f"{st['d']} delivered · {st['lo']} loaded · {st['b']} booked", n, delta=nd),
            card("Gross this week", short_money(g[-1]), f"${rpm:.2f} / mile" if rpm else "", g, delta=nd),
            card("Miles this week", f"{float(mi[-1]):,.0f}", "by the routes of his loads", mi, delta=nd),
            card("Last check", f"${float(lc['paid_totals']['t']['check']):,.2f}" if lc else "—",
                 (f"week {lc['week_start'].isocalendar()[1]} · {'sent ✓' if lc['sent_at'] else 'not sent'}" if lc else "no paid check yet"), checks,
                 delta=("", "mu"))]


def fuel_cards(ck: dict) -> list[dict]:
    with db.conn() as c:
        rows = c.execute("""SELECT r.id, r.period_start, (SELECT COALESCE(sum(x.gross), 0) FROM fuel_report_lines x WHERE x.report_id = r.id AND x.kind = 'fuel') AS g,
                                   (SELECT COALESCE(sum(x.discount), 0) FROM fuel_report_lines x WHERE x.report_id = r.id) AS d
                              FROM fuel_reports r WHERE r.status <> 'undone' ORDER BY r.period_start NULLS LAST, r.id DESC LIMIT 10""").fetchall()
    gs = [r["g"] for r in rows]
    ds = [r["d"] for r in rows]
    t = ck["totals"]
    return [card("Diesel (gross)", short_money(t["fuel_gross"]), f"charged {short_money(t['fuel'])}", gs, good_down=True),
            card("Discount back", short_money(t["discount"]), "as dead head on the checks", ds),
            card("DEF", short_money(t["def"]), "", None),
            card("Cash advances", short_money(t["cash"]), "incl. fees", None)]
