"""GapFade: at the 09:30 New York open, trade a modest overnight gap back toward
yesterday's 16:00 close, but only when the market has not just sold off.

Why this rule (see tools/edge_study.py and data/research/gapfade_evidence.json):

* Small and medium gaps between the 16:00 cash close and the 09:30 open tend to fill on
  the same day (SPY since 1993: ~60-80% for gaps under 0.5%).
* Fading them fails after a sell-off: when the 5-day RSI of cash closes is low, dealers
  tend to be short gamma and intraday moves keep going (Baltussen et al. 2021;
  Zarattini et al. 2024). On OANDA US30 M5 history, gaps faded with a 5-day RSI below
  30 lost 0.22R per trade, while RSI >= 40 won about 70% of trades.

Rule, all in New York time:

1. GAP: today's 09:30 open versus the previous session's last cash close (15:55 bar).
   Trade only when the gap is between ``gap_min_pct`` and ``gap_max_pct`` of price.
2. REGIME: the RSI(``rsi_period``) of the last cash closes must be at least ``rsi_min``.
3. ENTRY: during the first ``entry_window_minutes`` after 09:30, while at least
   ``min_remaining_fill`` of the gap is still open. Sell a gap up, buy a gap down.
4. EXIT: target = ``fill`` of the gap closed (1.0 = back to yesterday's close); stop =
   ``stop_gap`` gap sizes beyond the open; close at ``exit_time_ny`` (15:30) otherwise.
   No breakeven move. Size so the stop loses at most ``max_loss_pct`` of the balance;
   skip the day if even the minimum lot would lose more.
"""

from __future__ import annotations

import itertools
import json
import math
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from ..models import MAX_TRADE_RISK_PCT, SignalAction
from .base import Strategy, StrategyResult

NEW_YORK = ZoneInfo("America/New_York")
CASH_OPEN = time(9, 30)
CASH_CLOSE = time(16, 0)
EVIDENCE_PATH = Path("data/research/gapfade_evidence.json")


@dataclass
class SymbolConfig:
    mt5_point_to_index_point: float = 0.1
    value_per_index_point_per_lot_usd: float = 1.0


@dataclass
class GapFadeConfig:
    gap_min_pct: float = 0.05
    gap_max_pct: float = 0.6
    fill: float = 1.0
    stop_gap: float = 2.5
    rsi_period: int = 5
    rsi_min: float = 40.0
    entry_window_minutes: int = 5
    min_remaining_fill: float = 0.5
    exit_time_ny: str = "15:30"
    max_loss_pct: float = 0.003
    max_spread_stop_ratio: float = 0.1
    max_lot: float = 0.10
    min_lot: float = 0.01
    lot_step: float = 0.01
    commission_per_lot_usd: float = 0.0
    symbol_config: SymbolConfig = field(default_factory=SymbolConfig)

    @classmethod
    def from_params(cls, params: dict[str, Any]) -> GapFadeConfig:
        cfg = cls()
        for name in cfg.__dataclass_fields__:
            if name == "symbol_config" or params.get(name) is None:
                continue
            current = getattr(cfg, name)
            value = params[name]
            if isinstance(current, int) and not isinstance(current, bool):
                setattr(cfg, name, int(value))
            elif isinstance(current, float):
                setattr(cfg, name, float(value))
            else:
                setattr(cfg, name, value)
        symbol = params.get("symbol_config")
        if isinstance(symbol, dict):
            for name in cfg.symbol_config.__dataclass_fields__:
                if name in symbol:
                    setattr(cfg.symbol_config, name, float(symbol[name]))
        # The account rule: never risk more than MAX_TRADE_RISK_PCT on one position.
        cfg.max_loss_pct = min(MAX_TRADE_RISK_PCT, max(0.0, cfg.max_loss_pct))
        cfg.fill = min(1.0, max(0.1, cfg.fill))
        cfg.stop_gap = max(0.5, cfg.stop_gap)
        cfg.entry_window_minutes = max(1, cfg.entry_window_minutes)
        return cfg

    @property
    def exit_time(self) -> time:
        hour, _, minute = self.exit_time_ny.partition(":")
        return time(int(hour), int(minute or 0))


