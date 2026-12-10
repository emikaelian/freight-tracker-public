"""
v5.2.2 tests: the page finder is a small neural network (DocCornerNet, MIT, ~2 MB) running on the phone through a
minimal ONNX Runtime (~1.5 MB), both served by the app; its corners are then put exactly on the paper's edges; when it
isn't sure, the driver is asked to check the corners. (The real thing in a browser: tests/scan_browser_check.py.)

    DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/t_v522 python -m tests.test_v522
"""
import os
import sys

os.environ.setdefault("ADMIN_PASSWORD", "pw")
os.environ.setdefault("SECRET_KEY", "test")
os.environ.setdefault("ADMIN_USER", "admin")

from fastapi.testclient import TestClient  # noqa: E402

from app import db, driverapp  # noqa: E402
from app.web import app  # noqa: E402

FAILS = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


V = "app/static/vendor/doccorner/"
files = {"doccornernet_lean.ort": 1_500_000, "ort-wasm-simd-threaded.wasm": 1_000_000, "ort-wasm-simd-threaded.mjs": 5_000,
         "scanic-mlDetector.js": 2_000, "scanic-ort.wasm.min.js": 20_000, "LICENSE": 500, "MODEL_CARD.md": 1_000}
for f, size in files.items():
    check(os.path.getsize(V + f) > size, f"vendored in the app: {f}")
check("MIT License" in open(V + "LICENSE").read(), "MIT licensed (scanic / scanic-ml)")
check(sum(os.path.getsize(V + f) for f in files) < 4_000_000, "the network + its runtime stay under 4 MB")

db.init_schema()
cl = TestClient(app)
r = cl.get("/static/vendor/doccorner/ort-wasm-simd-threaded.wasm")
check(r.status_code == 200 and r.headers["content-type"] == "application/wasm", "the runtime is served as WebAssembly")
r = cl.get("/static/vendor/doccorner/ort-wasm-simd-threaded.mjs")
check(r.status_code == 200 and "javascript" in r.headers["content-type"], "its loader is served as JavaScript (needed to import it)")
check(cl.get("/static/vendor/doccorner/doccornernet_lean.ort").status_code == 200, "the model is served")

js = open("app/static/scan.js").read()
tpl = open("app/templates/driver/scan.html").read()
sw = open("app/static/sw.js").read()
check("'ml': '/static/vendor/doccorner/'" in tpl and "import(CFG.ml + 'scanic-mlDetector.js')" in js and "numThreads: 1" in js,
      "the scanner loads the network from the app, one thread (no special server headers needed)")
check("function refineQuad" in js and "function refineOnce" in js and "support >= 155" in js and "convex(r.q)" in js,
      "corners are put on the paper's edges; sure only when all 4 sides line up; a sanity check")
check("return classic(c)" in js and "function findQuad" in js, "old phones (no network): the older edge finder is still there")
check("'Check corners'" in js and "p.sure" in js, "not sure -> 'Check the corners' on the page")
check("/static/vendor/doccorner/" in sw and "VENDOR" in sw, "the phone keeps the network across app versions")
check(driverapp.VERSION.startswith("5."),
      "version 5.2.2 or later")

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
