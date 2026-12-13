"""
#8471 item 5a: the MCP usage beacon sends `error_reason` from a CLOSED enum and `arg_keys` (sorted argument NAMES, never values). No network.

Run:
    python mcp-server/tests/test_beacon_error_reason_enum.py
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import net_guard  # noqa: E402

net_guard.activate()

from statsmapped_mcp import client, server

ENUM = ("arg_conflict", "unknown_stat", "unknown_area", "ambiguous_series", "bad_country", "upstream_4xx", "upstream_5xx", "timeout")


class _SyncThread:
    def __init__(self, target=None, args=(), daemon=None):
        self._t, self._a = target, args

    def start(self):
        self._t(*self._a)


def _sent(fn):
    """The params each beacon would have carried."""
    seen = []
    with patch.dict("os.environ", {"STATSMAPPED_NO_LOG": "", "DO_NOT_TRACK": ""}), \
         patch.object(client.threading, "Thread", _SyncThread), \
         patch.object(client, "_post_tool_call_event", lambda tool, country, status, params=None, *rest: seen.append(params)):
        try:
            fn()
        except Exception:
            pass
    return seen


class ErrorReasonEnum(unittest.TestCase):
    def test_enum_is_closed(self):
        self.assertEqual(client.BEACON_ERROR_REASONS, ENUM)

    def test_every_mapping_lands_in_the_enum_or_none(self):
        excs = [client.ArgumentError("x"), client.ArgumentError("unknown country 'xx'"), client.ArgumentError("name matches more than one series"),
                client.StatsMappedAPIError("404 unknown stat_key 'q'", status_code=404), client.StatsMappedAPIError("404 unknown geography", status_code=404),
                client.StatsMappedAPIError("404 nope", status_code=404), client.StatsMappedAPIError("422 bad", status_code=422),
                client.StatsMappedAPIError("503", status_code=503), httpx.ReadTimeout("slow"), ValueError("a sentence with john@example.ie"), RuntimeError("boom")]
        for exc in excs:
            self.assertIn(client.error_reason_for(exc), ENUM + (None,), repr(exc))

    def test_expected_reasons(self):
        r = client.error_reason_for
        self.assertEqual(r(client.ArgumentError("give it alone")), "arg_conflict")
        self.assertEqual(r(client.ArgumentError("unknown country")), "bad_country")
        self.assertEqual(r(client.StatsMappedAPIError("404 unknown stat", status_code=404)), "unknown_stat")
        self.assertEqual(r(client.StatsMappedAPIError("404 unknown geography", status_code=404)), "unknown_area")
        self.assertEqual(r(client.StatsMappedAPIError("404 other", status_code=404)), "upstream_4xx")
        self.assertEqual(r(client.StatsMappedAPIError("500", status_code=500)), "upstream_5xx")
        self.assertEqual(r(httpx.ConnectTimeout("t")), "timeout")
        self.assertIsNone(r(RuntimeError("free text")))
        self.assertIsNone(r(None))

    def test_free_text_never_becomes_a_reason(self):
        out = client.beacon_params({"stat_key": "cpi"}, RuntimeError("john.smith@example.ie"))
        self.assertNotIn("error_reason", out)

    def test_arg_keys_sorted_names_no_values(self):
        params = client.demand_params(stat_key="secret-looking-value", area_id="county:cork", level=None, question="free text")
        out = client.beacon_params(params)
        self.assertEqual(out["arg_keys"], ["area_id", "stat_key"])
        self.assertEqual(out["arg_keys"], sorted(out["arg_keys"]))
        self.assertNotIn("secret-looking-value", repr(out["arg_keys"]))
        self.assertNotIn("county:cork", repr(out["arg_keys"]))

    def test_no_args_no_arg_keys(self):
        self.assertIsNone(client.beacon_params({}))
        self.assertIsNone(client.beacon_params(None))

    def test_failed_call_beacon_carries_reason_and_names(self):
        with patch.object(client, "rank_areas", side_effect=client.StatsMappedAPIError("boom", status_code=503)):
            seen = _sent(lambda: server.compare(stat_key="a", country="ireland"))
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["error_reason"], "upstream_5xx")
        self.assertEqual(seen[0]["arg_keys"], ["stat_key"])

    def test_malformed_call_is_arg_conflict(self):
        seen = _sent(lambda: server.compare(stat_key="a", pair_key="b", country="ireland"))
        self.assertEqual(seen[0]["error_reason"], "arg_conflict")
        self.assertEqual(seen[0]["arg_keys"], ["pair_key", "stat_key"])

    def test_success_has_no_error_reason(self):
        with patch.object(client, "rank_areas", return_value=[{"x": 1}]):
            seen = _sent(lambda: server.compare(stat_key="a", country="ireland"))
        self.assertNotIn("error_reason", seen[0])


if __name__ == "__main__":
    unittest.main(argv=sys.argv[:1])
