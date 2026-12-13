"""
#8471 item 4: stat_key aliases. median_price and house_price resolve to sale_price; unemployment_rate resolves to live_register
with a 'count, not a rate' caveat and a resolved_from_alias field. An unknown stat_key's error names the right key.

PURE: no network, no fixtures beyond an in-memory catalogue.

Run:
    python3 tests/test_stat_key_aliases.py        (from mcp-server/)
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import net_guard  # noqa: E402

net_guard.activate()

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from statsmapped_mcp import client  # noqa: E402

failures: list[str] = []

STATS = [{"key": "rppi", "label": "Residential property price index"},
         {"key": "sale_price", "label": "Median sale price"},
         {"key": "live_register", "label": "Live Register"}]


def check(label: str, condition: bool, detail: str = "") -> None:
    if not condition:
        failures.append(f"{label}{': ' + detail if detail else ''}")


def main() -> int:
    table = client.STAT_KEY_ALIASES
    check("table is a plain dict", type(table) is dict)
    check("median_price and house_price -> sale_price", table["median_price"][0] == "sale_price" and table["house_price"][0] == "sale_price")
    check("unemployment_rate -> live_register with a count-not-rate caveat",
          table["unemployment_rate"][0] == "live_register" and "count, not a rate" in (table["unemployment_rate"][1] or ""))

    for alias, want in (("median_price", "sale_price"), ("house_price", "sale_price"), ("unemployment_rate", "live_register")):
        check(f"resolve_stat_key_in({alias})", client.resolve_stat_key_in(alias, STATS, "ireland") == want)
        key, note = client.resolve_measure_in(alias, STATS, "ireland")
        check(f"resolve_measure_in({alias}) key", key == want, key)
        check(f"resolve_measure_in({alias}) resolved_from_alias", bool(note) and note.get("resolved_from_alias") == alias
              and note.get("resolved_to") == want, str(note))
    _, note = client.resolve_measure_in("unemployment_rate", STATS, "ireland")
    check("unemployment_rate note carries the caveat", "count, not a rate" in (note or {}).get("note", ""), str(note))
    _, note = client.resolve_measure_in("median_price", STATS, "ireland")
    check("median_price carries no caveat note", "note" not in (note or {}), str(note))

    key, note = client.resolve_measure_in("sale_price", STATS, "ireland")
    check("an exact key resolves with no note", key == "sale_price" and note is None, str(note))

    no_sale = [s for s in STATS if s["key"] != "sale_price"]
    try:
        client.resolve_stat_key_in("median_price", no_sale, "ireland")
        check("alias with absent target errors", False)
    except client.ArgumentError as exc:
        check("error names the right stat_key and the valid keys", "'sale_price'" in str(exc) and "rppi" in str(exc), str(exc))

    try:
        client.resolve_stat_key_in("france_gdp", STATS, "ireland")
        check("unknown key errors", False)
    except client.ArgumentError as exc:
        check("unknown key still names valid keys", "sale_price" in str(exc) and "probably" not in str(exc), str(exc))

    if failures:
        print("FAIL")
        for f in failures:
            print(" -", f)
        return 1
    print("OK: stat_key aliases")
    return 0


if __name__ == "__main__":
    sys.exit(main())
