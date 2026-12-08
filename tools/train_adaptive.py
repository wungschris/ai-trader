"""Search, train and save the Adaptive strategy's market-reading model.

    python tools/train_adaptive.py --search      # optimization loop, then train the winner
    python tools/train_adaptive.py               # retrain the saved settings on fresh bars
    python tools/train_adaptive.py --download    # refresh M5 bars from MT5 first

The search walks forward through history in two-week blocks. For each setting (target
and stop in ATRs, hold time, days of history to train on) it trains only on the days
before a block, keeps the model's best ``per_day`` bars per day, and scores the block it
has not seen. The setting with the best unseen points per trade, among those that keep at
least 10 trades a day and a 60% win rate, is saved to data/research/adaptive_settings.json
and the model is trained on the most recent window of bars.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.strategies import adaptive_model as am
from services.edge_research import download, load
from services.history import preset_params

SETTINGS_PATH = Path("data/research/adaptive_settings.json")
GRID_EXITS = [
    (0.5, 1.0, 6),
    (0.5, 1.5, 6),
    (0.75, 1.5, 12),
    (1.0, 2.0, 12),
    (1.0, 2.0, 24),
    (1.5, 3.0, 24),
]
GRID_WINDOWS = [40, 80, 160, 0]  # trading days of history to train on; 0 = all
BLOCK_DAYS = 10
BLOCKS = 8


def labels(bars, idx, atr, tp_k, sl_k, hold):
    minute = bars.minute
    spreads = np.array([am.spread_at(int(m)) for m in minute])
    o, h, low, c = bars.open, bars.high, bars.low, bars.close
    n = len(o)
    out = np.empty((len(idx), 2))
    for row, (i, a) in enumerate(zip(idx, atr, strict=True)):
        tp, sl = tp_k * a, sl_k * a
        last = min(n, i + hold) - 1
        entry = o[i] + spreads[i] + am.SLIPPAGE
        r = None
        for j in range(i, last + 1):
            if low[j] <= entry - sl:
                r = -sl - am.SLIPPAGE
                break
            if h[j] >= entry + tp:
                r = tp
                break
        out[row, 0] = c[last] - entry if r is None else r
        entry = o[i] - am.SLIPPAGE
        r = None
        for j in range(i, last + 1):
            if h[j] + spreads[j] >= entry + sl:
                r = -sl - am.SLIPPAGE
                break
            if low[j] + spreads[j] <= entry - tp:
                r = tp
                break
        out[row, 1] = entry - (c[last] + spreads[last]) if r is None else r
    return out


def samples(bars):
    minute = bars.minute
    prev = np.concatenate([[minute[0]], minute[:-1]])
    raw = am.feature_matrix(
        bars.open, bars.high, bars.low, bars.close, bars.volume, minute
    )
    ok = am.tradable(minute, prev)
    idx = np.array(
        [
            i
            for i in range(am.WARMUP, len(bars.open) - 48)
            if ok[i] and np.all(np.isfinite(raw[i - 1])) and raw[i - 1][-1] > 0
        ]
    )
    return idx, raw[idx - 1], bars.day[idx]


def fit_pair(x, y):
    return am.regressor().fit(x, y[:, 0]), am.regressor().fit(x, y[:, 1])


def threshold_for(mb, ms, x, n_days, per_day):
    best = np.maximum(mb.predict(x), ms.predict(x))
    share = min(1.0, per_day * n_days / max(len(best), 1))
    return float(np.quantile(best, 1 - share))


def evaluate(x, y, day, window, per_day):
    days = np.unique(day)
    pnl, counts, sessions = [], 0, 0
    for b in range(BLOCKS, 0, -1):
        start = len(days) - b * BLOCK_DAYS
        if start <= 20:
            continue
        test_days = days[start : start + BLOCK_DAYS]
        first = days[max(0, start - window)] if window else days[0]
        train = (day >= first) & (day < test_days[0])
        test = (day >= test_days[0]) & (day <= test_days[-1])
        if train.sum() < 2000:
            continue
        mb, ms = fit_pair(x[train], y[train])
        thr = threshold_for(mb, ms, x[train], len(np.unique(day[train])), per_day)
        pb, ps = mb.predict(x[test]), ms.predict(x[test])
        take = np.maximum(pb, ps) > thr
        pnl.append(np.where(pb >= ps, y[test, 0], y[test, 1])[take])
        counts += int(take.sum())
        sessions += len(test_days)
    r = np.concatenate(pnl) if pnl else np.zeros(0)
    return {
        "trades_per_day": round(counts / max(sessions, 1), 1),
        "win_rate": round(float((r > 0).mean()), 3) if len(r) else 0.0,
        "points_per_trade": round(float(r.mean()), 2) if len(r) else -99.0,
        "blocks_positive": int(sum(1 for p in pnl if len(p) and p.mean() > 0)),
        "blocks": len(pnl),
        "sessions": sessions,
    }


def search(bars, per_day: int) -> dict:
    idx, x, day = samples(bars)
    atr = x[:, -1]
    rows = []
    for tp_k, sl_k, hold in GRID_EXITS:
        y = labels(bars, idx, atr, tp_k, sl_k, hold)
        for window in GRID_WINDOWS:
            result = evaluate(x, y, day, window, per_day)
            row = {
                "tp_atr": tp_k,
                "sl_atr": sl_k,
                "hold_bars": hold,
                "train_days": window,
                "per_day": per_day,
                **result,
            }
            rows.append(row)
            print(json.dumps(row), flush=True)
    ok = [r for r in rows if r["trades_per_day"] >= 10 and r["win_rate"] >= 0.6]
    pool = ok or rows
    best = max(pool, key=lambda r: (r["points_per_trade"], r["win_rate"]))
    return {"best": best, "met_targets": bool(ok), "all": rows}


def train_live(bars, settings: dict) -> dict:
    """Train on the most recent window and save the model the live strategy loads."""
    idx, x, day = samples(bars)
    y = labels(
        bars,
        idx,
        x[:, -1],
        settings["tp_atr"],
        settings["sl_atr"],
        settings["hold_bars"],
    )
    days = np.unique(day)
    window = int(settings.get("train_days") or 0)
    keep = (
        day >= days[-window]
        if window and window < len(days)
        else np.ones(len(day), bool)
    )
    mb, ms = fit_pair(x[keep], y[keep])
    thr = threshold_for(mb, ms, x[keep], len(np.unique(day[keep])), settings["per_day"])
    model = {
        "buy": mb,
        "sell": ms,
        "features": am.FEATURES,
        "threshold_points": thr,
        "trained_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "samples": int(keep.sum()),
        "last_bar_day": int(days[-1]),
        **{
            k: settings[k]
            for k in ("tp_atr", "sl_atr", "hold_bars", "train_days", "per_day")
        },
    }
    am.save(model)
    return model


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--search", action="store_true")
    parser.add_argument("--download", action="store_true")
    parser.add_argument("--per-day", type=int, default=12)
    parser.add_argument("--preset", default="config/saved_configs/US30.json")
    args = parser.parse_args()
    if args.download:
        print(
            "Downloaded",
            download("M5", preset_params(Path(args.preset)).get("terminal_path")),
        )
    bars = load("M5")
    if args.search or not SETTINGS_PATH.exists():
        found = search(bars, args.per_day)
        settings = found["best"]
        report = {
            "generated_utc": datetime.now(UTC).isoformat(timespec="seconds"),
            "met_targets": found["met_targets"],
            "best": settings,
            "grid": found["all"],
            "method": f"walk-forward, {BLOCKS} blocks of {BLOCK_DAYS} sessions, "
            "trained only on days before each block",
            "costs": "spread 2.5-4 pts by hour + 0.5 pt slippage in and on stops",
        }
        am.REPORT_PATH.write_text(json.dumps(report, indent=1), encoding="utf-8")
        SETTINGS_PATH.write_text(json.dumps(settings, indent=1), encoding="utf-8")
        print("BEST", json.dumps(settings))
    settings = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
    model = train_live(bars, settings)
    print(
        "Trained",
        model["samples"],
        "samples; threshold",
        round(model["threshold_points"], 2),
        "points",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
