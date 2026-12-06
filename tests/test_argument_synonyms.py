"""
#5673: argument synonyms and limit on the list tools.

1. area, geography, county and geography_id on query_data (and area, geography, county on notable_changes) are
   rewritten to the tool's own area argument before the unknown-argument refusal, and give the same answer as the real one.
   A synonym and the real argument with DIFFERENT values raise an error naming both. An unrelated unknown argument is still refused.
2. limit on list_areas, compare (ranking and pair listing), query_data (area listing) and notable_changes: at most limit items,
   truncated true when more existed. A limit outside the tool's range raises an error naming the allowed range.

PURE: no network. client._get is faked (any path it does not know raises), and httpx.Client is replaced so a real request
cannot be made even if a call escapes the fake. STATSMAPPED_NO_LOG=1 and a dead local base URL as well.

Run:
    python3 tests/test_argument_synonyms.py        (from mcp-server/)
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import net_guard  # noqa: E402

net_guard.activate()

from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError  # noqa: E402

os.environ["STATSMAPPED_MCP_BASE_URL"] = "http://127.0.0.1:9"
os.environ["STATSMAPPED_NO_LOG"] = "1"

from statsmapped_mcp import client, server  # noqa: E402

failures: list[str] = []
CALLS: list[tuple[str, dict]] = []

COUNTIES = [{"id": f"county:c{i:02d}", "name": f"County {i:02d}", "level": "county"} for i in range(1, 27)]
STATS = [{"key": "rppi", "label": "Residential property price index", "compatible_levels": ["county"],
          "ranking_link": {"slug": "rppi"}}]
SERIES = [{"series_key": f"s{i}", "display_name": f"Series {i}", "stat_key": f"stat{i}", "unit": "index",
           "latest_period": "2026", "latest_value": float(i), "year_on_year_pct": 1.0, "caveats": [],
           "publisher": "CSO", "licence_class": "open", "licence_restrictions": []} for i in range(8)]
ALERTS = [{"id": i, "stat_key": "rppi", "geography_id": "county:cork", "period": "2026Q2", "direction": "up"}
          for i in range(12)]


def check(label: str, condition: bool, detail: str = "") -> None:
    if not condition:
        failures.append(f"{label}{': ' + detail if detail else ''}")


def fake_get(path: str, params=None):
    params = dict(params or {})
    CALLS.append((path, params))
    if path == "/ireland/api/v1/stats":
        return STATS
    if path == "/ireland/api/v1/geographies":
        lvl = params.get("level")
        return [r for r in COUNTIES if r["level"] == lvl] if lvl else COUNTIES
    if path == "/ireland/api/v1/geographies/county:cork/series":
        return {"geography": {"id": "county:cork"}, "available": SERIES, "not_county_comparable": [], "national": []}
    if path == "/ireland/api/v1/rankings/rppi":
        return {"rows": [{"geo_id": r["id"], "name": r["name"], "value": float(i)} for i, r in enumerate(COUNTIES)],
                "latest_period": "2026"}
    if path == "/ireland/api/v1/alerts/notable":
        rows = [a for a in ALERTS if params.get("geography_id") in (None, a["geography_id"])]
        return rows[: params.get("limit", 8)]
    # fail closed: any other request is a test failure, never a real call
    raise AssertionError(f"unexpected request in a hermetic test: {path} {params}")


def _refuse_network(*a, **k):
    raise AssertionError("a real HTTP client was constructed in a hermetic test")


def outcome(tool: str, args: dict):
    """What an agent reads: ('ok', parsed JSON value) or ('tool_error', text)."""
    try:
        r = asyncio.run(server.server.call_tool(tool, args))
    except UnexpectedToolError as exc:
        return ("crash", str(exc))
    except ToolError as exc:
        return ("tool_error", str(exc))
    # a list result arrives as one content block per item, so read the structured form, which wraps a list as {"result": [...]}
    sc = r.structured_content
    if isinstance(sc, dict) and set(sc) == {"result"}:
        sc = sc["result"]
    return ("ok", sc if sc is not None else json.loads(r.content[0].text))


def run(tool: str, args: dict):
    CALLS.clear()
    with patch.object(client, "_get", side_effect=fake_get), \
         patch.object(client, "log_tool_call", lambda *a, **k: None), \
         patch.object(client.httpx, "Client", side_effect=_refuse_network):
        return outcome(tool, args)


def series_requests() -> list[str]:
    return [p for p, _ in CALLS if p.endswith("/series")]


def check_synonyms() -> None:
    want = run("query_data", {"area_id": "county:cork", "country": "ireland"})
    check("query_data(area_id) answers", want[0] == "ok", repr(want)[:200])
    for syn in ("area", "geography", "county", "geography_id"):
        got = run("query_data", {syn: "county:cork", "country": "ireland"})
        check(f"query_data({syn}=...) gives the same answer as area_id", got == want, repr(got)[:300])
        check(f"query_data({syn}=...) reads the same series", series_requests() == ["/ireland/api/v1/geographies/county:cork/series"],
              repr(series_requests()))

    want_n = run("notable_changes", {"geography_id": "county:cork", "limit": 3})
    check("notable_changes(geography_id) answers", want_n[0] == "ok", repr(want_n)[:200])
    for syn in ("area", "geography", "county"):
        got = run("notable_changes", {syn: "county:cork", "limit": 3})
        check(f"notable_changes({syn}=...) gives the same answer as geography_id", got == want_n, repr(got)[:300])

    # list_areas has no area argument (decision: refused with its valid arguments, not mapped)
    kind, text = run("list_areas", {"area": "county:cork"})
    check("list_areas(area=...) is a legible refusal naming the valid arguments",
          kind == "tool_error" and "area" in text and all(a in text for a in ("level", "country", "include_parents")), f"{kind}: {text}")


def check_conflicts() -> None:
    kind, text = run("query_data", {"area": "county:cork", "area_id": "county:dublin"})
    check("query_data area + area_id with different values raises, naming both",
          kind == "tool_error" and "'area'" in text and "'area_id'" in text, f"{kind}: {text}")
    check("a conflicting call makes no request", not CALLS, repr(CALLS))

    kind, text = run("notable_changes", {"county": "county:cork", "geography_id": "county:dublin"})
    check("notable_changes county + geography_id with different values raises, naming both",
          kind == "tool_error" and "'county'" in text and "'geography_id'" in text, f"{kind}: {text}")

    kind, text = run("query_data", {"area": "county:cork", "area_id": "county:cork", "country": "ireland"})
    check("a synonym and area_id with the SAME value are accepted", kind == "ok", f"{kind}: {text}")


def check_unrelated_unknown() -> None:
    kind, text = run("query_data", {"area": "county:cork", "bogus": 1})
    check("an unrelated unknown argument is still refused with the valid list",
          kind == "tool_error" and "bogus" in text and "area_id" in text and "limit" in text, f"{kind}: {text}")
    check("the refused call makes no request", not CALLS, repr(CALLS))


def check_list_limits() -> None:
    kind, v = run("list_areas", {"limit": 5, "country": "ireland"})
    check("list_areas(limit=5) is a dict with 5 items", kind == "ok" and isinstance(v, dict) and len(v.get("items", [])) == 5, repr(v)[:200])
    check("list_areas(limit=5) is truncated with total 26",
          kind == "ok" and v.get("truncated") is True and v.get("total") == 26, repr(v)[:200])
    kind, v = run("list_areas", {"limit": 26, "country": "ireland"})
    check("list_areas(limit=26) returns all 26, not truncated",
          kind == "ok" and len(v.get("items", [])) == 26 and v.get("truncated") is False, repr(v)[:200])
    kind, v = run("list_areas", {"country": "ireland"})
    check("list_areas() with no limit keeps the plain list shape", kind == "ok" and isinstance(v, list) and len(v) == 26, repr(v)[:200])
    for bad in (0, 101):
        kind, text = run("list_areas", {"limit": bad, "country": "ireland"})
        check(f"list_areas(limit={bad}) raises, naming 1 to 100", kind == "tool_error" and "1 to 100" in text, f"{kind}: {text}")

    kind, v = run("compare", {"stat_key": "rppi", "limit": 5, "country": "ireland"})
    check("compare(stat_key, limit=5) returns 5 rows, truncated",
          kind == "ok" and len(v.get("items", [])) == 5 and v.get("truncated") is True, repr(v)[:200])
    kind, text = run("compare", {"stat_key": "rppi", "limit": 0, "country": "ireland"})
    check("compare(limit=0) raises, naming 1 to 100", kind == "tool_error" and "1 to 100" in text, f"{kind}: {text}")
    kind, text = run("compare", {"stat_key": "rppi", "limit": 101, "country": "ireland"})
    check("compare(limit=101) raises, naming 1 to 100", kind == "tool_error" and "1 to 100" in text, f"{kind}: {text}")

    kind, v = run("query_data", {"area_id": "county:cork", "limit": 3, "country": "ireland"})
    check("query_data(area_id, limit=3) caps each bucket at 3 and says truncated",
          kind == "ok" and len(v["available"]) == 3 and v.get("truncated") is True, repr(v)[:200])
    kind, text = run("query_data", {"area_id": "county:cork", "dataset": "s1", "limit": 3, "country": "ireland"})
    check("query_data(limit) with dataset raises (it applies to the area listing only)",
          kind == "tool_error" and "limit" in text, f"{kind}: {text}")
    kind, text = run("query_data", {"area_id": "county:cork", "limit": 101, "country": "ireland"})
    check("query_data(limit=101) raises, naming 1 to 100", kind == "tool_error" and "1 to 100" in text, f"{kind}: {text}")


def check_notable_limits() -> None:
    kind, v = run("notable_changes", {"limit": 5})
    check("notable_changes(limit=5) returns at most 5 alerts with truncated true",
          kind == "ok" and len(v["alerts"]) == 5 and v["count"] == 5 and v.get("truncated") is True, repr(v)[:200])
    kind, v = run("notable_changes", {"limit": 12})
    check("notable_changes(limit=12) with 12 existing: all 12, no truncated key",
          kind == "ok" and len(v["alerts"]) == 12 and "truncated" not in v, repr(v)[:200])
    kind, v = run("notable_changes", {})
    check("notable_changes() default limit 8 of 12 is truncated",
          kind == "ok" and len(v["alerts"]) == 8 and v.get("truncated") is True, repr(v)[:200])
    kind, v = run("notable_changes", {"limit": 50})
    check("notable_changes(limit=50) at the maximum: 12 alerts, truncated absent (cannot be probed past 50)",
          kind == "ok" and len(v["alerts"]) == 12 and "truncated" not in v, repr(v)[:200])
    for bad in (0, 51):
        kind, text = run("notable_changes", {"limit": bad})
        check(f"notable_changes(limit={bad}) raises, naming 1 to 50", kind == "tool_error" and "1 to 50" in text, f"{kind}: {text}")


def main() -> int:
    check_synonyms()
    check_conflicts()
    check_unrelated_unknown()
    check_list_limits()
    check_notable_limits()

    if failures:
        print(f"FAILURES ({len(failures)}):")
        for f in failures:
            print("  -", f)
        return 1
    print("PASS: test_argument_synonyms (synonyms rewritten to the real argument, conflicts named, unrelated unknowns refused, limit truncates and names its range)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
