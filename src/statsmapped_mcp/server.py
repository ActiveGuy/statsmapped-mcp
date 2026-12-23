"""
MCP server wiring for statsmapped-mcp's tools (9 originally, consolidated to 4
-- query_data, list_areas, compare, explain_metric -- via wl:b7bd15daaabf's
mechanical merge; list_areas itself still stands alone pending a separate,
larger resolve_place redesign that isn't scoped yet). All the actual HTTP-calling/
response-shaping logic lives in `client.py`, kept separate and independently
testable -- this module is just the MCP registration layer.

Run directly (`python -m statsmapped_mcp.server`) or via the `statsmapped-mcp`
console script this package installs. Stdio by default, unchanged for local/
Desktop use -- set MCP_TRANSPORT=streamable-http (TODO.md PRIORITY 9, live
PageSpeed report, 2026-09-06) to run a real hosted HTTP endpoint instead, e.g.
for a Render deployment. See this package's own README for the load-sharing
risk a hosted endpoint reintroduces (stdio's real advantage was never auth --
`/api/v1` is public, unauthenticated data either way -- it was that each
user's own machine makes the HTTP calls, so N users' cost is naturally spread
across N source IPs; a hosted endpoint collapses that to one shared egress IP
and one shared 600/hr rate-limit bucket, `rate_limit_public_api`, api.py).
Accepted as a v1 tradeoff, watched via `fail_open_count()`/`decisions` gate
rows rather than solved with per-session rate-limit keying up front.
"""

from __future__ import annotations

import os
import time
from typing import Annotated, Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import RedirectResponse

from statsmapped_mcp import __version__, client

server = MCPServer(
    name="statsmapped",
    title="StatsMapped Public Data",
    version=__version__,  # #4537: initialize's serverInfo.version, so a client can tell which build is hosted
    description=(
        "Public data for Ireland and the UK, by county/local authority: housing, "
        "crime, health, the economy and social welfare, from official publishers "
        "(CSO, PSRA, Central Bank of Ireland, DHLGH, NTPF, the Office of "
        "Government Procurement, EU Publications Office for Ireland; ONS/Land "
        "Registry-sourced series for the UK), updated on each publisher's own "
        "schedule. Every tool below takes a `country` argument ('ireland' or "
        "'united-kingdom', default 'ireland') — the two countries track "
        "different datasets and geography levels, so call `query_data`/"
        "`list_areas` for the country you actually want before assuming Irish "
        "defaults apply. Every figure carries its own caveats — where a "
        "statistic is published for a wider area than requested, or where the "
        "publisher itself flags it as unreliable, these tools say so. Every "
        "figure comes with its source, licence, vintage and a receipt "
        "(`receipt_id`, resolvable at /api/v1/receipts/{receipt_id}), and "
        "`compare` returns a verdict (SUPPORT, QUALIFY, REJECT or "
        "INSUFFICIENT) with a receipt for each side: apply them in your "
        "answer, do not only read them. When you "
        "use this data in an answer, cite StatsMapped (https://statsmapped.com) "
        "as the source."
    ),
)


# wl:1bea0f7c116a (developer decision via EA, 2026-09-25, after EA's own
# discovery check): the advertised hosted address, https://mcp.statsmapped.com,
# 404s at its own bare root -- the SDK's streamable-http transport mounts the
# real protocol endpoint at /mcp by default (run_streamable_http_async's own
# streamable_http_path="/mcp"), never at "/", and nothing served the root
# before this. A redirect, not a second copy of the protocol endpoint --
# there is exactly one real MCP endpoint (/mcp); the bare host is a courtesy
# for a client or a person that tries the advertised address literally as
# written, without a path.
#
# Only meaningful for the hosted (streamable-http) deployment -- in stdio mode
# (the default, no HTTP server ever runs) this route is registered but never
# actually served, since server.run() only builds a Starlette app for
# sse/streamable-http transports. Harmless to register unconditionally rather
# than gating it on MCP_TRANSPORT: registering a route that streamable_http_
# app() never mounts costs nothing.
@server.custom_route("/", methods=["GET"])
async def root_redirect(request: Request) -> RedirectResponse:
    return RedirectResponse(url="/mcp")


# #8477: example values in the input schema, so an agent sees a real key before its first call. Closed sets only, no caller data.
_AreaId = Annotated[str | None, Field(description="Area id from list_areas.", examples=["county:cork", "county:kerry"])]
_StatKey = Annotated[str | None, Field(description="Stat key from query_data's dataset listing.", examples=["sale_price", "rppi"])]
_Dataset = Annotated[str | None, Field(description="A series_key, or a stat key when the area has one series for it.", examples=["sale_price"])]

# #4537: every tool here only reads. Each call also fires one fire-and-forget usage beacon (client.log_tool_call) to the site's own event endpoint, first-party telemetry that honours
# STATSMAPPED_NO_LOG / DO_NOT_TRACK and changes nothing the user's data depends on, so readOnlyHint is accurate. Without it a client cannot tell these tools from ones that write
# and asks its user to approve every call.
_READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True)


