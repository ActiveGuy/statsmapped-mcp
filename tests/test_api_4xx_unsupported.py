"""
#8471 item 3: an API 4xx is a typed refusal (ArgumentError kind 'unsupported') whose try_instead names the list-stats call; compare's refusal names it too;
every call example in the query_data and compare docstrings parses and uses only real parameters, and the stat_key-alone example is gone.

PURE: httpx is patched with a canned response; the demand log is stubbed.

Run:
    python mcp-server/tests/test_api_4xx_unsupported.py
"""

from __future__ import annotations

import ast
import asyncio
import inspect
import re
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import net_guard  # noqa: E402

net_guard.activate()

from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402

from statsmapped_mcp import client, server  # noqa: E402

failures: list[str] = []


def check(label: str, condition: bool, detail: str = "") -> None:
    if not condition:
        failures.append(f"{label}{': ' + detail if detail else ''}")


class _Resp:
    def __init__(self, status: int, body: dict | None = None) -> None:
        self.status_code = status
        self._body = body if body is not None else {"error": {"message": "unknown stat"}}
        self.text = "x"

    def json(self):
        return self._body


class _Client:
    def __init__(self, status: int) -> None:
        self._status = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def get(self, url, params=None):
        return _Resp(self._status)


def get_with_status(status: int, path: str = "/ireland/api/v1/stats/cpi/explain"):
    with patch.object(client.httpx, "Client", lambda *a, **k: _Client(status)):
        try:
            client._get(path)
        except Exception as exc:  # noqa: BLE001
            return exc
    return None


def docstring_calls(fn) -> list[str]:
    """Every `tool(...)` example in a docstring, balanced to its closing bracket."""
    doc = inspect.getdoc(fn) or ""
    out = []
    for m in re.finditer(r"\b(query_data|compare)\(", doc):
        depth, i = 0, m.end() - 1
        while i < len(doc):
            depth += doc[i] == "("
            depth -= doc[i] == ")"
            i += 1
            if depth == 0:
                break
        text = doc[m.start():i]
        if "..." not in text and "<" not in text:   # skip placeholders such as compare(stat_key_a=..., stat_key_b=...)
            out.append(text)
    return out


def main() -> int:
    exc = get_with_status(404)
    check("a 404 is an ArgumentError", isinstance(exc, client.ArgumentError), repr(exc))
    check("a 404 has kind unsupported", getattr(exc, "kind", None) == "unsupported", repr(exc))
    check("a 404 is still a StatsMappedAPIError carrying its status", isinstance(exc, client.StatsMappedAPIError) and exc.status_code == 404, repr(exc))
    check("a 404 try_instead names the list-stats call", "query_data(country='ireland')" in getattr(exc, "try_instead", ""), repr(exc))
    check("a 404 message keeps the status and path and carries try_instead", "404 from" in str(exc) and "query_data(country='ireland')" in str(exc), str(exc))
    check("a 404 counts as an unsupported answer type", client.answer_type_for(exc=exc) == "unsupported")
    uk = get_with_status(404, "/united-kingdom/api/v1/stats/x/explain")
    check("the try_instead follows the country of the path", "query_data(country='united-kingdom')" in getattr(uk, "try_instead", ""), repr(uk))
    check("a 400 is unsupported too", getattr(get_with_status(400), "kind", None) == "unsupported")
    for status in (429, 500, 503):
        e = get_with_status(status)
        check(f"a {status} stays a plain API error", isinstance(e, client.StatsMappedAPIError) and not isinstance(e, client.ArgumentError), repr(e))

    # (c) compare's refusal names the list-stats call
    def refuse(path, params=None):
        raise client.UpstreamRefusal("404 from x: nope", status_code=404, try_instead="t")

    with patch.object(client, "log_tool_call", lambda *a, **k: None), patch.object(client, "check_comparability", lambda *a, **k: refuse("x")):
        try:
            asyncio.run(server.server.call_tool("compare", {"stat_key_a": "a", "stat_key_b": "b", "country": "united-kingdom"}))
            text = "(no error raised)"
        except ToolError as e:
            text = str(e)
    check("compare's refusal names the list-stats call for the country", "query_data(country='united-kingdom')" in text, text)

    # (b) docstring examples parse and use real parameters; the stat_key-alone example is gone
    for fn in (server.query_data, server.compare):
        calls = docstring_calls(fn)
        check(f"{fn.__name__} docstring has examples", bool(calls))
        for text in calls:
            try:
                node = ast.parse(text, mode="eval").body
            except SyntaxError as e:
                check(f"{fn.__name__} example parses", False, f"{text!r}: {e}")
                continue
            names = {k.arg for k in node.keywords}
            target = set(inspect.signature(getattr(server, node.func.id)).parameters)
            check(f"{fn.__name__} example uses real parameters", names <= target, f"{text!r}: {sorted(names - target)}")
            if node.func.id == "query_data" and "stat_key" in names:
                check("query_data example with stat_key also gives area_id", "area_id" in names, text)
    check("query_data docstring no longer claims stat_key alone lists coverage", 'query_data(stat_key="sale_price") lists' not in (server.query_data.__doc__ or ""))

    if failures:
        print(f"FAILURES ({len(failures)}):")
        for f in failures:
            print("  -", f)
        return 1
    print("PASS: test_api_4xx_unsupported")
    return 0


if __name__ == "__main__":
    sys.exit(main())
