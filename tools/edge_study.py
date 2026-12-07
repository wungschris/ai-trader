"""Search long US30 history for rules that win at least 60% of trades AND make money.

    python tools/edge_study.py --download          # refresh M5/M1 bars from MT5 first
    python tools/edge_study.py --split 2026-06-01  # tune before, judge on/after the split
    python tools/edge_study.py --rules gap_fade,vwap_fade

Writes data/research/edge_study.json. See services/edge_research.py for the rules and
the deliberately pessimistic fill model.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services.edge_research import RESEARCH_DIR, download, load, run_study
from services.history import preset_params


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--download", action="store_true")
    parser.add_argument("--timeframe", default="M5", choices=["M1", "M5"])
    parser.add_argument("--split", default="2026-06-01")
    parser.add_argument("--rules", help="comma separated subset of rules")
    parser.add_argument("--min-win", type=float, default=0.6)
    parser.add_argument("--min-n", type=int, default=30)
    parser.add_argument("--out", default=str(RESEARCH_DIR / "edge_study.json"))
    args = parser.parse_args()

    if args.download:
        terminal = preset_params().get("terminal_path")
        for tf in ("M5", "M1"):
            print("Downloaded", download(tf, terminal))
    bars = load(args.timeframe)
    report = run_study(
        bars,
        date.fromisoformat(args.split),
        rules=args.rules.split(",") if args.rules else None,
        min_n=args.min_n,
        min_win=args.min_win,
    )
    Path(args.out).write_text(
        json.dumps(report, indent=1, default=str), encoding="utf-8"
    )
    print(f"Train {report['train']}  Test {report['test']}")
    for name, block in report["rules"].items():
        print(
            f"\n== {name}: {block['tested']} tested, {block['qualified']} pass train, "
            f"{block['qualified_and_held']} also hold on test"
        )
        for row in block["top"][:5]:
            tr, te = row["train"], row["test"]
            print(
                f"  train n={tr['n']:4d} win={tr['win_rate']:.2f} avgR={tr['avg_r']:+.3f} "
                f"pf={tr['profit_factor']} | test n={te.get('n', 0):4d} "
                f"win={te.get('win_rate', 0):.2f} avgR={te.get('avg_r', 0):+.3f} "
                f"pf={te.get('profit_factor')} | {row['params']}"
            )
    print(f"\nWrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
