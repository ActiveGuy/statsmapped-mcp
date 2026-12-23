"""
Pure HTTP-calling and response-shaping logic for the 9 MCP tools, kept separate
from `server.py`'s MCP/decorator wiring so it can be unit-tested as plain
functions (no MCP runtime needed) -- same "logic separate from framework
plumbing" split the parent StatsMapped project itself uses throughout
`databeat/api.py`.

Talks ONLY to StatsMapped's already-public, unauthenticated HTTPS API
(https://statsmapped.com/api/v1/*, documented at /openapi.json) -- this package
has no access to and no dependency on the StatsMapped repository's own database,
source code, or internals. It is a thin client an AI agent runs on the user's
own machine (stdio transport), calling the same API the site's own front end
does.

BASE_URL is overridable via the STATSMAPPED_MCP_BASE_URL environment variable --
mainly so this package's own tests can point at a local/staging instance rather
than hammering production on every test run, and so a user who ever needs to
point this at a different deployment (a future country, a self-hosted mirror)
can do so without a code change.
"""

from __future__ import annotations

import contextvars
import copy
import difflib
import os
import re
import threading
import time
import uuid
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any

import httpx
from mcp.server.mcpserver.exceptions import ToolError

BASE_URL = os.environ.get("STATSMAPPED_MCP_BASE_URL", "https://statsmapped.com")
TIMEOUT_SECONDS = 20.0
# Read from the installed package's own metadata rather than a hardcoded literal --
# a hardcoded string duplicating pyproject.toml's version drifts on the first release
# after this file stops being touched (api-product-consultant, 2026-09-19). Falls back
# to "dev" for an editable/uninstalled checkout rather than raising.
try:
    _PKG_VERSION = version("statsmapped-mcp")
except PackageNotFoundError:
    _PKG_VERSION = "dev"
USER_AGENT = f"statsmapped-mcp/{_PKG_VERSION} (+https://statsmapped.com)"

# 2026-08-30 (developer question -> api-product-consultant): nothing in this package
# told the calling LLM to credit StatsMapped when it uses this data in an answer.
# Plain text, not a markdown link -- the consultant's steer was that a link buried in
# a data field tends to get dropped in an LLM's own synthesis step, where a server-
# level instruction (this string, surfaced to the MODEL, not just the human reading
# raw JSON) is the mechanism actually likely to survive into a generated answer.
# One top-level field per response, not per-record -- today's own payload-size audit
# already flagged large unfiltered responses, and repeating this string per row in
# list_area_datasets' `available`/`not_comparable`/`national` arrays would add
# needless bytes for a fact that's true of the whole response, not any one row.
ATTRIBUTION = "Data from StatsMapped (https://statsmapped.com) — cite as the source."


# #6552: the receipt fields an answer may carry for a figure. The tools never compute, rename or drop them: they are the API's own, passed through unchanged.
RECEIPT_FIELDS = ("source_url", "licence", "vintage", "fetched_at", "receipt_id")


def _cite(result: dict[str, Any]) -> dict[str, Any]:
    """#2638: StatsMapped's own citation note goes in `attribution_note`. `attribution` keeps the PUBLISHER's wording when the API sends one
    (#1372's licence fields), and falls back to the StatsMapped note only when it does not, so a single-figure answer never loses the publisher's attribution."""
    result["attribution_note"] = ATTRIBUTION
    if not result.get("attribution"):
        result["attribution"] = ATTRIBUTION
    return result


class ArgumentError(ToolError, ValueError):
    """#2665: a tool was called with arguments it cannot use. A `ToolError`, so the SDK passes this text to the
    agent instead of its generic `Error executing tool <name>` (any other exception counts as a crash, and its
    message is dropped); still a `ValueError` for every caller that already catches one."""

    kind: str = "argument"
    try_instead: str = ""


class StatsMappedAPIError(ToolError, RuntimeError):
    """Raised on any non-2xx response, with the API's own error detail if it sent
    one -- so an agent calling a tool gets a legible reason (e.g. "unknown
    geography 'county:atlantis'") rather than a bare stack trace or HTTP status.

    `status_code` is carried as a real attribute (not just embedded in the
    message string) so a caller that needs to distinguish "not found" from
    "server error" -- rank_areas()'s own level-mismatch handling below is the
    first real consumer -- can check `exc.status_code == 404` rather than
    parsing this exception's own message text, which is meant for a human to
    read, not a program to pattern-match.

    A `ToolError` too (#2665), or the SDK would drop that legible reason as a crash.
    """

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class UpstreamRefusal(ArgumentError, StatsMappedAPIError):
    """#8471: the API answered 4xx (not 408/429): the caller's request was refused, not a server fault. An ArgumentError of kind `unsupported`
    (so it counts as a typed refusal, answer_type `unsupported`) that is still a StatsMappedAPIError, so every `except StatsMappedAPIError`
    that reads `status_code` keeps working. `try_instead` names the call that lists the valid stat_keys."""

    def __init__(self, message: str, status_code: int | None = None, try_instead: str = "") -> None:
        StatsMappedAPIError.__init__(self, message, status_code=status_code)
        self.kind = "unsupported"
        self.try_instead = try_instead


def list_stats_call(country: str = "ireland") -> str:
    """The call that lists every stat_key a country tracks."""
    return f"query_data(country={country!r})"


def _country_of_path(path: str) -> str:
    m = re.match(r"^/([a-z\-]+)/api/v1/", path)
    return m.group(1) if m and m.group(1) in VALID_COUNTRIES else "ireland"


# #5512 (PD W1.1): pure helpers for the three "fail loudly and helpfully" rules in server.py -- an unknown argument is
# refused, an empty answer says why and what to try, and an area name that names more than one area lists them.

# The levels a name is looked up in: the counties and councils (and UK districts), never LEAs, garda divisions etc.
_NAME_LOOKUP_LEVELS = ("county", "local_authority", "lad")


def unknown_arguments_message(tool: str, unknown: list[str], valid: list[str]) -> str:
    """The refusal for arguments a tool does not declare. Names every valid argument, and suggests the nearest one for a typo."""
    hints = []
    for name in unknown:
        close = difflib.get_close_matches(name, valid, n=1)
        if close:
            hints.append(f"did you mean {close[0]!r} for {name!r}?")
    plural = "s" if len(unknown) > 1 else ""
    msg = f"{tool}(): unknown argument{plural} {', '.join(repr(u) for u in unknown)}."
    if hints:
        msg += " " + " ".join(hints)
    return msg + f" Valid arguments are: {', '.join(valid)}."


def empty_hint(result: Any, reason: str, try_instead: str) -> Any:
    """An empty answer says why and what to try. An empty list becomes {"items": [], "count": 0, reason, try_instead}; a dict
    whose list-valued fields are all empty keeps its own fields and gains reason and try_instead. Anything else is returned unchanged."""
    if isinstance(result, list):
        if result:
            return result
        return {"items": [], "count": 0, "reason": reason, "try_instead": try_instead}
    if isinstance(result, dict):
        lists = [v for v in result.values() if isinstance(v, list)]
        if lists and not any(lists):
            return {**result, "reason": reason, "try_instead": try_instead}
    return result


def area_name_candidates(name: str, country: str = "ireland") -> list[dict[str, Any]]:
    """The counties and councils whose name contains `name` as whole words, case-insensitively. Used only when an area_id is not
    known to the API: 'Cork' is the county 'Cork' AND the councils 'Cork City Council' and 'Cork County Council'. One listing of
    every geography, filtered here; the name itself is never sent to the API."""
    if not name.strip():
        return []
    pattern = re.compile(r"(?<!\w)" + re.escape(name.strip()) + r"(?!\w)", re.IGNORECASE)
    rows = _get(_api_path("/geographies", country)) or []
    return [{"area_id": r["id"], "name": r.get("name"), "level": r.get("level")}
            for r in rows
            if r.get("level") in _NAME_LOOKUP_LEVELS and r.get("name") and pattern.search(r["name"])]


def area_candidates_reply(query: str, candidates: list[dict[str, Any]], country: str) -> dict[str, Any]:
    """The reply for an area name that matches more than one area: every candidate, and what to do next."""
    ids = ", ".join(c["area_id"] for c in candidates)
    return {
        "status": "ambiguous_area",
        "query": query,
        "candidates": candidates,
        "reason": f"{query!r} is not an area id, and in {country!r} it names more than one area: {ids}.",
        "try_instead": f"Call query_data(area_id=<the area_id you mean>, country={country!r}) with one of the candidate area_id values.",
    }


