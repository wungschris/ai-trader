"""Backtest the GapFade strategy and write the evidence the dashboard shows.

    python tools/gapfade_backtest.py                 # M5 history + tick check, A$ sizing
    python tools/gapfade_backtest.py --balance 10000
    python tools/gapfade_backtest.py --download      # refresh bars from MT5 first

Uses the preset parameters (config/saved_configs/US30.json) and the same decision code
as the live engine (core/strategies/gapfade.py). Bars come from data/research (see
tools/edge_study.py); the tick check uses data/cache tick files where they exist.
Writes data/research/gapfade_evidence.json.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.strategies.gapfade import EVIDENCE_PATH
from services.edge_research import download
from services.gapfade_evidence import build_evidence
from services.history import preset_params


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--balance", type=float, default=1000.0)
    parser.add_argument("--download", action="store_true")
    parser.add_argument("--preset", default="config/saved_configs/US30.json")
    args = parser.parse_args()
    params = preset_params(Path(args.preset))
    if args.download:
        for tf in ("M5", "M1"):
            print("Downloaded", download(tf, params.get("terminal_path")))
    summary = build_evidence(params, args.balance)
    printable = {k: v for k, v in summary.items() if k not in ("monthly", "curve")}
    printable["tick_check"] = {
        k: v for k, v in summary["tick_check"].items() if k != "rows"
    }
    print(json.dumps(printable, indent=1))
    for row in summary["monthly"]:
        print(row)
    for row in summary["tick_check"]["rows"]:
        print(row)
    print(f"Wrote {EVIDENCE_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
