"""#6552: the MCP tools pass the API's per-value receipt fields (source_url, licence, vintage, fetched_at, receipt_id) through unchanged in EVERY query_data mode and in the
comparability check, and the tool descriptions tell an agent the receipt and the verdicts exist and what QUALIFY and REJECT mean. No network: `client._get` is patched and the
tool functions are called as the MCP server registers them.

Run:
    python mcp-server/tests/test_receipt_passthrough_6552.py
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import net_guard  # noqa: E402

net_guard.activate()

from statsmapped_mcp import client, server

failures: list[str] = []
RCPT = {"source_url": "https://data.cso.ie/table/CJA07", "licence": "https://creativecommons.org/licenses/by/4.0/",
        "vintage": "2025-12-01", "fetched_at": "2026-11-20T06:00:00+00:00", "receipt_id": 4242}


def check(label: str, condition: bool, detail: str = "") -> None:
    if not condition:
        failures.append(f"{label}{': ' + detail if detail else ''}")


def carries(row: dict) -> bool:
    return all(row.get(k) == v for k, v in RCPT.items())


def main() -> int:
    quiet = patch.object(client, "log_tool_call", lambda *a, **k: None)
    quiet.start()
    try:
        # Mode 1: no area_id, no dataset. The stat listing is the API's list, returned as it came.
        stats = [{"key": "crime", "label": "Crime", "compatible_levels": ["county"], **RCPT}]
        with patch.object(client, "_get", return_value=stats):
            out = server.query_data()
        check("query_data mode 1 passes the receipt fields through unchanged", isinstance(out, list) and carries(out[0]), str(out))

        # Mode 2: area_id only. The projection must not drop them, in every bucket.
        listing = {"geography": {"id": "county:kerry"},
                   "available": [{"series_key": "a", "stat_key": "crime", **RCPT}],
                   "not_county_comparable": [{"series_key": "b", "stat_key": "rppi", **RCPT}],
                   "national": [{"series_key": "c", "stat_key": "cpi", **RCPT}]}
        with patch.object(client, "_get", return_value=listing):
            out = server.query_data(area_id="county:kerry")
        for bucket in ("available", "not_comparable", "national"):
            check(f"query_data mode 2 keeps the receipt fields in `{bucket}`", bool(out.get(bucket)) and carries(out[bucket][0]), str(out.get(bucket)))

        # Mode 3: area_id and dataset. The full answer, returned as it came.
        detail = {"dataset": {"series_key": "a"}, **RCPT}
        with patch.object(client, "_get", return_value=dict(detail)):
            out = server.query_data(area_id="county:kerry", dataset="a")
        check("query_data mode 3 passes the receipt fields through unchanged", carries(out), str(out))

        # Mode 4: council planning view.
        planning = {"council": "cork-city-council", **RCPT}
        with patch.object(client, "_get", return_value=dict(planning)):
            out = server.query_data(council="cork-city-council")
        check("query_data mode 4 (council) passes the receipt fields through unchanged", carries(out), str(out))

        # check_comparability, through the client and through the `compare` tool: the verdict and a receipt per side, unchanged.
        verdict = {"verdict": "QUALIFY", "comparable": "yes", "reasons": ["qualify: x"], "uncertainty": {"causal_strength": "not_established"}, "receipt_id": 7,
                   "receipts": {"a": {"stat_key": "crime", **RCPT}, "b": {"stat_key": "cattle", **RCPT, "receipt_id": 4243}}}
        with patch.object(client, "_get", return_value=dict(verdict)):
            direct = client.check_comparability("crime", "cattle")
            via_tool = server.compare(stat_key_a="crime", stat_key_b="cattle")
        for name, out in (("client.check_comparability", direct), ("compare tool", via_tool)):
            check(f"{name} returns the verdict untouched", out.get("verdict") == "QUALIFY" and out.get("receipt_id") == 7, str(out))
            check(f"{name} returns a receipt for each side unchanged", out.get("receipts") == verdict["receipts"], str(out.get("receipts")))
    finally:
        quiet.stop()

    # The descriptions an agent reads at the point of use.
    by_name = {t.name: (t.description or "") for t in server.server._tool_manager.list_tools()}
    q, c = by_name.get("query_data", ""), by_name.get("compare", "")
    for field in ("receipt_id", "source_url", "licence", "vintage", "fetched_at"):
        check(f"query_data's description names `{field}`", field in q, q[:80])
    check("query_data's description says the receipt resolves at /api/v1/receipts/{receipt_id}", "/api/v1/receipts/" in q)
    check("compare's description says the check returns a receipt for each side (`receipts`)", "receipts" in c and "each side" in c.lower(), c[:80])
    for word in ("SUPPORT", "QUALIFY", "REJECT", "INSUFFICIENT"):
        check(f"compare's description names {word}", word in c)
    check("compare's description says what to DO on QUALIFY (state the caveats) and on REJECT (do not present the stats as comparable)",
          "QUALIFY" in c and "REJECT" in c and "do not present" in " ".join(c.lower().split()) and "caveat" in c.lower(), c[:80])
    overall = (server.server.description or "") if hasattr(server.server, "description") else ""
    check("the server description tells agents every figure carries a receipt and comparisons a verdict", "receipt" in overall.lower() and "verdict" in overall.lower(), overall[-200:])

    for f in failures:
        print("FAIL", f)
    print(f"test_receipt_passthrough_6552: {'FAIL' if failures else 'PASS'} ({len(failures)} failures)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