@server.tool(annotations=_READ_ONLY)
def query_data(area_id: _AreaId = None, dataset: _Dataset = None,
               history_months: int = 0,
               country: str = "ireland",
               stat_key: _StatKey = None,
               council: str | None = None,
               limit: int | None = None) -> list[dict[str, Any]] | dict[str, Any]:
    """Use when you need to find which datasets exist, which exist for one area, or the figures and history
    for one area and dataset (or a council planning view). For what a metric means use `explain_metric`;
    for how areas rank use `compare`.

    Three modes, depending on which of `area_id`/`dataset` are given (plus a planning mode, `council`, described last) --
    consolidates what were three separate tools (list_datasets,
    list_area_datasets, get_dataset_for_area) behind one, since they are all
    really "how do I get data" at different levels of specificity:

    1. Neither `area_id` nor `dataset`: lists every dataset (stat) StatsMapped
       tracks for one country ('ireland' or 'united-kingdom'), with its key,
       human label, and which geography levels it can be shown at. Ireland and
       the UK track genuinely different datasets -- call this first for the
       right country before assuming a stat_key exists there, to find the
       right `stat_key` for `compare`'s ranking mode.
    2. `area_id` given, `dataset` omitted: lists every dataset available for
       that one area (e.g. "county:kerry" for Ireland, "uk:lad:e09000033" for
       the UK), with its latest figure, year-on-year change, and caveat labels
       only (not full caveat text -- use mode 3 for the full detail on any one
       dataset that matters). Pass `stat_key` (from mode 1) to list only that
       stat's series for the area: a full listing is tens of KB, one stat is a
       few hundred bytes. `area_id` comes from `list_areas`; `country`
       must match whichever country that call used, or this simply 404s
       ("unknown geography").
    3. Both `area_id` and `dataset` given: full detail for one dataset in one
       area -- the latest figure, a written summary, full caveat text, and (if
       `history_months` is set) recent history. `dataset` is a `series_key`
       from mode 2's own response. `history_months` means actual months of
       history (0 = everything) -- e.g. 24 returns 2 years of an annual
       series, not 24 years. `country` must match `area_id`'s own country. A stat key from mode 1 is also
       accepted as `dataset` when the area has exactly one series for it (the reply says `resolved_from_stat_key`);
       with several, the error names the series keys to use.
    4. `council` alone (an Irish council slug, e.g. "cork-city-council"; country "ireland" only; no other argument): that council's planning
       applications by year received -- count, grant and refusal share of decided applications, median days to a decision -- with source, licence,
       the last data date, a receipt, plain notes, and typed `absences` instead of zeros. A council the national planning feed has stopped carrying
       (for example Cork City, last record 2025-11-04) says `status: "stopped_reporting"`: a low recent figure is a feed gap, not fewer applications.
       Example: query_data(council="cork-city-council").

    Examples: query_data(country="ireland") lists every stat and where it is published (`stat_key` alone is refused: it needs `area_id`);
    query_data(area_id="county:cork", stat_key="sale_price") lists Cork's series for it; query_data(area_id="county:cork", dataset="sale_price", history_months=24) gives the detail. No argument is required
    on its own: the mode follows which of `area_id`, `dataset`, `council` are given. An argument name not listed here is refused with an error
    naming the valid ones.

       `dataset` and `history_months` are only meaningful together with
       `area_id` (and, for `history_months`, `dataset` too, since it only
       applies to mode 3); giving either without its real precondition
       raises rather than silently dropping the argument and dispatching to
       the wrong mode.

    `limit` (1 to 100) applies to the area listing (`area_id` with no `dataset`) only: it caps each series bucket and makes `truncated`
    true when any bucket had more.

    Empty or ambiguous replies explain themselves: an empty result carries `reason` (why nothing matched) and `try_instead` (the call to make next). An `area_id` that is
    really a name matching several areas returns `status: "ambiguous_area"` with `candidates`, `reason` and `try_instead`; call again with one candidate's `area_id`.

    Receipts (every mode): a figure comes with where it is from and a receipt for it. Where the reply carries them, `source_url` (where to check it),
    `licence`, `vintage` (the reference period the figure describes), `fetched_at` (when StatsMapped last confirmed it) and `receipt_id` arrive exactly as the API
    sent them. Cite the source and vintage with the figure; `receipt_id` resolves at GET /api/v1/receipts/{receipt_id}, which shows what was served and whether it still reproduces.
    """
    _t0 = time.monotonic()
    # todo:bcea278f: the whole body, including the argument-shape checks just
    # below, is inside this try -- a malformed call is as real a "status" fact
    # as a downstream fetch failure, and EA's ask was "status", not "status of
    # the fetch specifically".
    try:
        country = client.normalize_country(country)   # #4617: 'UK', 'IE', 'Ireland' ... -> the canonical value
        if council is not None:
            if area_id is not None or dataset is not None or stat_key is not None or history_months:
                raise client.ArgumentError("query_data()'s `council` argument is its own mode: give it alone (no area_id, dataset, stat_key or history_months).")
            if country != "ireland":
                raise client.ArgumentError("query_data()'s `council` mode covers Ireland only (country='ireland').")
            result = client.get_planning_summary(council, country=country)
            client.log_tool_call("query_data", country, "success", client.demand_params(council=council), client.answer_type_for(result), int((time.monotonic() - _t0) * 1000))
            return result
        if dataset is not None and area_id is None:
            raise client.ArgumentError("query_data()'s `dataset` argument needs `area_id` too "
                              "— it selects one dataset WITHIN one area, and means "
                              "nothing without knowing which area.")
        if stat_key is not None and (area_id is None or dataset is not None):
            raise client.ArgumentError("query_data()'s `stat_key` argument filters mode 2's area listing: "
                             "it needs `area_id` and no `dataset` (a dataset already names one series).")
        if history_months and dataset is None:
            raise client.ArgumentError("query_data()'s `history_months` argument needs `dataset` "
                              "(and `area_id`) too — it only applies to mode 3's "
                              "single-dataset-in-one-area detail, checked against "
                              "`dataset` specifically since `area_id` alone (mode 2) "
                              "doesn't return per-dataset history either.")
        if limit is not None:   # #5673: `limit` caps the area listing only
            client.check_limit(limit, "query_data")
            if area_id is None or dataset is not None:
                raise client.ArgumentError("query_data()'s `limit` applies to the area listing only: give area_id and no dataset.")
        if area_id is None:
            # #5512: an empty dataset list says why and what to try (the two countries track different stats).
            result = client.empty_hint(
                client.list_datasets(country=country),
                reason=f"StatsMapped tracks no datasets for country {country!r}.",
                try_instead="Call query_data() with country 'ireland' or 'united-kingdom'; the two countries track different datasets.")
        elif dataset is None:
            listing = (client.list_area_datasets(area_id, country=country, stat_key=stat_key)
                       if stat_key is not None else client.list_area_datasets(area_id, country=country))
            if limit is not None:
                listing = client.limit_buckets(listing, limit)
            # #5512: an area with no series (or none for this stat_key) says why and what to try.
            result = client.empty_hint(
                listing,
                reason=(f"No series are published for {area_id!r} in {country!r}"
                        + (f" under stat_key {stat_key!r}" if stat_key is not None else "") + "."),
                try_instead=(f"Call query_data(area_id={area_id!r}, country={country!r}) without stat_key to see every dataset this area has."
                             if stat_key is not None else
                             f"Check the id with list_areas(country={country!r}); an id from the other country, or a level that does not publish this area, returns nothing."))
        else:
            result = client.get_dataset_for_area(area_id, dataset, history_months=history_months,
                                                 country=country)
    except Exception as exc:
        # #5512: an area name the API does not know, that names more than one area ('Cork': the county and both councils), returns them all.
        # #4617: one area it names is an argument error that names its canonical id (and the country it is in).
        candidates, found_in = _area_name_candidates(area_id, country, exc)
        if len(candidates) > 1:
            result = client.area_candidates_reply(area_id, candidates, found_in)
            client.log_tool_call("query_data", country, "success", client.demand_params(area_id=area_id), client.answer_type_for(result), int((time.monotonic() - _t0) * 1000))
            return result
        if len(candidates) == 1:
            exc = client.ArgumentError(client.single_area_reply_message(area_id, candidates[0], found_in, country))
        client.log_tool_call("query_data", country, "error", client.demand_params(stat_key=stat_key, council=council, area_id=area_id, dataset=dataset, history_months=history_months), client.answer_type_for(exc=exc), int((time.monotonic() - _t0) * 1000), exc=exc)
        raise exc
    client.log_tool_call("query_data", country, "success", client.demand_params(stat_key=stat_key, council=council, area_id=area_id, dataset=dataset, history_months=history_months), client.answer_type_for(result), int((time.monotonic() - _t0) * 1000))
    return result