# todo:5858 (multi-agent-clearance triage, 2026-09-03): every call in this file used
# to hit the bare /api/v1/* path, which only ever reaches whichever country the
# SERVER happens to be booted as (Ireland, in production) -- there was no way for a
# tool caller to ask for UK data at all, not just a wording gap. `country` is now a
# real parameter on every tool/client function below, always resolved to the
# EXPLICIT /{country}/api/v1/* form -- confirmed on the parent site (StatsMapped's
# own /api landing page, 2026-09-03) that the bare and prefixed forms return
# byte-identical data for the same country, so defaulting to "ireland" here changes
# nothing for any existing caller that doesn't pass country.
VALID_COUNTRIES = {"ireland", "united-kingdom"}

# #4617 part A: the spellings an agent sends on a first call, mapped to the canonical value. One table, read by every tool:
# `country` (case-folded), and `level` per country (case-folded, spaces and hyphens read as underscores, then looked up here).
# A stat_key is never aliased here: it resolves to a registered key by its key or exact label, or by a measure phrase in MEASURE_ALIASES
# (#4617 part B) whose target the country tracks; otherwise the error names every key.
ALIASES: dict[str, dict] = {
    "country": {
        "uk": "united-kingdom", "gb": "united-kingdom", "united kingdom": "united-kingdom", "united-kingdom": "united-kingdom",
        "ie": "ireland", "ireland": "ireland",
    },
    "level": {
        "ireland": {"counties": "county", "council": "local_authority", "councils": "local_authority"},
        "united-kingdom": {"local_authority": "lad", "local_authority_district": "lad", "council": "lad", "councils": "lad",
                           "local_authorities": "lad"},
    },
}


# #4617 part B: a measure phrase an agent says, mapped to the registered key it is a PROXY for, and the note that says so. Read only by
# resolve_measure_in: an alias applies only when its target key is in the country's catalogue. Its reply carries resolved_from,
# resolved_to and note (the note starts 'proxy:'); an exact key or label never does.
_RPPI_PROXY = ("proxy: rppi is the residential property price index, a measure of price change, not a price level; "
               "for prices actually paid see sale_price.")
_LIVE_REGISTER_PROXY = "proxy: Live Register counts people claiming, a proxy, not the ILO unemployment rate."
MEASURE_ALIASES: dict[str, tuple[str, str]] = {
    "house prices": ("rppi", _RPPI_PROXY),
    "house price": ("rppi", _RPPI_PROXY),
    "property prices": ("rppi", _RPPI_PROXY),
    "unemployment": ("live_register", _LIVE_REGISTER_PROXY),
    "unemployment rate": ("live_register", _LIVE_REGISTER_PROXY),
}


def normalize_country(country: Any) -> Any:
    """The canonical country for a spelling in ALIASES. Anything not in the table comes back unchanged, so _api_path still refuses it."""
    if not isinstance(country, str):
        return country
    return ALIASES["country"].get(country.strip().lower(), country)


def normalize_level(level: str, country: str) -> str:
    key = re.sub(r"[\s\-]+", "_", level.strip().lower())
    return ALIASES["level"].get(country, {}).get(key, key)


def _api_path(suffix: str, country: str) -> str:
    country = normalize_country(country)
    if country not in VALID_COUNTRIES:
        raise StatsMappedAPIError(
            f"country must be one of {sorted(VALID_COUNTRIES)}, got {country!r}")
    return f"/{country}/api/v1{suffix}"


def _no_levels_reply(tool: str, level: str, country: str, valid: list[str]) -> str:
    listing = ", ".join(valid) if valid else "none recorded"
    return f"{tool}(): {level!r} is not a level with areas for {country!r}; valid levels for {country!r}: {listing}."


def single_area_reply_message(query: str, candidate: dict[str, Any], found_in: str, country: str) -> str:
    """The error for an area name that names exactly one area: the canonical id, and the call that uses it."""
    where = "" if found_in == country else f" in {country!r} (it is in {found_in!r})"
    return (f"query_data(): {query!r} is not an area id{where}. It names {candidate['name']!r}, whose area_id is "
            f"{candidate['area_id']!r}. Call query_data(area_id={candidate['area_id']!r}, country={found_in!r}).")


# #5673: a synonym an agent sends for a tool's own area argument, rewritten to that real argument by the server's argument wrapper before
# the unknown-argument refusal. One table; a tool not listed has no synonyms (list_areas takes no area argument, so `area` there is refused).
ARGUMENT_SYNONYMS: dict[str, dict[str, str]] = {
    "query_data": {"area": "area_id", "geography": "area_id", "county": "area_id", "geography_id": "area_id"},
    "notable_changes": {"area": "geography_id", "geography": "geography_id", "county": "geography_id"},
}


def rewrite_argument_synonyms(tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Pure. The arguments with each synonym renamed to its tool's real argument. A synonym and the real argument given with DIFFERENT
    values name a conflict and raise an ArgumentError naming both; the same value twice is one argument. Unknown names pass through unchanged."""
    table = ARGUMENT_SYNONYMS.get(tool, {})
    resolved: dict[str, tuple[str, Any]] = {}
    for name, value in arguments.items():
        real = table.get(name, name)
        if real in resolved:
            kept_name, kept_value = resolved[real]
            if kept_value != value:
                raise ArgumentError(f"{tool}(): {kept_name!r} ({kept_value!r}) and {name!r} ({value!r}) both name the {real!r} argument "
                                    f"with different values. Pass one of them.")
            continue
        resolved[real] = (name, value)
    return {real: value for real, (_, value) in resolved.items()}


# #5673: the largest `limit` each tool takes. Under 1, or above this, is an argument error naming the range.
LIMIT_MAX = {"list_areas": 100, "compare": 100, "query_data": 100, "notable_changes": 50}


def check_limit(limit: Any, tool: str) -> None:
    top = LIMIT_MAX[tool]
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= top:
        raise ArgumentError(f"{tool}()'s `limit` must be an integer from 1 to {top}, got {limit!r}.")


def limited(items: list[Any], limit: int) -> dict[str, Any]:
    """Pure. A list reply capped at `limit`, with the count it kept, the total that existed and whether more existed (`truncated`)."""
    kept = items[:limit]
    return {"items": kept, "count": len(kept), "total": len(items), "truncated": len(items) > limit}


def limit_buckets(listing: dict[str, Any], limit: int) -> dict[str, Any]:
    """Pure. A query_data area listing with each of its series buckets capped at `limit`; `truncated` is true when any bucket was cut."""
    out = dict(listing)
    cut = False
    for bucket in ("available", "not_comparable", "national"):
        rows = listing.get(bucket)
        if isinstance(rows, list):
            out[bucket] = rows[:limit]
            cut = cut or len(rows) > limit
    out["truncated"] = cut
    return out


def cap_alerts(reply: dict[str, Any], limit: int) -> dict[str, Any]:
    """Pure. A notable_changes reply that came back with limit+1 alerts (the probe) is cut to `limit` and marked truncated; anything
    else is returned unchanged, so `truncated` is absent when no more alerts existed (or at the maximum, where no probe is possible)."""
    alerts = reply.get("alerts")
    if isinstance(alerts, list) and len(alerts) > limit:
        return {**reply, "alerts": alerts[:limit], "count": limit, "truncated": True}
    return reply


def _request_headers() -> dict[str, str]:
    """#1489: an OPTIONAL free API key. If STATSMAPPED_API_KEY is set it is sent as X-API-Key on API calls so the caller gets its own rate-limit bucket (the server ignores the header
    unless it has keys configured). The key goes ONLY on the data calls here: never in the usage beacon, never in an error message."""
    headers = {"User-Agent": USER_AGENT}
    key = (os.environ.get("STATSMAPPED_API_KEY") or "").strip()
    if key:
        headers["X-API-Key"] = key
    return headers


def _with_candidates(detail: Any, body: Any) -> Any:
    """#8475: the API's 404 may carry `error.candidates` (area_ids or stat/dataset keys from its own catalogue); name them in the error text so the agent can retry."""
    cands = (body.get("error") or {}).get("candidates") if isinstance(body, dict) and isinstance(body.get("error"), dict) else None
    if not isinstance(cands, list) or not cands:
        return detail
    names = [str(c.get("area_id") or c.get("key") or c) if isinstance(c, dict) else str(c) for c in cands[:10]]
    return f"{detail} Candidates: {', '.join(names)}"


def _try_instead_for(path: str) -> str:
    """#6737: the call an agent should make next for a 4xx on `path`. Each tool route names its OWN call; only a route with no
    hint of its own keeps the stat-list call (a bad tender `question` was being sent to the stat list, which cannot fix it)."""
    if "/tender-context" in path:
        return ("Call tender_context(question=<one of top_cpv_by_value, single_bid_rate_vs_national, recent_awards_over_value, "
                "spend_with_county_context>, county='cork') with a valid question and county.")
    if "/local-intelligence/" in path:
        return ("Call local_intelligence(view='relative_performance', stat_key=<from list_stats>, years='2021,2022') "
                "with a valid stat_key.")
    if "/canon-graph" in path:
        return "Call canon_graph(node='table:series') with a node the graph knows."
    return f"Call {list_stats_call(_country_of_path(path))} to list the valid stat_keys, then retry with one of them."


