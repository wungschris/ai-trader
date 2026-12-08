"""GapFade backtest evidence: bar replay over long history plus a tick-level check.

Shared by tools/gapfade_backtest.py and the dashboard replay button. Writes
data/research/gapfade_evidence.json, which the dashboard's evidence panel reads.
"""

from __future__ import annotations

import json
import math
from collections import defaultdict
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np

from core.strategies.gapfade import EVIDENCE_PATH, GapFadeConfig, gap_setup
from services.edge_research import (
    Trade,
    build_days,
    last_before,
    load,
    metrics,
    simulate,
)
from services.history import HistoryStore

NEW_YORK = ZoneInfo("America/New_York")
SPLIT = date(2026, 6, 1)
LATENCY_MS = 1500  # quote seen, scored by Jev, order sent


def exit_minute(cfg: GapFadeConfig) -> int:
    return cfg.exit_time.hour * 60 + cfg.exit_time.minute


def lots_for(stop_points: float, balance: float, cfg: GapFadeConfig) -> float:
    value = cfg.symbol_config.value_per_index_point_per_lot_usd
    raw = balance * cfg.max_loss_pct / max(stop_points * value, 1e-9)
    lots = math.floor(min(cfg.max_lot, raw) / cfg.lot_step + 1e-9) * cfg.lot_step
    return round(lots, 2) if lots >= cfg.min_lot - 1e-12 else 0.0


def bar_trades(cfg: GapFadeConfig) -> tuple[list[Trade], list]:
    bars = load("M5")
    days = build_days(bars)
    trades: list[Trade] = []
    for d in days:
        setup = gap_setup(d.prev_close, d.open, d.rsi5, cfg)
        if not setup.ready:
            continue
        side = 1 if setup.side == "BUY" else -1
        last = last_before(bars, d, exit_minute(cfg))
        trade = simulate(
            bars,
            "gap_fade",
            d.start,
            side,
            setup.stop,
            setup.target,
            last,
            {"gap_pct": round(setup.gap_pct, 3), "rsi": round(d.rsi5 or 0, 1)},
        )
        if trade is not None:
            trades.append(trade)
    return trades, days


def tick_check(cfg: GapFadeConfig, days, params: dict) -> list[dict]:
    """Replay every cached tick day: fill on the real quote 1.5 s after 09:30."""
    store = HistoryStore(terminal_path=params.get("terminal_path"))
    out: list[dict] = []
    cached = {
        p.stem.split("_")[-1] for p in Path("data/cache").glob("US30_ticks_*.npz")
    }
    for d in days:
        day = d.date
        # Older cache files were written with a fixed +2 h server offset, which is an
        # hour wrong while the US is on daylight saving (until 2026-11-01).
        if day.isoformat() not in cached or day < date(2026, 11, 2):
            continue
        setup = gap_setup(d.prev_close, d.open, d.rsi5, cfg)
        if not setup.ready:
            continue
        ticks = store.ticks(day)
        ms, bid, ask = ticks["ms"], ticks["bid"], ticks["ask"]
        open_ms = int(datetime.combine(day, time(9, 30), NEW_YORK).timestamp() * 1000)
        exit_ms = int(datetime.combine(day, cfg.exit_time, NEW_YORK).timestamp() * 1000)
        i = int(np.searchsorted(ms, open_ms + LATENCY_MS))
        if i >= len(ms) or ms[i] > open_ms + 120_000:
            continue
        buy = setup.side == "BUY"
        entry = float(ask[i] if buy else bid[i])
        sign = 1 if buy else -1
        # Same "gap still mostly open" guard as the live plan.
        if (setup.target - entry) * sign < cfg.min_remaining_fill * abs(
            setup.gap_points
        ):
            out.append(
                {"day": day.isoformat(), "skipped": "gap mostly filled at entry"}
            )
            continue
        end = int(np.searchsorted(ms, exit_ms))
        px = (bid if buy else ask)[i + 1 : end]
        stops = px <= setup.stop if buy else px >= setup.stop
        targets = px >= setup.target if buy else px <= setup.target
        hit = np.flatnonzero(stops | targets)
        if len(hit):
            k = int(hit[0])
            outcome = "stop" if stops[k] else "target"
            exit_price = float(px[k])
        else:
            outcome, exit_price = "time", float(px[-1]) if len(px) else entry
        risk = abs(entry - setup.stop)
        pnl = (exit_price - entry) * sign
        out.append(
            {
                "day": day.isoformat(),
                "side": setup.side,
                "gap_pct": round(setup.gap_pct, 3),
                "entry": entry,
                "exit": exit_price,
                "outcome": outcome,
                "pnl_points": round(pnl, 2),
                "r": round(pnl / risk, 3),
                "spread": round(float(ask[i] - bid[i]), 2),
            }
        )
    return out