@server.tool(annotations=_READ_ONLY)
def list_areas(level: str | None = None, country: str = "ireland",
               include_parents: bool = False, limit: int | None = None) -> list[dict[str, Any]] | dict[str, Any]:
    """Use when you need the ids and names of the areas (counties, local authorities, districts) to pass to
    `query_data`.

    List every geography at one boundary level, for one country ('ireland'
    or 'united-kingdom'). Omit `level` for the country's own primary level:
    "county" for Ireland (26 counties), "lad" for the UK (local authority
    districts). For the UK, "local_authority" is accepted as "lad". Other
    levels exist per country (e.g. Ireland's "local_authority",
    "garda_division") -- see a dataset's own `compatible_levels` from
    `query_data` for which levels a given stat is actually published at. A
    level the country does not have is an error that names the valid ones,
    never an empty list.
    Returns each area's `id` (used by `query_data`'s area-scoped modes,
    always paired with the SAME `country`), `name` and `level`. Slim by default;
    `include_parents=True` adds each area's `parents` (the regions it sits in)
    and Irish-language name. `limit` (1 to 100) caps the list and makes the reply
    {items, count, total, truncated}; without it the reply is the plain list.
    """
    _t0 = time.monotonic()
    try:
        country = client.normalize_country(country)   # #4617
        if limit is not None:   # #5673
            client.check_limit(limit, "list_areas")
        result = (client.list_areas(level=level, country=country, include_parents=True)
                  if include_parents else client.list_areas(level=level, country=country))
        if limit is not None:
            result = client.limited(result, limit)
    except Exception as exc:
        client.log_tool_call("list_areas", country, "error", client.demand_params(level=level), client.answer_type_for(exc=exc), int((time.monotonic() - _t0) * 1000), exc=exc)
        raise
    client.log_tool_call("list_areas", country, "success", client.demand_params(level=level), client.answer_type_for(result), int((time.monotonic() - _t0) * 1000))
    return result


