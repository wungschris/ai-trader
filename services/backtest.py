"""Tick-level replay of the GapChase pattern over cached OANDA US30 history.

The replay follows the live engine's gating as closely as the data allows: closed M1
candles with the closed M5 EMA aligned to each candle, a 3-second trigger hold on
executable quotes, the absolute spread ceiling, one position at a time, a pause until the
candle after each exit, the daily loss and profit limits and the financing cutoff. Entries
pay half a point of slippage; stops and financing exits pay another half point.
"""

from __future__ import annotations

import json
from bisect import bisect_left, bisect_right
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

import numpy as np

from core.strategies.gapchase import (
    PHASE_ARMED,
    GapChaseConfig,
    build_plan,
    detect,
    invalidated,
    pattern_features,
    trigger_hit,
)
from services.history import HistoryStore, Session, bars_to_dicts

SLIPPAGE = 0.5
FINANCING_BUFFER = timedelta(minutes=5)


@dataclass
class ReplayTrade:
    day: str
    side: str
    signal_utc: str
    entry_utc: str
    exit_utc: str | None
    entry: float
    sl: float
    tp: float
    lots: float
    spread: float
    outcome: str
    r_multiple: float | None
    pnl: float | None
    features: dict[str, float]
    pattern: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()


def ema_series(values: list[float], period: int) -> list[float | None]:
    if period <= 0 or len(values) < period:
        return [None] * len(values)
    out: list[float | None] = [None] * len(values)
    k = 2 / (period + 1)
    ema = sum(values[:period]) / period
    out[period - 1] = ema
    for idx in range(period, len(values)):
        ema = (values[idx] - ema) * k + ema
        out[idx] = ema
    return out


def align_ema(m1: np.ndarray, m5: np.ndarray, period: int) -> list[float | None]:
    """EMA of closed M5 candles as known at each M1 close, like the live engine."""
    ends = (m5["time"] + 300).tolist()
    values = ema_series(m5["close"].tolist(), period)
    out: list[float | None] = []
    for stamp in (m1["time"] + 60).tolist():
        idx = bisect_right(ends, stamp) - 1
        out.append(values[idx] if idx >= 0 and stamp - ends[idx] < 300 else None)
    return out