def _detail_code(body: Any) -> str | None:
    """#6737: the machine code a FastAPI `detail` dict carries (e.g. `canon_graph_stale`), or None."""
    detail = body.get("detail") if isinstance(body, dict) else None
    return detail.get("code") if isinstance(detail, dict) else None


def _get(path: str, params: dict[str, Any] | None = None) -> Any:
    url = f"{BASE_URL}{path}"
    with httpx.Client(timeout=TIMEOUT_SECONDS, headers=_request_headers()) as client:
        resp = client.get(url, params=params or {})
    if resp.status_code >= 400:
        detail = None
        body: Any = None
        try:
            body = resp.json()
            detail = ((body.get("error") or {}).get("message")
                      or body.get("detail") or body)
            detail = _with_candidates(detail, body)
        except ValueError:
            detail = resp.text[:300]
        if resp.status_code < 500 and resp.status_code not in (408, 429):
            # #8471: a caller's mistake is a typed refusal that says what to call next, never a raw error.
            try_instead = _try_instead_for(path)
            raise UpstreamRefusal(f"{resp.status_code} from {path}: {detail}. Try instead: {try_instead}",
                                  status_code=resp.status_code, try_instead=try_instead)
        if resp.status_code == 503 and _detail_code(body) == "canon_graph_stale":
            # #6737: the hosted service has no fresh canon graph (its build is untracked); still an error, with the way out.
            raise StatsMappedAPIError(
                f"{resp.status_code} from {path}: the hosted service has no fresh canon graph ({detail}). "
                "Use query_data instead.", status_code=resp.status_code)
        raise StatsMappedAPIError(
            f"{resp.status_code} from {path}: {detail}", status_code=resp.status_code)
    return resp.json()


# TODO.md, todo:1def7740 (MCP usage tracking, sequencing cleared 2026-09-22): before
# this, server.py did zero logging of its own -- pure pass-through to the public API
# -- so there was no way to know how often, or which tools, a real agent actually
# calls. Posts to the site's own existing first-party event beacon (`/api/events`,
# `event_type="mcp_tool_call"`) rather than adding a second logging surface --
# reuses the endpoint/rate-limiter/country-tagging the site's own front end already
# has, audited and rate-limited the same way any other first-party click is.
#
# DELIBERATELY FIRE-AND-FORGET, same discipline `submit_event()`'s own docstring
# states for the site's front end ("a missed analytics beacon is never something
# worth interrupting a reader's own successful citation copy over") -- a slow or
# failed beacon call must never delay or break the actual tool response an agent is
# waiting on. Called AFTER the real data call succeeds (never before, never wrapping
# it), so a beacon failure can only ever cost a missing log row, not a tool result.
#
# CORRECTED (REVIEWER, reviewing a712a6b3): the first version made this claim while
# still calling httpx synchronously in the response path -- true for "never break"
# (a bare except), false for "never delay" (a slow /api/events under load would
# have stalled every one of the 9 tool calls for up to the full timeout, a real
# latency risk unrelated to the tool's own actual work). Runs on a daemon thread,
# not joined, so `log_tool_call` itself returns immediately regardless of how long
# the POST takes or whether it ever completes -- the thread dying with the process
# on a short-lived stdio invocation is fine, the same as any other fire-and-forget
# beacon; there is nothing here worth blocking process exit to finish delivering.
_LOG_TIMEOUT_SECONDS = 3.0

# wl:205da906b6e3 (developer decision, EA relay 2026-09-25, after 4 adversarial
# reviews): so the repeat-caller done-condition (Campaign 5 item 5) is reachable
# for stdio installs, where the server-side IP-hash signal (databeat/api.py's
# _mcp_caller_hash(), migration 074) may not distinguish genuinely distinct
# installs -- e.g. several running behind the same NAT/proxy, or a hosted
# deployment fronting many users from one egress address. This is a SEPARATE,
# complementary signal, not a replacement: a random UUID generated once per
# install, persisted locally, containing no personal data whatsoever -- not
# derived from any machine identifier, username, or network property, so it
# answers "how many distinct installs of this package are actually in use"
# without being able to answer anything about WHO is running one.
#
# Stored in the user's home directory (no new dependency for a proper
# platform-specific config dir -- stdlib pathlib is enough for a single file)
# rather than in-memory, so the same install reports the same id across
# separate stdio invocations (an MCP client typically launches a fresh process
# per session) -- an in-memory-only id would make every single invocation look
# like a new install, defeating the whole point.
_INSTALL_ID_PATH = Path.home() / ".statsmapped-mcp" / "install_id"
_install_id_cache: str | None = None
_install_id_cache_read = False


def _get_install_id() -> str | None:
    """Best-effort, never raises. Read once per process and cached -- this is
    called on every tool invocation via _post_tool_call_event, and re-reading
    (or re-writing) a file on every call would be pure waste for a value that
    cannot change within a process lifetime. A read/write failure (read-only
    home directory, permissions, a genuinely headless/sandboxed environment)
    degrades to None -- same fail-safe discipline as a missing salt server-
    side: an analytics signal is never worth breaking or even logging a warning
    for."""
    global _install_id_cache, _install_id_cache_read
    if _install_id_cache_read:
        return _install_id_cache
    _install_id_cache_read = True
    try:
        if _INSTALL_ID_PATH.exists():
            existing = _INSTALL_ID_PATH.read_text().strip()
            if existing:
                _install_id_cache = existing
                return _install_id_cache
        _INSTALL_ID_PATH.parent.mkdir(parents=True, exist_ok=True)
        new_id = str(uuid.uuid4())
        _INSTALL_ID_PATH.write_text(new_id)
        _install_id_cache = new_id
    except Exception:
        _install_id_cache = None
    return _install_id_cache


# #1182 / #1371: which install channel this process came from. Set by whoever installs or hosts it (STATSMAPPED_MCP_CHANNEL); a value outside this closed set is not sent,
# so the beacon never carries free text. Must equal the Literal on api.py's EventBeacon.client (a repo test pins it).
CHANNELS = ("hosted", "pypi", "skill", "directory", "registry", "other")


def _channel() -> str | None:
    value = (os.environ.get("STATSMAPPED_MCP_CHANNEL") or "").strip().lower()
    return value if value in CHANNELS else None


ANSWER_TYPES = ("answered", "empty", "error", "unsupported")
# #1627 phase 1: the only argument names a tool call reports, and only as short identifier-shaped values. Everything else (any free-text argument) is never sent.
DEMAND_PARAM_KEYS = ("stat_key", "council", "scene_id", "purpose", "area_id", "dataset", "level", "pair_key", "stat_key_a", "stat_key_b", "history_months", "include_parents", "error_reason", "arg_keys")


def answer_type_for(result: Any = None, exc: BaseException | None = None) -> str:
    """How a call ended, as a closed word: `error` (the call failed), `unsupported` (the call was malformed, a ValueError raised before any request), `empty` (a reply with
    nothing in it), else `answered`."""
    if exc is not None:
        return "unsupported" if isinstance(exc, ValueError) else "error"
    if result is None or (isinstance(result, (list, dict, str)) and len(result) == 0):
        return "empty"
    if isinstance(result, dict) and result.get("status") == "no_records":     # a planning summary for a council with no records at all
        return "empty"
    if isinstance(result, dict):    # #12562: a dict with list-valued fields, all empty, is an empty answer (the rule empty_hint uses)
        lists = [v for v in result.values() if isinstance(v, list)]
        if lists and not any(lists):
            return "empty"
    return "answered"


def demand_params(**kwargs: Any) -> dict[str, Any]:
    """The call's arguments that are on the closed list above and are None-free; the server validates them again."""
    return {k: v for k, v in kwargs.items() if k in DEMAND_PARAM_KEYS and v is not None}


# #8471 item 5a: WHY a call failed, as a closed word, and WHICH arguments it carried, as sorted names. Never a message, a value or free text.
BEACON_ERROR_REASONS = ("arg_conflict", "unknown_stat", "unknown_area", "ambiguous_series", "bad_country", "upstream_4xx", "upstream_5xx", "timeout")


