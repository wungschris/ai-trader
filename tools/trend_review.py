"""Build the numbered trend-review page from cached history.

    python tools/trend_review.py --days 5 --count 20 --out data/review/trends.html

The dashboard serves the same page at /review with a Submit button; this command writes a
standalone copy for offline grading.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services.history import HistoryStore, preset_params
from services.trend_review import build_setups, render_page


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--days", type=int, default=5)
    parser.add_argument("--count", type=int, default=20)
    parser.add_argument("--end", help="last session YYYY-MM-DD (default: yesterday)")
    parser.add_argument("--out", default="data/review/trends.html")
    parser.add_argument("--set", action="append", default=[], metavar="KEY=VALUE")
    args = parser.parse_args()
    params = dict(preset_params())
    for item in args.set:
        key, _, value = item.partition("=")
        try:
            params[key] = json.loads(value)
        except ValueError:
            params[key] = value
    last = datetime.strptime(args.end, "%Y-%m-%d").date() if args.end else None
    store = HistoryStore(terminal_path=params.get("terminal_path"))
    try:
        setups, summary = build_setups(
            store, params, args.days, args.count, last_day=last
        )
    finally:
        store.close()
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render_page(setups, summary, params), encoding="utf-8")
    print(f"{len(setups)} setups written to {out}")
    print(
        json.dumps(
            {
                k: summary.get(k)
                for k in ("trades", "win_rate", "pnl", "mean_r", "outcomes")
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
