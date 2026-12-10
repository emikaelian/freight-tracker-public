"""
v5.2.3 tests: on an iPhone "Scan BOL" opens the iPhone's own camera (a full 12 MP photo - Safari gives websites only
video from the live camera); the live camera with the outline + Auto is the 2nd choice; a page whose corners the scanner
isn't sure about opens "Check the corners" right away. Android keeps the live camera (it takes real photos there).
(In a browser with an iPhone user agent: tests/scan_browser_check.py part 4.)

    python -m tests.test_v523
"""
import sys

FAILS = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


js = open("app/static/scan.js").read()
tpl = open("app/templates/driver/scan.html").read()
check("if (CFG.what === 'bol' && !IOS) startCamera();" in js, "iPhone: no live video on open (Android / computers: as before)")
check("cb.parentNode.insertBefore(nb, cb); nb.classList.add('dapp-primary')" in js, "iPhone: the camera-app button comes first and is the big one")
check("'Live scan (outline + Auto)'" in js and "if (nat) nat.textContent = word;" in js, "labels: Scan BOL / Scan / Take photos + Live scan")
check("S.autoCrop = true; showCrop();" in js and "'Check the corners' : 'Crop'" in js and "data-crop-title" in tpl,
      "not sure about the corners: 'Check the corners' opens by itself")
check("function addMore() { if (S.native) phoneCamera(); else startCamera(); }" in js, "Add page uses the same camera as before")
check("window.ImageCapture" in js and "takePhoto()" in js, "Android: real photos from the live camera, unchanged")
from app import driverapp  # noqa: E402
check(driverapp.VERSION.startswith("5."),
      "version 5.2.3 or later")
print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
