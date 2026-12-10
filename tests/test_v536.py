"""
v5.3.6 tests: Settlements - the drivers column is as tall as the screen, the names scroll inside it and the Send & pay /
Mark paid bar stays in sight at its bottom (checked in a real browser with 20 drivers by hand; here: the page and CSS).
All data is made up.

    DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/t_v536 python -m tests.test_v536
"""
import os
import re
import sys
import tempfile

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ["BOL_DIR"] = tempfile.mkdtemp(prefix="bols536-")
for _k in ("GEMINI_API_KEY", "MAPS_PROVIDER", "SMS_URL", "TEST_MODE", "BOL_WATCH_FOLDER_ID", "TELEGRAM_BOT_TOKEN", "MAIL_USER"):
    os.environ.pop(_k, None)

exec(open("tests/test_v535.py").read().split("sent = []")[0].split('"""', 2)[2])  # the same made-up drivers + loads
from app import driverapp  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from app.web import app  # noqa: E402
from tests._auth import login as _login  # noqa: E402
cl = TestClient(app, headers={"Origin": "http://testserver"})
_login(cl)
h = cl.get(f"/settlements?week={WS.isoformat()}&driver={amy}").text
aside = h[h.index('<aside class="card s48-list settle-list'):h.index("</aside>")]
scroll = aside[aside.index('<div class="drv-scroll">'):aside.index("data-drv-bar")]
check(scroll.count('class="dsel"') == 3 and "Tick all open checks" in scroll, "the names (and Tick all) are inside the scrolling part")
check(aside.index("data-drv-bar") > aside.index('<div class="drv-scroll">') and "Week total:" in aside[aside.index("data-drv-bar"):],
      "the bar and the week total come after it, at the bottom of the column")
css = open("app/static/style.css").read()
check(re.search(r"\.settle-list \{ display: flex; flex-direction: column; max-height: calc\(100vh - 24px\)", css) and
      ".settle-list .drv-scroll { flex: 1 1 auto; min-height: 0; overflow-y: auto;" in css and
      ".settle-list .drv-bar { position: sticky; bottom: 10px;" in css, "CSS: column = screen height, names scroll, bar sticks to the bottom")
V = driverapp.VERSION
check(V.startswith("5.") and f"?v={V}" in open("app/templates/base.html").read()
      and f"ft-static-{V}" in open("app/static/sw.js").read(), "version 5.3.6 or later")
print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
