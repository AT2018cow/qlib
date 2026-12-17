"""Build a market's date and name index for the static Pages dashboard.

Keeps history discovery offline instead of probing nonexistent calendar days
from every visitor's browser. Reads published artifacts, never modifies them.
"""

import argparse
import csv
import json
import re
from calendar import monthrange
from datetime import date
from pathlib import Path


def _signal_suffix(market: str) -> str:
    return "_top20_lgb158.csv" if market == "csi1000" else f"_top20_lgb158_{market}.csv"


def _paper_codes(path: Path, day: str, market: str):
    try:
        paper = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return None
    if not isinstance(paper, dict) or paper.get("usage_date") != day or paper.get("market") != market:
        return None
    positions = paper.get("positions")
    pending = paper.get("pending_orders") or {}
    if not isinstance(positions, dict) or not isinstance(pending, dict):
        return None
    symbols = list(positions)
    for side in ("buy", "sell"):
        orders = pending.get(side, [])
        if not isinstance(orders, list):
            return None
        symbols.extend(orders)
    if any(not isinstance(code, str) or not re.fullmatch(r"(SH|SZ|BJ)[0-9]{6}", code) for code in symbols):
        return None
    return {symbol[2:] for symbol in symbols}


def build_index(signals: Path, market: str = "csi1000", *, version: int = 2) -> dict:
    suffix = _signal_suffix(market)
    pattern = re.compile(rf"^(\d{{4}}-\d{{2}}-\d{{2}}){re.escape(suffix)}$")
    published = []
    for entry in signals.iterdir():
        match = pattern.fullmatch(entry.name)
        if not match or not entry.is_file():
            continue
        try:
            published.append(date.fromisoformat(match.group(1)))
        except ValueError:
            continue
    published.sort(reverse=True)
    dates = []
    comparison_date = None
    if version == 1:
        # Older tabs show 24 entries and use the 25th only for comparison.
        dates = [day.isoformat() for day in published[:25]]
    elif published:
        latest = published[0]
        year = max(1, latest.year - 1)
        cutoff = date(year, latest.month, min(latest.day, monthrange(year, latest.month)[1]))
        for day in published:
            if day < cutoff:
                # The oldest visible ranking still needs its previous ranking.
                comparison_date = day.isoformat()
                break
            dates.append(day.isoformat())

    name_lookup = {}
    names_path = signals / "code_name_map.csv"
    if names_path.is_file():
        with names_path.open(encoding="utf-8-sig", newline="") as stream:
            for row in csv.DictReader(stream):
                code = (row.get("code") or "").strip()
                name = (row.get("name") or "").strip()
                # R04: the manifest crosses a trust boundary into innerHTML;
                # never publish markup/control characters or unbounded names.
                if not re.fullmatch(r"\d{6}", code):
                    continue
                if not name or len(name) > 40 or re.search(r"""[<>&"'\x00-\x1f]""", name):
                    continue
                name_lookup[code] = name

    names = {}
    market_suffix = "" if market == "csi1000" else f"_{market}"
    visible_dates = dates[:24] if version == 1 else dates
    for day in visible_dates:
        ranking = set()
        with (signals / (day + suffix)).open(encoding="utf-8-sig", newline="") as stream:
            for row in csv.DictReader(stream):
                instrument = row.get("instrument", "")
                if re.fullmatch(r"(SH|SZ|BJ)\d{6}", instrument):
                    ranking.add(instrument[2:])
        paper = _paper_codes(signals / f"{day}_paper_portfolio{market_suffix}.json", day, market)
        required = ranking | (paper or set())
        names.update({code: name_lookup[code] for code in required if code in name_lookup})
        if version == 2 and day == visible_dates[0]:
            missing = sorted(required - name_lookup.keys())
            coverage = "unavailable" if paper is None else f"{len(paper & name_lookup.keys())}/{len(paper)}"
            print(
                f"[names] market={market} usage={day} ranking={len(ranking & name_lookup.keys())}/{len(ranking)} "
                f"paper={coverage} missing={len(missing)} codes={','.join(missing) or '-'}",
                flush=True,
            )
    index = {"version": version, "dates": dates, "names": dict(sorted(names.items()))}
    if version == 1:
        return index

    backfill_dates = []
    for day in dates:
        metadata_path = signals / f"{day}_mvp_metadata{market_suffix}.json"
        try:
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            continue
        if isinstance(metadata, dict) and metadata.get("data_mode") == "BACKFILL_RESEARCH":
            backfill_dates.append(day)

    return {**index, "comparison_date": comparison_date, "backfill_dates": backfill_dates}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--signals", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--legacy-output", type=Path, help="Also write a bounded v1 index for older dashboard tabs")
    parser.add_argument(
        "--market",
        default="csi1000",
        choices=("csi1000", "csi500", "csi300"),
    )
    args = parser.parse_args()
    outputs = [(args.output, 2)]
    if args.legacy_output:
        outputs.append((args.legacy_output, 1))
    for output, version in outputs:
        index = build_index(args.signals, market=args.market, version=version)
        if not index["dates"]:
            parser.error(f"no {args.market} Top20 signal files found")
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(index, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
        print(f"Pages {args.market} index v{version}: {len(index['dates'])} dates, {len(index['names'])} names")


if __name__ == "__main__":
    main()