# region pure rule


@dataclass
class CashSession:
    day: date
    open: float
    close: float
    first_bar: time
    last_bar: time


def rsi(values: list[float], period: int) -> float | None:
    """Plain RSI of the last `period` changes (sum of gains over sum of moves)."""
    if period <= 0 or len(values) < period + 1:
        return None
    window = values[-(period + 1) :]
    gains = losses = 0.0
    for prev, cur in itertools.pairwise(window):
        change = cur - prev
        if change > 0:
            gains += change
        else:
            losses -= change
    if gains + losses == 0:
        return 50.0
    return 100.0 * gains / (gains + losses)


@dataclass
class GapSetup:
    """What the rule sees at today's open; every field is shown on the dashboard."""

    reason: str = "waiting"
    prev_day: str | None = None
    prev_close: float | None = None
    today_open: float | None = None
    gap_points: float | None = None
    gap_pct: float | None = None
    gap_pass: bool | None = None
    rsi: float | None = None
    rsi_pass: bool | None = None
    side: str | None = None
    target: float | None = None
    stop: float | None = None
    stop_distance: float | None = None

    @property
    def ready(self) -> bool:
        return bool(self.gap_pass and self.rsi_pass and self.side)

    def to_dict(self) -> dict[str, Any]:
        out = dict(self.__dict__)
        for key in (
            "prev_close",
            "today_open",
            "gap_points",
            "target",
            "stop",
            "stop_distance",
        ):
            if out[key] is not None:
                out[key] = round(float(out[key]), 2)
        for key in ("gap_pct", "rsi"):
            if out[key] is not None:
                out[key] = round(float(out[key]), 3)
        out["ready"] = self.ready
        return out


def gap_setup(
    prev_close: float | None,
    today_open: float | None,
    rsi_value: float | None,
    cfg: GapFadeConfig,
) -> GapSetup:
    """The whole decision for the day, from three numbers."""
    setup = GapSetup(prev_close=prev_close, today_open=today_open, rsi=rsi_value)
    if prev_close is None or prev_close <= 0:
        setup.reason = "no_prev_close"
        return setup
    if today_open is None:
        setup.reason = "before_open"
        return setup
    gap = today_open - prev_close
    setup.gap_points = gap
    setup.gap_pct = abs(gap) / prev_close * 100
    setup.gap_pass = cfg.gap_min_pct <= setup.gap_pct < cfg.gap_max_pct
    setup.rsi_pass = rsi_value is not None and rsi_value >= cfg.rsi_min
    if gap == 0:
        setup.reason = "no_gap"
        return setup
    setup.side = SignalAction.SELL.value if gap > 0 else SignalAction.BUY.value
    setup.target = today_open - gap * cfg.fill
    setup.stop_distance = abs(gap) * cfg.stop_gap
    setup.stop = today_open + math.copysign(setup.stop_distance, gap)
    if not setup.gap_pass:
        setup.reason = (
            "gap_too_small" if setup.gap_pct < cfg.gap_min_pct else "gap_too_big"
        )
    elif not setup.rsi_pass:
        setup.reason = "regime_sold_off"
    else:
        setup.reason = "ready"
    return setup


REASONS = {
    "waiting": "Waiting for candles",
    "no_prev_close": "No previous cash close in the loaded candles yet",
    "before_open": "Waiting for the 09:30 New York open",
    "no_gap": "Opened exactly at yesterday's close: nothing to fade",
    "gap_too_small": "Gap too small to be worth the spread",
    "gap_too_big": "Gap too big: large gaps tend to keep going",
    "regime_sold_off": "Market recently sold off (low 5-day RSI): fades fail, sit out",
    "ready": "Gap and regime pass: fade the gap during the entry window",
}