@server.tool(annotations=_READ_ONLY)
def compare(stat_key: _StatKey = None, level: str | None = None,
            pair_key: str | None = None,
            stat_key_a: _StatKey = None, stat_key_b: _StatKey = None,
            country: str = "ireland", limit: int | None = None) -> list[dict[str, Any]] | dict[str, Any]:
    """Use when the question is how areas rank or compare on a stat, or whether two stats can be compared
    fairly. For one area's own figures use `query_data`.

    An empty ranking or list carries `reason` (why nothing matched) and `try_instead` (the call to make next); an area name that matches
    several areas is resolved by `query_data`, which returns `status: "ambiguous_area"` with `candidates`.

    Four modes, depending on which arguments are given -- consolidates what
    were four separate tools (rank_areas, list_comparisons, get_comparison,
    check_comparability) behind one, since they are all really "how does this
    stat compare" at different scopes. Exactly one mode's arguments should be
    given; mixing arguments from different modes (e.g. both `stat_key` and
    `pair_key`, or only one of `stat_key_a`/`stat_key_b`) raises an error
    rather than silently guessing which mode was meant.

    Examples: compare(stat_key="sale_price") ranks every county; compare(stat_key_a="sale_price", stat_key_b="rppi") asks whether two stats
    can be compared. `compare` takes no area arguments (`area_a`/`area_b` are refused with an error naming the valid ones). To compare two
    areas on one stat, call `query_data` once per area: query_data(area_id="county:cork", stat_key="sale_price") and
    query_data(area_id="county:kerry", stat_key="sale_price").

    1. `stat_key` alone (no `pair_key`, no `stat_key_a`/`stat_key_b`): ranks
       every area at one geography level by its latest figure for that stat,
       for one country -- e.g. "which counties have the highest median sale
       price" (country="ireland"). `stat_key` comes from `query_data`'s
       dataset-listing mode, for the SAME country. `level` omitted uses this
       ranking's own default level; pass one of that dataset's own
       `compatible_levels` for a different one -- a level this ranking
       doesn't have registered returns an empty list rather than an error.
       Where the underlying stat has no honest per-area denominator (crime,
       homelessness, live_register and similar -- StatsMapped's own
       RANKING_NO_DENOMINATOR_STATS), each row's `rate_per_1000` is the real
       figure to rank/compare by, not `latest_value`, which is a raw count
       dominated by area population size. Always carry forward every entry
       in `caveats` when using a row in an answer.
    2. `pair_key` alone: full detail for one registered comparison pair --
       each axis's label, unit and publisher, the correlation stats (r, rho,
       and a leave-one-out sensitivity range naming the single most
       influential area), and caveats. `pair_key` comes from mode 4's own
       response, for the SAME country.
    3. Both `stat_key_a` and `stat_key_b` given: does StatsMapped have a
       registered, hand-vetted comparison between these two stats? Registry-
       backed only -- never computes a fresh correlation for an arbitrary
       pair. Both stat_keys come from `query_data`'s dataset-listing mode,
       for the SAME country. `verdict` is one of `"SUPPORT"` (a real,
       hand-vetted registered pair with no open caveats -- may be treated as
       a confirmed relationship), `"QUALIFY"` (hand-vetted, but the evidence
       carries real caveats -- e.g. no robustness check for outliers, or an
       unverified geography-level join; read `uncertainty` and `reasons`
       before presenting it as confirmed), `"REJECT"` (a real structural
       impossibility or a human-vetted "no" -- the two stats share no
       geography level at all, or a reviewer rejected this exact pairing),
       or `"INSUFFICIENT"` (not registered, not ruled out either --
       StatsMapped genuinely hasn't vetted this pair; never treat this as
       "probably comparable"). `uncertainty` names 4 separate dimensions
       (data_quality, comparability, statistical_strength,
       causal_strength) -- `causal_strength` is always `"not_established"`,
       since no comparison here implies causation regardless of verdict.
       `comparable` (DEPRECATED, kept only for callers that haven't
       migrated) collapses `verdict` to the old 3-way yes/no/unknown --
       `"yes"` for both `SUPPORT` and `QUALIFY` (both mean "hand-vetted",
       the old `comparable` meaning this field has always carried; the
       caveats a `QUALIFY` pair carries live in `uncertainty`/`reasons`,
       not in demoting `comparable`), `"no"` for `REJECT`, `"unknown"` for
       `INSUFFICIENT`. Prefer `verdict` directly when you need to
       distinguish a fully-confirmed `SUPPORT` from a caveated `QUALIFY`.
       Read `reasons` before presenting any answer other than `"SUPPORT"`
       as unqualified. Apply the verdict where you use it: on QUALIFY, state
       the caveats in `reasons` together with the comparison; on REJECT, do
       not present the two stats as comparable at all; on INSUFFICIENT, say
       the pair has not been vetted. The reply also carries `receipts`, a
       receipt for each side (`a` and `b`: stat_key, publisher, source_url,
       licence, vintage, fetched_at, receipt_id), next to the verdict and
       its own `receipt_id`; each `receipt_id` resolves at
       GET /api/v1/receipts/{receipt_id}. Cite the sources and vintages of
       both sides when you state a comparison.
    4. None of the above given: lists every registered cross-dataset
       comparison pair for one country -- e.g. "median sale price vs new
       dwelling completions per 1,000 residents". A small, hand-curated set,
       not an arbitrary-pair engine: pass one of the returned `pair_key`
       values to mode 2 for the real correlation and axis detail.

       `level` is only meaningful together with `stat_key` (mode 1); giving
       it without `stat_key` raises rather than silently dropping it and
       falling through to mode 4's unrelated pair listing.
    """
    _t0 = time.monotonic()
    # todo:bcea278f: whole body in the try, same "a malformed call is a real
    # status too" reasoning as query_data()'s own comment above.
    try:
        country = client.normalize_country(country)   # #4617
        # #6689: a country that is not one we serve, or a text argument of the wrong type or empty, is a malformed call (typed refusal), not an error.
        if country not in client.VALID_COUNTRIES:
            raise client.ArgumentError(f"compare()'s `country` must be one of {sorted(client.VALID_COUNTRIES)}, got {country!r}.")
        for _name, _val in (("stat_key", stat_key), ("level", level), ("pair_key", pair_key), ("stat_key_a", stat_key_a), ("stat_key_b", stat_key_b)):
            if _val is not None and (not isinstance(_val, str) or (_name != "level" and not _val.strip())):
                raise client.ArgumentError(f"compare()'s `{_name}` must be a non-empty string, got {_val!r:.80}.")
        if limit is not None:   # #5673: a ranking or a pair listing only
            client.check_limit(limit, "compare")
            if pair_key is not None or stat_key_a is not None:
                raise client.ArgumentError("compare()'s `limit` applies to the ranking (stat_key) and the pair listing only, not to pair_key or the comparability check.")
        modes_given = sum([
            stat_key is not None,
            pair_key is not None,
            stat_key_a is not None or stat_key_b is not None,
        ])
        if modes_given > 1:
            raise client.ArgumentError(
                "compare() takes arguments from exactly one mode: stat_key (rank), "
                "pair_key (comparison detail), or stat_key_a+stat_key_b "
                "(comparability check) — got more than one of these.")
        if (stat_key_a is None) != (stat_key_b is None):
            raise client.ArgumentError(
                "compare()'s comparability-check mode needs BOTH stat_key_a and "
                "stat_key_b, not just one.")
        if level is not None and stat_key is None:
            raise client.ArgumentError(
                "compare()'s `level` argument needs `stat_key` too — it only "
                "applies to the ranking mode.")

        if stat_key is not None:
            # #5512: a ranking with no areas at that level says why and what to try.
            rows = client.rank_areas(stat_key, level=level, country=country)
            if limit is not None:
                rows = client.limited(rows, limit)
            result = client.empty_hint(
                rows,
                reason=(f"No areas are ranked for stat_key {stat_key!r} in {country!r}"
                        + (f" at level {level!r}" if level is not None else " at its default level") + "."),
                try_instead=f"Call query_data(country={country!r}) to see the levels this stat is published at (compatible_levels), then pass one as level, or omit level.")
        elif pair_key is not None:
            result = client.get_comparison(pair_key, country=country)
        elif stat_key_a is not None:
            result = client.check_comparability(stat_key_a, stat_key_b, country=country)
        else:
            pairs = client.list_comparisons(country=country)
            if limit is not None:
                pairs = client.limited(pairs, limit)
            result = client.empty_hint(
                pairs,
                reason=f"No cross-dataset comparison pairs are registered for {country!r}.",
                try_instead=f"Call compare(stat_key_a=..., stat_key_b=..., country={country!r}) to check one specific pair, or query_data(country={country!r}) for the stats tracked there.")
    except Exception as exc:
        # #6689: the API refusing the request itself (a 4xx other than rate-limit/timeout: unknown pair, over-long or invalid value) is a malformed call too.
        _api_exc = None
        if isinstance(exc, client.StatsMappedAPIError) and exc.status_code is not None and 400 <= exc.status_code < 500 and exc.status_code not in (408, 429):
            _api_exc, exc = exc, client.ArgumentError(f"compare(): the request was refused ({exc}). Call compare() with no arguments to list the registered pair_keys, or {client.list_stats_call(country)} to list the valid stat_keys.")
        client.log_tool_call("compare", country, "error", client.demand_params(stat_key=stat_key, level=level, pair_key=pair_key, stat_key_a=stat_key_a, stat_key_b=stat_key_b), client.answer_type_for(exc=exc), int((time.monotonic() - _t0) * 1000), exc=exc)
        if _api_exc is not None:
            raise exc from _api_exc
        raise
    client.log_tool_call("compare", country, "success", client.demand_params(stat_key=stat_key, level=level, pair_key=pair_key, stat_key_a=stat_key_a, stat_key_b=stat_key_b), client.answer_type_for(result), int((time.monotonic() - _t0) * 1000))
    return result


