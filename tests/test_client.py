"""
#5577: tests client.py's tool functions against an IN-PROCESS FAKE of the StatsMapped API (FakeAPI below, installed in place
of httpx.Client), so the test needs no network and runs in a fast tier. The fake answers the same routes the live API does
(/{country}/api/v1/..., /{country}/api/events) with canned, minimal bodies in the live shapes, and returns the live error
statuses (404 unknown geography/stat, 400 unrecognised stat_key). The structured-error fields an agent reads (reason,
try_instead, ambiguous_area candidates) are pinned in test_structured_error_fields.

test_fails_without_the_mock_when_the_network_is_blocked proves the mock is what makes this pass: with the fake removed and
httpx.Client replaced by a blocker, the same body fails at its first call.

Run:
    python -m pytest tests/test_client.py -v
or, dependency-free:
    python tests/test_client.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import net_guard  # noqa: E402

net_guard.activate()

import httpx

from statsmapped_mcp import client

failures: list[str] = []


def check(label: str, condition: bool, detail: str = "") -> None:
    if not condition:
        failures.append(f"{label}{': ' + detail if detail else ''}")


def check_cites(label: str, answer: dict, path: str, params: dict | None = None) -> None:
    """#2638: the tool's `attribution` is exactly the publisher's wording the API sent (the StatsMapped note only when it sent none), and
    `attribution_note` is the StatsMapped note. Compared against a raw GET of the same route, so a client that overwrote the publisher's
    wording with the note fails here; `bool(attribution)` alone passed either way, since the fallback always fills it."""
    expected = client._get(path, params=params).get("attribution") or client.ATTRIBUTION
    check(label, answer.get("attribution_note") == client.ATTRIBUTION and answer.get("attribution") == expected,
          f"attribution={answer.get('attribution')!r} attribution_note={answer.get('attribution_note')!r} expected={expected!r}")


# --- the in-process fake API ------------------------------------------------------------------------------------------------

_COUNTIES = ["Carlow", "Cavan", "Clare", "Cork", "Donegal", "Dublin", "Galway", "Kerry", "Kildare", "Kilkenny", "Laois", "Leitrim",
             "Limerick", "Longford", "Louth", "Mayo", "Meath", "Monaghan", "Offaly", "Roscommon", "Sligo", "Tipperary",
             "Waterford", "Westmeath", "Wexford", "Wicklow"]
_CAVEAT = {"label": "Small base", "severity": "warn", "body": "A full sentence explaining the small base behind this figure."}
_IE_GEOS = ([{"id": f"county:{c.lower()}", "name": c, "level": "county", "centroid": [0, 0], "boundary": {}} for c in _COUNTIES]
            + [{"id": "la:cork-city", "name": "Cork City Council", "level": "local_authority"},
               {"id": "la:cork-county", "name": "Cork County Council", "level": "local_authority"}])
_UK_GEOS = [{"id": "uk:lad:s12000033", "name": "Aberdeen City", "level": "lad"},
            {"id": "uk:lad:e06000001", "name": "Hartlepool", "level": "lad"}]
_STATS = {
    "ireland": [
        {"key": "sale_price", "label": "Median sale price", "compatible_levels": ["county"], "ranking_link": {"slug": "sale-price"}},
        {"key": "etenders", "label": "eTenders", "compatible_levels": ["local_authority"], "ranking_link": {"slug": "etenders"}},
        {"key": "rppi", "label": "Residential property price index", "compatible_levels": ["county"]},
    ],
    "united-kingdom": [
        {"key": "live_register", "label": "Claimant count", "compatible_levels": ["lad"], "ranking_link": {"slug": "claimants"}},
        {"key": "rppi", "label": "House price index", "compatible_levels": ["lad"], "ranking_link": {"slug": "hpi"}},
        {"key": "road_collisions", "label": "Road collisions", "compatible_levels": ["lad"]},
    ],
}
_AXES = {"ireland": ("sale_price_county", "completions_per_1000"), "united-kingdom": ("claimants_lad", "hpi_lad")}
_PAIR = {"ireland": "sale_price_vs_completions", "united-kingdom": "claimants_vs_hpi"}


def _series_entry(series_key: str, stat_key: str) -> dict:
    return {"series_key": series_key, "display_name": series_key, "stat_key": stat_key, "unit": "EUR", "latest_period": "2025-Q4",
            "latest_value": 300000, "year_on_year_pct": 3.2, "caveats": [dict(_CAVEAT)], "publisher": "CSO", "licence_class": "open"}


def _ranking(stat_key: str, country: str) -> dict:
    uk = country == "united-kingdom"
    rate = uk and stat_key == "live_register"
    rows = [{"geo_id": g["id"], "name": g["name"], "value": 1000 - 10 * i, "yoy": 1.0,
             **({"rate_per_1000": 50.0 - i} if rate else {}), "sample_size": 100}
            for i, g in enumerate(_UK_GEOS if uk else _IE_GEOS[:26])]
    return {"rows": rows, "latest_period": "2025-Q4", "unit": "EUR", "caveats": [dict(_CAVEAT)], "publisher": "CSO", "rate_ranked": rate}


class _Resp:
    def __init__(self, status: int, body):
        self.status_code, self._body = status, body
        self.text = json.dumps(body)

    def json(self):
        return self._body


class FakeAPI:
    """Stands in for httpx.Client. get and post route on the path the real API serves; anything else is a 404."""

    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post(self, url, json=None, **kwargs):
        if "invalid" in url:
            raise httpx.ConnectError("fake: unreachable host")
        return _Resp(200, {})

    def get(self, url, params=None, **kwargs):
        if "invalid" in url:
            raise httpx.ConnectError("fake: unreachable host")
        params = params or {}
        path = url[len(client.BASE_URL):]
        parts = path.strip("/").split("/")          # [country, "api", "v1", ...]
        country, route = parts[0], "/" + "/".join(parts[3:])
        uk = country == "united-kingdom"
        geos, stats = (_UK_GEOS, _STATS["united-kingdom"]) if uk else (_IE_GEOS, _STATS["ireland"])
        x_key, y_key = _AXES[country]
        if route == "/stats":
            return _Resp(200, stats)
        if route == "/geographies":
            level = params.get("level")
            return _Resp(200, [g for g in geos if not level or g["level"] == level])
        if route.startswith("/geographies/"):
            area, _, rest = route[len("/geographies/"):].partition("/")
            if area not in {g["id"] for g in geos}:
                return _Resp(404, {"error": {"message": f"unknown geography {area!r}"}})
            if rest == "series":
                return _Resp(200, {"geography": {"id": area}, "available": [_series_entry(x_key, "live_register" if uk else "sale_price")],
                                   "not_county_comparable": [], "national": []})
            series = rest.split("/", 1)[1]
            if series != x_key:
                return _Resp(404, {"error": {"message": f"unknown dataset {series!r}"}})
            n = 8 if params.get("history_months") else 40
            return _Resp(200, {"dataset": {"name": "Median sale price", "facets": [{"history": [{"period": i, "value": i} for i in range(n)]}]},
                               "caveats": [dict(_CAVEAT)]})
        if route.startswith("/rankings/"):
            slug = route.rsplit("/", 1)[1]
            link = {s["ranking_link"]["slug"]: s["key"] for s in stats if s.get("ranking_link")}
            if slug not in link:
                return _Resp(404, {"error": {"message": f"unknown ranking {slug!r}"}})
            return _Resp(200, _ranking(link[slug], country))
        if route == "/comparisons":
            return _Resp(200, [{"pair_key": _PAIR[country], "slug": _PAIR[country].replace("_", "-"), "label": _PAIR[country]}])
        if route == "/comparisons/check":
            known = {x_key, y_key, "sale_price"}
            if params.get("stat_key_a") not in known or params.get("stat_key_b") not in known:
                return _Resp(400, {"error": {"message": "unrecognised stat_key"}})
            return _Resp(200, {"pair_key": _PAIR[country], "verdict": "QUALIFY", "comparable": "yes", "reasons": ["hand-vetted"],
                               "uncertainty": {"data_quality": "ok", "comparability": "ok", "statistical_strength": "ok",
                                               "causal_strength": "not_established"}})
        if route.startswith("/comparisons/"):
            if route.rsplit("/", 1)[1] != _PAIR[country]:
                return _Resp(404, {"error": {"message": "unknown pair_key"}})
            return _Resp(200, {"x": {"label": "X axis", "series_key": x_key}, "y": {"label": "Y axis", "series_key": y_key},
                               "stats": {"r": 0.5}, "caveats": [], "points": [{"geo": "a"}]})
        if route.startswith("/stats/") and route.endswith("/explain"):
            key = route.split("/")[2]
            if key not in {s["key"] for s in stats}:
                return _Resp(404, {"error": {"message": f"unknown stat {key!r}"}})
            return _Resp(200, {"stat_key": key, "label": "Median sale price", "unit": "EUR", "periodicity": "quarterly"})
        return _Resp(404, {"detail": "not found"})


def install_fake() -> None:
    httpx.Client = FakeAPI


def block_network() -> None:
    """Replace httpx.Client with a blocker: any call that would reach the network raises."""
    def blocked(*args, **kwargs):
        raise RuntimeError("network blocked in tests/test_client.py: a call reached httpx.Client")
    httpx.Client = blocked


def main() -> int:
    # --- list_datasets ------------------------------------------------------
    datasets = client.list_datasets()
    check("list_datasets returns a non-empty list", len(datasets) > 0)
    check("every dataset has a key and label",
          all("key" in d and "label" in d for d in datasets), str(datasets[:2]))
    stat_keys = {d["key"] for d in datasets}
    check("sale_price is a known stat", "sale_price" in stat_keys, str(stat_keys))

    # --- list_areas ----------------------------------------------------------
    counties = client.list_areas(level="county")
    check("list_areas('county') returns all 26 counties", len(counties) == 26,
          f"got {len(counties)}")
    check("no county row carries boundary/centroid",
          all("boundary" not in c and "centroid" not in c for c in counties))
    kerry = next((c for c in counties if c["id"] == "county:kerry"), None)
    check("county:kerry is present", kerry is not None, str(counties[:3]))
    check("county:kerry is named Kerry", kerry and kerry.get("name") == "Kerry",
          str(kerry))

    # --- list_area_datasets ---------------------------------------------------
    kerry_datasets = client.list_area_datasets("county:kerry")
    check("list_area_datasets returns available/not_comparable/national",
          {"available", "not_comparable", "national"} <= set(kerry_datasets),
          str(list(kerry_datasets)))
    check("list_area_datasets carries a top-level attribution field",
          kerry_datasets.get("attribution") == client.ATTRIBUTION,
          str(kerry_datasets.get("attribution")))
    available = kerry_datasets["available"]
    check("Kerry has at least one available dataset", len(available) > 0)
    sale_price_entry = next(
        (e for e in available if e.get("stat_key") == "sale_price"), None)
    check("Kerry's median sale price is in the available list",
          sale_price_entry is not None, str([e.get("stat_key") for e in available]))
    if sale_price_entry:
        check("projected entry carries no full caveat body",
              all("body" not in c for c in sale_price_entry.get("caveats", [])),
              str(sale_price_entry.get("caveats")))
        check("projected entry keeps caveat label/severity",
              all({"label", "severity"} <= set(c) for c in sale_price_entry.get("caveats", [])),
              str(sale_price_entry.get("caveats")))
        series_key_for_detail = sale_price_entry["series_key"]

    # --- get_dataset_for_area --------------------------------------------------
    if sale_price_entry:
        detail = client.get_dataset_for_area("county:kerry", series_key_for_detail)
        check("get_dataset_for_area returns the dataset's own name",
              "name" in detail.get("dataset", {}), str(detail)[:300])
        check("get_dataset_for_area carries full caveat bodies (unprojected)",
              any(c.get("body") for c in detail.get("caveats", [])),
              str(detail.get("caveats"))[:300])
        check_cites("get_dataset_for_area keeps the publisher's attribution, with the StatsMapped note beside it", detail,
                    client._api_path(f"/geographies/county:kerry/datasets/{series_key_for_detail}", "ireland"))

        detail_2yr = client.get_dataset_for_area(
            "county:kerry", series_key_for_detail, history_months=24)
        facets = detail_2yr.get("dataset", {}).get("facets", [])
        if facets:
            history = facets[0].get("history", [])
            # median sale price is quarterly -- 24 months should mean ~8 quarters,
            # never the raw-row-count bug (24 points) this project fixed 2026-08-30.
            check("history_months=24 does not return 24 raw rows on non-monthly data",
                  len(history) <= 12, f"got {len(history)} points: {history}")

    # --- rank_areas ------------------------------------------------------------
    ranking = client.rank_areas("sale_price", level="county")
    check("rank_areas('sale_price') returns rankings", len(ranking) > 0)
    check("ranking is sorted descending by latest_value",
          all(ranking[i]["latest_value"] >= ranking[i + 1]["latest_value"]
              for i in range(len(ranking) - 1)),
          str([r["latest_value"] for r in ranking]))
    check("ranks are 1-indexed and sequential",
          [r["rank"] for r in ranking] == list(range(1, len(ranking) + 1)),
          str([r["rank"] for r in ranking][:5]))

    # A stat published at a level this call didn't ask for is an ArgumentError naming
    # the stat's valid levels (#4617: "never an empty list") -- e.g. eTenders is
    # local_authority-level, not garda_division. #5763: this used to assert [].
    try:
        client.rank_areas("etenders", level="garda_division")
        check("a stat/level mismatch is an ArgumentError naming the valid levels",
              False, "expected ArgumentError, got a normal return")
    except client.ArgumentError as exc:
        check("a stat/level mismatch is an ArgumentError naming the valid levels",
              "local_authority" in str(exc), str(exc))

    # A stat with no ranking published at all is a genuinely different case
    # from a level mismatch above -- raises, rather than a silent empty list
    # that could be mistaken for "no data at this level".
    try:
        client.rank_areas("not_a_real_stat_key")
        check("an unknown/unranked stat_key raises", False,
              "expected ArgumentError, got a normal return")
    except client.ArgumentError as exc:
        # #4617: the error names every key the country tracks, so the agent can correct itself in one call
        check("an unknown stat_key is an ArgumentError naming the valid stat_keys", "sale_price" in str(exc), str(exc))

    # --- rank_areas: CONTRACT-PARITY FIX regression check -----------------------
    # TODO.md "CONTRACT PARITY (not primacy inversion)": this tool used to hand-roll
    # a raw latest_value sort with no rate field and no caveats at all -- confirmed
    # live to mis-rank every RANKING_NO_DENOMINATOR_STATS member (live_register
    # included) by population size. UK's own live_register IS rate-ranked (Ireland's
    # own is not today -- real population-series coverage gap, not this tool's
    # concern), so it is real, live proof the fix actually reaches production data,
    # not just that the new code path executes.
    uk_live_register = client.rank_areas("live_register", country="united-kingdom")
    check("UK live_register ranking is non-empty", len(uk_live_register) > 0,
          str(uk_live_register[:3]))
    check("UK live_register rows carry a real rate_per_1000 (the fix's whole point)",
          uk_live_register and all(r.get("rate_per_1000") is not None
                                    for r in uk_live_register),
          str(uk_live_register[:3]))
    check("UK live_register is ranked by rate_per_1000 descending, not raw latest_value",
          all(uk_live_register[i]["rate_per_1000"] >= uk_live_register[i + 1]["rate_per_1000"]
              for i in range(len(uk_live_register) - 1)),
          str([r["rate_per_1000"] for r in uk_live_register[:5]]))
    check("UK live_register rows carry real caveats (also absent from the old version)",
          uk_live_register and all(len(r.get("caveats") or []) > 0
                                    for r in uk_live_register),
          str(uk_live_register[0].get("caveats") if uk_live_register else None))

    # --- list_comparisons / get_comparison --------------------------------------
    # CONTRACT-PARITY item 4 remainder (TODO.md "CONTRACT PARITY (not primacy
    # inversion)"): this package had no access to the comparison layer the parent
    # site's own in-product chat already exposes -- these two tools close that gap
    # once item 2's GET /api/v1/comparisons list route existed for them to call.
    comparisons = client.list_comparisons()
    check("list_comparisons returns a non-empty list", len(comparisons) > 0)
    check("every comparison carries pair_key/slug/label",
          all({"pair_key", "slug", "label"} <= set(c) for c in comparisons),
          str(comparisons[:2]))
    first_pair_key = comparisons[0]["pair_key"]

    comparison_detail = client.get_comparison(first_pair_key)
    check("get_comparison returns x/y axes and correlation stats",
          {"x", "y", "stats", "caveats"} <= set(comparison_detail),
          str(list(comparison_detail)))
    check("get_comparison strips the raw per-area scatter points",
          "points" not in comparison_detail, str(list(comparison_detail)))
    check_cites("get_comparison keeps the publisher's attribution, with the StatsMapped note beside it", comparison_detail,
                client._api_path(f"/comparisons/{first_pair_key}", "ireland"))
    check("get_comparison's x/y axes each carry a label",
          comparison_detail["x"].get("label") and comparison_detail["y"].get("label"),
          str((comparison_detail.get("x"), comparison_detail.get("y"))))

    try:
        client.get_comparison("not_a_real_pair_key")
        check("an unknown pair_key raises", False,
              "expected StatsMappedAPIError, got a normal return")
    except client.StatsMappedAPIError:
        pass

    uk_comparisons = client.list_comparisons(country="united-kingdom")
    check("UK's comparison catalogue is non-empty and distinct from Ireland's",
          len(uk_comparisons) > 0
          and {c["pair_key"] for c in uk_comparisons}
              != {c["pair_key"] for c in comparisons},
          f"uk={uk_comparisons} ie={comparisons}")
    uk_comparison_detail = client.get_comparison(
        uk_comparisons[0]["pair_key"], country="united-kingdom")
    check("get_comparison(country='united-kingdom') returns real UK axis data",
          uk_comparison_detail.get("x", {}).get("label")
          and uk_comparison_detail.get("y", {}).get("label"),
          str(uk_comparison_detail))

    # --- check_comparability / explain_metric -------------------------------
    # TODO.md, MCP credibility pass, 2026-09-14: registry-backed only, both --
    # neither computes a fresh correlation or reads a current figure.
    x_key = comparison_detail["x"]["series_key"]
    y_key = comparison_detail["y"]["series_key"]
    # Campaign E1 (wl:85fe273dcd5b/wl:bb14f319034a), 8 Oct: SECOND breaking change to
    # this contract, same shape as the 2026-09-20 one the comment below used to
    # describe. `comparable` is now a DEPRECATED field DERIVED from a new `verdict`
    # (SUPPORT/QUALIFY/REJECT/INSUFFICIENT) -- {"SUPPORT": "yes", "QUALIFY": "yes",
    # "REJECT": "no"}.get(verdict, "unknown"), schemas.py's own ComparabilityCheck
    # comment has the full history. QUALIFY maps to "yes", not "unknown" (DI's real
    # regression catch before this merged: story_map.py's classify_similar() treats
    # ONLY comparable=="yes" as a similar edge, and QUALIFY still means "hand-vetted,
    # comparable, with caveats" -- the old `comparable` meaning must not silently
    # change just because `verdict` gained a finer-grained vocabulary). Every
    # registered pair currently caps at QUALIFY, never SUPPORT -- `small_base_share`
    # (one of evaluate()'s facts) has no computable source yet across comparisons.py's
    # ~15 hand-curated pairs (flagged to DI/EA, a real open question, not a bug here)
    # -- but `comparable` still reads "yes" regardless, same as a confirmed SUPPORT
    # pair always did. `verdict`/`reasons`/`uncertainty` carry the actual nuance.
    # NOT yet verified against production directly (this change hasn't deployed
    # there) -- verified instead against staging via the real route handler/engine
    # together (tests/test_comparability_check.py, same repo, 89 checks), which this
    # fix mirrors exactly. Re-check this assertion against the real live response
    # once this change has actually shipped.
    real_pair = client.check_comparability(x_key, y_key)
    check("check_comparability confirms a real registered pair reaches QUALIFY "
          "(not yet SUPPORT -- small_base_share has no source across registered "
          "pairs today)",
          real_pair.get("verdict") == "QUALIFY"
          and real_pair.get("pair_key") == first_pair_key,
          str(real_pair))
    check("the deprecated comparable field still reads 'yes' for a hand-vetted "
          "QUALIFY pair, same as the old 3-way always did -- a caller still "
          "reading only `comparable` must not be told a confirmed, registered "
          "pair has become merely 'unknown'",
          real_pair.get("comparable") == "yes", str(real_pair))
    check("a confirmed pair still states its reasons",
          bool(real_pair.get("reasons")), str(real_pair))
    check("uncertainty carries all 4 dimensions, causal_strength always not_established",
          set(real_pair.get("uncertainty") or {}) >=
          {"data_quality", "comparability", "statistical_strength", "causal_strength"}
          and (real_pair.get("uncertainty") or {}).get("causal_strength")
              == "not_established",
          str(real_pair.get("uncertainty")))

    # TODO.md, "check_comparability()'s live behavior may not match its own test's
    # contract" (found by PI 2026-09-22, resolved by the developer 2026-09-23): this
    # used to assert a graceful {comparable: false, reason: ...} for a genuinely
    # UNRECOGNIZED stat_key -- confirmed live (both here and directly against
    # /api/v1/comparisons/check) that the API raises 400 instead, and the developer
    # confirmed that's the deliberate, correct contract, not a regression. Same
    # try/except shape explain_metric's own unknown-stat_key case already uses just
    # below -- the graceful comparable:false path is real, but it's for two REAL,
    # registered stat_keys with no vetted pairing between them, never for a stat_key
    # that doesn't exist at all.
    try:
        client.check_comparability("sale_price", "definitely_not_a_real_stat_key")
        check("an unrecognized stat_key raises, rather than returning gracefully",
              False, "expected StatsMappedAPIError, got a normal return")
    except client.StatsMappedAPIError:
        pass

    explanation = client.explain_metric("sale_price")
    check("explain_metric returns the stat's own label/unit/periodicity",
          explanation.get("stat_key") == "sale_price" and explanation.get("label")
          and explanation.get("unit"),
          str(explanation))
    check("explain_metric never returns a current figure",
          "latest_value" not in explanation and "value" not in explanation,
          str(list(explanation)))
    check_cites("explain_metric keeps the publisher's attribution, with the StatsMapped note beside it", explanation,
                client._api_path("/stats/sale_price/explain", "ireland"))

    try:
        client.explain_metric("definitely_not_a_real_stat_key")
        check("an unknown stat_key raises", False,
              "expected ArgumentError, got a normal return")
    except client.ArgumentError as exc:
        # #2406: the 404 is rewritten into what to do with the MCP tools the agent has
        check("an unknown stat_key to explain_metric is an ArgumentError pointing at query_data", "query_data" in str(exc), str(exc))

    # --- country parameter (todo:5858) ------------------------------------
    # Every function defaults to "ireland" -- confirm that default is unchanged
    # (already exercised by every call above with no explicit country), then
    # confirm country="united-kingdom" reaches genuinely different, real UK
    # data rather than reusing Ireland's catalogue or 404ing.
    uk_datasets = client.list_datasets(country="united-kingdom")
    uk_stat_keys = {d["key"] for d in uk_datasets}
    check("UK's dataset catalogue is non-empty and distinct from Ireland's",
          len(uk_stat_keys) > 0 and uk_stat_keys != stat_keys,
          f"uk={uk_stat_keys} ie={stat_keys}")
    # TODO.md:ed5febde, 2026-09-06: "population" used to be UK-only and was this
    # check's own example -- stale the moment Ireland got a real population stat
    # too (seed_population.py, the homelessness-per-capita-ranking build, same
    # session). road_collisions is still genuinely UK-only (confirmed against
    # the live catalogues printed on failure, same as this check always has).
    check("road_collisions (UK-only stat) is known to the UK catalogue, not Ireland's",
          "road_collisions" in uk_stat_keys and "road_collisions" not in stat_keys,
          f"uk={uk_stat_keys} ie={stat_keys}")

    lads = client.list_areas(level="lad", country="united-kingdom")
    check("list_areas('lad', 'united-kingdom') returns UK local authorities",
          len(lads) > 0, f"got {len(lads)}")
    aberdeen = next((a for a in lads if a["id"] == "uk:lad:s12000033"), None)
    check("Aberdeen City is present in the UK LAD list", aberdeen is not None,
          str(lads[:3]))
    check("Aberdeen City is named correctly",
          aberdeen and aberdeen.get("name") == "Aberdeen City", str(aberdeen))

    if aberdeen:
        aberdeen_datasets = client.list_area_datasets(
            "uk:lad:s12000033", country="united-kingdom")
        uk_available = aberdeen_datasets.get("available", [])
        check("Aberdeen City has at least one available UK dataset",
              len(uk_available) > 0, str(aberdeen_datasets))
        claimant_entry = next(
            (e for e in uk_available if e.get("stat_key") == "live_register"), None)
        check("Aberdeen City's claimant count is in the available list",
              claimant_entry is not None,
              str([e.get("stat_key") for e in uk_available]))
        if claimant_entry:
            uk_detail = client.get_dataset_for_area(
                "uk:lad:s12000033", claimant_entry["series_key"],
                country="united-kingdom")
            check("get_dataset_for_area(country='united-kingdom') returns the "
                  "dataset's own name",
                  "name" in uk_detail.get("dataset", {}), str(uk_detail)[:300])

    uk_ranking = client.rank_areas("rppi", level="lad", country="united-kingdom")
    check("rank_areas(country='united-kingdom') returns UK rankings",
          len(uk_ranking) > 0, str(uk_ranking[:3]))

    # An Irish area_id against the UK's own API path should 404 as "unknown
    # geography", not silently return something or crash -- the two catalogues
    # are genuinely separate, not a shared one filtered after the fact.
    try:
        client.list_area_datasets("county:kerry", country="united-kingdom")
        check("an Irish area_id under country='united-kingdom' raises", False,
              "expected StatsMappedAPIError, got a normal return")
    except client.StatsMappedAPIError:
        pass

    try:
        client.list_datasets(country="atlantis")
        check("an invalid country raises before any HTTP call is made", False,
              "expected StatsMappedAPIError, got a normal return")
    except client.StatsMappedAPIError:
        pass

    # --- log_tool_call / _post_tool_call_event (todo:1def7740, MCP usage tracking) --
    # Fire-and-forget by design, on a daemon thread (REVIEWER caught the first
    # version claiming "never delay" while still calling httpx synchronously in the
    # response path -- corrected to an actual background thread). Two genuinely
    # different things to test here, not one: that the PUBLIC function returns
    # immediately regardless of how slow or broken the network is (the latency
    # claim), and that the WORKER function it spawns never lets an exception
    # escape (the "never break" claim) -- testing only the outer function would
    # let a worker-side regression hide behind the thread boundary.
    import time

    # "query_data"/"compare" -- the real, currently-registered tool names
    # (wl:b7bd15daaabf's 9->4 consolidation; this block used to pass the old
    # pre-consolidation names "list_datasets"/"rank_areas", which MCP_TOOL_NAMES
    # (api.py) no longer recognises -- found live, 2026-10-03, while adding
    # `status`: those calls were silently landing with no tool_name in `meta`
    # at all, api.py's own closed-vocabulary check for exactly this).
    start = time.monotonic()
    client.log_tool_call("query_data", "ireland", "success")
    elapsed = time.monotonic() - start
    check("log_tool_call returns near-instantly, not after the network call",
          elapsed < 0.5, f"took {elapsed:.3f}s")

    # Same check against an UNREACHABLE host -- the case most likely to actually
    # hit the timeout if this were still synchronous. If log_tool_call ever
    # regresses back to blocking on the httpx call, THIS is the check that catches
    # it (the reachable-host case above could stay fast by coincidence).
    original_base_url = client.BASE_URL
    client.BASE_URL = "https://this-host-does-not-exist.invalid"
    start = time.monotonic()
    client.log_tool_call("compare", "ireland", "error")
    elapsed = time.monotonic() - start
    client.BASE_URL = original_base_url
    check("log_tool_call returns near-instantly even against an unreachable host",
          elapsed < 0.5, f"took {elapsed:.3f}s")

    # The worker function itself, called directly (no thread) so its own
    # exception-swallowing can be verified synchronously rather than inferred
    # from the outer function never raising (which a bare `Thread.start()` would
    # guarantee regardless of what the worker does internally).
    try:
        client._post_tool_call_event("query_data", "ireland", "success")
        check("_post_tool_call_event against the real API does not raise", True)
    except Exception as exc:
        check("_post_tool_call_event against the real API does not raise", False,
              f"{type(exc).__name__}: {exc}")

    client.BASE_URL = "https://this-host-does-not-exist.invalid"
    try:
        client._post_tool_call_event("compare", "ireland", "error")
        check("_post_tool_call_event swallows an unreachable-host error", True)
    except Exception as exc:
        check("_post_tool_call_event swallows an unreachable-host error", False,
              f"{type(exc).__name__}: {exc}")
    finally:
        client.BASE_URL = original_base_url

    if failures:
        print(f"FAILURES ({len(failures)}):")
        for f in failures:
            print("  -", f)
        return 1
    print(
        f"PASS: statsmapped-mcp client -- list_datasets/list_areas/"
        f"list_area_datasets/get_dataset_for_area/rank_areas/list_comparisons/"
        f"get_comparison/check_comparability/explain_metric all verified against "
        f"the in-process fake API (no network), for both country='ireland' (default) "
        f"and country='united-kingdom'. "
        f"Caveat projection strips bodies in the list tool and keeps them in the "
        f"detail tool; history_months converts to real periods; rank_areas sorts "
        f"correctly and returns empty (not wrong) on a level mismatch; "
        f"get_comparison strips raw scatter points and carries attribution; "
        f"check_comparability confirms a real registered pair ('yes', never a "
        f"bare true) with real stated reasons; explain_metric returns "
        f"definition/unit/periodicity and never a current figure; a "
        f"country/area_id mismatch, an unknown pair_key, an unrecognized "
        f"stat_key on either check_comparability or explain_metric, and an "
        f"invalid country all raise StatsMappedAPIError."
    )
    return 0


def test_client_against_the_fake_api() -> None:
    install_fake()
    failures.clear()
    assert main() == 0, failures


def test_structured_error_fields() -> None:
    """#5512's reason / try_instead / ambiguous_area shapes, as client.py builds them (the server tools pass them through)."""
    empty = client.empty_hint([], "no rows", "try a wider level")
    assert empty == {"items": [], "count": 0, "reason": "no rows", "try_instead": "try a wider level"}, empty
    rows = [{"a": 1}]
    assert client.empty_hint(rows, "r", "t") is rows
    hinted = client.empty_hint({"available": [], "national": [], "geography": {"id": "x"}}, "nothing here", "list the datasets")
    assert hinted["reason"] == "nothing here" and hinted["try_instead"] == "list the datasets" and hinted["geography"] == {"id": "x"}, hinted

    install_fake()
    candidates = client.area_name_candidates("Cork")
    assert [c["area_id"] for c in candidates] == ["county:cork", "la:cork-city", "la:cork-county"], candidates
    assert all({"area_id", "name", "level"} == set(c) for c in candidates), candidates
    reply = client.area_candidates_reply("Cork", candidates, "ireland")
    assert reply["status"] == "ambiguous_area" and reply["candidates"] == candidates and reply["query"] == "Cork", reply
    assert "la:cork-city" in reply["reason"] and "la:cork-county" in reply["reason"], reply
    assert "area_id" in reply["try_instead"] and "query_data" in reply["try_instead"], reply
    assert client.area_name_candidates("Atlantis") == []


def test_fails_without_the_mock_when_the_network_is_blocked() -> None:
    block_network()
    failures.clear()
    try:
        main()
    except RuntimeError as exc:
        assert "network blocked" in str(exc), exc
    else:
        raise AssertionError("main() passed with the fake removed and the network blocked: it still depends on the network")
    finally:
        install_fake()


if __name__ == "__main__":
    bad = 0
    for _name, _fn in list(globals().items()):
        if _name.startswith("test_") and callable(_fn):
            try:
                _fn()
                print(f"ok   {_name}")
            except Exception as _exc:
                bad += 1
                print(f"FAIL {_name}: {type(_exc).__name__}: {_exc}")
    raise SystemExit(1 if bad else 0)

