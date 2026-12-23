"""#1374: rank_areas reads the /stats catalogue through an in-process cache, so a second rank_areas call for the same country makes no
extra /stats request. A fake httpx client counts every HTTP request; nothing reaches the network.

Run:
    python mcp-server/tests/test_rank_areas_request_count.py
"""

from __future__ import annotations

import copy
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import net_guard  # noqa: E402

net_guard.activate()

from statsmapped_mcp import client  # noqa: E402

STATS = [{"key": "homelessness", "label": "Homelessness", "ranking_link": {"slug": "homelessness"}, "compatible_levels": []}]
RANKING = {"unit": "count", "caveats": [], "latest_period": "2026-07-01", "rate_ranked": False,
           "rows": [{"geo_id": "county:cork", "name": "Cork", "value": 900}, {"geo_id": "county:kerry", "name": "Kerry", "value": 300}]}


class _Resp:
    def __init__(self, body, status_code=200):
        self._body = body
        self.status_code = status_code
        self.text = ""

    def json(self):
        return copy.deepcopy(self._body)


class FakeHttpClient:
    """Stands in for httpx.Client: records each GET by path and answers from the two fixtures."""
    seen: list[str] = []

    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, url, params=None):
        path = url.replace(client.BASE_URL, "", 1)
        FakeHttpClient.seen.append(path)
        if path == "/ireland/api/v1/stats":
            return _Resp(STATS)
        if path == "/ireland/api/v1/rankings/homelessness":
            return _Resp(RANKING)
        return _Resp({"detail": "not found"}, 404)


class RankAreasRequestCount(unittest.TestCase):
    def setUp(self):
        client.clear_stats_cache()
        FakeHttpClient.seen = []
        self._patch = patch.object(client.httpx, "Client", FakeHttpClient)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()
        client.clear_stats_cache()

    def _stats_requests(self):
        return [p for p in FakeHttpClient.seen if p.endswith("/api/v1/stats")]

    def test_stats_lookup_cached_in_process(self):
        first = client.rank_areas("homelessness", country="ireland")
        self.assertEqual(len(self._stats_requests()), 1, FakeHttpClient.seen)
        second = client.rank_areas("homelessness", country="ireland")
        self.assertEqual(len(self._stats_requests()), 1,
                         f"a second rank_areas call for the same country must not refetch /stats: {FakeHttpClient.seen}")
        self.assertEqual([r["display_name"] for r in first], [r["display_name"] for r in second])
        self.assertEqual(first[0]["latest_value"], second[0]["latest_value"])

    def test_cache_is_keyed_by_country_and_clearable(self):
        client.rank_areas("homelessness", country="ireland")
        client.clear_stats_cache()
        client.rank_areas("homelessness", country="ireland")
        self.assertEqual(len(self._stats_requests()), 2, "clear_stats_cache() must force a fresh /stats fetch")


if __name__ == "__main__":
    unittest.main(argv=sys.argv[:1])