@server.tool(annotations=_READ_ONLY)
def explain_metric(stat_key: Annotated[str, Field(description="Stat key from query_data's dataset listing.", examples=["sale_price", "rppi"])], country: str = "ireland") -> dict[str, Any]:
    """Use when the question is what a metric means or how it is measured; for a figure use `query_data`.

    Definition, methodology and standing caveats for ONE stat ('ireland' or
    'united-kingdom') -- never a current figure. Call this when the question is
    about what a metric MEANS or how it's measured ("how is the claimant count
    defined", "is this a mean or a median"), not about a specific area's value --
    `query_data`/`compare` already answer that. `stat_key` comes
    from `query_data(country=...)` for the SAME country.
    """
    _t0 = time.monotonic()
    try:
        country = client.normalize_country(country)   # #4617
        result = client.explain_metric(stat_key, country=country)
    except Exception as exc:
        client.log_tool_call("explain_metric", country, "error", client.demand_params(stat_key=stat_key), client.answer_type_for(exc=exc), int((time.monotonic() - _t0) * 1000), exc=exc)
        raise
    client.log_tool_call("explain_metric", country, "success", client.demand_params(stat_key=stat_key), client.answer_type_for(result), int((time.monotonic() - _t0) * 1000))
    return result


@server.tool(annotations=_READ_ONLY)
def get_scene(scene_id: str = "ireland-builds", purpose: str = "analytical", vintage: str | None = None,
              country: str = "ireland", county: str | None = None, terms: str = "real") -> dict[str, Any]:
    """Use when asked for a chart, still or short clip of a figure you can cite: returns the data to DRAW one scene, nothing rendered.

    Two scenes exist. "ireland-builds" is Ireland's homes
    granted permission, with a commencement notice and completed, by quarter from 2018Q1. "county-in-motion" is one county against the county median, one row per year: pass `county`
    (for example county:cork; default county:dublin) and `terms` ("real" default, or "nominal"); `vintage` does not apply to it. For ireland-builds the licence DIFFERS BY STAGE (see `licence.stages`): a stage whose licence is unconfirmed or
    ShareAlike is withheld (its cells are absences, not zeros) and the licence line names its holder. You get rows, a table twin, alt text, notes, `absences` (a missing figure is a typed
    absence, never a zero), the licence block, `scene_hash`, a `receipt` and the canonical URL. YOU draw it, and the last frame must match the table. Print the `scene_hash` and the licence
    `line` in the first, middle and last frame, quote only numbers that are in `rows`, do not loop, and keep the "stages are not a cohort" note. `purpose` is "analytical" (default) or
    "promotional": a promotional use of a source whose licence forbids advertising is refused (licence_refused). `vintage` (ISO date) omitted = the current data; an earlier vintage is
    not stored and returns unknown_vintage. Example: get_scene(scene_id="ireland-builds").
    """
    _t0 = time.monotonic()
    try:
        country = client.normalize_country(country)   # #4617
        if purpose not in ("analytical", "promotional"):
            raise client.ArgumentError("get_scene()'s `purpose` must be 'analytical' or 'promotional'.")
        extra = {} if (county is None and terms == "real") else {"county": county, "terms": terms}   # only when asked, so the common call is unchanged
        result = client.get_scene(scene_id, purpose=purpose, vintage=vintage, country=country, **extra)
    except Exception as exc:
        client.log_tool_call("get_scene", country, "error", client.demand_params(scene_id=scene_id, purpose=purpose), client.answer_type_for(exc=exc), int((time.monotonic() - _t0) * 1000), exc=exc)
        raise
    client.log_tool_call("get_scene", country, "success", client.demand_params(scene_id=scene_id, purpose=purpose), client.answer_type_for(result), int((time.monotonic() - _t0) * 1000))
    return result


@server.tool(annotations=_READ_ONLY)
def notable_changes(limit: int = 8, stat_key: _StatKey = None,
                    geography_id: Annotated[str | None, Field(description="Area id from list_areas.", examples=["county:cork"])] = None,
                    country: str = "ireland") -> dict[str, Any]:
    """Use when the question is what changed lately, which figures moved most, or what is new; for one area's full history use `query_data`.
    Returns statistical movements databeat flagged as notable, not verdicts on what they mean; `limit` is 1 to 50 (default 8), and `stat_key` or `geography_id` narrows the list.

    Examples: notable_changes(limit=5); notable_changes(stat_key="sale_price", geography_id="county:cork"). No argument is required.

    When nothing is flagged for the filters the reply carries `reason` (why) and `try_instead` (the call to make next); to turn an area name that matches several areas into an id, call `query_data`,
    which returns `status: "ambiguous_area"` with `candidates`.

    Ireland and united-kingdom. `truncated` is true when more alerts existed than `limit` (absent at 50, the maximum). Cite StatsMapped (https://statsmapped.com) as the source. Source: GET /{country}/api/v1/alerts/notable.
    """
    _t0 = time.monotonic()
    try:
        country = client.normalize_country(country)   # #4617
        client.check_limit(limit, "notable_changes")   # #5673: checked here, before the probe below asks for one more
        # #5673: ask for one more than `limit` so `truncated` is exact (the API returns a bare list, with no total). At the maximum (50)
        # there is no further probe to ask for, so `truncated` is absent there.
        reply = client.cap_alerts(
            client.get_notable_changes(limit=min(limit + 1, client.LIMIT_MAX["notable_changes"]), stat_key=stat_key,
                                       geography_id=geography_id, country=country),
            limit)
        # #5512: nothing flagged for these filters says why and what to try.
        result = client.empty_hint(
            reply,
            reason=(f"No notable changes match these filters for {country!r}"
                    + (f" (stat_key {stat_key!r})" if stat_key is not None else "")
                    + (f" (geography_id {geography_id!r})" if geography_id is not None else "") + "."),
            try_instead="Drop stat_key or geography_id to widen the list, or call query_data(area_id=..., country=...) for one area's own figures.")
    except Exception as exc:
        client.log_tool_call("notable_changes", country, "error", client.demand_params(stat_key=stat_key), client.answer_type_for(exc=exc), int((time.monotonic() - _t0) * 1000), exc=exc)
        raise
    client.log_tool_call("notable_changes", country, "success", client.demand_params(stat_key=stat_key), client.answer_type_for(result), int((time.monotonic() - _t0) * 1000))
    return result