def account_curve(trades: list[Trade], balance: float, cfg: GapFadeConfig) -> dict:
    """Compound at max_loss_pct risk; trades the minimum lot cannot afford are skipped."""
    equity = balance
    value = cfg.symbol_config.value_per_index_point_per_lot_usd
    taken = skipped = 0
    curve = []
    peak, worst = equity, 0.0
    for t in trades:
        lots = lots_for(t.risk_points, equity, cfg)
        if lots <= 0:
            skipped += 1
            continue
        taken += 1
        equity += t.pnl_points * lots * value
        peak = max(peak, equity)
        worst = min(worst, (equity - peak) / peak)
        curve.append({"day": t.day, "equity": round(equity, 2)})
    return {
        "start": balance,
        "end": round(equity, 2),
        "return_pct": round((equity / balance - 1) * 100, 2),
        "taken": taken,
        "skipped_unaffordable": skipped,
        "max_drawdown_pct": round(worst * 100, 2),
        "curve": curve,
    }


def build_evidence(params: dict[str, Any], balance: float = 1000.0) -> dict[str, Any]:
    """Run the backtest for the preset parameters and write the evidence file."""
    cfg = GapFadeConfig.from_params(params)
    trades, days = bar_trades(cfg)
    split = SPLIT.isoformat()
    train = [t for t in trades if t.day < split]
    test = [t for t in trades if t.day >= split]
    months: dict[str, list[Trade]] = defaultdict(list)
    for t in trades:
        months[t.day[:7]].append(t)
    monthly = [
        {"month": k, **{x: metrics(v)[x] for x in ("n", "win_rate", "avg_r", "sum_r")}}
        for k, v in sorted(months.items())
    ]
    ticks = tick_check(cfg, days, params)
    tick_rows = [r for r in ticks if "r" in r]
    full = metrics(trades)
    span_months = max(1.0, (days[-1].day - days[0].day) / 30.44)
    budget_stops = sorted(t.risk_points for t in trades)
    value = cfg.symbol_config.value_per_index_point_per_lot_usd
    needed = [s * value * cfg.min_lot / cfg.max_loss_pct for s in budget_stops]
    summary = {
        "strategy": "gapfade",
        "generated_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "rule": {
            "gap_pct": [cfg.gap_min_pct, cfg.gap_max_pct],
            "rsi_min": cfg.rsi_min,
            "fill": cfg.fill,
            "stop_gap": cfg.stop_gap,
            "exit_time_ny": cfg.exit_time_ny,
        },
        "risk_pct": cfg.max_loss_pct,
        "max_lot": cfg.max_lot,
        "period": [str(days[0].date), str(days[-1].date)],
        "sessions": len(days),
        "trades": full["n"],
        "trades_per_month": round(full["n"] / span_months, 1),
        "win_rate": full["win_rate"],
        "avg_r": full["avg_r"],
        "profit_factor": full["profit_factor"],
        "max_drawdown_r": full["max_drawdown_r"],
        "avg_win_r": full["avg_win_r"],
        "avg_loss_r": full["avg_loss_r"],
        "t_stat": full["t_stat"],
        "train": {"until": split, **metrics(train)},
        "test": {"from": split, **metrics(test)},
        "monthly": monthly,
        "tick_check": {
            "days": len(ticks),
            "n": len(tick_rows),
            "wins": sum(1 for r in tick_rows if r["pnl_points"] > 0),
            "sum_r": round(sum(r["r"] for r in tick_rows), 2),
            "rows": ticks,
        },
        "balance_needed_for_all_trades": round(max(needed), 0) if needed else None,
        "balance_needed_for_median_trade": round(float(np.median(needed)), 0)
        if needed
        else None,
        "accounts": {
            f"{b:.2f}": {
                k: v for k, v in account_curve(trades, b, cfg).items() if k != "curve"
            }
            for b in sorted(
                {round(balance, 2), 5000.0, 10000.0}
                | ({1000.0} if abs(balance - 1000) > 50 else set())
            )
        },
        "curve": account_curve(trades, max(balance, 10000.0), cfg)["curve"],
        "curve_balance": max(balance, 10000.0),
        "costs": "spread 2.5-3.5 pts by hour + 0.5 pt slippage in and on stops; "
        "stop wins ties inside a bar",
    }
    EVIDENCE_PATH.parent.mkdir(parents=True, exist_ok=True)
    EVIDENCE_PATH.write_text(
        json.dumps(
            {"summary": summary, "trades": [t.__dict__ for t in trades]}, indent=1
        ),
        encoding="utf-8",
    )
    return summary
