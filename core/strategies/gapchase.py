"""GapChase: a run of candles, a small pullback, then jump in when the run resumes.

Read the closed M1 candles the way the reference charts are drawn. No moving average.

1. TREND: a run of at least ``trend_min_candles`` candles of the same colour (dojis inside
   the run are allowed) that covers at least ``trend_atr_multiple`` typical candle ranges
   (the recent ATR), so the size is relative to the current market, never a fixed number.
   Green run means up, red run means down.
2. PULLBACK: one to ``confirm_max_candles`` small candles of the opposite colour right
   after the run. "Small" means they give back at most ``confirm_max_retrace`` of the run.
   Up to ``resume_max_candles`` candles of the trend colour may already have closed after
   the pullback; the setup stays valid while the live price has not passed the trigger.
3. RESUME: the live quote passes the high (uptrend) or low (downtrend) of the last closed
   candle and holds for ``post_confirmation_hold_seconds``. That is the run resuming, so
   the trade goes with it.

Exit: stop beyond the pullback extreme (at most ``max_loss_pct`` of the balance), target
``max_reward_multiple`` times the stop distance, and once price has moved
``breakeven_after_r`` stop distances in our favour the stop moves to the entry price.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from ..models import SignalAction
from .base import Strategy, StrategyResult

NEW_YORK = ZoneInfo("America/New_York")
PHASE_NONE = "none"
PHASE_GAP = "trend"
PHASE_CONFIRMATION = "pullback"
PHASE_ARMED = "armed"


@dataclass
class SymbolConfig:
    mt5_point_to_index_point: float = 0.1
    value_per_index_point_per_lot_usd: float = 1.0


@dataclass
class GapChaseConfig:
    ema_long: int = 14
    atr_period: int = 14
    trend_min_candles: int = 2
    trend_max_candles: int = 20
    trend_atr_multiple: float = 2.0
    context_candles: int = 30
    trend_prominence: float = 0.0
    doji_body_atr: float = 0.05
    confirm_max_candles: int = 2
    confirm_max_retrace: float = 0.6
    resume_max_candles: int = 1
    trigger_buffer_atr: float = 0.0
    post_confirmation_hold_seconds: int = 3
    stop_buffer_atr: float = 0.5
    stop_min_points: float = 3.0
    max_loss_pct: float = 0.003
    max_reward_multiple: float = 2.0
    min_reward_multiple: float = 1.0
    breakeven_after_r: float = 1.0
    max_spread_stop_ratio: float = 0.0
    max_hold_minutes: int = 0
    max_lot: float = 0.10
    min_lot: float = 0.01
    lot_step: float = 0.01
    commission_per_lot_usd: float = 0.0
    symbol_config: SymbolConfig = field(default_factory=SymbolConfig)

    @classmethod
    def from_params(cls, params: dict[str, Any]) -> GapChaseConfig:
        cfg = cls()
        aliases = {
            "ema_period": "ema_long",
            "commission_per_lot": "commission_per_lot_usd",
        }
        for name in cfg.__dataclass_fields__:
            if name == "symbol_config":
                continue
            value = params.get(name)
            if value is None:
                alias = next(
                    (k for k, v in aliases.items() if v == name and k in params), None
                )
                value = params.get(alias) if alias else None
            if value is None:
                continue
            current = getattr(cfg, name)
            if isinstance(current, bool):
                setattr(
                    cfg, name, str(value).strip().lower() in {"1", "true", "yes", "on"}
                )
            elif isinstance(current, int):
                setattr(cfg, name, int(value))
            elif isinstance(current, float):
                setattr(cfg, name, float(value))
            else:
                setattr(cfg, name, value)
        symbol_params = params.get("symbol_config")
        if isinstance(symbol_params, dict):
            for name in cfg.symbol_config.__dataclass_fields__:
                if name in symbol_params:
                    setattr(cfg.symbol_config, name, float(symbol_params[name]))
        cfg.trend_min_candles = max(1, cfg.trend_min_candles)
        cfg.trend_atr_multiple = max(0.0, cfg.trend_atr_multiple)
        cfg.context_candles = max(0, cfg.context_candles)
        cfg.trend_prominence = max(0.0, cfg.trend_prominence)
        cfg.trend_max_candles = max(cfg.trend_min_candles, cfg.trend_max_candles)
        cfg.confirm_max_candles = max(1, cfg.confirm_max_candles)
        cfg.resume_max_candles = max(0, cfg.resume_max_candles)
        cfg.confirm_max_retrace = min(1.0, max(0.0, cfg.confirm_max_retrace))
        cfg.max_loss_pct = min(0.003, max(0.0, cfg.max_loss_pct))
        cfg.max_reward_multiple = min(2.0, max(0.1, cfg.max_reward_multiple))
        cfg.min_reward_multiple = min(
            cfg.max_reward_multiple, max(0.0, cfg.min_reward_multiple)
        )
        cfg.breakeven_after_r = max(0.0, cfg.breakeven_after_r)
        return cfg


@dataclass
class Pattern:
    phase: str = PHASE_NONE
    reason: str = "init"
    atr: float = 0.0
    trend_dir: int = 0
    trend_indices: list[int] = field(default_factory=list)
    trend_start: float = 0.0
    trend_end: float = 0.0
    trend_span: float = 0.0
    trend_required: float = 0.0
    trend_prominence: float = 0.0
    context_range: float = 0.0
    trend_pass: bool = False
    pullback_indices: list[int] = field(default_factory=list)
    pullback_extreme: float | None = None
    pullback_retrace: float = 0.0
    pullback_pass: bool = False
    resume_indices: list[int] = field(default_factory=list)
    side: SignalAction | None = None
    trigger_level: float | None = None
    invalidation_level: float | None = None
    stop_level: float | None = None
    target_level: float | None = None
    last_candle_time: int = 0
    log: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["side"] = self.side.value if self.side else None
        for key in (
            "atr",
            "trend_span",
            "trend_required",
            "trend_prominence",
            "context_range",
            "pullback_retrace",
        ):
            data[key] = round(float(data[key]), 5)
        return data


REASONS = {
    "init": "Waiting for candles",
    "not_enough_candles": "Not enough closed candles yet",
    "no_trend": "No run of same-colour candles yet",
    "trend_too_short": "Run is too short to call it a trend",
    "trend_too_small": "Run is too small compared with recent candles",
    "trend_not_prominent": "Run does not stand out from the candles before it",
    "trend_ready": "Trend run in place, waiting for a small pullback",
    "pullback_too_deep": "Pullback gave back too much of the run",
    "pullback_too_long": "Too many pullback candles, trend stalled",
    "armed": "Small pullback done, waiting for the run to resume",
}


def _dir(open_price: float, close_price: float) -> int:
    if close_price > open_price:
        return 1
    if close_price < open_price:
        return -1
    return 0


def _candle_time(candle: dict[str, Any]) -> int:
    ts = candle.get("time")
    if isinstance(ts, datetime):
        return int(ts.timestamp())
    return int(ts or 0)


def _tick_value(tick: Any, name: str) -> float:
    if isinstance(tick, dict):
        return float(tick.get(name, 0.0) or 0.0)
    return float(getattr(tick, name, 0.0) or 0.0)


def average_true_range(
    highs: list[float], lows: list[float], closes: list[float], period: int
) -> float | None:
    if period <= 0 or len(closes) < period + 1:
        return None
    ranges = []
    for idx in range(len(closes) - period, len(closes)):
        prev_close = closes[idx - 1]
        ranges.append(
            max(
                highs[idx] - lows[idx],
                abs(highs[idx] - prev_close),
                abs(lows[idx] - prev_close),
            )
        )
    atr = sum(ranges) / period
    return atr if atr > 0 else None


def detect(
    opens: list[float],
    highs: list[float],
    lows: list[float],
    closes: list[float],
    times: list[int],
    cfg: GapChaseConfig,
) -> Pattern:
    """Classify the closed candles into trend, pullback and armed phases."""
    pattern = Pattern()
    n = len(closes)
    atr = average_true_range(highs, lows, closes, cfg.atr_period)
    if n < max(cfg.atr_period + 2, cfg.trend_min_candles + 2) or atr is None:
        pattern.reason = "not_enough_candles"
        return pattern
    pattern.atr = atr
    last = n - 1
    pattern.last_candle_time = times[last]
    doji = cfg.doji_body_atr * atr

    def colour(idx: int) -> int:
        return (
            0
            if abs(closes[idx] - opens[idx]) <= doji
            else _dir(opens[idx], closes[idx])
        )

    def reading(direction: int) -> Pattern | None:
        """Resume candles (trend colour), then pullback (other colour), then the run."""
        idx = last
        resume: list[int] = []
        while (
            idx >= 0
            and colour(idx) == direction
            and len(resume) < cfg.resume_max_candles
        ):
            resume.append(idx)
            idx -= 1
        pullback: list[int] = []
        while idx >= 0 and colour(idx) != direction:
            pullback.append(idx)
            idx -= 1
        run: list[int] = []
        while (
            idx >= 0 and colour(idx) != -direction and len(run) < cfg.trend_max_candles
        ):
            run.append(idx)
            idx -= 1
        while run and colour(run[-1]) == 0:
            run.pop()
        if not run:
            return None
        found = Pattern(phase=PHASE_GAP, atr=atr, last_candle_time=times[last])
        found.trend_dir = direction
        found.trend_indices = list(reversed(run))
        found.resume_indices = list(reversed(resume))
        found.pullback_indices = list(reversed(pullback))
        found.trend_start = opens[found.trend_indices[0]]
        found.trend_end = closes[found.trend_indices[-1]]
        found.trend_span = max(0.0, (found.trend_end - found.trend_start) * direction)
        found.trend_required = cfg.trend_atr_multiple * atr
        if len(run) < cfg.trend_min_candles:
            found.reason = "trend_too_short"
            return found
        if found.trend_span < found.trend_required:
            found.reason = "trend_too_small"
            return found
        first = found.trend_indices[0]
        context = range(max(0, first - cfg.context_candles), first)
        if len(context):
            found.context_range = max(highs[j] for j in context) - min(
                lows[j] for j in context
            )
            found.trend_prominence = found.trend_span / max(found.context_range, 1e-9)
        if (
            cfg.trend_prominence > 0
            and len(context)
            and found.trend_prominence < cfg.trend_prominence
        ):
            found.reason = "trend_not_prominent"
            return found
        found.trend_pass = True
        if not pullback:
            found.reason = "trend_ready"
            return found
        found.phase = PHASE_CONFIRMATION
        if direction > 0:
            extreme = min(lows[j] for j in pullback)
            retrace = (found.trend_end - extreme) / max(found.trend_span, 1e-9)
        else:
            extreme = max(highs[j] for j in pullback)
            retrace = (extreme - found.trend_end) / max(found.trend_span, 1e-9)
        found.pullback_extreme = extreme
        found.pullback_retrace = retrace
        if retrace > cfg.confirm_max_retrace:
            found.reason = "pullback_too_deep"
            return found
        if len(pullback) > cfg.confirm_max_candles:
            found.reason = "pullback_too_long"
            return found
        found.pullback_pass = True
        found.phase = PHASE_ARMED
        found.reason = "armed"
        buffer = cfg.trigger_buffer_atr * atr
        stop_buffer = max(cfg.stop_buffer_atr * atr, cfg.stop_min_points)
        if direction > 0:
            found.side = SignalAction.BUY
            found.trigger_level = highs[last] + buffer
            found.stop_level = extreme - stop_buffer
        else:
            found.side = SignalAction.SELL
            found.trigger_level = lows[last] - buffer
            found.stop_level = extreme + stop_buffer
        found.invalidation_level = extreme
        return found

    candidates = [p for p in (reading(1), reading(-1)) if p is not None]
    if not candidates:
        pattern.reason = "no_trend"
        return pattern
    order = {PHASE_ARMED: 3, PHASE_CONFIRMATION: 2, PHASE_GAP: 1}
    candidates.sort(
        key=lambda p: (order.get(p.phase, 0), len(p.trend_indices)), reverse=True
    )
    return candidates[0]


def pattern_features(
    pattern: Pattern,
    entry: float,
    spread: float,
    ema_series: list[float | None],
    now_utc: datetime,
) -> dict[str, float]:
    """Numeric description of an armed pattern for the local model and Jev."""
    atr = max(pattern.atr, 1e-9)
    sign = 1.0 if pattern.side == SignalAction.BUY else -1.0
    stop_distance = abs(entry - float(pattern.stop_level))
    ema_last = next((v for v in reversed(ema_series) if v is not None), None)
    slope = 0.0
    valid = [v for v in ema_series[-6:] if v is not None]
    if len(valid) >= 2:
        slope = (valid[-1] - valid[0]) / atr
    local = now_utc.astimezone(NEW_YORK)
    hour = local.hour + local.minute / 60.0
    return {
        "side": sign,
        "gap_span_atr": pattern.trend_span / atr,
        "gap_candles": float(len(pattern.trend_indices)),
        "gap_speed_atr": pattern.trend_span / atr / max(1, len(pattern.trend_indices)),
        "ema_distance_atr": (entry - ema_last) * sign / atr
        if ema_last is not None
        else 0.0,
        "retrace": pattern.pullback_retrace,
        "confirm_candles": float(len(pattern.pullback_indices)),
        "stop_atr": stop_distance / atr,
        "reward_multiple": 2.0,
        "spread_over_stop": spread / max(stop_distance, 1e-9),
        "atr_points": atr,
        "ema_slope_atr": slope * sign,
        "hour_sin": math.sin(2 * math.pi * hour / 24),
        "hour_cos": math.cos(2 * math.pi * hour / 24),
    }


def build_plan(
    pattern: Pattern,
    bid: float,
    ask: float,
    balance: float,
    cfg: GapChaseConfig,
    volume_cap: float | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """Size an armed pattern: lose at most the budget, aim for the reward cap."""
    if pattern.phase != PHASE_ARMED or pattern.side is None:
        return None, "Pattern not armed"
    if balance is None or balance <= 0:
        return None, "Balance unavailable"
    buy = pattern.side == SignalAction.BUY
    entry = ask if buy else bid
    sign = 1.0 if buy else -1.0
    stop = float(pattern.stop_level)
    stop_distance = (entry - stop) * sign
    if stop_distance <= 0:
        return None, "Stop is on the wrong side of the entry"
    tp_distance = cfg.max_reward_multiple * stop_distance
    if tp_distance < cfg.min_reward_multiple * stop_distance or tp_distance <= 0:
        return None, "Reward below the minimum multiple of the stop"
    spread = max(0.0, ask - bid)
    if (
        cfg.max_spread_stop_ratio > 0
        and spread > cfg.max_spread_stop_ratio * stop_distance + 1e-9
    ):
        return None, "Spread too large relative to the stop distance"
    value = cfg.symbol_config.value_per_index_point_per_lot_usd
    if value <= 0:
        return None, "Invalid point value"
    budget = balance * cfg.max_loss_pct
    loss_per_lot = stop_distance * value + max(0.0, cfg.commission_per_lot_usd)
    cap = cfg.max_lot if volume_cap is None else min(cfg.max_lot, volume_cap)
    lots = min(cap, budget / loss_per_lot)
    step = cfg.lot_step if cfg.lot_step > 0 else 0.01
    lots = math.floor(lots / step + 1e-9) * step
    if lots < cfg.min_lot - 1e-12:
        return None, "Stop too wide for the loss budget at the minimum lot"
    lots = round(lots, 2)
    target = entry + sign * tp_distance
    plan = {
        "side": pattern.side.value,
        "entry": entry,
        "sl": stop,
        "tp": target,
        "lots": lots,
        "reason": "Plan ready",
        "trigger_level": pattern.trigger_level,
        "invalidation_level": pattern.invalidation_level,
        "target_level": target,
        "stop_distance": round(stop_distance, 4),
        "tp_distance": round(tp_distance, 4),
        "reward_multiple": round(tp_distance / stop_distance, 4),
        "max_reward_multiple": cfg.max_reward_multiple,
        "breakeven_after_r": cfg.breakeven_after_r,
        "risk_budget": round(budget, 2),
        "planned_loss": round(lots * loss_per_lot, 2),
        "planned_gain": round(
            lots * tp_distance * value - lots * max(0.0, cfg.commission_per_lot_usd), 2
        ),
        "max_loss_pct": cfg.max_loss_pct,
        "max_hold_minutes": cfg.max_hold_minutes,
        "entry_mode": "trend",
    }
    return plan, "Plan ready"


def trigger_hit(pattern: Pattern, bid: float, ask: float) -> bool:
    if pattern.phase != PHASE_ARMED or pattern.trigger_level is None:
        return False
    if pattern.side == SignalAction.BUY:
        return ask > pattern.trigger_level
    return bid < pattern.trigger_level


def invalidated(pattern: Pattern, bid: float, ask: float) -> bool:
    if pattern.phase != PHASE_ARMED or pattern.invalidation_level is None:
        return False
    if pattern.side == SignalAction.BUY:
        return bid < pattern.invalidation_level
    return ask > pattern.invalidation_level


class GapChaseStrategy(Strategy):
    def __init__(self, symbol: str, params: dict[str, Any], logger):
        super().__init__(symbol, params, logger)
        self.state = "WAIT"
        self.last_signal_candle_time: int | None = None
        self._hold: dict[str, Any] | None = None

    @classmethod
    def required_lookback(cls, params: dict[str, Any]) -> int:
        cfg = GapChaseConfig.from_params(params)
        return (
            cfg.trend_max_candles
            + cfg.confirm_max_candles
            + cfg.resume_max_candles
            + cfg.atr_period
            + 8
        )

    def _hold_result(
        self, reason: str, checklist: dict[str, Any], ema_last: float | None, plan=None
    ) -> StrategyResult:
        checklist["state"] = self.state
        metadata = {
            "ema_60d": ema_last,
            "ema_period": self.get_param("ema_long", 14),
            "ema_timeframe": self.get_param("timeframe", "M1"),
            "plan": plan,
            "checklist": checklist,
        }
        return StrategyResult(SignalAction.HOLD, reason, metadata)

    @staticmethod
    def _ema_series(params: dict[str, Any], count: int) -> list[float | None]:
        series: list[float | None] = []
        for value in params.get("ema60_series") or []:
            try:
                series.append(None if value is None else float(value))
            except (TypeError, ValueError):
                series.append(None)
        if len(series) < count:
            series = [None] * (count - len(series)) + series
        return series[-count:] if count else []

    def evaluate(self, rates: list[dict[str, Any]], tick) -> StrategyResult:
        cfg = GapChaseConfig.from_params(self.params)
        balance = self.params.get("balance")
        scheduler_open = bool(self.params.get("scheduler_open", False))
        open_positions = int(self.params.get("open_positions", 0) or 0)
        now_utc = self.params.get("now_utc") or datetime.now(UTC)
        checklist: dict[str, Any] = {
            "strategy": "gapchase",
            "state": self.state,
            "locked_direction": "NONE",
            "scheduler_open": scheduler_open,
            "entry_mode": "trend",
            "trend": {},
            "pattern": {},
            "model": {},
            "risk": {
                "max_loss_pct": cfg.max_loss_pct,
                "max_reward_multiple": cfg.max_reward_multiple,
                "min_reward_multiple": cfg.min_reward_multiple,
                "breakeven_after_r": cfg.breakeven_after_r,
                "risk_budget": round(float(balance) * cfg.max_loss_pct, 2)
                if balance
                else None,
            },
            "trade": {},
            "log": [],
        }
        closed = rates[:-1] if len(rates) > 1 else []
        ema_series = self._ema_series(self.params, len(closed))
        ema_last = ema_series[-1] if ema_series else None
        if open_positions > 0:
            self.state = "POSITION_OPEN"
            self._hold = None
            checklist["pattern"] = {
                "phase": "in_trade",
                "reason_label": "In a trade: stop at -x, breakeven after +x, target 2x",
                "position_side": str(self.params.get("position_side") or ""),
            }
            checklist["log"].append("Position open, waiting for the exit")
            return self._hold_result("Position open", checklist, ema_last)
        if not scheduler_open:
            self.state = "WAIT_SCHEDULER"
            self._hold = None
            checklist["log"].append("Entries paused by the scheduler")
            return self._hold_result("Scheduler closed", checklist, None)
        if not closed:
            checklist["log"].append("No closed candles available")
            return self._hold_result("No closed candles", checklist, None)
        live_time = _candle_time(rates[-1])
        last_close_time = self.params.get("last_trade_close_time")
        try:
            last_close_time = (
                int(last_close_time) if last_close_time is not None else None
            )
        except (TypeError, ValueError):
            last_close_time = None
        if last_close_time is not None and live_time <= last_close_time:
            self._hold = None
            checklist["log"].append("Waiting for the next candle after the last close")
            return self._hold_result(
                "Waiting for next candle after close", checklist, None
            )

        opens = [float(c.get("open", 0.0)) for c in closed]
        highs = [float(c.get("high", 0.0)) for c in closed]
        lows = [float(c.get("low", 0.0)) for c in closed]
        closes = [float(c.get("close", 0.0)) for c in closed]
        times = [_candle_time(c) for c in closed]
        pattern = detect(opens, highs, lows, closes, times, cfg)
        checklist["trend"] = {
            "close": closes[-1],
            "ema60": ema_last,
            "ema_gate_indices": list(pattern.trend_indices),
            "long_all_above": pattern.trend_dir > 0 and pattern.trend_pass,
            "short_all_below": pattern.trend_dir < 0 and pattern.trend_pass,
        }
        checklist["pattern"] = {
            **pattern.to_dict(),
            "reason_label": REASONS.get(pattern.reason, pattern.reason),
            "trend_min_candles": cfg.trend_min_candles,
            "trend_atr_multiple": cfg.trend_atr_multiple,
            "trend_prominence_required": cfg.trend_prominence,
            "context_candles": cfg.context_candles,
            "confirm_max_candles": cfg.confirm_max_candles,
            "confirm_max_retrace": cfg.confirm_max_retrace,
            "post_confirmation_hold_seconds": cfg.post_confirmation_hold_seconds,
            "live_candle_time": live_time,
        }
        checklist["log"].append(REASONS.get(pattern.reason, pattern.reason))
        if pattern.phase != PHASE_ARMED:
            self.state = "WAIT_PATTERN"
            self._hold = None
            return self._hold_result("Pattern not met", checklist, ema_last)

        bid, ask = _tick_value(tick, "bid"), _tick_value(tick, "ask")
        spread = max(0.0, ask - bid)
        if bid <= 0 or ask <= 0 or ask < bid:
            checklist["log"].append("Invalid tick price")
            return self._hold_result("Invalid tick", checklist, ema_last)
        if live_time <= pattern.last_candle_time:
            self.state = "WAIT_TRIGGER"
            checklist["log"].append("Waiting for the live candle after the pullback")
            return self._hold_result(
                "Waiting post-confirmation candle", checklist, ema_last
            )
        if self.last_signal_candle_time == pattern.last_candle_time:
            checklist["log"].append("Signal already used for this candle")
            return self._hold_result("Already signaled", checklist, ema_last)

        live_price = ask if pattern.side == SignalAction.BUY else bid
        hit = trigger_hit(pattern, bid, ask)
        checklist["pattern"]["trigger_live_price"] = live_price
        checklist["pattern"]["trigger_hit"] = hit
        checklist["pattern"]["trigger_rule"] = (
            f"live ask > {pattern.trigger_level:.2f}"
            if pattern.side == SignalAction.BUY
            else f"live bid < {pattern.trigger_level:.2f}"
        )
        if invalidated(pattern, bid, ask):
            self.state = "WAIT_PATTERN"
            self._hold = None
            checklist["log"].append(
                "Live price broke the pullback extreme before the trigger"
            )
            return self._hold_result("Pattern invalidated", checklist, ema_last)
        key = (pattern.last_candle_time, pattern.side.value, live_time)
        if self._hold is None or self._hold.get("key") != key:
            self._hold = {"key": key, "started": None}
        if not hit:
            self._hold["started"] = None
            self.state = "WAIT_TRIGGER"
            checklist["pattern"]["hold_elapsed_seconds"] = 0.0
            checklist["log"].append(
                "Waiting for the live price to pass the trigger level"
            )
            return self._hold_result("Waiting for trigger", checklist, ema_last)
        started = self._hold.get("started")
        if started is None:
            started = now_utc
            self._hold["started"] = started
        elapsed = (now_utc - started).total_seconds()
        checklist["pattern"]["hold_started_at_utc"] = started.isoformat()
        checklist["pattern"]["hold_elapsed_seconds"] = round(elapsed, 3)
        if elapsed < cfg.post_confirmation_hold_seconds:
            self.state = "HOLDING"
            checklist["log"].append(
                f"Trigger held for {elapsed:.1f}/{cfg.post_confirmation_hold_seconds}s"
            )
            return self._hold_result("Waiting hold seconds", checklist, ema_last)

        volume_cap = self.params.get("fixed_lot")
        plan, note = build_plan(
            pattern,
            bid,
            ask,
            float(balance) if balance else 0.0,
            cfg,
            float(volume_cap) if volume_cap else None,
        )
        if plan is None:
            self.state = "WAIT_PATTERN"
            checklist["log"].append(note)
            return self._hold_result(note, checklist, ema_last)
        plan["features"] = pattern_features(
            pattern, plan["entry"], spread, ema_series, now_utc
        )
        plan["pattern"] = {
            "last_candle_time": pattern.last_candle_time,
            "trend_candles": len(pattern.trend_indices),
            "pullback_candles": len(pattern.pullback_indices),
            "trend_span": round(pattern.trend_span, 4),
            "retrace": round(pattern.pullback_retrace, 4),
            "atr": round(pattern.atr, 4),
        }
        checklist["trade"] = {
            "entry": plan["entry"],
            "sl": plan["sl"],
            "tp": plan["tp"],
            "lots": plan["lots"],
            "stop_distance": plan["stop_distance"],
            "tp_distance": plan["tp_distance"],
            "reward_multiple": plan["reward_multiple"],
            "planned_loss": plan["planned_loss"],
            "planned_gain": plan["planned_gain"],
            "risk_budget": plan["risk_budget"],
            "target_level": plan["target_level"],
        }
        checklist["log"].append(
            "Trade plan ready within the loss budget and reward cap"
        )
        self.state = "SIGNAL"
        self._hold = None
        self.last_signal_candle_time = pattern.last_candle_time
        checklist["state"] = self.state
        metadata = {
            "ema_60d": ema_last,
            "ema_period": cfg.ema_long,
            "ema_timeframe": self.get_param("timeframe", "M1"),
            "plan": plan,
            "checklist": checklist,
        }
        return StrategyResult(pattern.side, "Plan ready", metadata)
