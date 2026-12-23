"""#4633: the hosted MCP server's usage beacon carries X-Internal-Secret when INTERNAL_API_SECRET is set, and never logs it; offline.
Script style (CI has no pytest); pytest collects the test_ functions too.

Run:
    python mcp-server/tests/test_event_secret_header_4633.py
"""
from __future__ import annotations

import contextlib
import io
import logging
import os
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import net_guard  # noqa: E402

net_guard.activate()

from statsmapped_mcp import client  # noqa: E402

SECRET = "s-4633-not-a-real-secret"


def _post(env: dict) -> tuple[dict, str]:
    """(headers of the one beacon, everything logged or printed) with only `env` set among the variables that matter. Nothing leaves the process."""
    calls: list[dict] = []

    class Fake:
        def __init__(self, *args, headers=None, **kwargs):
            self.headers = dict(headers or {})

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def post(self, url, json=None):
            calls.append(self.headers)

    out, root = io.StringIO(), logging.getLogger()
    handler, level = logging.StreamHandler(out), root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    try:
        with mock.patch.dict(os.environ), mock.patch.object(client.httpx, "Client", Fake), mock.patch.object(client, "_get_install_id", lambda: None), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            for name in ("STATSMAPPED_NO_LOG", "DO_NOT_TRACK", "INTERNAL_API_SECRET", "STATSMAPPED_MCP_CHANNEL"):
                os.environ.pop(name, None)
            os.environ.update(env)
            client._post_tool_call_event("list_areas", "ireland", "success")
    finally:
        root.removeHandler(handler)
        root.setLevel(level)
    assert len(calls) == 1, calls
    return calls[0], out.getvalue()


def test_secret_is_sent_when_set_and_never_logged():
    headers, said = _post({"STATSMAPPED_MCP_CHANNEL": "hosted", "INTERNAL_API_SECRET": SECRET})
    assert headers["X-Internal-Secret"] == SECRET
    assert SECRET not in said


def test_no_header_when_unset():
    assert "X-Internal-Secret" not in _post({"STATSMAPPED_MCP_CHANNEL": "hosted"})[0]


def test_never_sent_from_a_users_own_machine():
    assert "X-Internal-Secret" not in _post({"INTERNAL_API_SECRET": SECRET})[0]


if __name__ == "__main__":
    test_secret_is_sent_when_set_and_never_logged()
    test_no_header_when_unset()
    test_never_sent_from_a_users_own_machine()
    print("OK  test_event_secret_header_4633")
