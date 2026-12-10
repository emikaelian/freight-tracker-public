"""
v5.3.21 tests (owner, 11/14): a live refresh changes only what changed. The page keeps the last server copy of #live and
compares the new one with it: unchanged parts are not touched (a driver picked but not sent, an open list or row stays),
a changed row is redrawn alone, a new row put in, a gone row taken out. The browser check (tests/soft_browser_check.py)
clicks it through; here: the pieces are in place and the rows have keys.

    DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/t_v5321 python -m tests.test_v5321
"""
import os
import sys

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")

from app import driverapp  # noqa: E402

FAILS = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


js = open("app/static/app.js").read()
check("function patch(live, oS, nS)" in js and "if (oS.outerHTML === nS.outerHTML) return live;" in js,
      "a part that is the same on the server is not touched")
check("d.shouldSwap = false;" in js and "top = patch(live, snap.html, nl)" in js and "snap = { el: top, html: nl };" in js,
      "a refresh compares the new server copy with the last one, not the whole part swapped")
check("takeSnap();" in js and "window.ftLiveSnap = takeSnap;" in js and "if (window.ftLiveSnap) window.ftLiveSnap();" in js,
      "the server copy is taken at page load and after an in-place page change, before the pickers are built")
check("snap.el !== live" in js and "pending = nl" in js, "no copy (another page's part): the whole part, as before")
check("function patchSelect(live, oS, nS)" in js and "picked && Array.prototype.some.call(live.options" in js,
      "a dropdown's new choices come in, a choice not sent yet stays")
check(".replace(/\\s+/g, ' ').trim()" in js, "the spaces between rows don't count as a change")
check("return swapOne(live, nS);                                           // a script rebuilt it" in js,
      "a part a script rebuilt is redrawn whole (safe fallback)")
check("navFrom(doc);" in js and "htmx.process(n)" in js and "ftMorph: true" in js,
      "menu numbers updated, new parts get their buttons working, the page's after-refresh code runs")
check("if (!window.ftIdle()) { d.shouldSwap = false; held = true; return; }" in js, "an open list / menu / panel still holds the refresh (5.3.20)")
check("DEBUG" not in js, "no debugging left in app.js")

un = open("app/templates/_unassigned.html").read()
rv = open("app/templates/_review.html").read()
check('data-key="un-{{ l.id }}"' in un, "Unassigned rows have a key")
check('<tr data-key="rv-{{ l.id }}">' in rv and 'data-key="tw-{{ g.bill_number }}-{{ g.loads[0].id }}"' in rv, "Needs review rows have a key")

V = driverapp.VERSION
check(tuple(map(int, V.split("."))) >= (5, 3, 21) and f"?v={V}" in open("app/templates/base.html").read()
      and f"ft-static-{V}" in open("app/static/sw.js").read(), "version 5.3.21 or later")

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
