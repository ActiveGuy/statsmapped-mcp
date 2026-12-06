"""
#5609: a ratchet. Every mcp-server/tests/test_*.py must import the shared net guard and activate it at module top
(a `net_guard.activate()` line at column 0), so no test can reach the live API or send a usage beacon, and a
conftest.py must activate it for pytest runs.

PURE: reads source text only.

Run:
    python mcp-server/tests/test_net_guard_wired.py
or
    python -m pytest mcp-server/tests/test_net_guard_wired.py -v
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import net_guard  # noqa: E402

net_guard.activate()

HERE = Path(__file__).resolve().parent
IMPORT_RE = re.compile(r"^import net_guard\b", re.M)
ACTIVATE_RE = re.compile(r"^net_guard\.activate\(\)", re.M)

failures: list[str] = []


def check(label: str, condition: bool, detail: str = "") -> None:
    if not condition:
        failures.append(f"{label}{': ' + detail if detail else ''}")


def unwired() -> list[str]:
    bad = []
    for path in sorted(HERE.glob("test_*.py")):
        text = path.read_text(encoding="utf-8")
        if not (IMPORT_RE.search(text) and ACTIVATE_RE.search(text)):
            bad.append(path.name)
    return bad


def main() -> int:
    check("at least one test_*.py exists", bool(list(HERE.glob("test_*.py"))))
    bad = unwired()
    check("every test_*.py imports net_guard and calls net_guard.activate() at module top", not bad,
          f"{len(bad)} not wired: {', '.join(bad)}")
    conftest = HERE / "conftest.py"
    text = conftest.read_text(encoding="utf-8") if conftest.exists() else ""
    check("conftest.py activates the guard for pytest", bool(ACTIVATE_RE.search(text)),
          "conftest.py missing or does not call net_guard.activate()")

    if failures:
        print(f"FAILURES ({len(failures)}):")
        for f in failures:
            print("  -", f)
        return 1
    print("PASS: test_net_guard_wired (every test_*.py and conftest.py activate the net guard)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
