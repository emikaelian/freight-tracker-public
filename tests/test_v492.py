"""
v4.9.2 tests: every dropdown opens the picker list (board BS). The page script turns each <select> into a picker; the
server gives the grey lines and tags: /pickers.json (drivers: truck # + where; trucks: Free / In use), the paid date and
Paid / Sent / Not paid on weeks, the dates of report periods, the last amount of each deduction.
Run:  DATABASE_URL=postgresql://... python -m tests.test_v492
"""
import os
import re
import tempfile
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols492-")
for _k in ("GEMINI_API_KEY", "MAPS_PROVIDER", "SMS_URL", "TEST_MODE", "BOL_WATCH_FOLDER_ID", "TELEGRAM_BOT_TOKEN", "MAIL_USER"):
    os.environ.pop(_k, None)

from app import db, money  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        raise SystemExit(1)


# ---- the page script and the look (no database)
JS = (ROOT / "app/static/app.js").read_text()
CSS = (ROOT / "app/static/style.css").read_text()
check("function enhanceSelect(sel)" in JS and "MutationObserver" in JS, "app.js turns every <select> into a picker, also ones added later")
check("var SEL_SEARCH = 7" in JS and "q.hidden = !many" in JS, "search box only when more than 7 choices")
check("dispatchEvent(new Event('change', { bubbles: true }))" in JS, "a pick fires change, so autosubmit / onchange / filters work as before")
check("data-native" in JS and "sel.multiple" in JS, "<select data-native> and multi-selects stay the browser's own")
check("q.setAttribute('form', 'ft-no-form')" in JS, "the search box is not part of the page's form")
check("select.sel-native" in CSS and ".combo.combo-sel" in CSS and ".o-tag.blue" in CSS, "styles: hidden real select, picker box, blue tag")
check(re.search(r"\.combo-btn \{ min-height: 36px;[^}]*border: 1px solid #d4d4d8", CSS) is not None, "old pickers get the 4.9.1 closed box")
for page_rule in (".tot-form select, .tot-form .combo-sel", ".filters48 select, .filters48 input[type=date], .filters48 .combo-sel",
                  ".fact-filters select, .fact-filters .combo-sel"):
    check(page_rule in CSS, f"page width rule carried over: {page_rule}")
import re as _re  # noqa: E402
_v = _re.search(r"app\.js\?v=(\d+)\.(\d+)(?:\.(\d+))?", (ROOT / "app/templates/base.html").read_text())
check(_v and tuple(int(x or 0) for x in _v.groups()) >= (4, 9, 2), "CSS/JS version bumped (4.9.2 or later)")

# ---- server: grey lines and tags
db.init_schema()
T = money.today()
with db.conn() as c:
    c.execute("TRUNCATE settlements, settlement_lines, bols, stops, loads, files, drivers, trucks RESTART IDENTITY CASCADE")
    c.execute("INSERT INTO settings (key, value) VALUES ('board_start', '2020-01-01') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
    d1 = c.execute("INSERT INTO drivers (name, folder_id) VALUES ('Test Able', 'f-a') RETURNING id").fetchone()["id"]
    t1 = c.execute("INSERT INTO trucks (unit_number) VALUES ('T-77') RETURNING id").fetchone()["id"]
    c.execute("INSERT INTO trucks (unit_number) VALUES ('T-88')")
    c.execute("INSERT INTO truck_assignments (truck_id, driver_id, start_date) VALUES (%s, %s, %s)", (t1, d1, T - timedelta(days=30)))

W2 = money.default_week() - timedelta(days=14)
money.add_line(d1, W2, "deduction", label="Insurance", amount=Decimal("315.00"))
money.add_line(d1, W2 - timedelta(days=7), "deduction", label="Insurance", amount=Decimal("300.00"))
money.add_line(d1, W2, "deduction", label="Tollways", amount=Decimal("46.75"))
money.mark_paid(d1, W2)
last = money.last_deductions(d1)
check(last.get("Insurance") == Decimal("315.00") and last.get("Tollways") == Decimal("46.75"), f"last amount of each deduction ({last})")

from fastapi.testclient import TestClient  # noqa: E402

from app.web import app  # noqa: E402
cl = TestClient(app)
r = cl.get("/pickers.json", follow_redirects=False)
check(r.status_code in (302, 303, 307, 401), "pickers.json needs the login")
from tests._auth import login as _login  # v5.0: email + password, then the authenticator code
_login(cl)
j = cl.get("/pickers.json").json()
check("T-77" in j["drivers"].get(str(d1), {}).get("sub", ""), f"driver's grey line has his truck # ({j['drivers'].get(str(d1))})")
tk = {v["sub"]: v for v in j["trucks"].values()}
check(any(v["tag"] == "In use" for v in j["trucks"].values()) and any(v["tag"] == "Free" for v in j["trucks"].values()), "trucks: In use / Free")

h = cl.get(f"/settlements/totals?driver={d1}").text
check(f'value="{W2.isoformat()}" data-sub="paid Wed {W2 + timedelta(days=9):%m/%d}" data-tag="Paid" data-tone="ok"' in h,
      "Totals weeks: paid date + Paid tag")
check('data-tag="Not paid"' in h, "a week not marked paid says so")
h = cl.get("/reports").text
mon = T - timedelta(days=T.weekday())
check(re.search(r'value="week" selected data-sub="' + f'{mon:%m/%d} – {mon + timedelta(days=6):%m/%d}', h) is not None, "report periods: the dates as the grey line")
h = cl.get(f"/settlements?driver={d1}&week={money.default_week().isoformat()}").text
check('data-sub="last: $315.00">Insurance</option>' in h, "＋ deduction: last amount as the grey line")
h = cl.get(f"/drivers/{d1}").text
check('data-sub="paid Wed' in h, "driver page escrow weeks: paid date as the grey line")
print("ALL V4.9.2 TESTS PASSED")