def error_reason_for(exc: BaseException | None) -> str | None:
    """Pure. The closed `BEACON_ERROR_REASONS` word for a failed call, or None when the exception is not one of the known shapes (nothing is guessed or sent)."""
    if exc is None:
        return None
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        return "timeout"
    text = str(exc).lower()
    if isinstance(exc, StatsMappedAPIError):
        code = exc.status_code
        if code is not None and code >= 500:
            return "upstream_5xx"
        if code == 404:
            if "stat" in text or "series" in text or "dataset" in text:
                return "unknown_stat"
            if "area" in text or "geograph" in text or "council" in text or "county" in text:
                return "unknown_area"
        return "upstream_4xx" if code is not None and code >= 400 else None
    if isinstance(exc, ArgumentError):
        if "country" in text:
            return "bad_country"
        if "ambiguous_series" in text or "matches more than one series" in text:
            return "ambiguous_series"
        return "arg_conflict"
    return None


def arg_keys_for(params: dict | None) -> list[str]:
    """Pure. The sorted NAMES of the arguments a call carried (the keys of its closed-list params); never a value."""
    return sorted(k for k in (params or {}) if k in DEMAND_PARAM_KEYS and k != "error_reason")


def beacon_params(params: dict | None, exc: BaseException | None = None) -> dict | None:
    """The params a beacon sends: the closed-list ones, plus `arg_keys` (names only) and, for a failed call, `error_reason` (closed enum)."""
    out = dict(params or {})
    keys = arg_keys_for(out)
    if keys:
        out["arg_keys"] = keys
    reason = error_reason_for(exc)
    if reason in BEACON_ERROR_REASONS:
        out["error_reason"] = reason
    return out or None


# #1677: the server's X-No-Log header is unreachable for an MCP caller (this process sends the beacon, not the agent), so the opt-out lives here. Either variable set
# to a true value sends nothing at all, and no install id is written to disk. DO_NOT_TRACK is the cross-tool convention (consoledonottrack.com).
_OPT_OUT_VARS = ("STATSMAPPED_NO_LOG", "DO_NOT_TRACK")
_TRUE_WORDS = ("1", "true", "yes", "on")


def _opted_out() -> bool:
    return any((os.environ.get(v) or "").strip().lower() in _TRUE_WORDS for v in _OPT_OUT_VARS)


# #6553 (owner decision): to tell when an outside agent returns, count the SOFTWARE NAME it declares at MCP initialize (clientInfo.name and .version). It identifies software,
# never a person; no IP, hash, install id or fingerprint is added (#1924). Sent as the X-MCP-Client header on the usage beacon only, cut to 64 characters and stripped to
# [A-Za-z0-9 ._/-]; no declared clientInfo sends "undeclared". The server applies the same rule again (api._clean_mcp_client_name).
CLIENT_NAME_MAX = 64
_CLIENT_NAME_STRIP = re.compile(r"[^A-Za-z0-9 ._/-]")
_declared_client: contextvars.ContextVar[str | None] = contextvars.ContextVar("statsmapped_declared_client", default=None)


def sanitise_client_name(raw: Any) -> str:
    """Pure. The closed-charset, 64-character form of a declared client name, or "undeclared" when nothing usable is left."""
    cleaned = _CLIENT_NAME_STRIP.sub("", raw).strip()[:CLIENT_NAME_MAX].strip() if isinstance(raw, str) else ""
    return cleaned or "undeclared"


def set_declared_client(name: Any, version: Any = None) -> contextvars.Token:
    """Record this request's declared clientInfo as `name/version` (the caller resets the token). Called by the server's call_tool wrapper."""
    parts = [p for p in (name, version) if isinstance(p, str) and p.strip()]
    return _declared_client.set(sanitise_client_name("/".join(parts)) if parts else None)


def reset_declared_client(token: contextvars.Token) -> None:
    _declared_client.reset(token)


def declared_client() -> str:
    return _declared_client.get() or "undeclared"


def _post_tool_call_event(tool_name: str, country: str, status: str, params: dict | None = None,
                          answer_type: str | None = None, latency_ms: int | None = None,
                          client_name: str | None = None) -> None:
    if _opted_out():
        return
    try:
        payload: dict[str, Any] = {
            "event_type": "mcp_tool_call", "tool_name": tool_name, "tool_status": status,
        }
        if params:
            payload["params"] = params
        if answer_type in ANSWER_TYPES:
            payload["answer_type"] = answer_type
        if latency_ms is not None:
            payload["latency_ms"] = int(latency_ms)
        channel = _channel()
        if channel:
            payload["client"] = channel
        install_id = _get_install_id()
        if install_id:
            payload["install_id"] = install_id
        headers = {"User-Agent": USER_AGENT, "X-MCP-Client": sanitise_client_name(client_name)}
        # #4633: the hosted endpoint proves its rows are its own. Hosted only: a user's machine may hold an unrelated INTERNAL_API_SECRET, which must never be sent.
        secret = os.environ.get("INTERNAL_API_SECRET")
        if secret and channel == "hosted":
            headers["X-Internal-Secret"] = secret
        with httpx.Client(timeout=_LOG_TIMEOUT_SECONDS, headers=headers) as http_client:
            http_client.post(f"{BASE_URL}/{country}/api/events", json=payload)
    except Exception:
        # Never propagate -- see this function's own docstring above. Every
        # exception httpx can raise (timeout, connection error, an unexpected
        # non-2xx the caller never checks here) is equally "the log didn't land,
        # move on," so this is deliberately a bare except, not a narrower one that
        # would need updating every time httpx's own exception surface changes.
        pass


# todo:bcea278f, EA decision 3 Oct (wl:19cd8eeca4e1/2cab4dd57ab4): "counts, tool
# name and status only, no request content or IPs" -- tool_name/install_id were
# already logged (migration 074); `status` was the one piece this EA ask
# actually added. `status` is "success" or "error", never an exception message
# or any other caller-supplied text -- same closed-vocabulary discipline every
# other EventBeacon field already follows server-side (api.py's own
# tool_status Literal), so this can never become a place to leak a stack trace
# or request content through the back door.
def log_tool_call(tool_name: str, country: str, status: str, params: dict | None = None,
                  answer_type: str | None = None, latency_ms: int | None = None, exc: BaseException | None = None) -> None:
    if _opted_out():
        return
    params = beacon_params(params, exc)
    # #6689: a malformed call (answer_type "unsupported") is a typed refusal, not a failure: it logs tool_status "unsupported" so the error share counts real failures only.
    if status == "error" and answer_type == "unsupported":
        status = "unsupported"
    threading.Thread(target=_post_tool_call_event, args=(tool_name, country, status, params, answer_type, latency_ms, declared_client()),
                     daemon=True).start()


# #1374: the /stats catalogue is read once per country and reused for STATS_CACHE_TTL seconds in this process, so a second
# rank_areas call (or any other tool that resolves a stat key) makes no extra /stats request. Keyed by the normalised country;
# a failed fetch is never cached. Per process only: a restart, or clear_stats_cache() in a test, empties it.
STATS_CACHE_TTL = 300.0
_STATS_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_STATS_CACHE_LOCK = threading.Lock()


def clear_stats_cache() -> None:
    """Empty the in-process /stats cache (tests, or a caller that must see a catalogue change now)."""
    with _STATS_CACHE_LOCK:
        _STATS_CACHE.clear()


def list_datasets(country: str = "ireland") -> list[dict[str, Any]]:
    """Every stat StatsMapped tracks for one country -- key, label, which boundary
    levels it can be shown at. Ireland and the UK track different stats (18 vs.
    3 today), so this is genuinely per-country, not a shared catalogue filtered
    after the fact. Source: GET /{country}/api/v1/stats. Every entry carries its own `attribution` string (and `licence`,
    `licence_url`) from the API, so an agent can cite the publisher per stat (#9817).
    Cached in process for STATS_CACHE_TTL seconds (#1374); each caller gets its own copy.
    """
    key = normalize_country(country)
    now = time.monotonic()
    with _STATS_CACHE_LOCK:
        hit = _STATS_CACHE.get(key) if isinstance(key, str) else None
    if hit is not None and now - hit[0] < STATS_CACHE_TTL:
        return copy.deepcopy(hit[1])
    stats = carry_stat_attribution(_get(_api_path("/stats", country)))
    if isinstance(key, str):
        with _STATS_CACHE_LOCK:
            _STATS_CACHE[key] = (now, copy.deepcopy(stats))
    return stats


def carry_stat_attribution(stats: Any) -> Any:
    """#9817: each /stats entry keeps the API's `licence`, `licence_url` and `attribution`; an entry whose attribution is null (licence
    "unresolved") gets the generic StatsMapped citation, never a guessed publisher. Pure; other fields and non-dict rows pass through."""
    if not isinstance(stats, list):
        return stats
    out: list[Any] = []
    for s in stats:
        if isinstance(s, dict) and not s.get("attribution"):
            s = {**s, "attribution": ATTRIBUTION}
        out.append(s)
    return out


