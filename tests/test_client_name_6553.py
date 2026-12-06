"""
#6553: the software name an agent declares at MCP initialize (clientInfo.name/version) is forwarded on the usage beacon as the `X-MCP-Client` header, cut to 64 characters and
stripped to [A-Za-z0-9 ._/-]. A missing clientInfo sends "undeclared". Software, never a person: no new identifier is added. No network (httpx.Client is patched).

Run:
    python mcp-server/tests/test_client_name_6553.py
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import net_guard  # noqa: E402

net_guard.activate()

from statsmapped_mcp import client

failures: list[str] = []


def check(label: str, condition: bool, detail: str = "") -> None:
    if not condition:
        failures.append(f"{label}{': ' + detail if detail else ''}")


class _Recorder:
    sent: list[dict] = []

    def __init__(self, *a, headers=None, **k):
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def post(self, url, **k):
        _Recorder.sent.append({"headers": dict(self.headers), "json": k.get("json")})


def _beacon(name_version) -> dict:
    _Recorder.sent = []
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, patch.object(client.httpx, "Client", _Recorder), \
            patch.dict("os.environ", {"HOME": tmp, "USERPROFILE": tmp, "STATSMAPPED_NO_LOG": "", "DO_NOT_TRACK": ""}):
        token = client.set_declared_client(*name_version) if name_version else None
        try:
            client._post_tool_call_event("compare", "ireland", "success", client_name=client.declared_client())
        finally:
            if token is not None:
                client.reset_declared_client(token)
    return _Recorder.sent[0]


def main() -> int:
    check("sanitiser strips to the closed charset", client.sanitise_client_name("Claude <b>Desk</b>;top") == "Claude bDesk/btop", client.sanitise_client_name("Claude <b>Desk</b>;top"))
    check("sanitiser keeps . _ / - and spaces", client.sanitise_client_name("my-agent_1.2/x y") == "my-agent_1.2/x y")
    check("sanitiser cuts to 64", len(client.sanitise_client_name("a" * 200)) == 64)
    check("empty or None or all-stripped is undeclared", all(client.sanitise_client_name(v) == "undeclared" for v in (None, "", "   ", "<>;;")))
    check("a non-string is undeclared", client.sanitise_client_name(123) == "undeclared")

    sent = _beacon(("claude-ai", "0.1.0"))
    check("the header is sent with name/version", sent["headers"].get("X-MCP-Client") == "claude-ai/0.1.0", str(sent["headers"]))
    check("the body carries no client name", "client_name" not in (sent["json"] or {}))
    sent = _beacon(None)
    check("a missing clientInfo sends undeclared", sent["headers"].get("X-MCP-Client") == "undeclared", str(sent["headers"]))
    sent = _beacon(("x" * 100, "1.0"))
    check("an over-long name is cut to 64 on the wire", len(sent["headers"]["X-MCP-Client"]) == 64)

    if failures:
        print("FAIL")
        for f in failures:
            print("  -", f)
        return 1
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
