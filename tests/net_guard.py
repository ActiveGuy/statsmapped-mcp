"""
#5861: a shared guard for the MCP tests. `activate()` makes any network call an MCP tool makes raise a GuardError that
names the tool call, instead of an httpx proxy or connection error, and sets STATSMAPPED_NO_LOG=1 so the demand log is off.

The guard wraps the tool manager's call_tool (the one entry every MCP call goes through), so a test that calls
`server.server.call_tool` without patching anything is guarded. Nothing is wired into other tests here: a test opts in
by calling `activate()` before its calls. It is permanent for the process.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import httpx  # noqa: E402
from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402

from statsmapped_mcp import server  # noqa: E402


class GuardError(ToolError):
    """A tool call tried the network while the guard was active. A ToolError, so the SDK reports its text, not a generic crash."""


_calls: list[str] = []   # the tool calls in progress, innermost last


class _GuardedClient:
    """Stands in for httpx.Client: refuses at construction, naming the tool call that tried to reach the network."""

    def __init__(self, *args, **kwargs):
        name = _calls[-1] if _calls else "(outside a tool call)"
        raise GuardError(f"net_guard: blocked a network call during the MCP call '{name}'; tests must not reach the network")


def activate() -> None:
    os.environ["STATSMAPPED_NO_LOG"] = "1"
    httpx.Client = _GuardedClient
    manager = server.server._tool_manager
    if getattr(manager, "_net_guard_active", False):
        return
    inner = manager.call_tool

    async def call_tool(name, arguments, context, convert_result=False):
        _calls.append(name)
        try:
            return await inner(name, arguments, context, convert_result=convert_result)
        finally:
            _calls.pop()

    manager.call_tool = call_tool
    manager._net_guard_active = True
