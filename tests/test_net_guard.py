"""
#5861: the shared net guard. Once `net_guard.activate()` runs, an unpatched `server.server.call_tool` that tries the
network raises a GuardError whose message names the call (not an httpx proxy or connection error), and the demand log
is switched off with STATSMAPPED_NO_LOG=1.

PURE: no network. Nothing here is patched except by the guard itself; the call is made unpatched.

Run:
    python mcp-server/tests/test_net_guard.py
or
    python -m pytest mcp-server/tests/test_net_guard.py -v
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError  # noqa: E402

import net_guard  # noqa: E402
from statsmapped_mcp import server  # noqa: E402

net_guard.activate()

failures: list[str] = []


def check(label: str, condition: bool, detail: str = "") -> None:
    if not condition:
        failures.append(f"{label}{': ' + detail if detail else ''}")


def main() -> int:
    net_guard.activate()

    check("activate() sets STATSMAPPED_NO_LOG=1", os.environ.get("STATSMAPPED_NO_LOG") == "1",
          repr(os.environ.get("STATSMAPPED_NO_LOG")))

    try:
        asyncio.run(server.server.call_tool("list_areas", {"country": "ireland"}))
        check("an unpatched call_tool that reaches the network is refused", False, "no error raised")
    except UnexpectedToolError as exc:
        check("the guard error is not a generic crash", False, f"crash: {exc}")
    except ToolError as exc:
        text = str(exc)
        check("the cause is the guard's GuardError", isinstance(exc.__cause__, net_guard.GuardError),
              type(exc.__cause__).__name__)
        check("the guard error names the call", "list_areas" in text, text)
        check("the guard error says it is the net guard", "net_guard" in text, text)
        check("the error is not an httpx proxy or connection error", "httpx" not in text.lower()
              and "connect" not in text.lower(), text)
    except Exception as exc:  # any other exception is a guard failure too
        check("an unpatched call_tool raises a ToolError, not another exception", False,
              f"{type(exc).__name__}: {exc}")

    if failures:
        print(f"FAILURES ({len(failures)}):")
        for f in failures:
            print("  -", f)
        return 1
    print("PASS: test_net_guard (an unpatched call_tool raises a guard error naming the call; STATSMAPPED_NO_LOG=1 is set)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
