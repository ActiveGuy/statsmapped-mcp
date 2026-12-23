"""#6568: query_data passes the per-value receipt fields (source_url, licence, vintage, fetched_at, receipt_id) through UNCHANGED for the answers the API now stamps them on: mode 3
(`/geographies/{id}/datasets/{dataset}`: the `dataset` entry, in the API's own nesting, not at the top level) and mode 2's three buckets (also under `limit`, and for a stat key
that falls back from mode 3). Mode 1 lists stats (`/stats` carries no values, so no receipt is expected there); this pins that it hands back whatever the API sent, unchanged.
No network: `client._get` is patched and the tool functions are called as the MCP server registers them.

Run:
    python mcp-server/tests/test_receipt_passthrough_6568.py
"""
from __future__ import annotations

import copy
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import net_guard  # noqa: E402

net_guard.activate()

from statsmapped_mcp import client, server

failures: list[str] = []
RCPT = {"source_url": "https://data.cso.ie/table/AVA01", "licence": "https://creativecommons.org/licenses/by/4.0/",
        "vintage": "2025-12-01", "fetched_at": "2026-11-20T06:00:00+00:00", "receipt_id": 4242}


def check(label: str, condition: bool, detail: str = "") -> None:
    if not condition:
        failures.append(f"{label}{': ' + detail if detail else ''}")


def carries(row: dict | None, receipt_id: int = RCPT["receipt_id"]) -> bool:
    return isinstance(row, dict) and all(row.get(k) == (receipt_id if k == "receipt_id" else v) for k, v in RCPT.items())


def main() -> int:
    quiet = patch.object(client, "log_tool_call", lambda *a, **k: None)
    quiet.start()
    try:
        # Mode 3: the API's real nesting. The stamp is on `dataset`; the dr1 `receipt` string beside it must survive too.
        detail = {"geography": {"id": "county:kerry"}, "dataset": {"dataset": "cattle:kerry", "latest_value": 5.0, "facets": [{"series_key": "cattle_dairy_kerry"}], **RCPT},
                  "receipt": "dr1-abc", "licence_record": {"class": "cc-by"}}
        with patch.object(client, "_get", return_value=copy.deepcopy(detail)):
            out = server.query_data(area_id="county:kerry", dataset="cattle:kerry")
        check("mode 3 keeps the five receipt fields on `dataset`, value for value", carries(out.get("dataset")), str(out.get("dataset")))
        check("mode 3 leaves the dataset's own facets and the dr1 receipt string alone", out["dataset"]["facets"] == detail["dataset"]["facets"] and out.get("receipt") == "dr1-abc", str(out))
        check("mode 3 adds no receipt field of its own at the top level", not any(k in out for k in ("source_url", "vintage", "fetched_at", "receipt_id")), str(sorted(out)))

        # Mode 3 through the stat-key fallback: the first call 404s, the single series for that stat is fetched, and its receipt rides through.
        listing = {"geography": {"id": "county:kerry"}, "available": [{"series_key": "cattle:kerry", "stat_key": "cattle", **RCPT}], "not_county_comparable": [], "national": []}

        def fake_get(path, params=None):
            if path.endswith("/series"):
                return copy.deepcopy(listing)
            if path.endswith("/datasets/cattle"):
                raise client.StatsMappedAPIError("unknown dataset", status_code=404)
            return copy.deepcopy(detail)

        with patch.object(client, "_get", side_effect=fake_get):
            out = server.query_data(area_id="county:kerry", dataset="cattle")
        check("mode 3 via a stat key (fallback) keeps the receipt fields", carries((out or {}).get("dataset")) and out.get("resolved_from_stat_key") == "cattle", str(out))

        # Mode 2: every bucket, with and without `limit`.
        buckets = {"geography": {"id": "county:kerry"},
                   "available": [{"series_key": "a", "stat_key": "crime", **RCPT}, {"series_key": "g", "stat_key": "cattle", "facets": [{"series_key": "g1"}], **RCPT}],
                   "not_county_comparable": [{"series_key": "b", "stat_key": "rppi", **RCPT}],
                   "national": [{"series_key": "c", "stat_key": "cpi", **RCPT}]}
        for label, kwargs in (("", {}), (" with limit", {"limit": 1})):
            with patch.object(client, "_get", return_value=copy.deepcopy(buckets)):
                out = server.query_data(area_id="county:kerry", **kwargs)
            for bucket in ("available", "not_comparable", "national"):
                rows = out.get(bucket) or []
                check(f"mode 2{label} keeps the receipt fields on every `{bucket}` entry", bool(rows) and all(carries(r) for r in rows), str(rows))

        # Mode 1: a stat listing is passed back exactly as the API sent it (no receipt is invented for a list of stats).
        stats = [{"key": "crime", "label": "Crime", "compatible_levels": ["county"]}, {"key": "cattle", "label": "Cattle", **RCPT}]
        with patch.object(client, "_get", return_value=copy.deepcopy(stats)):
            out = server.query_data()
        # #9817: every API field is kept as sent; the only addition is the generic citation where the API gave no
        # attribution (never a receipt, never a guessed publisher).
        kept = all(all(o.get(k) == v for k, v in orig.items()) for o, orig in zip(out, stats)) and len(out) == len(stats)
        added = [set(o) - set(orig) for o, orig in zip(out, stats)]
        check("mode 1 keeps every API field on the stat listing and invents no receipt",
              kept and all(a <= {"attribution"} for a in added), str(out))
        check("mode 1 invents no receipt field for a stat the API sent none for", not any(f in out[0] for f in RCPT), str(out[0]))
    finally:
        quiet.stop()

    for f in failures:
        print("FAIL", f)
    print(f"test_receipt_passthrough_6568: {'FAIL' if failures else 'PASS'} ({len(failures)} failures)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