def cash_sessions(rates: list[dict[str, Any]]) -> list[CashSession]:
    """Group bars (UTC epoch `time`) into New York cash sessions, oldest first."""
    sessions: list[CashSession] = []
    for bar in rates:
        stamp = _bar_time(bar)
        local = datetime.fromtimestamp(stamp, UTC).astimezone(NEW_YORK)
        if not (CASH_OPEN <= local.time() < CASH_CLOSE):
            continue
        if sessions and sessions[-1].day == local.date():
            sessions[-1].close = float(bar["close"])
            sessions[-1].last_bar = local.time()
        else:
            sessions.append(
                CashSession(
                    local.date(),
                    float(bar["open"]),
                    float(bar["close"]),
                    local.time(),
                    local.time(),
                )
            )
    return sessions


def setup_for_day(
    closed: list[dict[str, Any]],
    live: dict[str, Any] | None,
    today: date,
    cfg: GapFadeConfig,
) -> GapSetup:
    """Build today's setup from closed bars plus the live bar (for the 09:30 open)."""
    bars = closed + ([live] if live else [])
    sessions = cash_sessions(bars)
    prior = [s for s in sessions if s.day < today]
    current = next((s for s in sessions if s.day == today), None)
    today_open = (
        current.open if current is not None and current.first_bar == CASH_OPEN else None
    )
    prev_close = prior[-1].close if prior else None
    rsi_value = rsi([s.close for s in prior], cfg.rsi_period)
    setup = gap_setup(prev_close, today_open, rsi_value, cfg)
    setup.prev_day = prior[-1].day.isoformat() if prior else None
    return setup