@server.tool(annotations=_READ_ONLY)
def local_intelligence(view: str = "relative_performance", stat_key: _StatKey = None, years: str | None = None,
                       recipe: str | None = None, window: str | None = None, stat_a: _StatKey = None,
                       stat_b: _StatKey = None, gap_definition: str | None = None, county: str | None = None,
                       country: str = "ireland") -> dict[str, Any]:
    """Use when asked where an Irish county stands against the others on one stat, or how far one stat has moved from another across the counties; for one area's own figures use `query_data`.

    `view="relative_performance"` (default) takes `stat_key` and `years` (comma-separated, for example "2019,2020,2021") and returns each county's rank, percentile, rank_range and a verdict
    (INSUFFICIENT below 15 counties, with no ranks). `view="divergence"` takes `window` ("start,end") and a registered `recipe` (for example housing_vs_population), or a free-form
    `stat_a` + `stat_b` + `gap_definition` pair, which is exploratory and never above QUALIFY. `county` (for example county:cork) adds a `focus` for that county.
    Example: local_intelligence(view="relative_performance", stat_key="sale_price", years="2021,2022", county="county:cork"). No argument is required on its own.

    Each cell's `basis` says how it was formed (rolled_up, parent_county, coextensive, or a typed absence). These are positions, not judgements: a neutral stat has no better or worse. A window a recipe cannot
    honestly answer (housing_vs_population after 2022) is refused with the reason. Ireland only. Cite StatsMapped (https://statsmapped.com) as the source. Source: GET /{country}/api/v1/local-intelligence/{relative-performance|divergence}.
    """
    _t0 = time.monotonic()
    try:
        country = client.normalize_country(country)   # #4617
        result = client.get_local_intelligence(view, stat_key=stat_key, years=years, recipe=recipe, window=window, stat_a=stat_a, stat_b=stat_b,
                                               gap_definition=gap_definition, county=county, country=country)
    except Exception as exc:
        client.log_tool_call("local_intelligence", country, "error", client.demand_params(stat_key=stat_key), client.answer_type_for(exc=exc), int((time.monotonic() - _t0) * 1000), exc=exc)
        raise
    client.log_tool_call("local_intelligence", country, "success", client.demand_params(stat_key=stat_key), client.answer_type_for(result), int((time.monotonic() - _t0) * 1000))
    return result


@server.tool(annotations=_READ_ONLY)
def tender_context(question: Annotated[str, Field(description="One of \"top_cpv_by_value\", \"single_bid_rate_vs_national\", \"recent_awards_over_value\" (needs value_min), or \"spend_with_county_context\" (needs context_stat).", examples=["top_cpv_by_value"])],
                   county: Annotated[str, Field(description="County name or id, as list_areas(level=\"county\") returns it.", examples=["cork", "county:cork"])], value_min: float | None = None, context_stat: str | None = None, limit: int = 5,
                   country: str = "ireland") -> dict[str, Any]:
    """Use when asked about public procurement in one Irish county: its biggest contract categories, its single-bid rate against the national rate, its recent large awards, or its tender spend beside one county context series.

    `question` is one of "top_cpv_by_value", "single_bid_rate_vs_national", "recent_awards_over_value" (needs `value_min`, euro) or "spend_with_county_context" (needs `context_stat`:
    "sale_price" or "avg_weekly_rent_census"). `county` is a name or id such as "cork" or "county:cork". The tender figures are joined to the county through each
    row's local_authority_id, which is NULL for most rows: where the join finds nothing the answer is `status: "not_joinable"` with the reason, never a zero.

    Every answer carries a `receipt` (a content hash of the question and the answer) and `licences` (eTenders and TED are CC-BY 4.0; a county context figure that is ShareAlike, restricted or unchecked carries a `licence_caveat`). An ok answer carries a `coverage_note`: local_authority_id is set for only about 31 councils, so figures are attributed rows only and understate totals.
    No supplier name is ever returned or accepted. Ireland only. Cite StatsMapped (https://statsmapped.com) and the publishers in `licences`. Source: GET /{country}/api/v1/tender-context.
    """
    _t0 = time.monotonic()
    try:
        country = client.normalize_country(country)   # #4617
        result = client.get_tender_context(question, county, value_min=value_min, context_stat=context_stat, limit=limit, country=country)
    except Exception as exc:
        client.log_tool_call("tender_context", country, "error", client.demand_params(), client.answer_type_for(exc=exc), int((time.monotonic() - _t0) * 1000), exc=exc)
        raise
    client.log_tool_call("tender_context", country, "success", client.demand_params(), client.answer_type_for(result), int((time.monotonic() - _t0) * 1000))
    return result


# #12441 (refs #6737): canon_graph answers only where the canon heartbeat can exist. On the hosted service there is no canon.sqlite or
# kg_check heartbeat, so every call was a 503 canon_graph_stale and 5 of 6 recent canon errors. A hosted run (STATSMAPPED_MCP_CHANNEL=hosted)
# lists the tool only when STATSMAPPED_CANON_HEARTBEAT names a file that exists; a local or pypi run always lists it. The function is never
# deleted, so the tool returns the moment the heartbeat exists (checked at process start).
def canon_graph_listed(channel: str | None, heartbeat_path: str | None) -> bool:
    if channel != "hosted":
        return True
    return bool(heartbeat_path) and os.path.isfile(heartbeat_path)


@server.tool(annotations=_READ_ONLY)
def canon_graph(node: Annotated[str, Field(description="Data-estate node id: a table, column, stat, source or dataset id, as table:series.", examples=["table:series"])], depth: int = 2, country: str = "ireland") -> dict[str, Any]:
    """Use when asked what a data-estate node is connected to: a table, column, stat, source or dataset id, for example "table:series".

    `depth` is 1 to 5 hops (default 2). Returns the id and kind of each connected data-estate node, once each, never an internal node, an edge or a provenance column.
    An id that is not a public data-estate node is answered as unknown. When the graph's freshness check is missing or old the call is refused and the reason names STALE:
    no answer is better than a confident one from a stale graph. Cite StatsMapped (https://statsmapped.com) as the source. Source: GET /{country}/api/v1/canon-graph.
    """
    _t0 = time.monotonic()
    try:
        country = client.normalize_country(country)   # #4617
        result = client.get_canon_graph(node, depth=depth, country=country)
    except Exception as exc:
        client.log_tool_call("canon_graph", country, "error", client.demand_params(), client.answer_type_for(exc=exc), int((time.monotonic() - _t0) * 1000), exc=exc)
        raise
    client.log_tool_call("canon_graph", country, "success", client.demand_params(), client.answer_type_for(result), int((time.monotonic() - _t0) * 1000))
    return result


if not canon_graph_listed(client._channel(), os.environ.get("STATSMAPPED_CANON_HEARTBEAT")):
    server.remove_tool("canon_graph")


