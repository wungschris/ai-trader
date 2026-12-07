"""Replay the GapChase pattern over cached OANDA US30 history.

Examples (run from the repository root with the virtual environment active):

    python tools/backtest.py --days 32                      # preset parameters
    python tools/backtest.py --days 32 --set entry_mode=continuation
    python tools/backtest.py --days 32 --train              # also feed the local model
    python tools/backtest.py --days 32 --out data/replay.json

The first run for a session downloads M1, M5 and tick history from the connected MT5
terminal into ``data/cache``; later runs use the cache only.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.broker_clock import parse_offset_setting
from services.backtest import dump, run_days
from services.history import HistoryStore, preset_params, trading_days
from services.local_model import LocalModel


def parse_value(raw: str):
    lowered = raw.lower()
    if lowered in {"true", "false"}:
        return lowered == "true"
    try:
        return int(raw)
    except ValueError:
        pass
    try:
        return float(raw)
    except ValueError:
        return raw


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--days",
        type=int,
        default=20,
        help="number of trading sessions ending yesterday",
    )
    parser.add_argument(
        "--end", help="last session date YYYY-MM-DD (default: yesterday)"
    )
    parser.add_argument(
        "--set",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="override a strategy parameter",
    )
    parser.add_argument("--balance", type=float, default=1000.0)
    parser.add_argument(
        "--train",
        action="store_true",
        help="add settled replay trades to the local model and refit",
    )
    parser.add_argument("--out", help="write trades and summary to this JSON file")
    parser.add_argument("--preset", default="config/saved_configs/US30.json")
    args = parser.parse_args()

    params = dict(preset_params(Path(args.preset)))
    for item in args.set:
        key, _, value = item.partition("=")
        params[key] = parse_value(value)
    last = (
        datetime.strptime(args.end, "%Y-%m-%d").date()
        if args.end
        else (datetime.now(UTC) - timedelta(days=1)).date()
    )
    days = trading_days(last, args.days)
    store = HistoryStore(
        broker_offset_seconds=parse_offset_setting(
            params.get("broker_time_offset_seconds", "auto")
        ),
        terminal_path=params.get("terminal_path"),
    )
    try:
        trades, summary = run_days(
            store,
            params,
            days,
            balance=args.balance,
            max_spread_points=float(params.get("max_spread", 50)) * 0.1,
        )
    finally:
        store.close()
    print(f"Sessions {days[0]} .. {days[-1]} / entry_mode={params.get('entry_mode')}")
    print(json.dumps(summary, indent=2))
    if args.train:
        model = LocalModel(min_samples=int(params.get("local_model_min_samples", 40)))
        added = model.add_samples(
            (f"replay:{t.day}:{t.entry_utc}", t.features, int(t.pnl > 0), "replay")
            for t in trades
            if t.pnl is not None
        )
        print(
            f"Local model: {added} new samples, fit -> {json.dumps(model.fit(), indent=2)}"
        )
    if args.out:
        dump(trades, summary, Path(args.out))
        print(f"Wrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
