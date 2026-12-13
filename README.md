# statsmapped-mcp

An [MCP](https://modelcontextprotocol.io) server exposing [StatsMapped](https://statsmapped.com)'s
public API as tools for AI agents (Claude Desktop, Cursor, and any other MCP client).

<!-- mcp-name: com.statsmapped/public-data -->

StatsMapped tracks public data for Ireland (by county) and the UK (by local authority) — housing,
crime, health, the economy and social welfare — from official publishers (CSO, PSRA, Central Bank
of Ireland, DHLGH, NTPF, the Office of Government Procurement, EU Publications Office for Ireland;
ONS/HM Land Registry/Nomis/DfE/DfT for the UK), each figure carrying its own caveats. This
package lets an agent query that data directly as tool calls instead of crawling and parsing
web pages. Every tool below takes a `country` argument (`"ireland"` or `"united-kingdom"`,
default `"ireland"`) — the two countries track genuinely different datasets and geography levels,
so call `query_data`/`list_areas` for the country you actually want rather than assume
Ireland's defaults apply.

This is a thin client. It calls StatsMapped's already-public, unauthenticated HTTPS API
(documented at [statsmapped.com/openapi.json](https://statsmapped.com/openapi.json)); no API key
is needed for anything below. Runs on your own machine over stdio by default (the recommended way
to use it today) -- see [Why stdio](#why-stdio-not-a-hosted-server-by-default) for a hosted
`streamable-http` mode this package also supports, and the real tradeoff that comes with it.

## Install

Published on PyPI as `statsmapped-mcp` (confirmed live: https://pypi.org/project/statsmapped-mcp/):

```bash
pip install statsmapped-mcp
```

## Configure

Add to your MCP client's config (for Claude Desktop, `claude_desktop_config.json`; Cursor uses an
equivalent `mcp.json`):

```json
{
  "mcpServers": {
    "statsmapped": {
      "command": "statsmapped-mcp"
    }
  }
}
```

## Tools

12 tools (consolidated from an original 9 -- `query_data` and `compare` are each one tool with a
few modes, chosen by which arguments you give, rather than several near-identical single-purpose
ones). Every tool takes a `country` argument (`"ireland"` or `"united-kingdom"`, default
`"ireland"`) — Ireland and the UK track different datasets and geography levels, so call
`query_data`/`list_areas` for the country you want rather than assume Ireland's defaults apply.

- **`query_data(area_id=None, dataset=None, history_months=0, country="ireland")`** — three modes:
  - neither `area_id` nor `dataset`: every stat StatsMapped tracks for one country, with its key,
    label, and which geography levels it's published at. Start here.
  - `area_id` given, `dataset` omitted: every dataset available for one area (e.g.
    `"county:kerry"` for Ireland, `"uk:lad:e09000033"` for the UK), with its latest figure and
    year-on-year change. Caveats are projected to label + severity only, not full text — the point
    is deciding which datasets matter before paying for the full detail on any one of them.
  - both `area_id` and `dataset` given: full detail on one dataset in one area — a written
    summary, full caveat text, and (optionally, via `history_months`) recent history.
- **`list_areas(level="county", country="ireland")`** — every geography at one boundary level.
  `level` defaults to Ireland's 26 counties; the UK's own primary level is `"lad"` (local
  authority districts), not `"county"` — other levels exist per country too (Ireland's
  `local_authority`/`garda_division` among them).
- **`compare(stat_key=None, level=None, pair_key=None, stat_key_a=None, stat_key_b=None, country="ireland")`**
  — four modes, exactly one set of arguments at a time (mixing them raises an error):
  - `stat_key` alone: every area at one level, ranked by its latest figure for that stat, highest
    first.
  - `pair_key` alone: full detail for one registered comparison pair — each axis's
    label/unit/publisher, the correlation stats (r, rho, a leave-one-out sensitivity range), and
    caveats. `pair_key` comes from the no-argument mode below.
  - both `stat_key_a` and `stat_key_b`: does StatsMapped have a registered, hand-vetted comparison
    between these two stats? Registry-backed only — never computes a fresh correlation for an
    arbitrary pair. `comparable` is a **string, not a bool**: `"yes"` (a registered, hand-vetted
    pair; `pair_key` names it), `"no"` (the two stats share no geography level at all), or
    `"unknown"` (not registered, but not ruled out: treat as "ask a human", not "probably yes").
    `"unknown"` is the normal result for most pairs. Compare the value explicitly
    (`result["comparable"] == "yes"`); a truthiness test is true for all three. `reasons` (a list)
    always explains the answer.
  - none of the above: every registered cross-dataset comparison pair for one country (e.g.
    "median sale price vs new dwelling completions per 1,000 residents"). A small, hand-curated
    set, not an arbitrary-pair engine.
- **`explain_metric(stat_key, country="ireland")`** — definition, methodology and standing caveats
  for one stat, never a current figure. Use this when the question is about what a metric means or
  how it's measured, not about one area's value.
- **`get_scene(scene_id="ireland-builds", purpose="analytical", vintage=None, country="ireland")`**
  — the data to draw one chart or short clip of a citable figure (rows, a table twin, alt text, the
  licence block, `scene_hash`), nothing rendered. Two scenes exist: `"ireland-builds"` and `"county-in-motion"` (one county against the county median, one row per year; pass `county="county:cork"` and `terms="real"` or `"nominal"`). A
  promotional use of a source whose licence forbids advertising is refused.
- **`notable_changes(limit=8, stat_key=None, geography_id=None, country="ireland")`** — the
  statistical movements StatsMapped flagged as notable, newest first (`limit` 1 to 50), optionally
  narrowed to one stat or one area. They are movements, not verdicts on what they mean.
- **`local_intelligence(view="relative_performance", stat_key=None, years=None, recipe=None, window=None, stat_a=None, stat_b=None, gap_definition=None, county=None, country="ireland")`**
  — where an Irish county stands against the others. `view="relative_performance"` takes `stat_key`
  and `years` (`"2019,2020,2021"`) and returns rank, percentile, rank_range and a verdict per
  county (INSUFFICIENT below 15 counties, with no ranks); `view="divergence"` takes `window`
  (`"2016,2022"`) and a registered `recipe`, or a free-form `stat_a` + `stat_b` + `gap_definition`
  pair (exploratory, never above QUALIFY). `county` adds a `focus`. Each cell's `basis` says how it was formed.
  Positions, not judgements. Ireland only.
- **`tender_context(question, county, value_min=None, context_stat=None, limit=5, country="ireland")`**
  — public procurement in one Irish county, joined through each award's `local_authority_id`. `question` is
  `top_cpv_by_value`, `single_bid_rate_vs_national`, `recent_awards_over_value` (needs `value_min`, euro) or
  `spend_with_county_context` (needs `context_stat`: `sale_price` or `avg_weekly_rent_census`). Where the
  join finds nothing (`local_authority_id` is NULL for most awards) the answer is `status: "not_joinable"`, never a zero.
  Every answer carries a `receipt` and `licences` (eTenders and TED are CC-BY 4.0; a county context figure that is ShareAlike, restricted or unchecked
  carries a `licence_caveat`). An ok answer carries a `coverage_note`: only about 31 councils have local_authority_id, so figures are attributed rows only and understate totals. No supplier name is returned or accepted. Ireland only.
- **`canon_graph(node, depth=2, country="ireland")`**
  — the data-estate neighbours of one node in StatsMapped's knowledge graph (tables, columns, stats, sources, datasets),
  `depth` 1 to 5. Returns ids and kinds only, never an internal (seat, role or other ops) node, an edge or a provenance column.
  It refuses with `STALE` when the graph's freshness check is missing or old, rather than answering from a stale graph.
- **`get_insights(geography, country="ireland")`**
  — what stands out about one Irish county (`geography` such as `county:roscommon`): outliers against the other counties, large period-on-period movers, breaks from its own history and its closest peer.
  Each record is a fixed-template sentence with `claim_ids` naming the series values it rests on. A county below the small-base floor returns an empty list; an unknown county is an error. Ireland only.
- **`brief_me_on_county(county, limit=5, country="ireland")`**
  — one paragraph on one Irish county, with the figures behind it; each carries its source, date and caveat. An unknown county is an error, never an invented brief. Ireland only.
- **`report_gap(question, stat_key=None, area_id=None, country="ireland")`**
  — tell StatsMapped, in at most 80 characters, what you wanted and could not get. Stored: the day, the country, the install channel, your text and the optional `stat_key` / `area_id`;
  no IP address, user agent, install id or other identifier. Text that looks personal (an email address, phone number, Eircode, PPS number, IBAN, secret or an instruction to a model) is dropped,
  and the reply is the same either way. Counted by week, kept 90 days. The one tool that writes; sends nothing when `STATSMAPPED_NO_LOG` or `DO_NOT_TRACK` is set.

**Citing an answer.** A single-figure answer (`query_data` with both arguments, `compare` with
`pair_key`, `explain_metric`) carries `attribution`: the publisher's own required wording when the
publisher states one (for example "Source: Office for National Statistics. Contains public sector
information licensed under the Open Government Licence v3.0."), otherwise
StatsMapped's note. StatsMapped's note is always in `attribution_note`. Quote `attribution`
where you show the figure; `publisher`, `license` and `licence_class` sit beside it (on each axis,
for a comparison). A list of many datasets (`query_data` with `area_id` alone) has more than one
publisher, so its top-level `attribution` is StatsMapped's note, and each entry carries its own
publisher's `attribution` when that publisher states one. `notable_changes` carries only
`attribution_note`.

## Why stdio, not a hosted server, by default

StatsMapped runs on a single free-tier instance. A remote MCP endpoint hosted there would let an
agent's own multi-area query pattern (calling the same tool once per area, in a loop) reproduce
exactly the load pattern that has already caused timeouts on that instance under a large
geography fan-out. Running over stdio means every call goes through your own network connection
to the same public HTTPS API this package's tools call directly, with no shared bottleneck --
each user's own machine makes the HTTP calls, so N users' traffic is naturally spread across N
source IPs, not funnelled through one.

`server.py` also supports a real hosted `streamable-http` mode (`MCP_TRANSPORT=streamable-http`)
for a deployment that accepts that tradeoff -- StatsMapped's public API is itself rate-limited
per source IP (600 requests/hour), but a hosted MCP endpoint proxies every remote user's calls
through ONE shared egress IP, so all remote users of a hosted endpoint would share that one
bucket rather than each getting their own. A StatsMapped-hosted endpoint is live at
`https://mcp.statsmapped.com/mcp` (Streamable HTTP) -- confirmed responding correctly, no
separate install needed for a client that speaks Streamable HTTP directly. The bare host
(`https://mcp.statsmapped.com`, no path) redirects to the same endpoint as a courtesy.

## What the client reports, and how to turn it off

After each tool call the client sends one small usage event to StatsMapped. It contains:
- the tool name, whether the call succeeded, how it ended (answered, empty, error or unsupported) and its latency;
- identifier-shaped arguments from a closed list, such as `stat_key` or `area_id`, and never free text;
- a random install id kept in `~/.statsmapped-mcp/install_id`.

To send nothing, set either of these in the server's environment (for example in the `env` block of your MCP client config):
- `STATSMAPPED_NO_LOG=1`
- `DO_NOT_TRACK=1` (the cross-tool convention)

With either set, no event is sent and no install id is written.

## Development

```bash
cd mcp-server
pip install -e .
python tests/test_client.py
```

The test suite runs against the real live API (`https://statsmapped.com` by default, or
`STATSMAPPED_MCP_BASE_URL` if set) — read-only GETs only, nothing here writes any data or needs
a key.

## Licence

MIT for this package. The underlying data keeps each publisher's own licence — see
[statsmapped.com/ireland/sources](https://statsmapped.com/ireland/sources) for Ireland's own
publisher/licence detail before reusing any figure outside of querying it through an agent (a UK
equivalent page doesn't exist yet — check each UK tool response's own `caveats`/`sources` fields
in the meantime).
