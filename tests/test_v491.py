"""
v4.9.1 tests: one dropdown style on every page (board BR). The shared `select` rule sets the look; page rules may set only
the width (or flex / colours of the preloaded warning) - never the font, size, padding, height or border.
Run:  python -m tests.test_v491   (no database needed)
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CSS = (ROOT / "app/static/style.css").read_text()
BASE = (ROOT / "app/templates/base.html").read_text()


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        raise SystemExit(1)


i = CSS.index("/* v4.9.1 board BR")
shared, before = CSS[i:], CSS[:i]
m = re.search(r"\nselect \{([^}]*)\}", shared)
check(m is not None, "one shared select rule")
rule = m.group(1)
for want in ("appearance: none", "font-size: 14px", "font-weight: 400", "height: 36px", "border-radius: 8px", "background-image: url("):
    check(want in rule, f"shared rule: {want}")
check("select:hover" in shared and "select:focus" in shared and "select:disabled" in shared, "hover / clicked / greyed states")
check(shared.count("prefers-color-scheme: dark") >= 1 and "select.preloaded" in shared, "dark mode + preloaded warning arrow")

BANNED = re.compile(r"(^|;|\{)\s*(font|font-size|font-family|padding|padding-[a-z]+|height|min-height|border|border-radius|background|line-height)\s*:")
flat = re.sub(r"/\*.*?\*/", "", before, flags=re.S)
bad = []
for sel, body in re.findall(r"([^{}]+)\{([^{}]*)\}", flat):
    parts = [p.strip() for p in sel.split(",")]
    if not any(re.search(r"(^|[\s>+~])select\b", p) and "user-select" not in p for p in parts):
        continue
    if not any(re.search(r"(^|[\s>+~])select\b", p) for p in parts if not p.startswith("input")):
        continue
    for decl in body.split(";"):
        if BANNED.search(";" + decl) and not decl.strip().startswith(("border-color", "background-color")):
            # the old global "input, select" rules come before the shared one and are overridden by it - allowed
            if all(re.fullmatch(r"(input|select|textarea)(:focus)?", p) for p in parts):
                continue
            bad.append(f"{sel.strip()} {{ {decl.strip()} }}")
check(not bad, "no page rule sets a dropdown's font / size / padding / border" + ("" if not bad else ":\n  " + "\n  ".join(bad)))
import re as _re  # noqa: E402
_v = _re.search(r"style\.css\?v=(\d+)\.(\d+)(?:\.(\d+))?", BASE)
check(_v and tuple(int(x or 0) for x in _v.groups()) >= (4, 9, 1), "CSS version bumped (4.9.1 or later)")
print("ALL V4.9.1 TESTS PASSED")
