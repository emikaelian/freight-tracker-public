"""
v5.3.9 / v5.3.10 (optional, needs Playwright + Chromium): buttons work without reloading the page - Settlements,
Factoring (5.3.9); Loads, the load page, Today, BOLs, Fuel, a driver's page, Fleet tabs (5.3.10); Settings, Users, Messages,
Reports → Week sheet, Shipper list, Rate cons, New load; the search list over the Fleet map; the driver's phone first (5.3.11);
the menu's Unassigned number updates by itself on pages without a live part (5.3.12); BOL PU: Unassigned → It's not a new
load…, BOLs → 📎 BOL PU… (5.3.13); the driver box keeps its width, ⋮ → Delete the load… (5.3.14); load page ⋯ → 🔀 Combine (5.3.15); ✉ Gmail (5.3.17), ✉ on Today's rows (5.3.18); detention after paid + Same load # in Needs review (5.3.19); refreshes don't close the driver list (5.3.20); a refresh changes only what changed (5.3.21); our own load: RC / BOL per drop / Invoice (5.3.22); Trucks: Save works, ⋮, filter, search, retire / delete (5.3.23); Send to OTR box + Brokers (5.4.0).
A marker is put on the page (window.__stay); after each click it must still be there (no reload) and the page must
show the change. Made-up data only.

    DATABASE_URL=postgresql://... python -m tests.soft_browser_check
"""
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bolssoft-")
os.environ["CHAT_DIR"] = tempfile.mkdtemp(prefix="chatsoft-")
os.environ["TELEGRAM_BOT_TOKEN"] = "123:TEST-TOKEN"          # chat on (Telegram itself is a fake below)
os.environ["LIVE_UPDATES"] = "true"                           # v5.3.12: as on the server
for _k in ("GEMINI_API_KEY", "MAPS_PROVIDER", "SMS_URL", "TEST_MODE", "BOL_WATCH_FOLDER_ID", "MAIL_USER"):
    os.environ.pop(_k, None)

from app import db, money, telegram  # noqa: E402

TG_SENT = []


def _fake_tg(method, files=None, http_timeout=30, **params):
    if method == "sendMessage":
        TG_SENT.append(params.get("text"))
    return {"message_id": 1, "username": "ft_test_bot"}


telegram.call = _fake_tg

FAILS = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


db.init_schema()
TZ = money.TZ
WS = money.week_start(money.today()) - timedelta(days=21)
with db.conn() as c:
    c.execute("TRUNCATE settlements, settlement_lines, escrow_moves, bols, stops, loads, files, drivers, check_order RESTART IDENTITY CASCADE")
    c.execute("INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
    c.execute("""INSERT INTO settings (key, value) VALUES ('pay_bol_rule_from', '2020-01-01T00:00:00-06:00')
                 ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""")
    amy = c.execute("INSERT INTO drivers (name, folder_id, dispatch_pct) VALUES ('Amy Testdriver', 'f-a', 10) RETURNING id").fetchone()["id"]
    bob = c.execute("""INSERT INTO drivers (name, folder_id, dispatch_pct, tg_chat_id, tg_username, tg_linked_at, tg_mode)
                       VALUES ('Bob Sample', 'f-b', 10, 9001, '@bob', now(), 'live') RETURNING id""").fetchone()["id"]


def mk(d, bill, pickup, amount, broker):
    with db.conn() as c:
        lid = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, broker_name, loaded_at, delivered_at)
                           VALUES (%s, %s, %s, %s, %s, %s, now(), now()) RETURNING id""",
                        (d, bill, pickup, pickup + timedelta(days=1), amount, broker)).fetchone()["id"]
        c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 1, 'pickup', 'TESTVILLE', 'TX', %s)", (lid, pickup))
        sd = c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date) VALUES (%s, 2, 'drop', 'SAMPLETON', 'CO', %s) RETURNING id",
                       (lid, pickup + timedelta(days=1))).fetchone()["id"]
        c.execute("INSERT INTO bols (load_id, stop_id, source, status, decided_at) VALUES (%s, %s, 'upload', 'accepted', %s)",
                  (lid, sd, datetime.combine(pickup + timedelta(days=1), datetime.min.time(), TZ).replace(hour=12)))
    return lid


mk(amy, "TST-A1", WS + timedelta(days=1), 1000, "ALPHA BROKER")
mk(amy, "TST-A2", WS + timedelta(days=3), 3000, "ZULU BROKER")
mk(amy, "TST-A3", WS + timedelta(days=2), 2000, "MIKE BROKER")
mk(bob, "TST-B1", WS + timedelta(days=2), 1500, "BRAVO BROKER")
with db.conn() as c:
    TODAY = money.today()
    ll = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, broker_name)
                      VALUES (%s, 'TST-L1', %s, %s, 2500, 'LIMA BROKER') RETURNING id""", (bob, TODAY, TODAY + timedelta(days=1))).fetchone()["id"]
    c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date, lat, lng) VALUES (%s, 1, 'pickup', 'TESTVILLE', 'TX', %s, 32.7, -97.1)", (ll, TODAY))
    c.execute("INSERT INTO stops (load_id, seq, kind, city, state, stop_date, lat, lng) VALUES (%s, 2, 'drop', 'MOCKBURG', 'KS', %s, 37.6, -97.3)",
              (ll, TODAY + timedelta(days=1)))

# a signed-in session (the real login), handed to the browser
from fastapi.testclient import TestClient  # noqa: E402
from app.web import app  # noqa: E402
from tests._auth import login as _login  # noqa: E402
cl = TestClient(app, base_url="http://127.0.0.1")
_login(cl)
cookie = cl.cookies.get("freight_session")

