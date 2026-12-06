"""
#6689 (status split): a malformed call (answer_type "unsupported") is logged with tool_status "unsupported"; a real failure (StatsMappedAPIError) stays "error".
The beacon post is captured, no network.

Run:
    python mcp-server/tests/test_status_split_6689.py
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import net_guard  # noqa: E402

net_guard.activate()

from statsmapped_mcp import client, server


class _SyncThread:
    """Runs the beacon target inline so the captured call is visible to the test."""
    def __init__(self, target=None, args=(), daemon=None):
        self._t, self._a = target, args

    def start(self):
        self._t(*self._a)


class StatusSplit(unittest.TestCase):
    def _statuses(self, fn):
        seen = []
        with patch.dict("os.environ", {"STATSMAPPED_NO_LOG": "", "DO_NOT_TRACK": ""}), \
             patch.object(client.threading, "Thread", _SyncThread), \
             patch.object(client, "_post_tool_call_event", lambda tool, country, status, params=None, answer_type=None, latency_ms=None, *_client: seen.append((status, answer_type))):
            try:
                fn()
            except Exception:
                pass
        return seen

    def test_malformed_compare_logs_unsupported(self):
        seen = self._statuses(lambda: server.compare(stat_key="a", pair_key="b", country="ireland"))
        self.assertEqual(seen, [("unsupported", "unsupported")])

    def test_real_api_failure_stays_error(self):
        with patch.object(client, "rank_areas", side_effect=client.StatsMappedAPIError("boom", status_code=500)):
            seen = self._statuses(lambda: server.compare(stat_key="a", country="ireland"))
        self.assertEqual(seen, [("error", "error")])

    def test_success_unchanged(self):
        with patch.object(client, "rank_areas", return_value=[{"x": 1}]):
            seen = self._statuses(lambda: server.compare(stat_key="a", country="ireland"))
        self.assertEqual(seen, [("success", "answered")])


if __name__ == "__main__":
    unittest.main(argv=sys.argv[:1])