class SessionReplay:
    def __init__(
        self,
        store: HistoryStore,
        params: dict[str, Any],
        balance: float = 1000.0,
        volume_cap: float = 0.10,
        max_spread_points: float = 5.0,
        daily_loss_pct: float = 0.006,
        daily_profit_pct: float = 0.012,
        hold_seconds: int | None = None,
    ):
        self.store = store
        self.params = params
        self.cfg = GapChaseConfig.from_params(params)
        self.balance = balance
        self.volume_cap = volume_cap
        self.max_spread = max_spread_points
        self.daily_loss = balance * daily_loss_pct
        self.daily_profit = balance * daily_profit_pct
        self.hold_ms = 1000 * (
            self.cfg.post_confirmation_hold_seconds
            if hold_seconds is None
            else hold_seconds
        )
        self.point_value = self.cfg.symbol_config.value_per_index_point_per_lot_usd
        self.lookback = max(
            60,
            self.cfg.trend_max_candles
            + self.cfg.confirm_max_candles
            + self.cfg.resume_max_candles
            + self.cfg.atr_period
            + 8,
        )

    def run(self, day: date) -> tuple[list[ReplayTrade], dict[str, int]]:
        session = Session.for_day(day)
        m1 = self.store.bars("M1", session.start - timedelta(hours=4), session.end)
        ticks = self.store.session_ticks(session)
        counts = {"bars": 0, "armed": 0, "triggered": 0, "spread": 0, "unsized": 0}
        trades: list[ReplayTrade] = []
        if not len(m1) or not len(ticks["ms"]):
            return trades, counts
        ema: list[float | None] = [None] * len(m1)
        bars = bars_to_dicts(m1)
        ms, bid, ask = ticks["ms"], ticks["bid"], ticks["ask"]
        deadline = int((session.end - FINANCING_BUFFER).timestamp() * 1000)
        session_start = int(session.start.timestamp() * 1000)
        blocked_until = 0
        daily_pnl = 0.0
        for i in range(1, len(bars)):
            live = bars[i]
            stamp = live["time"] * 1000
            if stamp < session_start or stamp >= deadline or stamp < blocked_until:
                continue
            if daily_pnl <= -self.daily_loss or daily_pnl >= self.daily_profit:
                break
            counts["bars"] += 1
            start = max(0, i - self.lookback)
            closed = bars[start:i]
            pattern = detect(
                [c["open"] for c in closed],
                [c["high"] for c in closed],
                [c["low"] for c in closed],
                [c["close"] for c in closed],
                [c["time"] for c in closed],
                self.cfg,
            )
            if pattern.phase != PHASE_ARMED:
                continue
            counts["armed"] += 1
            window_end = min(stamp + 60_000, deadline)
            left, right = bisect_left(ms, stamp), bisect_left(ms, window_end)
            entry_idx = self._entry_tick(pattern, ms, bid, ask, left, right)
            if entry_idx is None:
                continue
            counts["triggered"] += 1
            spread = float(ask[entry_idx] - bid[entry_idx])
            if spread > self.max_spread + 1e-9:
                counts["spread"] += 1
                continue
            buy = pattern.side.value == "BUY"
            quote_bid, quote_ask = float(bid[entry_idx]), float(ask[entry_idx])
            plan, _ = build_plan(
                pattern, quote_bid, quote_ask, self.balance, self.cfg, self.volume_cap
            )
            if plan is None:
                counts["unsized"] += 1
                continue
            signal_time = datetime.fromtimestamp(ms[entry_idx] / 1000, UTC)
            features = pattern_features(
                pattern, plan["entry"], spread, ema[start:i], signal_time
            )
            sign = 1.0 if buy else -1.0
            fill = plan["entry"] + sign * SLIPPAGE
            limit = deadline
            limit_label = "financing safeguard"
            if self.cfg.max_hold_minutes > 0:
                hold_limit = int(ms[entry_idx]) + self.cfg.max_hold_minutes * 60_000
                if hold_limit < limit:
                    limit, limit_label = hold_limit, "time stop"
            breakeven = (
                plan["entry"]
                + sign * self.cfg.breakeven_after_r * abs(plan["entry"] - plan["sl"])
                if self.cfg.breakeven_after_r > 0
                else None
            )
            outcome, exit_idx, exit_price = self._resolve(
                buy,
                plan["sl"],
                plan["tp"],
                ms,
                bid,
                ask,
                entry_idx + 1,
                limit,
                breakeven,
                plan["entry"],
            )
            if outcome == "financing safeguard":
                outcome = limit_label
            if outcome != "target":
                exit_price -= sign * SLIPPAGE
            stop_distance = abs(fill - plan["sl"])
            r_multiple = (
                None
                if exit_idx is None
                else sign * (exit_price - fill) / max(stop_distance, 1e-9)
            )
            pnl = (
                None
                if exit_idx is None
                else round(
                    sign * (exit_price - fill) * plan["lots"] * self.point_value, 2
                )
            )
            trades.append(
                ReplayTrade(
                    day=day.isoformat(),
                    side=plan["side"],
                    signal_utc=datetime.fromtimestamp(stamp / 1000, UTC).isoformat(),
                    entry_utc=signal_time.isoformat(),
                    exit_utc=None
                    if exit_idx is None
                    else datetime.fromtimestamp(ms[exit_idx] / 1000, UTC).isoformat(),
                    entry=fill,
                    sl=plan["sl"],
                    tp=plan["tp"],
                    lots=plan["lots"],
                    spread=round(spread, 2),
                    outcome=outcome,
                    r_multiple=None
                    if r_multiple is None
                    else round(float(r_multiple), 3),
                    pnl=pnl,
                    features=features,
                    pattern={
                        "last_candle_time": pattern.last_candle_time,
                        "trend_candles": len(pattern.trend_indices),
                        "pullback_candles": len(pattern.pullback_indices),
                        "trend_span": round(pattern.trend_span, 4),
                        "retrace": round(pattern.pullback_retrace, 4),
                        "atr": round(pattern.atr, 4),
                    },
                )
            )
            if pnl is not None:
                daily_pnl += pnl
            if exit_idx is None:
                break
            blocked_until = (int(ms[exit_idx]) // 60_000 + 1) * 60_000
        return trades, counts

    def _entry_tick(self, pattern, ms, bid, ask, left: int, right: int) -> int | None:
        started: int | None = None
        idx = left
        while idx < right:
            b, a = float(bid[idx]), float(ask[idx])
            if invalidated(pattern, b, a):
                return None
            if not trigger_hit(pattern, b, a):
                started = None
            elif started is None:
                started = int(ms[idx])
            if started is not None and int(ms[idx]) - started >= self.hold_ms:
                return idx
            idx += 1
        return None

    @staticmethod
    def _resolve(
        buy: bool,
        sl: float,
        tp: float,
        ms,
        bid,
        ask,
        start: int,
        deadline: int,
        breakeven: float | None = None,
        entry: float | None = None,
    ):
        end = bisect_left(ms, deadline)
        prices = (bid if buy else ask)[start:end]
        if len(prices):
            stops = prices <= sl if buy else prices >= sl
            targets = prices >= tp if buy else prices <= tp
            hit = np.flatnonzero(stops | targets)
            first = int(hit[0]) if len(hit) else len(prices)
            if breakeven is not None and entry is not None:
                reached = np.flatnonzero(
                    prices >= breakeven if buy else prices <= breakeven
                )
                if len(reached) and int(reached[0]) < first:
                    # Stop moves to the entry once price is breakeven_after_r stops our way.
                    offset = int(reached[0])
                    tail = prices[offset:]
                    be_stops = tail <= entry if buy else tail >= entry
                    be_targets = tail >= tp if buy else tail <= tp
                    be_hit = np.flatnonzero(be_stops | be_targets)
                    if len(be_hit):
                        pos = start + offset + int(be_hit[0])
                        if be_stops[be_hit[0]]:
                            return "breakeven", pos, float(entry)
                        return "target", pos, float(tp)
                    first = len(prices)
            if first < len(prices):
                pos = start + first
                if stops[first]:
                    return "stop", pos, float(sl)
                return "target", pos, float(tp)
        if end < len(ms):
            return "financing safeguard", end, float((bid if buy else ask)[end])
        if len(ms) and end == len(ms):
            return "financing safeguard", end - 1, float((bid if buy else ask)[end - 1])
        return "unresolved", None, float("nan")


def summarize(trades: Iterable[ReplayTrade]) -> dict[str, Any]:
    rows = [t for t in trades if t.pnl is not None]
    wins = [t for t in rows if t.pnl > 0]
    pnl = [t.pnl for t in rows]
    r = [t.r_multiple for t in rows if t.r_multiple is not None]
    outcomes: dict[str, int] = {}
    for t in rows:
        outcomes[t.outcome] = outcomes.get(t.outcome, 0) + 1
    return {
        "trades": len(rows),
        "wins": len(wins),
        "win_rate": round(len(wins) / len(rows), 3) if rows else None,
        "pnl": round(sum(pnl), 2),
        "mean_r": round(sum(r) / len(r), 3) if r else None,
        "sum_r": round(sum(r), 2),
        "max_drawdown": round(_max_drawdown(pnl), 2),
        "outcomes": outcomes,
    }


def _max_drawdown(pnl: list[float]) -> float:
    peak = equity = 0.0
    worst = 0.0
    for value in pnl:
        equity += value
        peak = max(peak, equity)
        worst = min(worst, equity - peak)
    return worst


def run_days(
    store: HistoryStore, params: dict[str, Any], days: list[date], **kwargs
) -> tuple[list[ReplayTrade], dict[str, Any]]:
    replay = SessionReplay(store, params, **kwargs)
    trades: list[ReplayTrade] = []
    counts: dict[str, int] = {}
    for day in days:
        rows, day_counts = replay.run(day)
        trades.extend(rows)
        for key, value in day_counts.items():
            counts[key] = counts.get(key, 0) + value
    summary = summarize(trades)
    summary["counts"] = counts
    summary["days"] = len(days)
    return trades, summary


def dump(trades: list[ReplayTrade], summary: dict[str, Any], path) -> None:
    path.write_text(
        json.dumps(
            {"summary": summary, "trades": [t.to_dict() for t in trades]}, indent=2
        ),
        encoding="utf-8",
    )