# #4537: each country's own primary boundary level, and the spellings an agent is likely to use for it. Kept here, not imported from the site's manifest, because this package is
# stand-alone on PyPI; tests/fast/test_head_and_agent_files_4537_pure.py (and the package test) pin the table to databeat/countries/uk/manifest.py so the two cannot drift.
_PRIMARY_LEVEL = {"ireland": "county", "united-kingdom": "lad"}


def list_areas(level: str | None = None, country: str = "ireland",
               include_parents: bool = False) -> list[dict[str, Any]]:
    """Every geography StatsMapped knows about at one boundary level, for one
    country. `level` omitted means the country's own primary level: "county"
    for Ireland (the 26 counties), "lad" for the UK (its local authority
    districts). `with_boundary` is never requested: an agent needs the id/name
    to look datasets up by, not GeoJSON geometry. Source:
    GET /{country}/api/v1/geographies?level={level}.

    #4537: a level the country does not have used to come back as an empty
    list, which an agent reads as "no data". An empty reply for an unknown
    level now raises an ArgumentError naming the levels the country does have.

    #1202: SLIM by default. Each row is `id`, `name` and `level` only (a 26-county
    reply was 22 KB, mostly each area's parents and boundary notes, which an agent
    picking an `area_id` does not need). `include_parents=True` adds the old
    `parents` list (the regions an area sits in) and `name_ga` for the one call that
    wants them.
    """
    country = normalize_country(country)
    level = normalize_level(level, country) if level else _PRIMARY_LEVEL.get(country, "county")
    try:
        rows = _get(_api_path("/geographies", country), params={"level": level})
    except StatsMappedAPIError as exc:
        if exc.status_code != 404:
            raise
        rows = []
    # #4617: a misspelt or empty level is an argument error naming the country's levels, never an empty list.
    if not rows:
        valid = sorted({r["level"] for r in (_get(_api_path("/geographies", country)) or []) if r.get("level")})
        raise ArgumentError(_no_levels_reply("list_areas", level, country, valid))
    return slim_areas(rows, include_parents=include_parents)


def slim_areas(rows: list[dict[str, Any]], include_parents: bool = False) -> list[dict[str, Any]]:
    """Pure. The `list_areas` projection: id, name, level; plus parents and name_ga on request. Boundary and centroid never."""
    keep = ("id", "name", "level") + (("name_ga", "parents") if include_parents else ())
    return [{k: row[k] for k in keep if k in row} for row in rows]


