"""
#4617 B: a measure phrase an agent says ('house prices', 'unemployment') resolves to the registered key it is a proxy for,
and the reply says so in fields a machine can read.

1. 'house prices', 'house price' and 'property prices' resolve to rppi; 'unemployment' and 'unemployment rate' resolve to live_register.
2. A resolved phrase carries resolved_from, resolved_to and a note beginning 'proxy:' in every tool that takes stat_key
   (compare ranking, notable_changes, explain_metric, query_data area listing). The unemployment note says Live Register counts people claiming.
3. An exact registered key carries no note.
4. A phrase whose target key is not in the country's catalogue still errors, naming the valid keys.
5. 'sale prices' and an unknown place-like word ('France') still error, naming the valid keys.

PURE: no network. client._get is replaced by a fake that answers from fixtures; the usage beacon is stubbed.

Run:
    python3 tests/test_measure_aliases.py        (from mcp-server/)
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import net_guard  # noqa: E402

net_guard.activate()

# Hermetic even if a call escapes its patch: any stray request goes to a dead local port, never to the live API or its beacon.
os.environ["STATSMAPPED_MCP_BASE_URL"] = "http://127.0.0.1:9"
os.environ["STATSMAPPED_NO_LOG"] = "1"

from statsmapped_mcp import client, server  # noqa: E402

failures: list[str] = []

IE_STATS = [
    {"key": "rppi", "label": "Residential property price index", "compatible_levels": ["county"], "ranking_link": {"slug": "rppi"}},
    {"key": "sale_price", "label": "Median sale price", "compatible_levels": ["county"], "ranking_link": {"slug": "sale-price"}},
    {"key": "live_register", "label": "Live Register", "compatible_levels": ["county"], "ranking_link": {"slug": "live-register"}},
]
IE_STATS_NO_RPPI = [s for s in IE_STATS if s["key"] != "rppi"]
GEOS = [{"id": "county:cork", "name": "Cork", "level": "county"}]
LR_NOTE = "proxy: Live Register counts people claiming, a proxy, not the ILO unemployment rate."
CATALOGUE = {"stats": IE_STATS}


def check(label: str, condition: bool, detail: str = "") -> None:
    if not condition:
        failures.append(f"{label}{': ' + detail if detail else ''}")


def fake_get(path: str, params=None):
    params = params or {}
    prefix = "/ireland/api/v1"
    if not path.startswith(prefix + "/"):
        raise client.StatsMappedAPIError(f"404 from {path}: unknown route", status_code=404)
    rest = path[len(prefix):]
    if rest == "/stats":
        return CATALOGUE["stats"]
    if rest.startswith("/rankings/"):
        return {"rows": [{"geo_id": "county:cork", "name": "Cork", "value": 1.0}], "latest_period": "2026"}
    if rest == "/alerts/notable":
        return []
    if rest.startswith("/geographies/") and rest.endswith("/series"):
        return {"geography": {"id": "county:cork"}, "available": [], "not_county_comparable": [], "national": []}
    if rest.startswith("/stats/") and rest.endswith("/explain"):
        return {"definition": "a definition", "key": rest[len("/stats/"):-len("/explain")]}
    raise client.StatsMappedAPIError(f"404 from {path}: unknown route", status_code=404)


def outcome(fn):
    try:
        return ("ok", fn())
    except Exception as exc:  # noqa: BLE001 -- every failure mode is an outcome here
        return ("err", type(exc).__name__, str(exc))


def run(fn, stats=IE_STATS):
    CATALOGUE["stats"] = stats
    client.clear_stats_cache()   # #1374: each case swaps the /stats fixture, so none may read another case's cached catalogue
    with patch.object(client, "_get", side_effect=fake_get), patch.object(client, "log_tool_call", lambda *a, **k: None):
        return outcome(fn)


def proxy_fields(got, want_key: str, phrase: str) -> bool:
    """True when the reply carries the machine-readable proxy fields for this phrase and key, on the first row or the reply itself."""
    body = got[1]
    if isinstance(body, list):
        body = body[0] if body else {}
    return (body.get("resolved_from") == phrase and body.get("resolved_to") == want_key
            and isinstance(body.get("note"), str) and body["note"].startswith("proxy:"))


# ---- 1. both phrases resolve, at the client level ------------------------------------------------------------------------

def check_resolution() -> None:
    for phrase in ["house prices", "house price", "property prices"]:
        got = run(lambda: client.resolve_measure_in(phrase, IE_STATS, "ireland"))
        check(f"{phrase!r} resolves to rppi", got[0] == "ok" and got[1][0] == "rppi", repr(got))
    for phrase in ["unemployment", "unemployment rate"]:
        got = run(lambda: client.resolve_measure_in(phrase, IE_STATS, "ireland"))
        check(f"{phrase!r} resolves to live_register", got[0] == "ok" and got[1][0] == "live_register", repr(got))
        check(f"{phrase!r} note says Live Register counts people claiming, not the ILO rate",
              got[0] == "ok" and got[1][1] and got[1][1]["note"] == LR_NOTE, repr(got))


# ---- 2. the note is machine-readable in every stat_key tool -------------------------------------------------------------

def check_note_fields() -> None:
    got = run(lambda: server.compare(stat_key="house prices", country="ireland"))
    check("compare(stat_key='house prices') ranks", got[0] == "ok" and isinstance(got[1], list) and got[1], repr(got)[:300])
    check("compare(stat_key='house prices') carries resolved_from/resolved_to/note on the first row",
          got[0] == "ok" and proxy_fields(got, "rppi", "house prices"), repr(got)[:400])

    got = run(lambda: server.notable_changes(stat_key="unemployment", country="ireland"))
    check("notable_changes(stat_key='unemployment') carries the Live Register note in the reply",
          got[0] == "ok" and proxy_fields(got, "live_register", "unemployment")
          and got[1].get("note") == LR_NOTE, repr(got)[:400])

    got = run(lambda: server.explain_metric(stat_key="property prices", country="ireland"))
    check("explain_metric(stat_key='property prices') carries the proxy fields",
          got[0] == "ok" and proxy_fields(got, "rppi", "property prices"), repr(got)[:400])

    got = run(lambda: server.query_data(area_id="county:cork", stat_key="unemployment rate", country="ireland"))
    check("query_data(area_id, stat_key='unemployment rate') carries the Live Register note in the reply",
          got[0] == "ok" and proxy_fields(got, "live_register", "unemployment rate"), repr(got)[:400])


# ---- 3. exact keys carry no note ----------------------------------------------------------------------------------------

def check_exact_keys_have_no_note() -> None:
    cases = [
        ("compare(stat_key='rppi')", lambda: server.compare(stat_key="rppi", country="ireland")),
        ("notable_changes(stat_key='live_register')", lambda: server.notable_changes(stat_key="live_register", country="ireland")),
        ("explain_metric(stat_key='rppi')", lambda: server.explain_metric(stat_key="rppi", country="ireland")),
        ("query_data(stat_key='live_register')", lambda: server.query_data(area_id="county:cork", stat_key="live_register", country="ireland")),
    ]
    for label, fn in cases:
        got = run(fn)
        body = got[1][0] if got[0] == "ok" and isinstance(got[1], list) and got[1] else got[1] if got[0] == "ok" else {}
        has_note = any(k in body for k in ("note", "resolved_from", "resolved_to")) if isinstance(body, dict) else False
        check(f"{label} carries no proxy note", got[0] == "ok" and not has_note, repr(got)[:300])


# ---- 4. a phrase whose target is missing still errors naming valid keys ------------------------------------------------

def check_missing_target() -> None:
    for label, fn in [
        ("compare(stat_key='house prices')", lambda: server.compare(stat_key="house prices", country="ireland")),
        ("notable_changes(stat_key='house prices')", lambda: server.notable_changes(stat_key="house prices", country="ireland")),
        ("explain_metric(stat_key='house prices')", lambda: server.explain_metric(stat_key="house prices", country="ireland")),
    ]:
        got = run(fn, stats=IE_STATS_NO_RPPI)
        check(f"{label} with no rppi in the catalogue is an argument error naming the valid keys",
              got[0] == "err" and got[1] == "ArgumentError" and "sale_price" in got[2] and "live_register" in got[2], repr(got)[:300])
        check(f"{label} with no rppi does not claim a proxy note", "proxy:" not in str(got), repr(got)[:300])


# ---- 5. phrases that are not aliases still error --------------------------------------------------------------------------

def check_unaliased_phrases() -> None:
    for phrase in ["sale prices", "France"]:
        got = run(lambda: server.compare(stat_key=phrase, country="ireland"))
        check(f"compare(stat_key={phrase!r}) is an argument error naming the valid keys",
              got[0] == "err" and got[1] == "ArgumentError" and "rppi" in got[2] and "live_register" in got[2], repr(got)[:300])
        got = run(lambda: server.notable_changes(stat_key=phrase, country="ireland"))
        check(f"notable_changes(stat_key={phrase!r}) is an argument error naming the valid keys",
              got[0] == "err" and got[1] == "ArgumentError" and "rppi" in got[2], repr(got)[:300])


def main() -> int:
    check_resolution()
    check_note_fields()
    check_exact_keys_have_no_note()
    check_missing_target()
    check_unaliased_phrases()

    if failures:
        print(f"FAILURES ({len(failures)}):")
        for f in failures:
            print("  -", f)
        return 1
    print("PASS: test_measure_aliases (house prices and unemployment resolve with a machine-readable proxy note; exact keys carry none; "
          "a missing target and unaliased phrases still error naming the valid keys)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