s = socket.socket(); s.bind(("127.0.0.1", 0)); PORT = s.getsockname()[1]; s.close()
import threading  # noqa: E402
import uvicorn  # noqa: E402
srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=PORT, log_level="warning"))
threading.Thread(target=srv.run, daemon=True).start()
BASE = f"http://127.0.0.1:{PORT}"
try:
    import httpx
    for _ in range(60):
        try:
            httpx.get(BASE + "/login", timeout=1); break
        except Exception:  # noqa: BLE001
            time.sleep(0.25)
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        br = p.chromium.launch()
        ctx = br.new_context(viewport={"width": 1400, "height": 900})
        ctx.add_cookies([{"name": "freight_session", "value": cookie, "url": BASE}])
        pg = ctx.new_page()
        errors = []
        pg.on("pageerror", lambda e: errors.append(str(e)))
        pg.on("dialog", lambda d: d.accept())

        def mark():
            pg.evaluate("window.__stay = 1")

        def stayed():
            return pg.evaluate("window.__stay === 1")

        def bills():
            return pg.eval_on_selector_all("table.rev-table tr.rev-row", "rs => rs.map(r => r.getAttribute('data-key'))")

        def menu_click(row_sel, btn_sel):
            """open the first row's ⋮ and press a button in it (scrolled into view first: any scroll closes ⋮ menus)"""
            row = pg.locator(row_sel).first
            row.scroll_into_view_if_needed(); pg.wait_for_timeout(200)
            row.locator("details.row-menu summary").click(); pg.wait_for_timeout(150)
            check(row.locator("details.row-menu").get_attribute("open") is not None, "⋮ opens")
            row.locator(btn_sel).evaluate("b => b.click()")

        def idle():
            pg.wait_for_function("!document.documentElement.classList.contains('ft-busy')")
            pg.wait_for_timeout(400)

        # ---- Settlements: sort by a column name
        pg.goto(f"{BASE}/settlements?week={WS.isoformat()}&driver={amy}")
        check(pg.locator("main[data-soft]").count() == 1, "Settlements: the page is marked for in-place buttons")
        mark()
        pg.evaluate("window.scrollTo(0, 200)")
        y0 = pg.evaluate("window.scrollY")
        first = bills()
        pg.locator("table.rev-table th button", has_text="Amount").click()
        idle()
        b1 = bills()
        check(stayed(), "sort by Amount: no reload")
        check(b1 != first and sorted(b1) == sorted(first), f"…and the rows are in the new order {b1}")
        check(abs(pg.evaluate("window.scrollY") - y0) < 5, "…and the page didn't jump")
        pg.locator("table.rev-table th button", has_text="Amount").click()
        idle()
        check(stayed() and bills() == list(reversed(b1)), "click again: the other way, no reload")
        check(money.sheet(amy, WS).get("s", {}) is not None, "the order is saved on the server")
        with db.conn() as c:
            rs = c.execute("SELECT rev_sort FROM settlements WHERE driver_id = %s AND week_start = %s", (amy, WS)).fetchone()
        check(rs and rs["rev_sort"].startswith("amount"), f"…saved as {rs and rs['rev_sort']}")

        # ---- drag a row (My order)
        rows = pg.locator("table.rev-table tr.rev-row")
        before = bills()
        g = rows.nth(0).locator(".fgrip")
        if g.count():
            gb = g.bounding_box(); tb = rows.nth(2).bounding_box()
            pg.mouse.move(gb["x"] + 3, gb["y"] + 3); pg.mouse.down()
            pg.mouse.move(gb["x"] + 3, tb["y"] + tb["height"] - 3, steps=8); pg.mouse.up()
            idle()
            after = bills()
            check(stayed() and after[-1] == before[0], f"drag ⋮⋮ the first row to the bottom: saved, no reload {after}")
            check(pg.locator(".fact-mine, p.fact-mine").count() >= 1, "…and it says My order")
        else:
            check(False, "drag handle found")

        # ---- the drivers list keeps working after a swap (tick boxes + bar)
        pg.locator("input.dsel").first.check()
        check(pg.locator("[data-drv-bar]").is_visible(), "after the swap the tick boxes still open the Send & pay bar")
        pg.locator("input.dsel").first.uncheck()

        # ---- ＋ a deduction (a form in a pop-up)
        mark()
        pg.locator("#adjust summary.plus-btn").click()
        pg.locator("#adjust form.plus-pop input[name=amount]").fill("55")
        pg.locator("#adjust form.plus-pop button.primary").click(); idle()
        with db.conn() as c:
            n_ded = c.execute("SELECT count(*) AS n FROM settlement_lines WHERE amount = 55").fetchone()["n"]
        check(stayed() and n_ded == 1 and "$55.00" in pg.locator("section.settle-sheet").inner_text(), "＋ deduction $55: saved and shown, no reload")

        # ---- ⋮ → Remove from settlements (asks first)
        k0 = bills()
        menu_click("table.rev-table tr.rev-row", "button[value=remove]"); idle()
        check(stayed() and len(bills()) == len(k0) - 1, "⋮ → Remove: asked, removed, no reload")

        # ---- drivers list: tick Amy → ✓ Mark paid 1 (asks first)
        pg.locator(f"input.dsel[value='{amy}']").check()
        pg.locator("[data-drv-go=paid]").click(); idle()
        check(stayed() and money.is_paid(amy, WS), "drivers list: tick → Mark paid: paid, no reload")
        check("Cal" not in pg.content() and pg.locator(f"input.dsel[value='{amy}']").count() == 0, "…and her tick box is gone (paid)")

        # ---- another driver = link inside the page
        pg.locator("a.settle-drv", has_text="Bob Sample").click()
        idle()
        check(stayed() and "Bob Sample" in pg.locator("section.settle-sheet h2").inner_text() and f"driver={bob}" in pg.url,
              "a click on another driver opens his check without a reload (the address changes)")
        pg.go_back(); idle()
        check("Amy Testdriver" in pg.locator("section.settle-sheet h2").inner_text() and f"driver={amy}" in pg.url, "Back returns to the previous driver")

        # ---- Mark paid (a normal form, with the message)
        pg.locator("a.settle-drv", has_text="Bob Sample").click(); idle()
        mark()
        btn = pg.locator("form[action$='/paid'] button").first
        btn.click(); idle()
        check(stayed() and money.is_paid(bob, WS), "Mark paid: paid, no reload")
        check(pg.locator("main .flash").count() >= 1 or pg.locator("#toasts .toast").count() >= 1 or "Paid" in pg.locator("section.settle-sheet").inner_text(),
              "…and the page shows it")

        # ---- Totals tab
        pg.locator("nav.seg a", has_text="Totals").click(); idle()
        check(stayed() and "/settlements/totals" in pg.url, "One week → Totals without a reload")

        # ---- Factoring
        pg.goto(f"{BASE}/factoring")
        mark()
        check(pg.locator("main[data-soft]").count() == 1, "Factoring: marked too")

        def fbills():
            return pg.eval_on_selector_all("table.fact-table tr.fact-row", "rs => rs.map(r => r.getAttribute('data-id'))")
        f0 = fbills()
        pg.locator("table.fact-table th button", has_text="Amount").click(); idle()
        f1 = fbills()
        check(stayed() and len(f1) == len(f0) and len(f1) >= 3, f"Factoring sort by Amount: no reload ({len(f1)} rows)")
        pg.locator("table.fact-table th button", has_text="Broker").click(); idle()
        check(stayed() and fbills() != f1, "sort by Broker: no reload, new order")
        pg.locator("input.fsel").first.check()
        check(pg.locator("[data-fact-bar]").is_visible(), "tick boxes work after the swap")
        pg.locator("input.fsel").first.uncheck()
        # ---- ⋮ → zip: comes back as a download, the page stays
        with pg.expect_download(timeout=15000) as dl:
            menu_click("table.fact-table tr.fact-row", "button[value=zip]")
        idle()
        check(stayed() and dl.value.suggested_filename.endswith(".zip"), f"⋮ → zip: downloads {dl.value.suggested_filename}, no reload")

        # ================================================================ v5.3.10
        def soft_here(url, what):
            pg.goto(BASE + url); idle()
            check(pg.locator("main[data-soft]").count() == 1, f"{what}: marked for in-place buttons")
            mark()

        # ---- Loads: tabs, the side panel after a swap
        soft_here("/loads", "Loads")
        pg.locator("main nav.tabs a[href*='tab=road']").first.click(); idle()
        check(stayed() and "tab=road" in pg.url, "Loads → On the road tab without a reload")
        pg.go_back(); idle()
        check(stayed() and "tab=road" not in pg.url, "Back → All loads, no reload")
        pg.evaluate("""() => { const p = document.getElementById('period'); p.value = 'month'; p.dispatchEvent(new Event('change', {bubbles: true})); }""")
        idle()
        check(stayed() and "period=month" in pg.url, "the filters' own script works after a swap: Period → Month opens in place")
        row = pg.locator("tr[data-peek]").first
        if row.count():
            row.locator("td").nth(2).click(); pg.wait_for_timeout(800)
            check(pg.locator("#peek").is_visible() and "Loading" not in pg.locator("#peek").inner_text(),
                  "after the swap a click on a row still opens the load on the side")
        else:
            check(False, "a load row on Loads")

        # ---- the load page: status step, a charge, a BOL upload (a file)
        soft_here(f"/loads/{ll}", "The load page")
        pg.locator("form.head-steps button[value=loaded]").click(); idle()
        with db.conn() as c:
            st = c.execute("SELECT loaded_at FROM loads WHERE id = %s", (ll,)).fetchone()
        check(stayed() and st["loaded_at"] is not None and "on" in (pg.locator("form.head-steps button[value=loaded]").get_attribute("class") or ""),
              "status → Loaded: saved and shown, no reload")
        check(pg.evaluate("document.querySelectorAll('#map.leaflet-container').length === 1 && document.querySelectorAll('#map .leaflet-marker-icon').length === 2"),
              "…and the map is drawn again (its own script ran after the swap): 2 stops")
        pg.locator("#add-charge summary").scroll_into_view_if_needed(); pg.locator("#add-charge summary").click()
        f = pg.locator("form[action$='/charges']").first
        f.locator("input[name=amount]").fill("150")
        f.locator("button[type=submit], button:not([type])").first.evaluate("b => b.click()"); idle()
        with db.conn() as c:
            n_ch = c.execute("SELECT count(*) AS n FROM load_charges WHERE load_id = %s", (ll,)).fetchone()["n"]
        check(stayed() and n_ch == 1, "＋ a layover charge: saved, no reload")
        import io as _io
        from pypdf import PdfWriter
        w = PdfWriter(); w.add_blank_page(612, 792); buf = _io.BytesIO(); w.write(buf)
        pg.locator("form.bol-upload input[type=file]").set_input_files(files=[{"name": "bol.pdf", "mimeType": "application/pdf", "buffer": buf.getvalue()}])
        pg.locator("form.bol-upload button.primary").evaluate("b => b.click()"); idle()
        with db.conn() as c:
            nb = c.execute("SELECT count(*) AS n FROM bols WHERE load_id = %s", (ll,)).fetchone()["n"]
        check(stayed() and nb == 1, "⬆ Upload BOL (a PDF file): saved, no reload")

        # ---- the chat box on the load page still sends once (after swaps)
        sends = []
        pg.on("request", lambda r: sends.append(r.url) if r.method == "POST" and "/messages/" in r.url else None)
        ta = pg.locator("form[data-chat-form] textarea[name=text]")
        if ta.count():
            ta.fill("Test message one"); ta.press("Enter"); pg.wait_for_timeout(1500)
            with db.conn() as c:
                n_out = c.execute("SELECT count(*) AS n FROM chat_messages WHERE direction = 'out' AND body LIKE '%%Test message one'").fetchone()["n"]
            check(len(sends) == 1 and n_out == 1, f"chat on the load page after swaps: sent once ({len(sends)} sends, {n_out} saved)")
            check(pg.locator("#chat-msgs").inner_text().count("Test message one") == 1, "…and shows once in the chat")
        else:
            check(False, "the chat box is on the load page")

        # ---- Today: its views
        soft_here("/today", "Today")
        v = pg.locator("main a[href*='view=']").first
        if v.count():
            href = v.get_attribute("href"); v.click(); idle()
            check(stayed() and href.split("?")[-1] in pg.url, f"Today → {href} without a reload")
        # ---- BOLs: tabs
        soft_here("/bols", "BOLs")
        t = pg.locator("main nav.bol-tabs a").nth(1)
        href = t.get_attribute("href"); t.click(); idle()
        check(stayed() and href.split("?")[-1] in pg.url, f"BOLs → {href} without a reload")
        # ---- Fuel: week arrows
        soft_here("/settlements/fuel", "Fuel")
        a = pg.locator("main .wk-nav a").first
        if a.count():
            a.click(); idle()
            check(stayed() and "week=" in pg.url, "Fuel ‹ previous week without a reload")
        # ---- a driver's page: Pay settings form
        soft_here(f"/drivers/{amy}", "A driver's page")
        pf = pg.locator("form.pay48").first
        if pf.count():
            pf.locator("button[type=submit], button:not([type])").last.evaluate("b => b.click()"); idle()
            check(stayed() and "Amy Testdriver" in pg.locator("main").inner_text(), "driver → Save pay settings: no reload")
        # ---- Fleet tabs (the map keeps its own page)
        pg.set_viewport_size({"width": 400, "height": 850})          # the Fleet tabs show on a phone (the menu on a computer)
        soft_here("/fleet/drivers", "Fleet → Drivers")
        pg.locator("main nav.fleet-tabs a[href='/fleet/trucks']").click(); idle()
        check(stayed() and pg.url.endswith("/fleet/trucks"), "Fleet → Trucks tab without a reload")
        pg.goto(BASE + "/fleet/map"); idle()
        check(pg.locator("main[data-soft]").count() == 0, "Fleet map: opens as before (not in place)")
        pg.set_viewport_size({"width": 1400, "height": 900})

        # ================================================================ v5.3.11
        # ---- the search list shows over the map (it was under it)
        from app import eld as _eld
        _real_conns = _eld.connections
        _eld.connections = lambda *a, **k: [{"id": 1, "provider": "gtg", "name": "Test ELD"}]     # the map page draws its map
        pg.goto(BASE + "/fleet/map"); idle()
        pg.wait_for_selector("#fleet-map.leaflet-container")
        pg.locator("#gsearch").fill("amy"); pg.wait_for_timeout(900)
        TOP = """() => { const it = document.querySelector('#gs-pop .gs-item'); if (!it) return 'no list';
            const r = it.getBoundingClientRect(); const x = r.right - 12, y = r.top + r.height / 2;
            const el = document.elementFromPoint(x, y); return el && el.closest('#gs-pop') ? 'list' : (el ? String(el.className) || el.tagName : 'none'); }"""
        # map tiles can't download here (no internet): a stand-in tile, as a loaded map has
        pg.evaluate("""() => { const t = document.createElement('div'); t.className = 'ft-test-tile';
            t.style.cssText = 'position:absolute;left:-2000px;top:-2000px;width:5000px;height:5000px;background:#9cc';
            document.querySelector('#fleet-map .leaflet-tile-pane').appendChild(t); }""")
        top = pg.evaluate(TOP)
        check(top == "list", f"Fleet map: the search suggestions are on top of the map ({top})")
        pg.add_style_tag(content=".fm-page { isolation: auto !important; }")          # without the fix…
        under = pg.evaluate(TOP)
        check(under != "list", f"…(without the 5.3.11 fix they'd be under the map: {under})")
        pg.evaluate("document.querySelectorAll('style').forEach(s => { if (s.textContent.includes('isolation: auto')) s.remove(); })")
        pg.screenshot(path=os.environ.get("SOFT_SHOT", "/tmp/map-search.png"))
        pg.locator("#gsearch").fill("")
        _eld.connections = _real_conns

        # ---- the driver's page: the phone first
        with db.conn() as c:
            c.execute("UPDATE drivers SET phone = '555-010-0199' WHERE id = %s", (amy,))
        pg.goto(f"{BASE}/drivers/{amy}"); idle()
        sub = pg.locator(".drv-head .ph-sub").inner_text()
        check(sub.startswith("555-010-0199 · ") and sub.split(" · ")[1].startswith(("Truck", "no truck")), f"driver's line starts with the phone: {sub[:60]}")

        # ---- Settings: Compact on / off in place, Users / Roles
        soft_here("/settings", "Settings")
        was = pg.evaluate("document.body.classList.contains('compact')")
        pg.locator("form[action='/settings/compact'] input[name=on]").evaluate("b => b.click()"); idle()
        check(stayed() and pg.evaluate("document.body.classList.contains('compact')") != was, "Settings → Compact: switched in place (the whole page follows)")
        pg.locator("form[action='/settings/compact'] input[name=on]").evaluate("b => b.click()"); idle()
        check(stayed() and pg.evaluate("document.body.classList.contains('compact')") == was, "…and back")
        pg.locator("main a[href='/settings/users']").first.click(); idle()
        check(stayed() and pg.url.endswith("/settings/users"), "Settings → Users without a reload")
        pg.locator("main nav.seg a[href='/settings/roles']").click(); idle()
        check(stayed() and pg.url.endswith("/settings/roles"), "Users → Roles without a reload")

        # ---- Messages: open a conversation, send once
        soft_here("/messages", "Messages")
        pg.locator(f"main a.chat-conv[href='/messages?d={bob}']").click(); idle()
        check(stayed() and f"d={bob}" in pg.url and pg.locator("#chat-msgs").count() == 1, "Messages → open Bob's chat without a reload")
        sends.clear()
        ta = pg.locator("form[data-chat-form] textarea[name=text]")
        ta.fill("Test message two"); ta.press("Enter"); pg.wait_for_timeout(1500)
        with db.conn() as c:
            n2 = c.execute("SELECT count(*) AS n FROM chat_messages WHERE direction = 'out' AND body LIKE '%%Test message two'").fetchone()["n"]
        check(len(sends) == 1 and n2 == 1, f"…a message from there is sent once ({len(sends)} sends, {n2} saved)")

        # ---- Reports → Week sheet, Shipper list, Rate cons, New load
        soft_here("/reports", "Reports")
        pg.locator("main a[href^='/reports/weeksheet']").first.click(); idle()
        check(stayed() and "/reports/weeksheet" in pg.url, "Reports → Week sheet without a reload")
        soft_here("/shipper-list", "Shipper list")
        soft_here("/files", "Rate cons")
        soft_here("/loads/new", "New load")
        n0 = pg.locator("[data-stops] [data-stop]").count()
        add = pg.locator("main [data-stop-add]").first
        if add.count():
            add.evaluate("b => b.click()"); pg.wait_for_timeout(200)
            check(pg.locator("[data-stops] [data-stop]").count() == n0 + 1, "New load: its own script works (＋ a stop)")
        pg.goto(BASE + "/account"); idle()
        check(pg.locator("main[data-soft]").count() == 0, "My account: opens as before (Face ID / sign-in setup)")
        # ================================================================ v5.3.12: the menu numbers on any page
        def unassigned_pill():
            t = pg.locator("#side-badges a[href='/loads?tab=unassigned'] .pill").all_inner_texts()
            return t[0] if t else "0"
        for url in (f"/settlements?week={WS.isoformat()}&driver={amy}", "/factoring", "/bols", f"/loads/{ll}"):
            pg.goto(BASE + url); idle(); pg.wait_for_timeout(1500)
            was = int(unassigned_pill())
            with db.conn() as c:
                c.execute("INSERT INTO loads (bill_number, pickup_date, rate_usd) VALUES ('NEW-UNASSIGNED', %s, 900)", (money.today(),))
            pg.wait_for_timeout(4000)
            on = pg.locator("#side-badges a.on .lbl").all_inner_texts()
            check(int(unassigned_pill()) == was + 1, f"{url.split('?')[0]}: a new unassigned load shows in the menu by itself ({was} → {unassigned_pill()}, {on})")
        # ================================================================ v5.3.13: BOL PU
        from app import drive as _drive, bols as _bols
        _drive.download = lambda fid: buf.getvalue()
        with db.conn() as c:
            ub = c.execute("""INSERT INTO loads (bill_number, pickup_date, rate_usd) VALUES ('TST-L1', %s, 0) RETURNING id""",
                           (money.today(),)).fetchone()["id"]
            c.execute("""INSERT INTO files (drive_file_id, name, status, load_id, folder_id, uploaded_at)
                         VALUES ('F-PU', 'scan.pdf', 'done', %s, 'unassigned', now())""", (ub,))
        soft_here("/loads?tab=unassigned", "Unassigned")
        pg.wait_for_timeout(1500)
        row = pg.locator(f"a[href='/loads/{ub}']").locator("xpath=ancestor::tr")
        row.scroll_into_view_if_needed(); pg.wait_for_timeout(200)
        row.locator("details.row-menu summary").click(); pg.wait_for_timeout(150)
        row.locator("button[data-show=attach]").evaluate("b => b.click()"); pg.wait_for_timeout(300)
        panel = pg.locator(f"#up-{ub} [data-part=attach]")
        check(panel.is_visible() and panel.locator("button:has-text('Attach to the load')").is_visible()
              and not panel.locator("button:has-text('Merge into the load')").is_visible(), "Unassigned → It's not a new load…: the panel opens (A document)")
        picked = pg.evaluate(f"document.querySelector('#up-{ub} select[name=target]').value")
        check(picked == str(ll), f"…the load with the same load # is picked already ({picked})")
        panel.locator("label:has-text('The same load')").click(); pg.wait_for_timeout(150)
        check(panel.locator("button:has-text('Merge into the load')").is_visible() and not panel.locator("button:has-text('Attach to the load')").is_visible(),
              "…The same load: its own button (Merge)")
        panel.locator("label:has-text('A document for a load')").click(); pg.wait_for_timeout(150)
        pg.wait_for_timeout(2500)                                     # a live refresh doesn't close the open panel
        check(panel.is_visible(), "…the panel stays open while the page refreshes itself")
        os.environ.get("SOFT_SHOT_PU") and pg.locator(f"#up-{ub}").locator("xpath=preceding-sibling::tr[1]").screenshot(path=os.environ["SOFT_SHOT_PU"] + "-row.png")
        os.environ.get("SOFT_SHOT_PU") and pg.locator("main .table-scroll").screenshot(path=os.environ["SOFT_SHOT_PU"] + "-unassigned.png")
        mark()
        panel.locator("button:has-text('Attach to the load')").click(); idle()
        for _ in range(25):                      # 5.3.20: wait for the request itself (the check sometimes looked mid-way)
            with db.conn() as c:
                if not c.execute("SELECT 1 FROM loads WHERE id = %s", (ub,)).fetchone():
                    break
            pg.wait_for_timeout(200)
        idle()
        with db.conn() as c:
            gone = not c.execute("SELECT 1 FROM loads WHERE id = %s", (ub,)).fetchone()
            pu = c.execute("SELECT count(*) AS n FROM load_docs WHERE load_id = %s AND kind = 'pu_bol'", (ll,)).fetchone()["n"]
        check(stayed() and gone and pu == 1 and pg.locator(f"a[href='/loads/{ub}']").count() == 0, f"Attach to the load: in its Documents as BOL PU, the row is gone, no reload ({stayed()}, {gone}, {pu}, {pg.url})")
        # BOLs page: a Telegram BOL → 📎 BOL PU…
        with db.conn() as c:
            sd = c.execute("SELECT id FROM stops WHERE load_id = %s AND kind = 'drop'", (ll,)).fetchone()["id"]
        bp = _bols.create(load_id=ll, stop_id=sd, driver_id=bob, source="telegram", sender="@bob", files=[(buf.getvalue(), "bol.pdf", "application/pdf")])
        soft_here("/bols", "BOLs (BOL PU)")
        pg.locator(f"#bol-{bp} .bol-actions button[data-reveal=pu-{bp}]").click(); pg.wait_for_timeout(300)
        check(pg.locator(f"#pu-{bp}").is_visible(), "BOLs → 📎 BOL PU…: its box opens")
        os.environ.get("SOFT_SHOT_PU") and pg.locator(f"#bol-{bp}").screenshot(path=os.environ["SOFT_SHOT_PU"] + "-bols.png")
        pg.locator(f"#pu-{bp} button.primary").click(); idle()
        with db.conn() as c:
            n_pu = c.execute("SELECT count(*) AS n FROM load_docs WHERE load_id = %s AND kind = 'pu_bol'", (ll,)).fetchone()["n"]
        check(stayed() and _bols.get(bp) is None and n_pu == 2 and pg.locator(f"#bol-{bp}").count() == 0, "…Move to Documents: gone from BOLs, in Documents, no reload")
        pg.goto(f"{BASE}/loads/{ll}"); idle()
        os.environ.get("SOFT_SHOT_PU") and pg.locator("#docs").screenshot(path=os.environ["SOFT_SHOT_PU"] + "-docs.png")
        check(pg.locator("#docs").inner_text().count("BOL PU") >= 3, "the load page: both in Documents as BOL PU")
        # ================================================================ v5.3.14
        with db.conn() as c:
            c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Maximilian Longername-Testperson', 'f-max')")
            u1 = c.execute("INSERT INTO loads (bill_number, pickup_date, rate_usd) VALUES ('DEL-1', %s, 0) RETURNING id", (money.today(),)).fetchone()["id"]
        soft_here("/loads?tab=unassigned", "Unassigned (5.3.14)")
        pg.wait_for_timeout(1500)
        row = pg.locator(f"a[href='/loads/{u1}']").locator("xpath=ancestor::tr")
        BOX = """(r) => { const b = e => { const q = e.getBoundingClientRect(); return [Math.round(q.x), Math.round(q.width)]; };
                  return [b(r.querySelector('.combo')), b(r.querySelector('.assign48 button.primary')), b(r.querySelector('.dots'))]; }"""
        before = row.evaluate(BOX)
        row.scroll_into_view_if_needed(); pg.wait_for_timeout(200)
        row.locator(".combo-btn").click(); pg.wait_for_timeout(300)
        pg.locator(".combo-pop:not([hidden]) .combo-opt", has_text="Maximilian").first.click(); pg.wait_for_timeout(300)
        after = row.evaluate(BOX)
        check(before == after and before[0][1] == 260, f"picking a long driver name: the box, Assign and ⋮ don't move ({before} → {after})")
        check("Maximilian Longername-Testperson" in (row.locator(".combo-btn").get_attribute("title") or ""), "…the whole name shows on hover")
        pg.keyboard.press("Escape"); pg.wait_for_timeout(200)
        row.locator("details.row-menu summary").click(); pg.wait_for_timeout(250)
        check(row.locator("details.row-menu").get_attribute("open") is not None, "⋮ opens after a driver was picked")
        mark()
        row.locator("form[action$='/delete'] button").evaluate("b => b.click()"); idle()
        with db.conn() as c:
            gone = not c.execute("SELECT 1 FROM loads WHERE id = %s", (u1,)).fetchone()
        check(stayed() and gone and pg.locator(f"a[href='/loads/{u1}']").count() == 0, "⋮ → 🗑 Delete the load…: asked, deleted, the row is gone, no reload")
        # ================================================================ v5.3.15: load page ⋯ → 🔀 Combine
        with db.conn() as c:
            wl = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, rate_usd) VALUES (%s, 'TST-L1-BOL', %s, 0)
                              RETURNING id""", (bob, money.today())).fetchone()["id"]
            c.execute("""INSERT INTO files (drive_file_id, driver_id, name, status, load_id, folder_id, uploaded_at)
                         VALUES ('F-WL', %s, 'rc.pdf', 'done', %s, 'f-b', now())""", (bob, wl))
        soft_here(f"/loads/{wl}", "A load assigned by mistake")
        pg.locator("details.more-menu summary").click(); pg.wait_for_timeout(200)
        pg.locator(".more-pop button[data-reveal=combine]").click(); pg.wait_for_timeout(400)
        box = pg.locator("#combine")
        check(box.is_visible() and pg.locator("details.more-menu").get_attribute("open") is None, "⋯ → 🔀 Combine…: the box opens, the menu closes")
        check(pg.evaluate("document.querySelector('#combine select[name=target]').value") == str(ll), "…the load with the same load # is picked already")
        box.locator("label:has-text('The same load')").click(); pg.wait_for_timeout(150)
        check(box.locator("button:has-text('Merge')").is_visible() and not box.locator("button:has-text('Combine')").is_visible(), "…The same load: Merge")
        box.locator("label:has-text('a document of another load')").click(); pg.wait_for_timeout(150)
        os.environ.get("SOFT_SHOT_PU") and box.screenshot(path=os.environ["SOFT_SHOT_PU"] + "-combine.png")
        box.locator("button:has-text('Combine')").click(); idle()
        for _ in range(25):                      # 5.3.20: wait for the request itself
            with db.conn() as c:
                if not c.execute("SELECT 1 FROM loads WHERE id = %s", (wl,)).fetchone():
                    break
            pg.wait_for_timeout(200)
        idle()
        with db.conn() as c:
            gone = not c.execute("SELECT 1 FROM loads WHERE id = %s", (wl,)).fetchone()
        check(stayed() and gone and pg.url.endswith(f"/loads/{ll}") and "Combined into load TST-L1" in pg.locator("main").inner_text(),
              f"Combine: the other load's page opens with the message, no reload ({stayed()}, {gone}, {pg.url})")
        # ================================================================ v5.3.17 / v5.3.18: ✉ Gmail on Today's rows
        from app import web as _web
        def rows_info():
            pg.goto(BASE + "/today"); idle(); pg.wait_for_timeout(800)
            return pg.evaluate("""() => [...document.querySelectorAll('details.ev > summary')].map(s => {
                const g = s.querySelector('.ev-gm'), st = s.querySelector('.ev-st .st'), r = s.getBoundingClientRect();
                return {h: Math.round(r.height), gx: g ? Math.round(g.getBoundingClientRect().x) : null,
                        sx: st ? Math.round(st.getBoundingClientRect().x) : null}; })""")
        with db.conn() as c:
            c.execute("DELETE FROM settings WHERE key = 'gmail_account'")
        _web._GMAIL["at"] = 0.0
        before = rows_info()
        with db.conn() as c:
            c.execute("INSERT INTO settings (key, value) VALUES ('gmail_account', 'office@example.com')")
        _web._GMAIL["at"] = 0.0
        after = rows_info()
        check(before and len(before) == len(after) and all(r["gx"] for r in after), f"Today: a round ✉ on every row ({len(after)} rows)")
        check([r["h"] for r in before] == [r["h"] for r in after], f"…the rows keep their height ({[r['h'] for r in before]} → {[r['h'] for r in after]})")
        check(len({r["gx"] for r in after}) == 1 and len({r["sx"] for r in after}) == 1 and after[0]["gx"] < after[0]["sx"],
              f"…the ✉ buttons and the statuses line up, ✉ first ({after})")
        gm = pg.locator("details.ev > summary .ev-gm").first
        check(gm.get_attribute("target") == "_blank" and "authuser=office%40example.com#search/" in (gm.get_attribute("href") or ""), "…it opens Gmail in a new tab")
        with pg.context.expect_page() as newtab:
            gm.click()
        newtab.value.close()
        check(pg.evaluate("document.querySelector('details.ev').open") is False, "…clicking ✉ doesn't open the row")
        pg.evaluate("document.querySelector('details.ev').open = true"); pg.wait_for_timeout(400)
        check(pg.locator("details.ev[open] .ev-panel").count() == 1 and "Gmail" not in pg.locator("details.ev[open] .ev-panel").inner_text(),
              "the opened load has no ✉ Gmail any more")
        os.environ.get("SOFT_SHOT_PU") and pg.locator("#live").first.screenshot(path=os.environ["SOFT_SHOT_PU"] + "-gmail-today.png")
        pg.set_viewport_size({"width": 390, "height": 844}); pg.goto(BASE + "/today"); idle(); pg.wait_for_timeout(600)
        ph = pg.evaluate("""() => [...document.querySelectorAll('details.ev > summary')].map(s =>
            [Math.round(s.querySelector('.ev-st .st').getBoundingClientRect().x), Math.round(s.querySelector('.ev-gm').getBoundingClientRect().x)])""")
        check(ph and all(sx < gx for sx, gx in ph) and len({gx for _, gx in ph}) == 1, f"phone: the status first, then ✉ - lined up ({ph[:3]})")
        os.environ.get("SOFT_SHOT_PU") and pg.screenshot(path=os.environ["SOFT_SHOT_PU"] + "-gmail-phone.png")
        pg.set_viewport_size({"width": 1400, "height": 900})
        pg.goto(f"{BASE}/loads/{ll}"); idle()
        check(pg.locator(".head-acts a:has-text('✉ Gmail')").count() == 1, "the load page has ✉ Gmail")
        # ================================================================ v5.3.19: detention after paid; same load # in Needs review
        dt_load = mk(amy, "TST-DT", WS - timedelta(days=13), 1200, "DELTA BROKER")
        from app import lateextra
        OPEN = lateextra.next_open_week(amy, None)
        with db.conn() as c:
            xid = c.execute("""INSERT INTO load_extras (load_id, kind, amount, pay_week, source, factor, note)
                               VALUES (%s, 'Detention', 150, %s, 'ratecon', TRUE, 'revised rate con') RETURNING id""", (dt_load, OPEN)).fetchone()["id"]
        pg.goto(f"{BASE}/settlements?week={OPEN.isoformat()}&driver={amy}"); idle(); mark()
        lrow = pg.locator("tr.late-row")
        check(lrow.count() == 1 and "TST-DT" in lrow.inner_text() and "$150.00" in lrow.inner_text(), "Settlements: the TST-DT Detention line on its own")
        menu_click("tr.late-row", "button[data-show=share]")
        pan = pg.locator(f"#lx-{xid}")
        check(pan.is_visible() and pan.locator("[data-part=share]").is_visible(), "⋮ → What the driver gets: the panel opens under it")
        pan.locator("label:has(input[value=pct])").click(); pg.wait_for_timeout(150)
        os.environ.get("SOFT_SHOT_PU") and pg.locator("table.rev-table").screenshot(path=os.environ["SOFT_SHOT_PU"] + "-dt-settle.png")
        pan.locator("[data-part=share] button.primary").click(); idle()
        check(stayed() and "$135.00" in pg.locator("tr.late-row").inner_text(), "minus dispatch % → $135.00, no reload")
        pg.goto(f"{BASE}/factoring"); idle(); mark()
        check(pg.locator("#fx tr[data-fx]").count() == 1, "Factoring: 'Added after the load was uploaded' row")
        os.environ.get("SOFT_SHOT_PU") and pg.locator("#fx").screenshot(path=os.environ["SOFT_SHOT_PU"] + "-dt-factoring.png")
        pg.locator("#fx button[value=sent]").click(); idle()
        check(stayed() and pg.locator("#fx").count() == 0, "✓ Mark sent: gone from Ready, no reload")
        pg.goto(f"{BASE}/loads/{dt_load}"); idle()
        check(pg.locator("#late").count() == 1 and "Detention +$150.00" in pg.locator("#late").inner_text(), "load page: 'Added after it was paid'")
        os.environ.get("SOFT_SHOT_PU") and pg.locator("#late").screenshot(path=os.environ["SOFT_SHOT_PU"] + "-dt-load.png")
        with db.conn() as c:
            for pu_, amt in ((TODAY - timedelta(days=3), 900), (TODAY - timedelta(days=1), 950)):
                c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd) VALUES (%s, 'TST-TW', %s, %s, %s)""",
                          (bob, pu_, pu_ + timedelta(days=1), amt))
        pg.goto(f"{BASE}/loads?tab=review"); idle(); mark()
        tw = pg.locator("#twins")
        check(tw.count() == 1 and "TST-TW" in pg.locator(".twin-card").inner_text(), "Needs review: Same load # on 2 loads")
        os.environ.get("SOFT_SHOT_PU") and pg.locator(".twin-card").screenshot(path=os.environ["SOFT_SHOT_PU"] + "-twins.png")
        pg.locator(".twin-g", has_text="TST-TW").locator("button:has-text(\"They're different loads\")").click(); idle()
        check(stayed() and pg.locator(".twin-g", has_text="TST-TW").count() == 0, "They're different loads: gone, no reload")
        # ================================================================ v5.3.20: refreshes don't close the driver list
        with db.conn() as c:
            u20 = c.execute("INSERT INTO loads (bill_number, pickup_date, rate_usd) VALUES ('RF-1', %s, 0) RETURNING id", (money.today(),)).fetchone()["id"]
        pg.goto(f"{BASE}/loads?tab=unassigned"); idle(); pg.wait_for_timeout(3000)
        pg.evaluate("""() => { window.__live = document.getElementById('live'); window.__swaps = 0; window.__asked = 0;
                         document.body.addEventListener('htmx:afterSwap', e => { if (e.detail && e.detail.elt && e.detail.elt.id === 'live') window.__swaps++; });
                         document.body.addEventListener('htmx:beforeRequest', e => { if (e.detail && e.detail.elt && e.detail.elt.id === 'live') window.__asked++; }); }""")
        # a refresh already on its way, then the list is opened before it lands
        pg.evaluate(f"""() => {{ htmx.trigger(document.body, 'refresh');
                         document.querySelector("#live a[href='/loads/{u20}']").closest('tr').querySelector('.combo-btn').click(); }}""")
        pg.wait_for_timeout(1500)
        check(pg.locator(".combo-pop:not([hidden])").count() == 1 and pg.evaluate("window.__live === document.getElementById('live')"),
              "a refresh that was on its way doesn't close the driver list you just opened")
        asked0 = pg.evaluate("window.__asked")
        pg.keyboard.press("Escape"); pg.wait_for_timeout(200)
        if pg.locator(".combo-pop:not([hidden])").count():
            pg.locator("h1").first.click()
        pg.wait_for_timeout(2500)
        check(pg.locator(".combo-pop:not([hidden])").count() == 0 and pg.evaluate("window.__asked") > asked0,
              "…it comes right after the list is closed (5.3.21: and changes only what changed)")
        # a burst of real changes = one or two refreshes, not one a second
        pg.evaluate("window.__swaps = 0")
        for k in range(8):
            with db.conn() as c:
                c.execute("UPDATE loads SET rate_usd = %s WHERE id = %s", (k + 1, u20))
            time.sleep(0.5)
        pg.wait_for_timeout(3500)
        n_sw = pg.evaluate("window.__swaps")
        check(1 <= n_sw <= 3, f"8 changes in 4 seconds: {n_sw} refresh(es), at most one every 2.5 s")
        # nothing changed: no refresh at all
        pg.evaluate("window.__swaps = 0")
        for k in range(4):
            with db.conn() as c:
                c.execute("UPDATE drivers SET last_sync = now(), last_error = NULL")
                c.execute("UPDATE files SET name = name")
            time.sleep(0.5)
        pg.wait_for_timeout(3000)
        check(pg.evaluate("window.__swaps") == 0, "the Drive check touching every driver and PDF (nothing changed): no refresh")
        # ================================================================ v5.3.21: a refresh changes only what changed
        with db.conn() as c:
            ra, rb, rc_ = [c.execute("""INSERT INTO loads (bill_number, pickup_date, drop_date, rate_usd) VALUES (%s, %s, %s, %s) RETURNING id""",
                                     (b_, money.today(), money.today(), amt)).fetchone()["id"] for b_, amt in (("MO-A", 1100), ("MO-B", 1200), ("MO-C", 1300))]
            c.execute("INSERT INTO files (drive_file_id, name, status, load_id, via_unassigned) VALUES ('mo-x', 'mo.pdf', 'done', %s, TRUE)", (ra,))
        pg.goto(f"{BASE}/loads?tab=unassigned"); idle(); pg.wait_for_timeout(3000)
        def urow(lid):
            return pg.locator(f"#live tr[data-key='un-{lid}']")
        def upick(lid, name):
            urow(lid).locator(".combo-btn").click(); pg.wait_for_timeout(200)
            pg.locator(".combo-pop:not([hidden]) .combo-opt", has_text=name).first.click(); pg.wait_for_timeout(150)
        pg.evaluate(f"window.__rowB = document.querySelector(\"#live tr[data-key='un-{rb}']\"); window.__liveEl = document.getElementById('live')")
        upick(ra, "Amy")
        urow(ra).locator(".assign48 button.primary").click(); pg.wait_for_timeout(300)
        upick(rb, "Bob")                                              # the next load right away, not sent yet
        for k in range(3):                                            # the collector moving / renaming the PDF
            time.sleep(1.0)
            with db.conn() as c:
                c.execute("UPDATE files SET name = %s WHERE drive_file_id = 'mo-x'", (f"mo-{k}.pdf",))
        pg.wait_for_timeout(4000)
        with db.conn() as c:
            got_a = c.execute("SELECT driver_id FROM loads WHERE id = %s", (ra,)).fetchone()["driver_id"]
        check(got_a == amy and urow(ra).count() == 0, "assigned: that load's row is gone from Unassigned")
        check(pg.evaluate(f"window.__rowB === document.querySelector(\"#live tr[data-key='un-{rb}']\")")
              and "Bob Sample" in urow(rb).locator(".combo-val").inner_text(),
              "the next load's driver, picked but not sent yet, is still there after the refreshes (its row wasn't touched)")
        check(pg.evaluate("window.__liveEl === document.getElementById('live')"), "…the page's live part itself wasn't redrawn")
        with db.conn() as c:
            c.execute("UPDATE loads SET rate_usd = 1999 WHERE id = %s", (rc_,))
        pg.wait_for_timeout(4000)
        check("$1,999.00" in urow(rc_).inner_text() and pg.evaluate(f"window.__rowB === document.querySelector(\"#live tr[data-key='un-{rb}']\")")
              and "Bob Sample" in urow(rb).locator(".combo-val").inner_text(),
              "a changed load: only its row is redrawn (the other row keeps the picked driver)")
        with db.conn() as c:
            rd = c.execute("INSERT INTO loads (bill_number, pickup_date, drop_date, rate_usd) VALUES ('MO-D', %s, %s, 900) RETURNING id",
                           (money.today(), money.today())).fetchone()["id"]
        pg.wait_for_timeout(4000)
        check(urow(rd).count() == 1 and pg.evaluate(f"window.__rowB === document.querySelector(\"#live tr[data-key='un-{rb}']\")"),
              "a new load: one new row comes in, the others stay as they are")
        upick(rc_, "Amy"); urow(rc_).locator(".assign48 button.primary").click(); pg.wait_for_timeout(1500)
        with db.conn() as c:
            got_c = c.execute("SELECT driver_id FROM loads WHERE id = %s", (rc_,)).fetchone()["driver_id"]
        check(got_c == amy, "a redrawn row's buttons still work (Assign on it)")
        urow(rd).locator(".combo-btn").click(); pg.wait_for_timeout(300)
        check(pg.locator(".combo-pop:not([hidden]) .combo-opt", has_text="Bob").count() >= 1, "…the new row's driver picker opens with the drivers")
        pg.keyboard.press("Escape"); pg.wait_for_timeout(150)
        # Today: an open load stays open while another one changes
        pg.goto(f"{BASE}/today"); idle(); pg.wait_for_timeout(2500)
        pg.evaluate("document.querySelector('details.ev').open = true; window.__ev = document.querySelector('details.ev')")
        with db.conn() as c:
            c.execute("UPDATE loads SET rate_usd = rate_usd + 1 WHERE bill_number = 'TST-A1'")
            c.execute("UPDATE loads SET broker_name = 'CHANGED BROKER' WHERE id = %s", (rd,))
        pg.wait_for_timeout(4000)
        check(pg.evaluate("window.__ev === document.querySelector('details.ev') && window.__ev.open"),
              "Today: the opened load stays open (not redrawn) while others change")
        # ================================================================ v5.3.22: our own load
        pg.goto(f"{BASE}/loads/new"); idle()
        own_box = pg.locator(".nl-own-box")
        check(not own_box.is_visible() and not pg.locator("input[name=stop_po_0]").is_visible(), "New load: the own-load fields are hidden until the box is ticked")
        pg.locator("input[name=own_load]").check(); pg.wait_for_timeout(150)
        check(own_box.is_visible() and pg.locator("input[name=cust_name]").is_visible() and pg.locator("input[name=stop_po_0]").is_visible(),
              "…'Our own load - we are the broker' shows customer, commodity… and PO / phone on each stop")
        pg.fill("input[name=bill]", "OWN-77"); pg.fill("input[name=rate]", "1500"); pg.fill("input[name=cust_name]", "Made Up Foods Inc")
        pg.fill("input[name=commodity]", "Dry groceries")
        pg.fill("input[name=stop_name_0]", "Made Up DC"); pg.fill("input[name=stop_addr_0]", "1 Test Rd, Testville, TX 75001")
        pg.fill("input[name=stop_date_0]", money.today().isoformat()); pg.fill("input[name=stop_po_0]", "PO 55")
        pg.locator("[data-stop-add]").click(); pg.wait_for_timeout(100)
        last = pg.locator("[data-stop]").last
        last.locator("input[name^=stop_name_]").fill("Sample Store"); last.locator("input[name^=stop_addr_]").fill("2 Test St, Mockburg, KS 66101")
        last.locator("input[name^=stop_date_]").fill(money.today().isoformat())
        pg.locator(".nl-actions button[value=create]").click(); pg.wait_for_url(re.compile(r"/loads/\d+$")); idle()
        check(pg.locator("a.btn", has_text="📄 RC").count() == 1 and pg.locator("a.btn", has_text="📄 BOL D1").count() == 1
              and pg.locator("a.btn", has_text="📄 Invoice").count() == 1, "load page: 📄 RC · 📄 BOL D1 · 📄 Invoice")
        for nm in ("📄 RC", "📄 BOL D1", "📄 Invoice"):
            href = pg.locator("a.btn", has_text=nm).first.get_attribute("href")
            rsp = pg.request.get(BASE + href)
            check(rsp.status == 200 and rsp.headers.get("content-type") == "application/pdf" and rsp.body()[:4] == b"%PDF", f"…{nm} opens a PDF")
        # ================================================================ v5.3.23: Fleet → Trucks / Trailers
        with db.conn() as c:
            k1 = c.execute("INSERT INTO trucks (unit_number, plate) VALUES ('K-701', 'CO-7') RETURNING id").fetchone()["id"]
            k2 = c.execute("INSERT INTO trucks (unit_number) VALUES ('K-TYPO') RETURNING id").fetchone()["id"]
            c.execute("INSERT INTO truck_assignments (driver_id, truck_id, start_date) VALUES (%s, %s, %s)", (amy, k1, money.today()))
        pg.goto(f"{BASE}/fleet/trucks"); idle(); mark()
        pg.locator(f"#truck-{k1} summary.dots").click(); pg.wait_for_timeout(150)
        pg.locator(f"#truck-{k1} .row-menu-pop button[data-show=edit]").click(); pg.wait_for_timeout(150)
        pg.fill(f"#truck-form-{k1} input[name=mpg]", "6.9"); pg.click(f"#truck-form-{k1} button.primary"); idle(); pg.wait_for_timeout(600)
        with db.conn() as c:
            mpg = c.execute("SELECT mpg FROM trucks WHERE id = %s", (k1,)).fetchone()["mpg"]
        toast_txt = " ".join(pg.eval_on_selector_all(".toast, main > .flash", "els => els.map(e => e.innerText)"))
        check(stayed() and mpg is not None and float(mpg) == 6.9 and "check the connection" not in toast_txt,
              "Trucks: ⋮ → Edit → Save saves (no 'check the connection'), in place")
        pg.fill(".fl-q", "k-701"); pg.wait_for_timeout(100)
        check(pg.locator(f"#truck-{k1}").is_visible() and not pg.locator(f"#truck-{k2}").is_visible(), "…the search box filters the lines")
        pg.fill(".fl-q", "")
        pg.locator(f"#truck-{k2} summary.dots").click(); pg.locator(f"#truck-{k2} .row-menu-pop button[data-show=del]").click(); pg.wait_for_timeout(150)
        pg.locator(f"#tp-{k2} [data-part=del] button.danger").click(); idle(); pg.wait_for_timeout(500)
        check(stayed() and pg.locator(f"#truck-{k2}").count() == 0, "…a never-used truck: 🗑 Delete removes it")
        pg.locator(f"#truck-{k1} summary.dots").click(); pg.locator(f"#truck-{k1} .row-menu-pop button[data-show=retire]").click(); pg.wait_for_timeout(150)
        pg.locator(f"#tp-{k1} [data-part=retire] button.primary").click(); idle(); pg.wait_for_timeout(500)
        check(pg.locator(f"#truck-{k1}").count() == 0, "…a used one: Retire takes it off Active")
        pg.locator(".fl-show a", has_text="Retired").click(); idle(); pg.wait_for_timeout(400)
        check(stayed() and pg.locator(f"#truck-{k1}").count() == 1 and "show=retired" in pg.url, "…Retired shows it (in place)")
        pg.locator(f"#truck-{k1} summary.dots").click(); pg.locator(f"#truck-{k1} .row-menu-pop button", has_text="Bring back").click(); idle()
        with db.conn() as c:
            back_on = c.execute("SELECT active FROM trucks WHERE id = %s", (k1,)).fetchone()["active"]
        check(back_on, "…↩ Bring back")
        pg.goto(f"{BASE}/fleet/trailers"); idle()
        tr0 = pg.locator("#fl-trailers tr.fl-row").first
        if tr0.count():
            tr0.locator("button[data-show=give]").click(); pg.wait_for_timeout(150)
            check(pg.locator("#fl-trailers tr.row-panel:not([hidden]) [data-part=give]").is_visible(), "Trailers: Give to driver… opens its box")
        else:
            check(pg.locator(".fl-bar .fl-q").count() == 1, "Trailers: filter and search are there")
        # ================================================================ v5.4.0: Send to OTR box (a fake OTR) + Brokers
        import httpx as _hx
        from app import otr as _otr
        os.environ.update(OTR_USERNAME="carrier-test", OTR_PASSWORD="not-real", OTR_SUBSCRIPTION_KEY="not-real-key", OTR_ENV="stage")
        _otr._http = lambda m, u, **k: _hx.Response(200, json=({"access_token": "t"} if u.endswith("/auth/token") else {"message": "Approved"}),
                                                    request=_hx.Request(m, u))
        pg.goto(f"{BASE}/factoring"); idle(); mark()
        frow = pg.locator("tr.fact-row").first
        frow.locator("summary.dots").click(); pg.wait_for_timeout(150)
        frow.locator("button[data-show=otr]").click(); pg.wait_for_timeout(1500)
        box = pg.locator("[data-otr-body] .otr-box")
        check(stayed() and box.count() == 1 and box.locator("input[name=PoNumber]").count() == 1 and "STAGE" in box.inner_text(),
              "Factoring ⋮ → Send to OTR: the box opens under the load (fields filled in, STAGE)")
        box.locator("input[name=InvoiceAmount]").press("Enter"); pg.wait_for_timeout(300)
        check(stayed() and box.count() == 1, "…Enter in a field doesn't send")
        pg.goto(f"{BASE}/brokers"); idle(); mark()
        check(pg.locator("#br-list tr[data-key]").count() >= 1, "Brokers: the list from the loads")
        pg.locator("#br-list a").first.click(); idle()
        check(pg.locator("#br-loads tr[data-q]").count() >= 1 and "/brokers/" in pg.url, "…a broker opens with its loads")
        check(not errors, f"no script errors {errors[:3]}")
        br.close()
finally:
    srv.should_exit = True

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