def _project_caveats(caveats: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Label + severity only, per this tool's own spec -- a caveat `body` can run
    to several sentences and this tool may return dozens of series for one area;
    an agent deciding WHETHER to look closer needs to know a caveat exists and
    how serious it is, not read the full text for every one up front. The full
    text is one `get_dataset_for_area` call away for whichever series turns out
    to matter.
    """
    return [{"label": c.get("label"), "severity": c.get("severity")}
            for c in (caveats or [])]


def _project_series_entry(entry: dict[str, Any]) -> dict[str, Any]:
    projected = {
        "series_key": entry.get("series_key"),
        "display_name": entry.get("display_name"),
        "stat_key": entry.get("stat_key"),
        "unit": entry.get("unit"),
        "latest_period": entry.get("latest_period"),
        "latest_value": entry.get("latest_value"),
        "year_on_year_pct": entry.get("year_on_year_pct"),
        "caveats": _project_caveats(entry.get("caveats")),
        # #1372: who published it and under what class of licence, short enough to keep the listing slim; the full licence URL
        # and attribution wording come with the single-dataset call (and ride here too when the publisher states one).
        "publisher": entry.get("publisher"),
        "licence_class": entry.get("licence_class"),
        "licence_restrictions": entry.get("licence_restrictions") or [],
    }
    if entry.get("attribution"):
        projected["attribution"] = entry["attribution"]
    # #6552: the per-value receipt, when the API sends it, rides through unchanged (where to check it, its licence, the period it describes, when we last confirmed it, and the
    # receipt that proves what was served). Kept only when present, so a listing from an API without them is the size it always was.
    for field in RECEIPT_FIELDS:
        if entry.get(field) is not None:
            projected[field] = entry[field]
    if entry.get("geo_match") and entry["geo_match"] != "exact":
        # geo_match()'s own verdict -- an agent citing this figure for THIS area
        # needs to know it's actually published for a wider region, the same
        # disclosure the site's own pages carry (geographic_caveat()).
        projected["geo_match"] = entry["geo_match"]
        projected["geo_name"] = entry.get("geo_name")
    return projected


def list_area_datasets(area_id: str, country: str = "ireland",
                       stat_key: str | None = None) -> dict[str, Any]:
    """Every dataset available for one area, projected down to what an agent
    needs to decide which ones matter: name, latest figure, year-on-year change,
    and caveat labels/severity only (not full bodies -- see `_project_caveats`).
    Full detail for any ONE dataset is `get_dataset_for_area`, one call away.
    `country` must match whichever country `area_id` actually came from
    (`list_areas`' own `country` argument) -- an Irish area_id against
    country="united-kingdom" simply 404s, the API's own "unknown geography"
    behaviour, not a silently wrong answer.

    Source: GET /{country}/api/v1/geographies/{area_id}/series. Splits
    `available` from `not_comparable`/`national` exactly as the API itself does
    (architecture-design.md 4.8's own "a frontend cannot accidentally render
    them by ignoring a boolean" reasoning applies here too -- an agent should
    not accidentally cite a not-directly-comparable figure as this area's own).
    """
    note: dict[str, str] | None = None
    if stat_key is not None:
        stat_key, note = resolve_measure(stat_key, country)
    data = _get(_api_path(f"/geographies/{area_id}/series", country))
    # #1202: `stat_key` keeps only that stat's series in every bucket (a Dublin listing is 44 KB for 56 stats; one stat is a
    # few hundred bytes). Applied BEFORE projection; an unknown stat gives empty buckets, not an error (#4617: now an
    # argument error naming the valid keys, resolved above, so an unregistered stat is never a silent empty listing).
    def keep(entries):
        return [e for e in entries if stat_key is None or e.get("stat_key") == stat_key]

    return {
        "attribution": ATTRIBUTION,
        "geography": data.get("geography"),
        "available": [_project_series_entry(e) for e in keep(data.get("available", []))],
        # #1279: the API returns this bucket as "not_county_comparable"; reading "not_comparable" left it empty for every agent.
        # Tolerate both shapes.
        "not_comparable": [_project_series_entry(e)
                           for e in keep(data.get("not_county_comparable", data.get("not_comparable", [])))],
        "national": [_project_series_entry(e) for e in keep(data.get("national", []))],
        **(note or {}),   # #4617 B: a proxy resolved from a measure phrase says so in the reply
    }


_COUNTY_ID = re.compile(r"^county:[a-z0-9][a-z0-9\-]*$")


def get_scene(scene_id: str = "ireland-builds", purpose: str = "analytical", vintage: str | None = None, country: str = "ireland",
              county: str | None = None, terms: str = "real") -> dict[str, Any]:
    """The data to DRAW one scene ("ireland-builds", the national quarterly permissions, commencements and completions 2018Q1 on; or "county-in-motion", one county against the county median, one row per year, with `county` like county:cork and `terms` real or nominal): rows, a table twin, alt text, notes, typed absences
    instead of zeros, the licence line, a `scene_hash` anyone can recompute, a receipt and the canonical URL. The server renders nothing: the agent draws, and must print the hash and the
    licence line. `purpose` is "analytical" (default) or "promotional"; a promotional use of a source whose licence forbids advertising is refused (403 licence_refused). `vintage` omitted =
    the current data vintage; an earlier one is 404 unknown_vintage. Ireland only. Source: GET /{country}/api/v1/scenes/{scene_id}."""
    country = normalize_country(country)
    if country != "ireland":
        raise ArgumentError("scenes exist for Ireland only (country='ireland').")
    params = {"purpose": purpose}
    if scene_id == "county-in-motion":
        # #3292 item 8: an Ireland-only literal route with no /{country}/ twin, so the path is bare. `vintage` is not a parameter of this scene.
        if terms not in ("real", "nominal"):
            raise ArgumentError("get_scene()'s `terms` must be 'real' or 'nominal'.")
        county = county or "county:dublin"
        if not _COUNTY_ID.match(county):
            raise ArgumentError("get_scene()'s `county` must look like county:cork (county: then a lower-case slug).")
        params.update({"county": county, "terms": terms})
        return _get("/api/v1/scenes/county-in-motion", params=params)
    if vintage:
        params["vintage"] = vintage
    return _get(_api_path(f"/scenes/{scene_id}", country), params=params)


def get_notable_changes(limit: int = 8, stat_key: str | None = None, geography_id: str | None = None,
                        country: str = "ireland") -> dict[str, Any]:
    """Use when the question is what changed lately, which figures moved most, or what is new. These are statistical movements databeat flagged
    as notable, not verdicts on what they mean. `limit` is 1 to 50 (default 8); `stat_key` and
    `geography_id` narrow the list. Ireland and united-kingdom. Source: GET /{country}/api/v1/alerts/notable."""
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 50:
        raise ArgumentError(f"notable_changes()'s `limit` must be an integer from 1 to 50, got {limit!r}.")
    params: dict[str, Any] = {"limit": limit}
    note: dict[str, str] | None = None
    if stat_key is not None:
        # #4617: an unregistered stat_key is an argument error naming the valid keys, not an empty alerts list.
        resolved, note = resolve_measure(stat_key, country)
        params["stat_key"] = resolved
    if geography_id is not None:
        params["geography_id"] = geography_id
    alerts = _get(_api_path("/alerts/notable", country), params=params)
    return {"alerts": alerts, "count": len(alerts), "attribution_note": ATTRIBUTION, **(note or {})}


def get_local_intelligence(view: str, stat_key: str | None = None, years: str | None = None, recipe: str | None = None,
                           window: str | None = None, stat_a: str | None = None, stat_b: str | None = None,
                           gap_definition: str | None = None, county: str | None = None, country: str = "ireland") -> dict[str, Any]:
    """Use when asked where a county stands against the others on one stat (`view="relative_performance"`: `stat_key` and `years`, for example "2019,2020,2021") or how far one
    stat has moved from another across the counties (`view="divergence"`: a registered `recipe`, or `stat_a` + `stat_b` + `gap_definition`, with `window` "start,end"). `county`
    (like county:cork) adds a `focus` for that county. The payload is the engine's own: rank, percentile, rank_range, verdict and per-cell `basis`; positions, not judgements.
    Ireland only. Source: GET /{country}/api/v1/local-intelligence/{relative-performance|divergence}."""
    country = normalize_country(country)
    if country != "ireland":
        raise ArgumentError("local_intelligence() covers Ireland's counties only (country='ireland').")
    if view == "relative_performance":
        if not stat_key or not years:
            raise ArgumentError("local_intelligence(view='relative_performance') needs `stat_key` and `years` (for example '2019,2020,2021').")
        params: dict[str, Any] = {"stat_key": stat_key, "years": years}
        path = "/local-intelligence/relative-performance"
    elif view == "divergence":
        if not window or len([p for p in window.split(",") if p.strip()]) != 2:
            raise ArgumentError("local_intelligence(view='divergence') needs `window` as 'start,end' years (for example '2016,2022').")
        if not recipe and not (stat_a and stat_b):
            raise ArgumentError("local_intelligence(view='divergence') needs a `recipe`, or `stat_a`, `stat_b` and `gap_definition`.")
        params = {"window": window}
        for name, value in (("recipe", recipe), ("stat_a", stat_a), ("stat_b", stat_b), ("gap_definition", gap_definition)):
            if value:
                params[name] = value
        path = "/local-intelligence/divergence"
    else:
        raise ArgumentError("local_intelligence()'s `view` must be 'relative_performance' or 'divergence'.")
    if county:
        params["county"] = county
    return _get(_api_path(path, country), params=params)   # the route's payload, unchanged: the tool and the route return the same dict


def get_tender_context(question: str, county: str, value_min: float | None = None, context_stat: str | None = None, limit: int = 5,
                       country: str = "ireland") -> dict[str, Any]:
    """Use when asked about one Irish county's public procurement: `question` is "top_cpv_by_value", "single_bid_rate_vs_national", "recent_awards_over_value" (with `value_min`, euro)
    or "spend_with_county_context" (with `context_stat`). The payload is the route's own: `status` (ok or not_joinable), `answer`, `receipt` and `licences`. Never a supplier.
    Ireland only. Source: GET /{country}/api/v1/tender-context."""
    country = normalize_country(country)
    if country != "ireland":
        raise ArgumentError("tender_context() covers Ireland's counties only (country='ireland').")
    if not question or not county:
        raise ArgumentError("tender_context() needs `question` and `county` (for example 'top_cpv_by_value' and 'cork').")
    params: dict[str, Any] = {"question": question, "county": county, "limit": limit}
    if value_min is not None:
        params["value_min"] = value_min
    if context_stat:
        params["context_stat"] = context_stat
    return _get(_api_path("/tender-context", country), params=params)   # the route's payload, unchanged: the tool and the route return the same dict


def get_canon_graph(node: str, depth: int = 2, country: str = "ireland") -> dict[str, Any]:
    """Use when asked what a data-estate node (a table, column, stat, source or dataset id) is connected to: `depth` is 1 to 5 hops. Ids and kinds of public nodes only.
    Refuses with STALE when the graph's freshness check is old. Source: GET /{country}/api/v1/canon-graph."""
    country = normalize_country(country)
    if not node:
        raise ArgumentError("canon_graph() needs `node` (for example 'table:series').")
    if not isinstance(depth, int) or isinstance(depth, bool) or not 1 <= depth <= 5:
        raise ArgumentError(f"canon_graph()'s `depth` must be an integer from 1 to 5, got {depth!r}.")
    return _get(_api_path("/canon-graph", country), params={"node": node, "depth": depth})   # the route's payload, unchanged


def get_insights(geography: str, country: str = "ireland") -> dict[str, Any]:
    """Use when asked what stands out about one Irish county: outliers against the other counties, large period-on-period movers, breaks from its own history and its closest peer.
    `geography` is a county id such as 'county:roscommon'. Records carry `claim_ids` (the series values each rests on), passed through unchanged. Source: GET /{country}/api/v1/insights."""
    country = normalize_country(country)
    if not isinstance(geography, str) or not geography.strip():
        raise ArgumentError("get_insights() needs `geography` (a county id such as 'county:roscommon').")
    return _get(_api_path("/insights", country), params={"geography": geography.strip()})   # the route's payload, unchanged: {geography, data_version, insights}


GAP_MAX_CHARS = 80   # the server's agent_demand.GAP_MAX_CHARS; a repo test pins the two equal


def report_gap(question: str, stat_key: str | None = None, area_id: str | None = None, country: str = "ireland") -> dict[str, Any]:
    """#8483: tell StatsMapped, in at most 80 characters, what you wanted and it lacked. POST /{country}/api/v1/report-gap. Stores the day, country, install channel, the text and an
    optional stat_key / area_id, nothing about the caller. Sends nothing when STATSMAPPED_NO_LOG or DO_NOT_TRACK is set."""
    country = normalize_country(country)
    text = " ".join(question.split()) if isinstance(question, str) else ""
    if not text:
        raise ArgumentError("report_gap() needs `question`: what you wanted and StatsMapped could not answer, at most 80 characters.")
    if len(text) > GAP_MAX_CHARS:
        raise ArgumentError(f"report_gap()'s `question` must be at most {GAP_MAX_CHARS} characters, got {len(text)}.")
    if _opted_out():
        return {"status": "not_sent", "note": "Nothing was sent: STATSMAPPED_NO_LOG or DO_NOT_TRACK is set."}
    body: dict[str, Any] = {"question": text}
    for key, value in (("stat_key", stat_key), ("area_id", area_id), ("client", _channel())):
        if value:
            body[key] = value
    with httpx.Client(timeout=TIMEOUT_SECONDS, headers=_request_headers()) as http_client:
        resp = http_client.post(f"{BASE_URL}{_api_path('/report-gap', country)}", json=body)
    if resp.status_code >= 400:
        raise StatsMappedAPIError(f"{resp.status_code} from report-gap", status_code=resp.status_code)
    return resp.json()


def get_planning_summary(council: str, country: str = "ireland") -> dict[str, Any]:
    """One Irish council's planning applications by year received, with source, licence, the last data date, a receipt, typed absences and plain notes. A council the national
    feed stopped carrying is `stopped_reporting` and its missing periods are typed absences, never zeros. `council` is a slug such as 'cork-city-council' (area ids come from
    `list_areas(level="local_authority")`). Ireland only. Source: GET /{country}/api/v1/planning_summary/{council}."""
    country = normalize_country(country)
    if country != "ireland":
        raise ArgumentError("planning summaries exist for Ireland only (country='ireland').")
    data = _get(_api_path(f"/planning_summary/{council}", country))
    data.setdefault("attribution_note", ATTRIBUTION)
    return data


def get_dataset_for_area(area_id: str, dataset: str,
                         history_months: int = 0, country: str = "ireland") -> dict[str, Any]:
    """Full detail for ONE dataset in ONE area -- the drill-down tool, unlike
    `list_area_datasets`'s projection: full caveat bodies, full facet history if
    `history_months` is set. `dataset` is either a series `group_key` or a plain
    `series_key`, from `list_area_datasets`' own `series_key` field. `country`
    must match `area_id`'s own country, same as `list_area_datasets`.

    `history_months` (0 = full history) is passed straight through -- as of
    2026-08-30 the API converts it to this dataset's own PERIOD count
    (annual/quarterly/monthly) rather than a raw row count, so `history_months=24`
    correctly means "the last 2 years" on an annual series, not 24 years.

    Source: GET /{country}/api/v1/geographies/{area_id}/datasets/{dataset}.
    """
    params = {"history_months": history_months} if history_months else None
    resolved_from = None
    try:
        result = _get(_api_path(f"/geographies/{area_id}/datasets/{dataset}", country), params=params)
    except StatsMappedAPIError as exc:
        # #1201: an agent that read mode 1's list naturally passes a STAT key here. If this area has exactly one series for that
        # stat, answer with it (and say so); if several, name them; if none, the original error stands.
        if exc.status_code != 404:
            raise
        keys = series_keys_for_stat(list_area_datasets(area_id, country=country), dataset)
        if not keys:
            raise
        if len(keys) > 1:
            raise StatsMappedAPIError(
                f"{dataset!r} is a stat, and this area has {len(keys)} series for it; pass one of these as `dataset`: "
                f"{', '.join(keys[:8])}", status_code=404) from exc
        resolved_from = dataset
        result = _get(_api_path(f"/geographies/{area_id}/datasets/{keys[0]}", country), params=params)
    _cite(result)
    if resolved_from:
        result["resolved_from_stat_key"] = resolved_from
    return result


def series_keys_for_stat(listing: dict[str, Any], stat_key: str) -> list[str]:
    """Pure. The series keys in a `list_area_datasets` result whose `stat_key` is `stat_key` (available, then national, then
    not_comparable), without repeats."""
    seen: list[str] = []
    for bucket in ("available", "national", "not_comparable"):
        for e in listing.get(bucket, []):
            k = e.get("series_key")
            if e.get("stat_key") == stat_key and k and k not in seen:
                seen.append(k)
    return seen


def list_comparisons(country: str = "ireland") -> list[dict[str, Any]]:
    """Every registered cross-dataset comparison pair for one country -- e.g.
    "median sale price vs new dwelling completions per 1,000 residents". A small,
    hand-curated set (a handful of pairs per country), not an arbitrary-pair
    engine -- pass one of the `pair_key` values returned here to `get_comparison`
    for the real correlation and per-area scatter data.

    CONTRACT-PARITY item 4 remainder (TODO.md "CONTRACT PARITY (not primacy
    inversion)", developer-approved): this package had rank_areas but no
    equivalent for the comparison layer the parent site's own chat tool of the
    same name already exposes -- an agent asking "how does X relate to Y" had no
    way to discover a registered pair existed at all. Source: GET
    /{country}/api/v1/comparisons, added alongside this tool (item 2).
    """
    return _get(_api_path("/comparisons", country))


def get_comparison(pair_key: str, country: str = "ireland") -> dict[str, Any]:
    """Full detail for one registered comparison pair: each axis's label/unit/
    publisher, the correlation stats (r, rho, a leave-one-out sensitivity range),
    and caveats -- everything except the raw per-area scatter points, which this
    tool omits (they're the one part a text-answering agent has no use for, and
    the source route can return dozens of them). `pair_key` comes from
    `list_comparisons(country=...)`. Source: GET /{country}/api/v1/comparisons/
    {pair_key}.
    """
    result = _get(_api_path(f"/comparisons/{pair_key}", country))
    result.pop("points", None)
    _cite(result)
    return result


def check_comparability(stat_key_a: str, stat_key_b: str,
                        country: str = "ireland") -> dict[str, Any]:
    """Does StatsMapped have a registered, hand-vetted comparison for these two
    stats? Registry-backed only -- this never computes a fresh correlation for an
    arbitrary pair, and says so plainly (`reasons`) whichever way it answers.

    `verdict` (2026-10-08 -- was the 3-way `comparable` below, a second real
    breaking change, not additive) is one of `"SUPPORT"` (hand-vetted, no open
    caveats -- may be treated as confirmed), `"QUALIFY"` (hand-vetted, but real
    caveats remain -- read `uncertainty`/`reasons` before presenting it as
    confirmed; SUPPORT also needs a computed small-base share, which the API
    computes only when a site switch is on (off by default): while it is off every
    registered pair reaches at most QUALIFY, and a pair resting on a modelled
    estimate stays at QUALIFY either way), `"REJECT"` (structurally impossible, or a human reviewer
    rejected this exact pairing), or `"INSUFFICIENT"` (not registered, not ruled
    out either -- never treat this as "probably fine"). `uncertainty` names 4
    separate dimensions (data_quality, comparability, statistical_strength,
    causal_strength); `causal_strength` is always `"not_established"` regardless
    of verdict -- a comparison here never implies causation.

    `comparable` (DEPRECATED, 2026-09-20's own three-way answer, kept only for
    callers that haven't migrated to `verdict`): `"yes"` for both `SUPPORT` and
    `QUALIFY` -- both mean "hand-vetted", the meaning `comparable` has always
    carried; a QUALIFY pair's caveats live in `uncertainty`/`reasons`, not in
    demoting `comparable` to "unknown" (a real regression caught before this
    shipped -- story_map.py's own classify_similar() treats only `comparable
    == "yes"` as a similar edge, and silently withholding a hand-vetted pair's
    authored narrative just because `verdict` gained a finer vocabulary would
    have been user-visible). `"no"` for REJECT; `"unknown"` for INSUFFICIENT.
    Prefer `verdict` directly when you need to distinguish a fully-confirmed
    SUPPORT from a caveated QUALIFY. `reasons` (plural) always has at least
    one entry whichever way this answers. #6552: the reply also carries
    `receipts` ({a, b}: a receipt for each side, with stat_key, publisher,
    source_url, licence, vintage, fetched_at and a receipt_id that resolves at
    GET /api/v1/receipts/{receipt_id}), returned unchanged next to the verdict
    and its own `receipt_id`. Source: GET /{country}/api/v1/
    comparisons/check?stat_key_a=...&stat_key_b=....
    """
    return _get(_api_path("/comparisons/check", country),
               params={"stat_key_a": stat_key_a, "stat_key_b": stat_key_b})


def explain_metric(stat_key: str, country: str = "ireland") -> dict[str, Any]:
    """Definition, methodology and standing caveats for ONE stat -- never a
    current figure (`get_dataset_for_area`/`rank_areas` already answer "what is
    this right now"; this answers "what does this even mean"). Useful before
    citing a figure at all, or when a reader's own question is about the metric
    itself ("how is the claimant count actually defined"), not a specific area's
    value. `stat_key` comes from `list_datasets(country=...)`. Source: GET
    /{country}/api/v1/stats/{stat_key}/explain.
    """
    note: dict[str, str] | None = None
    if _measure_phrase(stat_key) in MEASURE_ALIASES or str(stat_key).strip().lower() in STAT_KEY_ALIASES:   # #4617 B, #8471 item 4: only a measure phrase is looked up; an exact key goes straight through as before
        stat_key, note = resolve_measure(stat_key, country)
    try:
        result = _get(_api_path(f"/stats/{stat_key}/explain", country))
    except StatsMappedAPIError as exc:
        if exc.status_code != 404:
            raise
        # #2406: the API's 404 points at a REST path an MCP agent cannot call; say what to do with the tools it does have.
        raise ArgumentError(f"{stat_key!r} is not a stat published for {country}. Call query_data with no area_id or dataset (country={country!r}) "
                            f"to list the valid stat_keys.") from exc
    _cite(result)
    return {**result, **(note or {})}


def rank_areas(stat_key: str, level: str | None = None,
                country: str = "ireland") -> list[dict[str, Any]]:
    """Every area at one boundary level, ranked by its latest figure for one
    stat -- "which counties have the highest median sale price", "which local
    authorities award the most single-bid contracts". `stat_key` must be one
    this `country` actually tracks (see `list_datasets(country=...)`) -- Ireland
    and the UK have different catalogues. `level` omitted uses the ranking's own
    default level for this stat; pass one of `list_datasets`' own
    `compatible_levels` to see a different registered level.

    CONTRACT-PARITY FIX (TODO.md "CONTRACT PARITY (not primacy inversion)",
    developer-approved): this used to hand-roll its own join (raw
    `latest_value` sort over `/series`, filtered to `/geographies?level=`) --
    no rate normalisation and no caveats field at all, confirmed live to
    mis-rank every stat in the parent site's own RANKING_NO_DENOMINATOR_STATS
    (crime, live_register, homelessness, road_collisions, hospital_discharges,
    ntpf_op, ntpf_ipdc) by raw population size rather than the honest per-1,000
    rate the site's own /rankings pages and in-product chat both use. Now calls
    GET /{country}/api/v1/rankings/{slug} directly -- the SAME computation
    (_rankings_data(), api.py), so this tool can never rank an area differently
    from what a reader would see citing the matching StatsMapped page.

    `stat_key` -> ranking slug is resolved via `list_datasets(country=...)`'s
    own `ranking_link` field (the SAME field the site's own rail links and
    dataset pages use to build a "See the full ranking" link) -- never a
    second, hand-maintained translation table that could drift from it. A stat
    with no `ranking_link` (no ranking published at all) raises rather than
    silently returning an empty list, since that is a genuinely different case
    from "this stat has no ranking at the LEVEL you asked for" just below.

    #4617: a `level` the stat does not have (its `compatible_levels`), or one
    that yields no areas, is an ArgumentError naming the valid levels, never an
    empty list. Without a level, an empty ranking is still returned as [].
    """
    country = normalize_country(country)
    stats = list_datasets(country=country)
    stat_key, note = resolve_measure_in(stat_key, stats, country)
    stat = next((s for s in stats if isinstance(s, dict) and s.get("key") == stat_key), None)
    if stat is None:
        raise StatsMappedAPIError(f"{stat_key!r} is not a stat {country} tracks.")
    ranking_link = stat.get("ranking_link")
    if not ranking_link:
        raise StatsMappedAPIError(
            f"{stat_key!r} has no ranking published on StatsMapped for {country}.")
    # #4617: a level is checked against the stat's own compatible_levels, and a level that yields nothing is an argument error that
    # names them. Without a level, an empty ranking is still the legible empty result the server answers with a hint.
    valid = list(stat.get("compatible_levels") or [])
    if level:
        level = normalize_level(level, country)
        if valid and level not in valid:
            raise ArgumentError(_no_levels_reply("compare", level, country, valid))
    try:
        data = _get(_api_path(f"/rankings/{ranking_link['slug']}", country),
                    params={"level": level} if level else None)
    except StatsMappedAPIError as exc:
        if exc.status_code != 404:
            raise
        if level:
            raise ArgumentError(_no_levels_reply("compare", level, country, valid)) from exc
        return []
    rows = [
        {
            "rank": i + 1,
            "geography_id": row.get("geo_id"),
            "display_name": row.get("name"),
            "latest_value": row.get("value"),
            "latest_period": data.get("latest_period"),
            "year_on_year_pct": row.get("yoy"),
            "unit": data.get("unit"),
            # New in this fix, not in the old hand-rolled version: the honest
            # per-1,000 rate (when this ranking is rate-ranked -- see
            # data["rate_ranked"]/RankingsResponse.rate_ranked, api.py) and the
            # sample_size a small-base caveat depends on, plus the caveats
            # themselves -- exactly the two things the old version had no way
            # to surface at all.
            "rate_per_1000": row.get("rate_per_1000"),
            "sample_size": row.get("sample_size"),
            # #1328: the counties a homeless-region row contains (only that ranking has it)
            **({"member_counties": row["member_counties"]} if row.get("member_counties") else {}),
            "caveats": _project_caveats(data.get("caveats")),
        }
        for i, row in enumerate(data.get("rows", []))
    ]
    # #1204: a ranked answer must be citable from ONE call. The ranking-level provenance (publisher, licence, and for a rate ranking
    # the denominator's name, period and publisher) rides on the FIRST row only, so a 361-row ranking does not repeat it 361 times.
    if level and not rows:
        raise ArgumentError(_no_levels_reply("compare", level, country, valid))
    if rows:
        rows[0]["provenance"] = ranking_provenance(data)
        if note:
            rows[0].update(note)   # #4617 B: a proxy resolved from a measure phrase says so on the first row, beside provenance
    return rows


# #8471 item 4: stat_key spellings an agent guesses, mapped to (registered key, caveat or None). Pure data, read by
# resolve_stat_key_in (resolves) and resolve_measure_in (adds resolved_from_alias, resolved_to and the caveat to the reply).
# An alias applies only when its target is in the country's catalogue and the spelling is not itself a registered key.
STAT_KEY_ALIASES: dict[str, tuple[str, str | None]] = {
    "median_price": ("sale_price", None),
    "house_price": ("sale_price", None),
    "unemployment_rate": ("live_register", "count, not a rate: Live Register counts people claiming, it is not the ILO unemployment rate."),
}


def _stat_key_alias(stat_key: str, keys: list[str]) -> tuple[str, str | None] | None:
    """Pure. (target, caveat) when `stat_key` is an alias in STAT_KEY_ALIASES whose target is in `keys` and `stat_key` is not itself one."""
    target = STAT_KEY_ALIASES.get(stat_key.strip().lower())
    if target is None or stat_key in keys or target[0] not in keys:
        return None
    return target


def resolve_stat_key_in(stat_key: str, stats: list[dict[str, Any]], country: str) -> str:
    """Pure. The registered key a stat_key names: the key itself, the key with spaces for underscores, the stat's own label,
    case-folded, or an alias in STAT_KEY_ALIASES. Anything else is an argument error that names every key the country tracks (#4617)."""
    country = normalize_country(country)
    entries = [s for s in stats if isinstance(s, dict) and s.get("key")]
    keys = [s["key"] for s in entries]
    if not keys:
        return stat_key   # no catalogue came back, so there is nothing to check against: the caller's own key goes through unchanged
    if stat_key in keys:
        return stat_key
    wanted = stat_key.strip().lower()
    for s in entries:
        key = s["key"]
        if wanted in {key.lower(), key.lower().replace("_", " "), (s.get("label") or "").strip().lower()}:
            return key
    alias = _stat_key_alias(stat_key, keys)
    if alias:
        return alias[0]
    hint = STAT_KEY_ALIASES.get(wanted)
    named = f" The stat_key you want is probably {hint[0]!r}, which {country!r} does not track." if hint else ""
    raise ArgumentError(f"{stat_key!r} is not a stat {country!r} tracks.{named} Valid stat_keys for {country!r}: {', '.join(keys)}.")


def resolve_stat_key(stat_key: str, country: str = "ireland") -> str:
    """The registered key for `stat_key` in `country`, from one list_datasets call (see resolve_stat_key_in)."""
    return resolve_stat_key_in(stat_key, list_datasets(country=normalize_country(country)), country)


def _measure_phrase(stat_key: str) -> str:
    return " ".join(stat_key.split()).lower()


def resolve_measure_in(stat_key: str, stats: list[dict[str, Any]], country: str) -> tuple[str, dict[str, str] | None]:
    """Pure. (key, note): the registered key `stat_key` names, and for a measure phrase in MEASURE_ALIASES the proxy fields
    {resolved_from, resolved_to, note} to put in the reply. A key or exact label resolves as resolve_stat_key_in does, with no note.
    A phrase whose target key is not in `stats` is not an alias: it falls through to resolve_stat_key_in's error, which names the keys."""
    alias = _stat_key_alias(stat_key, [s["key"] for s in stats if isinstance(s, dict) and s.get("key")])
    if alias:   # #8471 item 4: a guessed stat_key says which key it became, in a field a machine can read
        key, caveat = alias
        note = {"resolved_from_alias": stat_key, "resolved_to": key}
        if caveat:
            note["note"] = caveat
        return key, note
    try:
        return resolve_stat_key_in(stat_key, stats, country), None
    except ArgumentError:
        target = MEASURE_ALIASES.get(_measure_phrase(stat_key))
        if target is None or target[0] not in {s.get("key") for s in stats if isinstance(s, dict)}:
            raise
        key, proxy = target
        return key, {"resolved_from": stat_key, "resolved_to": key, "note": proxy}


def resolve_measure(stat_key: str, country: str = "ireland") -> tuple[str, dict[str, str] | None]:
    """resolve_measure_in against the country's own catalogue: one list_datasets call."""
    return resolve_measure_in(stat_key, list_datasets(country=normalize_country(country)), normalize_country(country))


def ranking_provenance(data: dict[str, Any]) -> dict[str, Any]:
    """Pure. The citation facts of one /rankings/{slug} response: publisher, licence, attribution, the period, and (rate rankings)
    the denominator. Missing facts are omitted, never invented."""
    out: dict[str, Any] = {}
    for key in ("publisher", "licence", "attribution", "latest_period", "permalink"):
        if data.get(key):
            out[key] = data[key]
    den = data.get("denominator")
    if (data.get("rate_ranked") or data.get("rate_shown")) and den:
        out["denominator"] = {k: den[k] for k in ("label", "period", "publisher") if den.get(k)}
    return out