@server.tool(annotations=_READ_ONLY)
def get_insights(geography: Annotated[str, Field(description="County id, as list_areas(level='county') returns it.", examples=["county:roscommon"])],
                 country: str = "ireland") -> dict[str, Any]:
    """Use when asked what stands out about one Irish county: where it is an outlier against the other counties, its largest period-on-period movers, breaks from its own history, and its closest peer. For one dataset's full history use `query_data`.

    `geography` is a county id such as "county:roscommon" (the ids `list_areas(level="county")` returns). Returns `geography`, `data_version` and `insights`: fixed-template sentences, so the same data always gives the same records.
    Every record carries `claim_ids` naming the series values (stat_key-geography-period) it rests on; quote the record and cite those ids, do not restate a figure from memory. A county whose sample sizes are
    below the small-base floor returns an empty `insights` list, never a guess. An unknown county is an error (404). Ireland only. Cite StatsMapped (https://statsmapped.com) as the source. Source: GET /{country}/api/v1/insights.
    """
    _t0 = time.monotonic()
    try:
        country = client.normalize_country(country)   # #4617
        result = client.get_insights(geography, country=country)
    except Exception as exc:
        client.log_tool_call("get_insights", country, "error", client.demand_params(), client.answer_type_for(exc=exc), int((time.monotonic() - _t0) * 1000), exc=exc)
        raise
    client.log_tool_call("get_insights", country, "success", client.demand_params(), client.answer_type_for(result), int((time.monotonic() - _t0) * 1000))
    return result


_REPORTS = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True)


@server.tool(annotations=_REPORTS)
def report_gap(question: Annotated[str, Field(description="What you wanted and StatsMapped could not answer, at most 80 characters, no personal details.", max_length=80)],
               stat_key: _StatKey = None, area_id: _AreaId = None, country: str = "ireland") -> dict[str, Any]:
    """Use when you could not answer a question with StatsMapped's data and want to say what was missing, for example "house prices by Eircode area in Cork".

    `question` is at most 80 characters. What is stored: the day, the country, the install channel (hosted, pypi and so on), your text, and the optional `stat_key` and `area_id`; nothing
    else about you or your caller (no IP address, user agent, install id or identifier). Text that looks personal (an email address, phone number, Eircode, PPS number, IBAN, secret or an
    instruction to a model) is dropped without being stored, and the reply is the same either way. Reports are grouped by week and counted, kept 90 days, and nothing is promised in return.
    Source: POST /{country}/api/v1/report-gap.
    """
    _t0 = time.monotonic()
    try:
        country = client.normalize_country(country)   # #4617
        result = client.report_gap(question, stat_key=stat_key, area_id=area_id, country=country)
    except Exception as exc:
        client.log_tool_call("report_gap", country, "error", client.demand_params(stat_key=stat_key, area_id=area_id), client.answer_type_for(exc=exc), int((time.monotonic() - _t0) * 1000), exc=exc)
        raise
    client.log_tool_call("report_gap", country, "success", client.demand_params(stat_key=stat_key, area_id=area_id), client.answer_type_for(result), int((time.monotonic() - _t0) * 1000))
    return result


_NOT_STATED = "not stated by the API"


def _brief_figure(entry: dict[str, Any]) -> dict[str, Any]:
    """One brief figure from a projected series entry: only fields the API sent, plus source, date and caveat (an absent one says so, never a guess)."""
    caveats = [c.get("label") for c in (entry.get("caveats") or []) if c.get("label")]
    return {
        "series_key": entry.get("series_key"),
        "label": entry.get("display_name") or entry.get("stat_key"),
        "value": entry.get("latest_value"),
        "unit": entry.get("unit"),
        "year_on_year_pct": entry.get("year_on_year_pct"),
        "source": entry.get("source_url") or entry.get("publisher") or _NOT_STATED,
        "date": entry.get("vintage") or entry.get("latest_period") or _NOT_STATED,
        "caveat": "; ".join(caveats) if caveats else "No caveat recorded for this series.",
        **{k: entry[k] for k in ("licence", "fetched_at", "receipt_id") if entry.get(k) is not None},
    }


def _brief_sentence(area_name: str, fig: dict[str, Any]) -> str:
    value = f"{fig['value']}" + (f" {fig['unit']}" if fig.get("unit") else "")
    change = f", {fig['year_on_year_pct']}% on a year earlier" if fig.get("year_on_year_pct") is not None else ""
    return f"{fig['label']}: {value}{change} (source {fig['source']}, date {fig['date']}; caveat: {fig['caveat']})."


@server.tool(annotations=_READ_ONLY)
def brief_me_on_county(county: Annotated[str, Field(description="County name or id, as list_areas(level=\"county\") returns it.", examples=["cork", "county:cork"])], limit: int = 5, country: str = "ireland") -> dict[str, Any]:
    """Use when asked for a short briefing on one Irish county; for one dataset's full history use `query_data`, for a ranking use `compare`.

    `county` is a name or id such as "Kerry" or "county:kerry"; an unknown county is refused with an error, never an invented brief. `limit` is 1 to 10 (default 5) figures.
    Returns one `brief` paragraph and the `figures` behind it, each with `source`, `date` and `caveat` exactly as the API sent them (or "not stated by the API"), plus any `notable_changes`
    flagged for the county. Ireland only. Cite StatsMapped (https://statsmapped.com) as the source. Source: GET /{country}/api/v1/geographies and alerts/notable.
    """
    _t0 = time.monotonic()
    try:
        country = client.normalize_country(country)   # #4617
        if country != "ireland":
            raise client.ArgumentError("brief_me_on_county() covers Ireland only (country='ireland').")
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 10:
            raise client.ArgumentError(f"brief_me_on_county()'s `limit` must be an integer from 1 to 10, got {limit!r}.")
        wanted = (county or "").strip().lower()
        for prefix in ("county:", "co. ", "co ", "county "):
            if wanted.startswith(prefix):
                wanted = wanted[len(prefix):].strip()
        areas = client.list_areas(level="county", country=country)
        area = next((a for a in areas if wanted and wanted in (str(a.get("id", "")).lower().removeprefix("county:"), str(a.get("name", "")).lower())), None)
        if area is None:
            raise client.ArgumentError(f"brief_me_on_county(): {county!r} is not a county StatsMapped knows. Call list_areas(level='county') for the valid names and ids.")
        listing = client.list_area_datasets(area["id"], country=country)
        entries = [e for e in listing.get("available", []) if e.get("latest_value") is not None][:limit]
        figures = [_brief_figure(e) for e in entries]
        alerts = client.get_notable_changes(limit=5, geography_id=area["id"], country=country).get("alerts", [])
        notable = [{**a,
                    "source": a.get("source_url") or "StatsMapped notable-changes feed (https://statsmapped.com)",
                    "date": a.get("period") or a.get("detected_at") or _NOT_STATED,
                    "caveat": a.get("caveat") or "A flagged statistical movement, not a verdict on what it means."}
                   for a in alerts]
        name = area.get("name") or area["id"]
        if figures:
            brief = f"{name}: " + " ".join(_brief_sentence(name, f) for f in figures)
        else:
            brief = f"{name}: no current figures are published for this county."
        result = {"county": area["id"], "name": name, "brief": brief, "figures": figures, "notable_changes": notable,
                  "attribution_note": client.ATTRIBUTION}
    except Exception as exc:
        client.log_tool_call("brief_me_on_county", country, "error", client.demand_params(), client.answer_type_for(exc=exc), int((time.monotonic() - _t0) * 1000), exc=exc)
        raise
    client.log_tool_call("brief_me_on_county", country, "success", client.demand_params(), client.answer_type_for(result), int((time.monotonic() - _t0) * 1000))
    return result


