"""
#5512 (PD W1.1): an MCP call fails loudly and helpfully.

1. An unknown argument to any of the 6 tools is an error that names the valid arguments. Before this the SDK
   silently dropped the argument and ran the call anyway.
2. An empty result from query_data, compare or notable_changes carries a `reason` and a `try_instead` hint,
   instead of a bare empty list an agent can only read as "no data".
3. An area name that matches both a council and a county ("Cork") returns both candidates, not an empty answer
   or a bare "unknown geography" 404.

PURE: no network. The HTTP layer (`client._get`) and the client functions are patched.

Run:
    python tests/test_argument_errors.py
or
    python -m pytest tests/test_argument_errors.py -v
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import net_guard  # noqa: E402

net_guard.activate()

from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError  # noqa: E402

from statsmapped_mcp import client, server  # noqa: E402

failures: list[str] = []

# The valid arguments of each of the six tools, as their signatures define them today.
VALID_ARGS = {
    "query_data": {"area_id", "council", "country", "dataset", "history_months", "stat_key"},
    "list_areas": {"country", "include_parents", "level"},
    "compare": {"country", "level", "pair_key", "stat_key", "stat_key_a", "stat_key_b"},
    "explain_metric": {"country", "stat_key"},
    "get_scene": {"country", "county", "purpose", "scene_id", "terms", "vintage"},
    "notable_changes": {"country", "geography_id", "limit", "stat_key"},
}

COUNTY_AND_COUNCILS = [
    {"id": "county:cork", "name": "Cork", "level": "county"},
    {"id": "la:cork-city-council", "name": "Cork City Council", "level": "local_authority"},
    {"id": "la:cork-county-council", "name": "Cork County Council", "level": "local_authority"},
    {"id": "lea:1340406", "name": "Bantry-West Cork", "level": "lea"},   # a name that contains "Cork" but is not a county or council
]


def check(label: str, condition: bool, detail: str = "") -> None:
    if not condition:
        failures.append(f"{label}{': ' + detail if detail else ''}")


def call_text(tool: str, args: dict) -> tuple[str, str]:
    """(kind, text) for what the agent would read: kind is 'ok', 'tool_error' or 'crash'."""
    try:
        asyncio.run(server.server.call_tool(tool, args))
    except UnexpectedToolError as exc:
        return "crash", str(exc)
    except ToolError as exc:
        return "tool_error", str(exc)
    return "ok", "(no error raised)"


def hinted(result) -> bool:
    return (isinstance(result, dict)
            and isinstance(result.get("reason"), str) and bool(result["reason"].strip())
            and isinstance(result.get("try_instead"), str) and bool(result["try_instead"].strip()))


def check_unknown_arguments() -> None:
    with patch.object(client, "log_tool_call", lambda *a, **k: None), \
         patch.object(client, "_get", MagicMock(side_effect=AssertionError("no HTTP call"))) as m_get:
        for tool, valid in VALID_ARGS.items():
            kind, text = call_text(tool, {"not_a_real_arg": 1})
            check(f"{tool}: unknown argument is a legible error, not a crash", kind == "tool_error", f"{kind}: {text}")
            check(f"{tool}: the error names the unknown argument", "not_a_real_arg" in text, text)
            missing = sorted(a for a in valid if a not in text)
            check(f"{tool}: the error names every valid argument", not missing, f"missing {missing}: {text}")

            # a valid argument alongside the unknown one must still be refused, not half-applied
            first = sorted(valid)[0]
            kind, text = call_text(tool, {first: None, "not_a_real_arg": 1})
            check(f"{tool}: a valid argument does not rescue an unknown one", kind == "tool_error", f"{kind}: {text}")

        check("unknown arguments are refused before any HTTP call", not m_get.called)

    # a typo gets a suggestion, not just the list
    with patch.object(client, "log_tool_call", lambda *a, **k: None), \
         patch.object(client, "_get", MagicMock(side_effect=AssertionError("no HTTP call"))):
        # #5673: `area` is now a synonym for area_id (accepted), so the near-miss example is a typo that is not a synonym.
        kind, text = call_text("query_data", {"area_idd": "county:cork"})
        check("a near-miss argument name is suggested", kind == "tool_error" and "area_id" in text, f"{kind}: {text}")


def check_empty_hints() -> None:
    with patch.object(client, "log_tool_call", lambda *a, **k: None):
        # query_data, mode 1: no datasets for the country
        with patch.object(client, "list_datasets", return_value=[]):
            r = server.query_data(country="ireland")
            check("query_data empty dataset list carries reason and try_instead", hinted(r), repr(r))
        with patch.object(client, "list_datasets", return_value=[{"stat_key": "x"}]):
            r = server.query_data(country="ireland")
            check("query_data non-empty dataset list is returned unchanged",
                  r == [{"stat_key": "x"}], repr(r))

        # query_data, mode 2: an area with no series at all
        empty_area = {"geography": {"id": "county:cork"}, "available": [], "not_comparable": [], "national": []}
        with patch.object(client, "list_area_datasets", return_value=empty_area):
            r = server.query_data(area_id="county:cork", country="ireland")
            check("query_data empty area listing carries reason and try_instead", hinted(r), repr(r))
            check("query_data empty area listing keeps its own buckets", r.get("available") == [], repr(r))
        with patch.object(client, "list_area_datasets", return_value=empty_area):
            r = server.query_data(area_id="county:cork", stat_key="sale_price", country="ireland")
            check("query_data empty stat-filtered listing hints at dropping stat_key",
                  hinted(r) and "stat_key" in r["try_instead"], repr(r))

        # compare, mode 1: a ranking with no areas at that level
        with patch.object(client, "rank_areas", return_value=[]):
            r = server.compare(stat_key="sale_price", level="garda_division", country="ireland")
            check("compare empty ranking carries reason and try_instead", hinted(r), repr(r))
        # compare, mode 4: no registered pairs
        with patch.object(client, "list_comparisons", return_value=[]):
            r = server.compare(country="united-kingdom")
            check("compare empty pair listing carries reason and try_instead", hinted(r), repr(r))

        # notable_changes: nothing flagged for these filters
        with patch.object(client, "get_notable_changes", return_value={"alerts": [], "count": 0, "attribution_note": "x"}):
            r = server.notable_changes(stat_key="sale_price")
            check("notable_changes empty alerts carry reason and try_instead", hinted(r), repr(r))
            check("notable_changes keeps its own count", r.get("count") == 0, repr(r))
        with patch.object(client, "get_notable_changes", return_value={"alerts": [{"id": 1}], "count": 1, "attribution_note": "x"}):
            r = server.notable_changes()
            check("notable_changes non-empty result gets no hint",
                  "reason" not in r and "try_instead" not in r, repr(r))


def fake_geographies(path: str, params=None):
    # only the no-level geographies listing is ever asked for by the name lookup
    check("name lookup asks for every level, not one", not params, repr(params))
    return COUNTY_AND_COUNCILS


def check_area_name_candidates() -> None:
    with patch.object(client, "log_tool_call", lambda *a, **k: None), \
         patch.object(client, "_get", side_effect=fake_geographies), \
         patch.object(client, "list_area_datasets",
                      side_effect=client.StatsMappedAPIError("unknown geography 'Cork'", status_code=404)):
        try:
            r = server.query_data(area_id="Cork", country="ireland")
        except client.StatsMappedAPIError as exc:
            r = {}
            check("an ambiguous area name is returned, not raised", False, str(exc))
        check("an ambiguous area name is returned, not raised", isinstance(r, dict) and bool(r), repr(r))
        ids = sorted(c.get("area_id") for c in (r.get("candidates") or []) if isinstance(c, dict))
        check("'Cork' returns the county and both councils",
              ids == ["county:cork", "la:cork-city-council", "la:cork-county-council"], repr(ids))
        check("the 'Bantry-West Cork' lea is not a candidate", "lea:1340406" not in ids, repr(ids))
        check("the ambiguous reply carries a reason and a try_instead", hinted(r), repr(r))

    # the same name through the real MCP call path
    with patch.object(client, "log_tool_call", lambda *a, **k: None), \
         patch.object(client, "_get", side_effect=fake_geographies), \
         patch.object(client, "list_area_datasets",
                      side_effect=client.StatsMappedAPIError("unknown geography 'Cork'", status_code=404)):
        kind, text = call_text("query_data", {"area_id": "Cork"})
        check("'Cork' through call_tool is not an error", kind == "ok", f"{kind}: {text}")

    # a name that matches nothing keeps today's legible 404, not an empty candidate list
    with patch.object(client, "log_tool_call", lambda *a, **k: None), \
         patch.object(client, "_get", side_effect=fake_geographies), \
         patch.object(client, "list_area_datasets",
                      side_effect=client.StatsMappedAPIError("unknown geography 'Atlantis'", status_code=404)):
        try:
            r = server.query_data(area_id="Atlantis", country="ireland")
            check("an unmatched area name still raises the API's own 404", False, repr(r))
        except client.StatsMappedAPIError as exc:
            check("an unmatched area name still raises the API's own 404", exc.status_code == 404, str(exc))


def main() -> int:
    check_unknown_arguments()
    check_empty_hints()
    check_area_name_candidates()

    if failures:
        print(f"FAILURES ({len(failures)}):")
        for f in failures:
            print("  -", f)
        return 1
    print("PASS: test_argument_errors (unknown arguments are named, empty results carry a hint, ambiguous area names return candidates)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
