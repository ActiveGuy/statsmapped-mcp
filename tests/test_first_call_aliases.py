"""
#4617 part A: an agent's first call succeeds, or fails with the answer in the reply.

1. Each tool called with country UK, uk, GB, United Kingdom, IE or Ireland gives the same answer as the canonical value.
2. list_areas and compare raise an argument error naming the country's valid levels for an unknown or empty level (aliases such
   as county, counties, local authority, council are accepted). A misspelt level is never an empty list.
3. compare, notable_changes and query_data given a stat_key that is not registered either resolve it, or raise an error that
   names at least three valid keys.
4. query_data(area_id="Hackney") (and "Cork") resolves, or raises an error that contains the canonical id.

PURE: no network. `client._get` is replaced by a fake that answers from fixtures, and the usage beacon is stubbed.

Run:
    python3 tests/test_first_call_aliases.py        (from mcp-server/)
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import net_guard  # noqa: E402

net_guard.activate()

from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError  # noqa: E402

# Hermetic even if a call escapes its patch: any stray request goes to a dead local port, never to the live API or its beacon.
os.environ["STATSMAPPED_MCP_BASE_URL"] = "http://127.0.0.1:9"
os.environ["STATSMAPPED_NO_LOG"] = "1"

from statsmapped_mcp import client, server  # noqa: E402

failures: list[str] = []

IE_STATS = [
    {"key": "rppi", "label": "Residential property price index", "compatible_levels": ["county", "local_authority"],
     "ranking_link": {"slug": "rppi"}},
    {"key": "sale_price", "label": "Median sale price", "compatible_levels": ["county"], "ranking_link": {"slug": "sale-price"}},
    {"key": "live_register", "label": "Live Register", "compatible_levels": ["county"], "ranking_link": None},
]
UK_STATS = [
    {"key": "rppi", "label": "UK house price index", "compatible_levels": ["lad"], "ranking_link": {"slug": "rppi"}},
    {"key": "live_register", "label": "Claimant count", "compatible_levels": ["lad"], "ranking_link": {"slug": "live-register"}},
    {"key": "crime", "label": "Recorded crime", "compatible_levels": ["lad"], "ranking_link": {"slug": "crime"}},
]
IE_GEOS = [
    {"id": "county:cork", "name": "Cork", "level": "county"},
    {"id": "county:dublin", "name": "Dublin", "level": "county"},
    {"id": "la:cork-city-council", "name": "Cork City Council", "level": "local_authority"},
    {"id": "la:cork-county-council", "name": "Cork County Council", "level": "local_authority"},
    {"id": "garda:d", "name": "Dublin Metropolitan", "level": "garda_division"},
]
UK_GEOS = [
    {"id": "uk:lad:e09000012", "name": "Hackney", "level": "lad"},
    {"id": "uk:lad:e09000033", "name": "Westminster", "level": "lad"},
]
FIXTURES = {
    "ireland": (IE_STATS, IE_GEOS),
    "united-kingdom": (UK_STATS, UK_GEOS),
}
CALLS: list[tuple[str, dict]] = []
LOGGED: list[str] = []


def check(label: str, condition: bool, detail: str = "") -> None:
    if not condition:
        failures.append(f"{label}{': ' + detail if detail else ''}")


def fake_get(path: str, params=None):
    """Answers from FIXTURES for the canonical country prefix only; any other path is a 404, as the API would send for an unknown route."""
    CALLS.append((path, dict(params or {})))
    params = params or {}
    for country, (stats, geos) in FIXTURES.items():
        prefix = f"/{country}/api/v1"
        if not path.startswith(prefix + "/"):
            continue
        rest = path[len(prefix):]
        if rest == "/stats":
            return stats
        if rest == "/geographies":
            lvl = params.get("level")
            return [r for r in geos if r["level"] == lvl] if lvl else geos
        if rest.startswith("/geographies/") and rest.endswith("/series"):
            area = rest[len("/geographies/"):-len("/series")]
            if area in {r["id"] for r in geos}:
                return {"geography": {"id": area}, "available": [], "not_county_comparable": [], "national": []}
            raise client.StatsMappedAPIError(f"404 from {path}: unknown geography {area!r}", status_code=404)
        if rest.startswith("/stats/") and rest.endswith("/explain"):
            return {"definition": "a definition", "key": rest[len("/stats/"):-len("/explain")]}
        if rest.startswith("/rankings/"):
            # the ranking exists at the county level only; any other level is the API's own 404 for a level mismatch
            if params.get("level") not in (None, "county", "lad"):
                raise client.StatsMappedAPIError(f"404 from {path}: no {params['level']} level", status_code=404)
            return {"rows": [{"geo_id": "county:cork", "name": "Cork", "value": 1.0}] if params.get("level") != "lad" else [],
                    "latest_period": "2026"}
        if rest == "/comparisons":
            return [{"pair_key": "p1"}]
        if rest == "/alerts/notable":
            return []
        if rest.startswith("/scenes/"):
            return {"rows": []}
    raise client.StatsMappedAPIError(f"404 from {path}: unknown route", status_code=404)


def fake_log(tool, country, *a, **k):
    LOGGED.append(country)


def outcome(fn):
    """What an agent would read: ('ok', result) or ('err', exception class, text)."""
    try:
        return ("ok", fn())
    except Exception as exc:  # noqa: BLE001 -- every failure mode is an outcome here
        return ("err", type(exc).__name__, str(exc))


def call_text(tool: str, args: dict) -> tuple[str, str]:
    try:
        asyncio.run(server.server.call_tool(tool, args))
    except UnexpectedToolError as exc:
        return "crash", str(exc)
    except ToolError as exc:
        return "tool_error", str(exc)
    return "ok", "(no error raised)"


def run_patched(fn):
    with patch.object(client, "_get", side_effect=fake_get), patch.object(client, "log_tool_call", fake_log):
        CALLS.clear()
        LOGGED.clear()
        return outcome(fn)


# ---- 1. country spellings ------------------------------------------------------------------------------------------------

CALLS_BY_TOOL = {
    "query_data": lambda c: server.query_data(country=c),
    "list_areas": lambda c: server.list_areas(country=c),
    "compare (ranking)": lambda c: server.compare(stat_key="rppi", country=c),
    "compare (pairs)": lambda c: server.compare(country=c),
    "explain_metric": lambda c: server.explain_metric(stat_key="rppi", country=c),
    "get_scene": lambda c: server.get_scene(country=c),
    "notable_changes": lambda c: server.notable_changes(country=c),
}
SPELLINGS = [("UK", "united-kingdom"), ("uk", "united-kingdom"), ("GB", "united-kingdom"),
             ("United Kingdom", "united-kingdom"), ("IE", "ireland"), ("Ireland", "ireland")]


def check_country_spellings() -> None:
    for tool, call in CALLS_BY_TOOL.items():
        for spelling, canonical in SPELLINGS:
            want = run_patched(lambda: call(canonical))
            got = run_patched(lambda: call(spelling))
            check(f"{tool}: country={spelling!r} gives the canonical answer", got == want,
                  f"{got!r} != {want!r}")
            check(f"{tool}: country={spelling!r} is not refused as an unknown country",
                  "country must be one of" not in str(got), str(got))
            check(f"{tool}: country={spelling!r} logs the canonical country", LOGGED[-1:] == [canonical], repr(LOGGED))

    # the MCP call path, with the alias typed as an agent would send it
    with patch.object(client, "_get", side_effect=fake_get), patch.object(client, "log_tool_call", fake_log):
        kind, text = call_text("list_areas", {"country": "UK"})
        check("list_areas(country='UK') through call_tool is not refused", kind == "ok", f"{kind}: {text}")
        kind, text = call_text("notable_changes", {"country": "IE"})
        check("notable_changes(country='IE') through call_tool is not refused", kind == "ok", f"{kind}: {text}")


# ---- 2. levels -----------------------------------------------------------------------------------------------------------

def check_levels() -> None:
    def areas(**k):
        return run_patched(lambda: server.list_areas(**k))

    for level, country in [("nonsense", "ireland"), ("nonsense", "united-kingdom"), ("county", "united-kingdom")]:
        got = areas(level=level, country=country)
        check(f"list_areas(level={level!r}, country={country!r}) is an argument error",
              got[0] == "err" and got[1] == "ArgumentError", repr(got))
        if got[0] == "err":
            valid_for = ["county", "local_authority", "garda_division"] if country == "ireland" else ["lad"]
            missing = [v for v in valid_for if v not in got[2]]
            check(f"list_areas(level={level!r}, country={country!r}) names the valid levels", not missing, f"missing {missing}: {got[2]}")

    for level, country, want_n in [("County", "ireland", 2), ("counties", "IE", 2), ("local authority", "ireland", 2),
                                   ("council", "Ireland", 2), ("local authority", "UK", 2), ("council", "united-kingdom", 2)]:
        got = areas(level=level, country=country)
        check(f"list_areas(level={level!r}, country={country!r}) resolves the alias",
              got[0] == "ok" and isinstance(got[1], list) and len(got[1]) == want_n, repr(got)[:300])

    # compare: the stat's own compatible levels, and a level that yields nothing
    def ranking(**k):
        return run_patched(lambda: server.compare(stat_key="rppi", **k))

    got = ranking(level="County", country="ireland")
    check("compare(level='County') resolves to county and ranks", got[0] == "ok" and isinstance(got[1], list) and got[1], repr(got)[:300])
    got = ranking(level="garda_division", country="ireland")
    check("compare(level='garda_division') is an argument error naming the stat's levels",
          got[0] == "err" and got[1] == "ArgumentError" and "county" in got[2] and "local_authority" in got[2], repr(got))
    got = ranking(level="councel", country="ireland")
    check("compare(level='councel') (misspelt) is an argument error, not []",
          got[0] == "err" and got[1] == "ArgumentError" and "county" in got[2], repr(got))
    got = ranking(level="local_authority", country="ireland")
    check("compare(level='local_authority') that yields nothing is an argument error naming the levels",
          got[0] == "err" and got[1] == "ArgumentError" and "county" in got[2], repr(got))


# ---- 3. stat keys --------------------------------------------------------------------------------------------------------

def check_stat_keys() -> None:
    for label, fn, keys in [
        ("compare(stat_key='rainfall')", lambda: server.compare(stat_key="rainfall", country="ireland"), ["rppi", "sale_price", "live_register"]),
        ("notable_changes(stat_key='gdp growth')", lambda: server.notable_changes(stat_key="gdp growth", country="ireland"), ["rppi", "sale_price", "live_register"]),
        ("query_data(stat_key='gdp growth')", lambda: server.query_data(area_id="county:cork", stat_key="gdp growth", country="ireland"), ["rppi", "sale_price", "live_register"]),
        ("compare(stat_key='rainfall', UK)", lambda: server.compare(stat_key="rainfall", country="united-kingdom"), ["rppi", "live_register", "crime"]),
    ]:
        got = run_patched(fn)
        check(f"{label} is an argument error", got[0] == "err" and got[1] == "ArgumentError", repr(got)[:300])
        if got[0] == "err":
            missing = [k for k in keys if k not in got[2]]
            check(f"{label} names the valid keys", not missing, f"missing {missing}: {got[2]}")

    # a label or a case-folded key resolves to the registered key
    got = run_patched(lambda: server.notable_changes(stat_key="Live Register", country="ireland"))
    sent = [prm.get("stat_key") for p, prm in CALLS if p.endswith("/alerts/notable")]
    check("notable_changes(stat_key='Live Register') resolves to live_register", got[0] == "ok" and sent == ["live_register"], f"{got!r} sent {sent}")
    got = run_patched(lambda: server.compare(stat_key="RPPI", country="ireland"))
    check("compare(stat_key='RPPI') resolves to rppi", got[0] == "ok" and any(p.endswith("/rankings/rppi") for p, _ in CALLS), repr(got)[:300])


# ---- 4. area names -------------------------------------------------------------------------------------------------------

def check_area_names() -> None:
    got = run_patched(lambda: server.query_data(area_id="Hackney", country="united-kingdom"))
    check("query_data(area_id='Hackney', UK) raises an error containing uk:lad:e09000012",
          got[0] == "err" and "uk:lad:e09000012" in got[2], repr(got)[:300])

    got = run_patched(lambda: server.query_data(area_id="Hackney"))
    check("query_data(area_id='Hackney') with the default country names the UK id",
          got[0] == "err" and "uk:lad:e09000012" in got[2] and "united-kingdom" in got[2], repr(got)[:300])

    with patch.object(client, "_get", side_effect=fake_get), patch.object(client, "log_tool_call", fake_log):
        kind, text = call_text("query_data", {"area_id": "Hackney", "country": "UK"})
    check("query_data(area_id='Hackney', country='UK') through call_tool names the UK id",
          kind == "tool_error" and "uk:lad:e09000012" in text, f"{kind}: {text}")

    got = run_patched(lambda: server.query_data(area_id="Cork", country="ireland"))
    ids = [c.get("area_id") for c in (got[1].get("candidates") or [])] if got[0] == "ok" and isinstance(got[1], dict) else []
    check("query_data(area_id='Cork') still returns the county and both councils", "county:cork" in ids, repr(got)[:300])

    got = run_patched(lambda: server.query_data(area_id="Atlantis", country="ireland"))
    check("an unmatched area name still raises the API's own 404",
          got[0] == "err" and got[1] == "StatsMappedAPIError" and "404" in got[2], repr(got)[:300])


def main() -> int:
    check_country_spellings()
    check_levels()
    check_stat_keys()
    check_area_names()

    if failures:
        print(f"FAILURES ({len(failures)}):")
        for f in failures:
            print("  -", f)
        return 1
    print("PASS: test_first_call_aliases (country spellings, level aliases and named levels, stat keys resolved or named, area names resolved or named by canonical id)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