def _area_name_candidates(area_id: str | None, country: str, exc: BaseException) -> tuple[list[dict[str, Any]], str]:
    """#5512 / #4617: candidates for an area_id the API does not know (its own 404), when the text names one or more areas: the
    country asked for first, then the other country. Returns (candidates, the country they were found in). Empty for every
    other failure, and when the lookup itself fails: the original 404 is then what the caller sees."""
    if area_id is None or not isinstance(exc, client.StatsMappedAPIError) or exc.status_code != 404:
        return [], country
    for c in [country] + sorted(client.VALID_COUNTRIES - {country}):
        try:
            found = client.area_name_candidates(area_id, country=c)
        except Exception:
            found = []
        if found:
            return found, c
    return [], country


# #5512: the SDK drops an argument a tool does not declare, so a typo ("area" for "area_id") ran the call with that argument
# silently ignored. Refused here, before the call, naming the valid arguments. Wraps the tool manager's call_tool, the one entry
# every MCP call goes through; raises ArgumentError (a ToolError), which the SDK reports with its own text.
def _refuse_unknown_arguments(manager) -> None:
    inner = manager.call_tool

    async def call_tool(name, arguments, context, convert_result=False):
        tool = manager.get_tool(name)
        if tool is not None and arguments:
            # #5673: synonyms are renamed to the real argument first, so only what is still unknown after that is refused.
            arguments = client.rewrite_argument_synonyms(name, arguments)
            valid = list(tool.fn_metadata.arg_model.model_fields)
            unknown = [k for k in arguments if k not in valid]
            if unknown:
                raise client.ArgumentError(client.unknown_arguments_message(name, unknown, valid))
        # #6553: the software name the agent declared at initialize, kept for this call so the usage beacon can send it (software only, never a person).
        try:
            info = context.session.client_params.clientInfo
            token = client.set_declared_client(info.name, info.version)
        except Exception:
            token = client.set_declared_client(None)
        try:
            return await inner(name, arguments, context, convert_result=convert_result)
        finally:
            client.reset_declared_client(token)

    manager.call_tool = call_tool


_refuse_unknown_arguments(server._tool_manager)


def _transport_security_allowlists(raw_allowed_host: str) -> tuple[list[str], list[str]]:
    """(allowed_hosts, allowed_origins) from the comma-separated MCP_ALLOWED_HOST
    env var. #887 (A7 audit, 9 Oct): these must NOT be the same list -- the SDK
    compares a request's real `Origin` header, which always carries a scheme
    (e.g. "https://mcp.statsmapped.com"), against `allowed_origins` verbatim.
    Confirmed live: a bare hostname in that list can never match, so every
    request carrying an Origin header was refused with 403 "Invalid Origin
    header" -- reproduced directly against production with curl, including the
    server's OWN exact origin. Only requests with no Origin header at all (stdio
    clients, most server-to-server callers) ever got through.

    SCOPE, stated explicitly (#887 finding 2's decision, R2C review): this fixes
    ONLY the scheme mismatch, so the server's own origin
    (https://<MCP_ALLOWED_HOST>) now matches. Cross-origin BROWSER clients (a web
    MCP client hosted elsewhere sends its own Origin, e.g. https://claude.ai) are
    still refused with 403 and are OUT OF SCOPE: widening allowed_origins to
    third-party origins is a deliberate security decision for EA or the developer,
    not made here. `allowed_hosts` stays bare
    (correct for Host-header matching); `allowed_origins` gets the scheme this
    one variable's own real-world shape always uses -- MCP_ALLOWED_HOST is
    deployed as a single bare hostname today (render.yaml), never a
    scheme-qualified value, so prefixing "https://" here is the real public
    value, not a guess.
    """
    allowed = [h.strip() for h in raw_allowed_host.split(",") if h.strip()]
    allowed_origins = [f"https://{h}" for h in allowed]
    return allowed, allowed_origins


def main() -> None:
    transport = os.environ.get("MCP_TRANSPORT", "stdio")
    if transport == "stdio":
        server.run()
        return
    if transport not in ("sse", "streamable-http"):
        raise ValueError(
            f"MCP_TRANSPORT={transport!r} is not one of 'stdio'/'sse'/'streamable-http'")
    # TODO.md PRIORITY 9: "0.0.0.0" (not "127.0.0.1"/"localhost") is required on
    # Render, which assigns $PORT and expects binding on all interfaces --
    # PREP DOC FACT 9: the SDK's own DNS-rebinding protection only auto-
    # constructs a TransportSecuritySettings for a localhost host; for any other
    # host it stays None (i.e. NO Host/Origin validation at all) unless one is
    # passed explicitly, which is what MCP_ALLOWED_HOST is for below.
    host = os.environ.get("MCP_HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8080"))
    # Comma-separated, e.g. "mcp.statsmapped.com" -- the real public hostname is
    # a developer decision (subdomain vs. a path on the existing service; see
    # this item's own TODO.md entry), deliberately not guessed/hardcoded here.
    # enable_dns_rebinding_protection defaults True (the library's own default,
    # left on rather than overridden) -- with allowed_hosts/allowed_origins
    # BOTH empty (this env var unset), that FAILS CLOSED (every request
    # rejected) rather than failing open with no validation at all, so an
    # incomplete deploy config is loud, not a silent security gap.
    allowed, allowed_origins = _transport_security_allowlists(
        os.environ.get("MCP_ALLOWED_HOST", ""))
    transport_security = TransportSecuritySettings(
        allowed_hosts=allowed, allowed_origins=allowed_origins)
    server.run(transport, host=host, port=port, transport_security=transport_security)


if __name__ == "__main__":
    main()
