"""
`brief_me_on_county` (#6816): one paragraph on one Irish county, built from the existing list_areas, list_area_datasets and get_notable_changes paths.
Every returned figure carries source, date and caveat; an unknown county is an error, never an invented brief. No network, no database: the client functions are stubbed.

Run:
    python mcp-server/tests/test_brief_me_on_county.py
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

AREAS = [{"id": "county:kerry", "name": "Kerry", "level": "county"}, {"id": "county:cork", "name": "Cork", "level": "county"}]
LISTING = {"available": [
    {"series_key": "sale_price_kerry", "display_name": "Median sale price", "stat_key": "sale_price", "unit": "EUR", "latest_period": "2026Q2",
     "latest_value": 310000, "year_on_year_pct": 4.1, "caveats": [{"label": "Provisional", "severity": "info"}], "source_url": "https://example.test/ppr"},
    {"series_key": "rent_kerry", "display_name": "Average weekly rent", "stat_key": "rent", "unit": "EUR", "latest_period": "2021",
     "latest_value": 190, "caveats": [], "publisher": "CSO", "vintage": "Census 2022"},
    {"series_key": "empty", "display_name": "No value", "latest_value": None},
]}
ALERTS = {"alerts": [{"stat_key": "sale_price", "geography_id": "county:kerry", "period": "2026Q2", "direction": "up"}], "count": 1}


def _call(county, **kw):
    with patch.object(server.client, "list_areas", return_value=AREAS), \
            patch.object(server.client, "list_area_datasets", return_value=LISTING), \
            patch.object(server.client, "get_notable_changes", return_value=ALERTS), \
            patch.object(server.client, "log_tool_call"):
        return server.brief_me_on_county(county, **kw)


def _test_listed_and_figures_carry_source_date_caveat_problems() -> list[str]:
    bad: list[str] = []
    if "brief_me_on_county" not in [t.name for t in server.server._tool_manager.list_tools()]:
        bad.append("brief_me_on_county is not a registered MCP tool")
    r = _call("Kerry")
    if r["county"] != "county:kerry" or not isinstance(r["brief"], str) or "\n" in r["brief"]:
        bad.append(f"expected one paragraph for county:kerry, got {r.get('brief')!r}")
    if len(r["figures"]) != 2:
        bad.append(f"series without a value must be dropped, got {len(r['figures'])} figures")
    for f in r["figures"] + r["notable_changes"]:
        for k in ("source", "date", "caveat"):
            if not f.get(k):
                bad.append(f"{f} lacks {k}")
    first = r["figures"][0]
    if (first["source"], first["date"], first["caveat"], first["value"]) != ("https://example.test/ppr", "2026Q2", "Provisional", 310000):
        bad.append(f"figure fields not passed through unchanged: {first}")
    if r["figures"][1]["source"] != "CSO" or r["figures"][1]["date"] != "Census 2022":
        bad.append(f"publisher/vintage fallback wrong: {r['figures'][1]}")
    if "310000" not in r["brief"] or "2026Q2" not in r["brief"]:
        bad.append("the paragraph does not state the figure and its date")
    if _call("county:kerry")["county"] != "county:kerry":
        bad.append("an id is not accepted")
    return bad


def _test_unknown_county_refused_problems() -> list[str]:
    bad: list[str] = []
    for name in ("Atlantis", "", "   "):
        try:
            _call(name)
            bad.append(f"{name!r} returned a brief instead of an error")
        except client.ArgumentError:
            pass
    with patch.object(server.client, "list_areas", return_value=AREAS), \
            patch.object(server.client, "list_area_datasets") as lad, \
            patch.object(server.client, "log_tool_call"):
        try:
            server.brief_me_on_county("Atlantis")
        except client.ArgumentError:
            pass
        if lad.called:
            bad.append("figures were fetched for an unknown county")
    return bad


def _test_ireland_only_and_limit_problems() -> list[str]:
    bad: list[str] = []
    for kw in ({"country": "united-kingdom"}, {"limit": 0}, {"limit": 11}):
        try:
            _call("Kerry", **kw)
            bad.append(f"{kw} was not refused")
        except client.ArgumentError:
            pass
    return bad


# #6816: plain-assert wrappers, so a pytest `::name` run fails too (the problem lists alone pass vacuously under pytest).
def test_listed_and_figures_carry_source_date_caveat() -> None:
    bad = _test_listed_and_figures_carry_source_date_caveat_problems()
    assert not bad, bad


def test_unknown_county_refused() -> None:
    bad = _test_unknown_county_refused_problems()
    assert not bad, bad


def test_ireland_only_and_limit() -> None:
    bad = _test_ireland_only_and_limit_problems()
    assert not bad, bad


if __name__ == "__main__":
    problems: list[str] = []
    for name, fn in (("test_listed_and_figures_carry_source_date_caveat", _test_listed_and_figures_carry_source_date_caveat_problems), ("test_unknown_county_refused", _test_unknown_county_refused_problems), ("test_ireland_only_and_limit", _test_ireland_only_and_limit_problems)):
        problems += [f"{name}: {p}" for p in fn()]
    if problems:
        print("FAIL")
        for p in problems:
            print("  -", p)
        raise SystemExit(1)
    print("OK  test_brief_me_on_county")
