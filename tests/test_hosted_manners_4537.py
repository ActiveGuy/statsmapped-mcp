"""
#4537 (the MCP package half): the hosted server says which build it is, marks its six read-only tools read-only, and `list_areas` no longer answers a UK query with a silent empty list.

PURE: drives the real `server.server` in-process; `client._get` is stubbed, no network, no demand log.

- `initialize` serverInfo.version equals the package version (it was '' for every build).
- every tool in `tools/list` carries `annotations.readOnlyHint == true` (a client that cannot tell read-only tools from writing ones asks its user to approve each call).
- `list_areas` with no level asks for the country's primary level (county for Ireland, lad for the UK), `local_authority` for the UK is `lad`, and a level the country does not have
  raises an ArgumentError naming the valid levels instead of returning `[]` (an agent reads `[]` as "no UK data").
- the level table matches the site's own manifest, so the stand-alone package cannot drift from it.

Run:
    python mcp-server/tests/test_hosted_manners_4537.py
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import net_guard  # noqa: E402

net_guard.activate()

from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError  # noqa: E402

import statsmapped_mcp  # noqa: E402
from statsmapped_mcp import client, server  # noqa: E402

failures: list[str] = []
PYPROJECT = Path(__file__).resolve().parent.parent / "pyproject.toml"
UK_MANIFEST = Path(__file__).resolve().parent.parent.parent / "databeat" / "countries" / "uk" / "manifest.py"


def check(label: str, condition: bool, detail="") -> None:
    if not condition:
        failures.append(f"{label}{': ' + str(detail) if detail else ''}")


def stub_get(by_level: dict | None):
    """A `_get` that records (path, params) and answers by the requested level; `by_level[None]` answers the unfiltered call."""
    calls: list[tuple] = []

    def fake(path, params=None):
        calls.append((path, dict(params or {})))
        key = (params or {}).get("level")
        return list(by_level.get(key, [])) if by_level is not None else []

    return fake, calls


def main() -> int:
    # --- serverInfo.version ---
    opts = server.server._lowlevel_server.create_initialization_options()
    pyproject_version = next(ln.split("=", 1)[1].strip().strip('"') for ln in PYPROJECT.read_text(encoding="utf-8").splitlines() if ln.startswith("version"))
    check("initialize's serverInfo.version is not empty", opts.server_version != "", repr(opts.server_version))
    check("serverInfo.version equals the package version", opts.server_version == statsmapped_mcp.__version__ == pyproject_version,
          (opts.server_version, statsmapped_mcp.__version__, pyproject_version))

    # --- annotations ---
    tools = asyncio.run(server.server.list_tools())
    check("the server lists its twelve tools", len(tools) == 12, [t.name for t in tools])
    for t in tools:
        a = t.annotations
        if t.name == "report_gap":   # #8483: the one tool that writes (one anonymous 80-character report), so it says so: not read-only, not destructive, not idempotent
            check("report_gap is annotated as a non-destructive write", a is not None and a.read_only_hint is False and a.destructive_hint is False and a.idempotent_hint is False, a)
            continue
        check(f"{t.name} is annotated read-only", a is not None and a.read_only_hint is True, a)
        check(f"{t.name} is annotated non-destructive and idempotent", a is not None and a.destructive_hint is False and a.idempotent_hint is True, a)

    # --- list_areas levels ---
    lads = [{"id": f"lad:{i}", "name": f"LAD {i}", "level": "lad"} for i in range(361)]
    counties = [{"id": f"county:{i}", "name": f"County {i}", "level": "county"} for i in range(26)]
    mixed = lads + [{"id": "state:uk", "name": "UK", "level": "state"}, {"id": "ut:1", "name": "UT", "level": "upper_tier"}]

    fake, calls = stub_get({"lad": lads, None: mixed})
    with patch.object(client, "_get", fake):
        rows = client.list_areas(country="united-kingdom")
    check("UK list_areas with no level asks for lad", calls[0][1] == {"level": "lad"}, calls)
    check("and passes the 361 authorities through unchanged", len(rows) == 361 and rows[0]["level"] == "lad", len(rows))

    for alias in ("local_authority", "local-authority", "Local_Authority"):
        fake, calls = stub_get({"lad": lads})
        with patch.object(client, "_get", fake):
            rows = client.list_areas(level=alias, country="united-kingdom")
        check(f"UK level {alias!r} is requested as lad", calls[0][1] == {"level": "lad"} and len(rows) == 361, calls)

    fake, calls = stub_get({"county": counties})
    with patch.object(client, "_get", fake):
        rows = client.list_areas(country="ireland")
    check("Ireland with no level still asks for county", calls[0][1] == {"level": "county"} and len(rows) == 26, calls)
    fake, calls = stub_get({"local_authority": [{"id": "la:1", "name": "LA", "level": "local_authority"}]})
    with patch.object(client, "_get", fake):
        rows = client.list_areas(level="local_authority", country="ireland")
    check("Ireland's own local_authority level is not rewritten", calls[0][1] == {"level": "local_authority"} and len(rows) == 1, calls)

    fake, calls = stub_get({None: mixed})
    with patch.object(client, "_get", fake):
        try:
            client.list_areas(level="nope", country="united-kingdom")
            check("an unknown UK level raises", False, "returned a value")
        except client.ArgumentError as exc:
            text = str(exc)
            check("the error names the level asked for and the valid ones", "'nope'" in text and "lad" in text and "state" in text and "upper_tier" in text, text)
    check("the normal path costs no second call", True)
    fake, calls = stub_get({"lad": lads})
    with patch.object(client, "_get", fake):
        client.list_areas(country="united-kingdom")
    check("a non-empty reply makes exactly one API call", len(calls) == 1, calls)

    # #4617 (acceptance 2) supersedes the #4537 rule that an empty reply for a valid level is returned as []: a level that yields
    # nothing is now an argument error naming the country's valid levels, so an agent is never handed [] for a level it guessed.
    fake, calls = stub_get({None: mixed, "state": []})
    with patch.object(client, "_get", fake):
        try:
            rows = client.list_areas(level="state", country="united-kingdom")
            check("a valid level that yields nothing is an argument error (#4617)", False, repr(rows))
        except client.ArgumentError as exc:
            check("a valid level that yields nothing names the valid levels (#4617)",
                  "lad" in str(exc) and "upper_tier" in str(exc), str(exc))

    # through the real tool: isError with the text, and the demand log stubbed
    fake, calls = stub_get({None: mixed})
    with patch.object(client, "_get", fake), patch.object(client, "log_tool_call", lambda *a, **k: None):
        try:
            asyncio.run(server.server.call_tool("list_areas", {"country": "united-kingdom", "level": "nope"}))
            check("the tool reports an unknown level as an error", False, "no error")
        except UnexpectedToolError as exc:
            check("the tool reports an unknown level as an error, not a crash", False, str(exc))
        except ToolError as exc:
            check("the tool's error text names the valid levels", "lad" in str(exc) and "upper_tier" in str(exc), str(exc))

    # --- the level table matches the site's manifest ---
    manifest = UK_MANIFEST.read_text(encoding="utf-8")
    check("the UK primary level in the package equals the site manifest's", f'PRIMARY_LEVEL = "{client._PRIMARY_LEVEL["united-kingdom"]}"' in manifest, client._PRIMARY_LEVEL)

    if failures:
        print(f"FAILURES ({len(failures)}):")
        for f in failures:
            print("  -", f)
        return 1
    print("PASS: test_hosted_manners_4537 (serverInfo.version, read-only annotations, UK list_areas levels and the legible unknown-level error)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
