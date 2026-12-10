"""
v5.0.1 tests: phone fixes - room for the iPhone status bar, 16px fields (no zoom on tap), no double-tap zoom,
maximum-scale=1, Face ID only on phones, search list inside the menu drawer, pull down to refresh, Caddyfile without the
IP rule. Computers unchanged.
Run:  DATABASE_URL=... python -m tests.test_v501
"""
import os
import re
import sys
from pathlib import Path

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test-secret")

ROOT = Path(__file__).resolve().parent.parent
CSS = (ROOT / "app/static/style.css").read_text()
CUR = "5.4.8"   # the current version (5.0.1 tests keep running on later versions)
JS = (ROOT / "app/static/app.js").read_text() + (ROOT / "app/static/ptr.js").read_text()   # v5.1: pull-to-refresh moved to ptr.js
PK = (ROOT / "app/static/passkey.js").read_text()
SW = (ROOT / "app/static/sw.js").read_text()
CADDY = (ROOT / "Caddyfile").read_text()
TPL = {n: (ROOT / "app/templates" / n).read_text() for n in ("base.html", "login.html", "account.html")}
FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def phone_blocks(css: str) -> str:
    """Everything inside @media (max-width: 760px) { ... } blocks (balanced braces)."""
    out = []
    for m in re.finditer(r"@media \(max-width: 760px\) \{", css):
        i, depth = m.end(), 1
        while depth and i < len(css):
            depth += {"{": 1, "}": -1}.get(css[i], 0)
            i += 1
        out.append(css[m.end():i - 1])
    return "\n".join(out)


V501 = CSS[CSS.index("/* --- v5.0.1 phone fixes"):]
PHONE = phone_blocks(V501)

# ------------------------------------------------------------------ status bar
check(re.search(r"\.topbar \{[^}]*height: calc\(52px \+ env\(safe-area-inset-top\)\)[^}]*padding-top: env\(safe-area-inset-top\)", PHONE),
      "phone top bar leaves room for the iPhone status bar")
check("html.side-drawer .sidenav { padding-top: calc(8px + env(safe-area-inset-top))" in PHONE, "the menu drawer too")
check(".login-page { padding-top: calc(16px + env(safe-area-inset-top))" in PHONE, "and the sign-in page")
check("safe-area-inset-top" not in re.sub(r"@media \(max-width: 760px\) \{.*", "", V501, flags=re.S).replace(".ptr {", ""),
      "outside phone width nothing new uses the status-bar room (computers unchanged)")

# ------------------------------------------------------------------ no zoom
check(re.search(r"input:not\(\[type=checkbox\]\)[^{]*, textarea, select \{ font-size: 16px; \}", PHONE),
      "every field 16px on phones (no zoom when tapped)")
smaller = []
for sel, body in re.findall(r"([^{}]+)\{([^{}]*)\}", phone_blocks(CSS)):
    if re.search(r"(^|[\s,>])(input|textarea|select)\b", sel) and not re.search(r"checkbox|radio|range", sel):
        m = re.search(r"font-size:\s*(\d+(?:\.\d+)?)px", body)
        if m and float(m.group(1)) < 16:
            smaller.append(sel.strip())
check(not smaller, "no phone rule makes a field smaller than 16px" + (": " + ", ".join(smaller) if smaller else ""))
check("html { touch-action: manipulation; }" in V501, "no double-tap zoom")
for n in ("base.html", "login.html"):
    check('content="width=device-width, initial-scale=1, maximum-scale=1, viewport-fit=cover"' in TPL[n]
          and "user-scalable=no" not in TPL[n], f"{n}: maximum-scale=1 (pinch zoom still allowed)")

# ------------------------------------------------------------------ Face ID only on phones
check("(pointer: coarse)" in PK and "maxTouchPoints" in PK and "isUserVerifyingPlatformAuthenticatorAvailable" in PK,
      "passkey.js: Face ID only on a touch screen with its own Face ID / Touch ID")
check(re.search(r"if \(!touch\) return;", PK), "computers: nothing about Face ID is shown")
check(TPL["login.html"].count("data-phone-only hidden") == 2, "sign-in page: 'or' line and Face ID button hidden until a phone shows them")
check('<section class="card" data-phone-only hidden>' in TPL["account.html"] and "data-passkey-add data-passkey-only data-phone-only hidden" in TPL["account.html"],
      "My account: Face ID card hidden until a phone shows it")

# ------------------------------------------------------------------ search in the drawer
check(".gs-pop { position: absolute; left: -1px; right: -1px; width: auto; top: calc(100% + 6px); }" in PHONE,
      "phone: the search list opens inside the menu drawer, as wide as the search box")
check("visualViewport" in JS and "vv.offsetTop + vv.height" in JS, "the list stops above the keyboard")

# ------------------------------------------------------------------ pull to refresh
p = JS[JS.index("// v5.0.1: pull down to refresh"):]
check("display-mode: standalone" in p and "navigator.standalone" in p and "(pointer: coarse)" in p,
      "pull to refresh only in the home-screen app on a phone")
check("side-drawer" in p and ".gs-pop:not([hidden])" in p and "dialog[open]" in p and "input, textarea, select" in p,
      "not while the menu, the search list, a pop-up or a field is in use")
check("location.reload()" in p and "Release to refresh" in p and "MARK = 70" in p, "pull past the mark and let go -> the page loads again")
check("overscroll-behavior-y: none" in V501, "no rubber-band bounce at the top in the app")

# ------------------------------------------------------------------ versions + Caddy
for n in ("base.html", "login.html", "account.html"):
    vs = set(re.findall(r"/static/(?:style\.css|app\.js|passkey\.js)\?v=([0-9.]+)", TPL[n]))
    check(vs == {CUR}, f"{n}: CSS/JS at ?v={CUR}")
check(f"ft-static-{CUR}" in SW and f"style.css?v={CUR}" in SW and f"app.js?v={CUR}" in SW and f"passkey.js?v={CUR}" in SW,
      "service worker caches the 5.0.1 files under a new name (old cache dropped)")
check("remote_ip" not in CADDY and "Not available yet" not in CADDY and "reverse_proxy web:8000" in CADDY,
      "Caddyfile: the IP rule is gone; the app's own sign-in protects it")

# ------------------------------------------------------------------ the pages as the app sends them
if os.environ.get("DATABASE_URL"):
    from fastapi.testclient import TestClient

    from app.web import app
    from tests._auth import login

    with TestClient(app) as cl:
        r = cl.get("/login")
        check(r.status_code == 200 and "maximum-scale=1" in r.text and f"style.css?v={CUR}" in r.text, "sign-in page served with the current version")
        check(re.search(r'data-passkey-login data-passkey-only data-phone-only hidden', r.text), "sign-in page: Face ID button starts hidden")
        login(cl)
        r = cl.get("/today")
        check(r.status_code == 200 and f"app.js?v={CUR}" in r.text and "maximum-scale=1" in r.text, "pages served with the current version")
        a = cl.get("/account").text
        check('<section class="card" data-phone-only hidden>' in a, "My account: Face ID card starts hidden")
        css = cl.get(f"/static/style.css?v={CUR}")
        check(css.status_code == 200 and "v5.0.1 phone fixes" in css.text, "the new style sheet is served")
else:
    print("(no DATABASE_URL - skipped the served-page checks)")

print()
if FAILS:
    print(f"{len(FAILS)} FAILED")
    sys.exit(1)
print("ALL V5.0.1 TESTS PASSED")