def size_plan(
    setup: GapSetup,
    bid: float,
    ask: float,
    balance: float,
    cfg: GapFadeConfig,
    volume_cap: float | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """Lots so the stop loses at most max_loss_pct of the balance."""
    if not setup.ready or setup.stop is None or setup.target is None:
        return None, REASONS.get(setup.reason, setup.reason)
    if bid <= 0 or ask <= 0 or ask < bid:
        return None, "Invalid quote"
    if balance <= 0:
        return None, "Balance unavailable"
    buy = setup.side == SignalAction.BUY.value
    sign = 1.0 if buy else -1.0
    entry = ask if buy else bid
    stop_distance = (entry - setup.stop) * sign
    target_distance = (setup.target - entry) * sign
    full_gap = abs(setup.gap_points or 0.0) * cfg.fill
    if stop_distance <= 0:
        return None, "Price is already beyond the stop"
    if target_distance < cfg.min_remaining_fill * full_gap or target_distance <= 0:
        return None, "Gap has mostly filled already: too late to enter"
    spread = ask - bid
    if (
        cfg.max_spread_stop_ratio > 0
        and spread > cfg.max_spread_stop_ratio * stop_distance
    ):
        return None, "Spread too large relative to the stop"
    value = cfg.symbol_config.value_per_index_point_per_lot_usd
    loss_per_lot = stop_distance * value + max(0.0, cfg.commission_per_lot_usd)
    budget = balance * cfg.max_loss_pct
    cap = cfg.max_lot if volume_cap is None else min(cfg.max_lot, volume_cap)
    step = cfg.lot_step if cfg.lot_step > 0 else 0.01
    lots = math.floor(min(cap, budget / loss_per_lot) / step + 1e-9) * step
    if lots < cfg.min_lot - 1e-12:
        needed = cfg.min_lot * loss_per_lot / max(cfg.max_loss_pct, 1e-9)
        return None, (
            f"Stop of {stop_distance:.0f} pts costs {cfg.min_lot * loss_per_lot:.2f} at the "
            f"minimum lot, above the {budget:.2f} budget (needs balance >= {needed:,.0f})"
        )
    lots = round(lots, 2)
    min_remaining = setup.target - sign * cfg.min_remaining_fill * full_gap
    return {
        "side": setup.side,
        "entry": entry,
        "sl": round(setup.stop, 2),
        "tp": round(setup.target, 2),
        "lots": lots,
        "reason": "Plan ready",
        "entry_mode": "gap_fade",
        # The execution layer refuses a fill beyond this level (gap mostly filled).
        "entry_limit": round(min_remaining, 2),
        "trigger_level": None,
        "target_level": round(setup.target, 2),
        "stop_distance": round(stop_distance, 2),
        "tp_distance": round(target_distance, 2),
        "reward_multiple": round(target_distance / stop_distance, 3),
        "max_reward_multiple": 2.0,
        "breakeven_after_r": 0.0,
        "risk_budget": round(budget, 2),
        "planned_loss": round(lots * loss_per_lot, 2),
        "planned_gain": round(lots * target_distance * value, 2),
        "max_loss_pct": cfg.max_loss_pct,
    }, "Plan ready"


# endregion


def _bar_time(bar: dict[str, Any]) -> int:
    ts = bar.get("time")
    if isinstance(ts, datetime):
        return int(ts.timestamp())
    return int(ts or 0)


def _tick_value(tick: Any, name: str) -> float:
    if isinstance(tick, dict):
        return float(tick.get(name, 0.0) or 0.0)
    return float(getattr(tick, name, 0.0) or 0.0)


_evidence_cache: tuple[float, dict[str, Any] | None] = (0.0, None)


def load_evidence(path: Path = EVIDENCE_PATH) -> dict[str, Any] | None:
    """Backtest summary written by tools/gapfade_backtest.py, re-read when it changes."""
    global _evidence_cache
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    if _evidence_cache[0] != mtime:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            _evidence_cache = (
                mtime,
                data.get("summary") if isinstance(data, dict) else None,
            )
        except (OSError, ValueError):
            _evidence_cache = (mtime, None)
    return _evidence_cache[1]


def evidence_headline() -> dict[str, Any] | None:
    """The few backtest numbers the checklist repeats; /api/evidence has the rest."""
    data = load_evidence()
    if not data:
        return None
    keys = (
        "period",
        "trades",
        "win_rate",
        "avg_r",
        "profit_factor",
        "trades_per_month",
    )
    return {k: data.get(k) for k in keys}


class GapFadeStrategy(Strategy):
    def __init__(self, symbol: str, params: dict[str, Any], logger):
        super().__init__(symbol, params, logger)
        self.state = "WAIT"
        self.signalled_bars: set[int] = set()

    @classmethod
    def required_lookback(cls, params: dict[str, Any]) -> int:
        # Enough M5 bars for rsi_period + 2 cash sessions across a long weekend.
        cfg = GapFadeConfig.from_params(params)
        return max(1500, 288 * (cfg.rsi_period + 5))

    def evaluate(self, rates: list[dict[str, Any]], tick) -> StrategyResult:
        cfg = GapFadeConfig.from_params(self.params)
        now_utc: datetime = self.params.get("now_utc") or datetime.now(UTC)
        now_ny = now_utc.astimezone(NEW_YORK)
        today = now_ny.date()
        balance = float(self.params.get("balance") or 0.0)
        scheduler_open = bool(self.params.get("scheduler_open", False))
        open_positions = int(self.params.get("open_positions", 0) or 0)
        window_start = datetime.combine(today, CASH_OPEN, NEW_YORK)
        window_end = window_start + timedelta(minutes=cfg.entry_window_minutes)
        exit_at = datetime.combine(today, cfg.exit_time, NEW_YORK)

        closed = rates[:-1] if len(rates) > 1 else []
        live = rates[-1] if rates else None
        setup = setup_for_day(closed, live, today, cfg)
        if now_utc < window_start:
            window_state = "before"
        elif now_utc < window_end:
            window_state = "open"
        else:
            window_state = "closed"
        if now_ny.weekday() >= 5:
            window_state = "weekend"

        checklist: dict[str, Any] = {
            "strategy": "gapfade",
            "state": self.state,
            "scheduler_open": scheduler_open,
            "setup": {
                **setup.to_dict(),
                "reason_label": REASONS.get(setup.reason, setup.reason),
                "gap_min_pct": cfg.gap_min_pct,
                "gap_max_pct": cfg.gap_max_pct,
                "rsi_min": cfg.rsi_min,
                "rsi_period": cfg.rsi_period,
                "fill": cfg.fill,
                "stop_gap": cfg.stop_gap,
                "today": today.isoformat(),
                "window_start_utc": window_start.astimezone(UTC).isoformat(),
                "window_end_utc": window_end.astimezone(UTC).isoformat(),
                "exit_utc": exit_at.astimezone(UTC).isoformat(),
                "window_state": window_state,
            },
            # The chart draws these levels: open (TRIG), stop (SL) and target (TP).
            "pattern": {
                "phase": "armed" if setup.side else "none",
                "side": setup.side,
                "trigger_level": setup.today_open,
                "stop_level": setup.stop,
                "target_level": setup.target,
                "invalidation_level": None,
                "reason_label": REASONS.get(setup.reason, setup.reason),
            },
            "risk": {
                "max_loss_pct": cfg.max_loss_pct,
                "risk_budget": round(balance * cfg.max_loss_pct, 2)
                if balance
                else None,
                "breakeven_after_r": 0.0,
            },
            "trade": {},
            "evidence": evidence_headline(),
            "log": [REASONS.get(setup.reason, setup.reason)],
        }

        def hold(reason: str, state: str) -> StrategyResult:
            self.state = state
            checklist["state"] = state
            checklist["log"].append(reason)
            return StrategyResult(
                SignalAction.HOLD, reason, {"plan": None, "checklist": checklist}
            )

        if open_positions > 0:
            checklist["pattern"]["phase"] = "in_trade"
            return hold(
                f"In a trade: exits at stop, target or {cfg.exit_time_ny} New York",
                "POSITION_OPEN",
            )
        if not scheduler_open:
            return hold("Entries paused by the scheduler", "WAIT_SCHEDULER")
        if window_state == "weekend":
            return hold(
                "Weekend: the next setup is Monday 09:30 New York", "WAIT_SESSION"
            )
        if window_state == "before":
            return hold("Waiting for the 09:30 New York open", "WAIT_OPEN")
        if window_state == "closed":
            return hold("Entry window closed for today", "DONE_FOR_TODAY")
        if not setup.ready:
            return hold(REASONS.get(setup.reason, setup.reason), "NO_TRADE_TODAY")
        last_close = self.params.get("last_trade_close_time")
        if last_close is not None and int(last_close) >= int(window_start.timestamp()):
            return hold("Already traded today's gap", "DONE_FOR_TODAY")
        bar = _bar_time(live) if live else 0
        if bar in self.signalled_bars:
            return hold("Signal already sent for this candle", "SIGNAL_SENT")

        bid, ask = _tick_value(tick, "bid"), _tick_value(tick, "ask")
        if bid <= 0 or ask <= 0:
            return hold(
                "No valid quote: never trade on a zero bid or ask", "WAIT_QUOTE"
            )
        volume_cap = self.params.get("fixed_lot")
        plan, note = size_plan(
            setup, bid, ask, balance, cfg, float(volume_cap) if volume_cap else None
        )
        if plan is None:
            return hold(note, "NO_TRADE_TODAY")
        hold_minutes = max(1, int((exit_at - now_utc).total_seconds() // 60))
        plan["max_hold_minutes"] = hold_minutes
        plan["features"] = {
            "side": 1.0 if plan["side"] == "BUY" else -1.0,
            "gap_pct": float(setup.gap_pct or 0.0),
            "rsi": float(setup.rsi or 0.0),
            "stop_points": float(plan["stop_distance"]),
            "target_points": float(plan["tp_distance"]),
            "spread": ask - bid,
        }
        checklist["trade"] = {
            k: plan[k]
            for k in (
                "entry",
                "sl",
                "tp",
                "lots",
                "stop_distance",
                "tp_distance",
                "reward_multiple",
                "planned_loss",
                "planned_gain",
                "risk_budget",
            )
        }
        checklist["trade"]["exit_time_ny"] = cfg.exit_time_ny
        self.signalled_bars = {bar}
        self.state = "SIGNAL"
        checklist["state"] = "SIGNAL"
        checklist["log"].append("Plan ready within the 0.3% loss budget")
        return StrategyResult(
            SignalAction(plan["side"]),
            "Plan ready",
            {"plan": plan, "checklist": checklist},
        )
