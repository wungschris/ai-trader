"""GapChase: gap away from the EMA, a weak counter-move, then the start of the move back.

The pattern has three phases on closed M1 candles, measured against the closed M5 EMA:

1. GAP: a run of same-direction candles that all close on one side of the EMA and span
   at least ``max(gap_min_points, gap_atr_multiple * ATR)``. Thresholds adapt to the
   current M1 average true range instead of a fixed point count.
2. CONFIRMATION: one to ``confirm_max_candles`` candles against the gap that retrace only
   part of it (``confirm_min_retrace`` .. ``confirm_max_retrace``) and never close on the
   far side of the EMA. The counter-move is real but "not strong enough to break the gap".
3. TRIGGER: the live quote moves beyond the confirmation extreme. In ``reversal`` mode the
   trade goes back toward the gap and the EMA (the gap fill drawn in the reference chart).
   In ``continuation`` mode it follows the gap, like the earlier DEE2 rule.

Risk rules are enforced in the plan: the stop budget is ``max_loss_pct`` of the balance
and the target never exceeds ``max_reward_multiple`` times the stop distance.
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
PHASE_GAP = "gap"
PHASE_CONFIRMATION = "confirmation"
PHASE_ARMED = "armed"


@dataclass
class SymbolConfig:
    mt5_point_to_index_point: float = 0.1
    value_per_index_point_per_lot_usd: float = 1.0


@dataclass
class GapChaseConfig:
    ema_long: int = 14
    atr_period: int = 14
    gap_min_candles: int = 2
    gap_max_candles: int = 12
    gap_min_points: float = 8.0
    gap_atr_multiple: float = 1.5
    doji_body_atr: float = 0.05
    confirm_max_candles: int = 3
    confirm_min_retrace: float = 0.05
    confirm_max_retrace: float = 0.6
    entry_mode: str = "reversal"
    trigger_buffer_atr: float = 0.0
    post_confirmation_hold_seconds: int = 3
    stop_buffer_atr: float = 0.25
    stop_min_points: float = 3.0
    max_loss_pct: float = 0.003
    max_reward_multiple: float = 2.0
    min_reward_multiple: float = 1.0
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
        if cfg.entry_mode not in {"reversal", "continuation"}:
            cfg.entry_mode = "reversal"
        cfg.confirm_max_retrace = min(1.0, max(0.0, cfg.confirm_max_retrace))
        cfg.confirm_min_retrace = min(
            cfg.confirm_max_retrace, max(0.0, cfg.confirm_min_retrace)
        )
        cfg.max_loss_pct = min(0.003, max(0.0, cfg.max_loss_pct))
        cfg.max_reward_multiple = min(2.0, max(0.1, cfg.max_reward_multiple))
        cfg.min_reward_multiple = min(
            cfg.max_reward_multiple, max(0.0, cfg.min_reward_multiple)
        )
        return cfg


@dataclass
class Pattern:
    phase: str = PHASE_NONE
    reason: str = "init"
    atr: float = 0.0
    gap_dir: int = 0
    gap_indices: list[int] = field(default_factory=list)
    gap_origin: float = 0.0
    gap_end: float = 0.0
    gap_span: float = 0.0
    gap_required: float = 0.0
    gap_pass: bool = False
    gap_candles_pass: bool = False
    ema_at_end: float | None = None
    ema_at_last: float | None = None
    ema_distance: float = 0.0
    confirm_indices: list[int] = field(default_factory=list)
    confirm_extreme: float | None = None
    confirm_retrace: float = 0.0
    confirm_pass: bool = False
    pattern_extreme: float | None = None
    side: SignalAction | None = None
    trigger_level: float | None = None
    invalidation_level: float | None = None
    stop_level: float | None = None
    target_level: float | None = None
    last_candle_time: int = 0
    gap_start_time: int = 0
    log: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["side"] = self.side.value if self.side else None
        for key in (
            "atr",
            "gap_span",
            "gap_required",
            "ema_distance",
            "confirm_retrace",
        ):
            data[key] = round(float(data[key]), 5)
        return data


REASONS = {
    "init": "Waiting for candles",
    "not_enough_candles": "Not enough closed candles for ATR and pattern",
    "ema_missing": "EMA missing for pattern candles",
    "flat_last": "Latest closed candle is flat",
    "gap_building": "Tracking gap build-up",
    "gap_too_small": "Gap span below the adaptive threshold",
    "gap_too_few": "Need more candles in the gap run",
    "gap_ready": "Gap formed, waiting for a counter candle",
    "confirm_crossed_ema": "Counter-move closed across the EMA, gap already filled",
    "confirm_too_deep": "Counter-move retraced too much of the gap",
    "confirm_too_shallow": "Counter-move too shallow to count as a confirmation",
    "confirm_too_long": "Too many candles since the gap ended",
    "armed": "Pattern armed, waiting for the trigger",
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
    ema: list[float | None],
    times: list[int],
    cfg: GapChaseConfig,
) -> Pattern:
    """Classify the closed-candle history into the three GapChase phases."""
    pattern = Pattern()
    n = len(closes)
    atr = average_true_range(highs, lows, closes, cfg.atr_period)
    if n < cfg.atr_period + cfg.gap_min_candles + 1 or atr is None:
        pattern.reason = "not_enough_candles"
        return pattern
    pattern.atr = atr
    last = n - 1
    pattern.last_candle_time = times[last]
    pattern.ema_at_last = ema[last] if last < len(ema) else None
    doji = cfg.doji_body_atr * atr
    required = max(cfg.gap_min_points, cfg.gap_atr_multiple * atr)
    pattern.gap_required = required

    def side_ok(idx: int, direction: int) -> bool | None:
        value = ema[idx] if idx < len(ema) else None
        if value is None:
            return None
        return closes[idx] > value if direction > 0 else closes[idx] < value

    def run_ending_at(end: int) -> tuple[int, list[int], bool]:
        """Gap run in the direction of candle `end`, allowing dojis inside the run."""
        direction = _dir(opens[end], closes[end])
        if direction == 0 or abs(closes[end] - opens[end]) <= doji:
            return 0, [], False
        indices: list[int] = []
        idx = end
        missing = False
        while idx >= 0 and len(indices) < cfg.gap_max_candles:
            body = abs(closes[idx] - opens[idx])
            candle_dir = _dir(opens[idx], closes[idx])
            if candle_dir == -direction and body > doji:
                break
            ok = side_ok(idx, direction)
            if ok is None:
                missing = True
                break
            if not ok:
                break
            indices.append(idx)
            idx -= 1
        while indices and abs(closes[indices[-1]] - opens[indices[-1]]) <= doji:
            indices.pop()
        indices.reverse()
        return direction, indices, missing

    def fill_gap(direction: int, indices: list[int]) -> None:
        pattern.gap_dir = direction
        pattern.gap_indices = indices
        pattern.gap_start_time = times[indices[0]]
        pattern.gap_origin = opens[indices[0]]
        pattern.gap_end = closes[indices[-1]]
        pattern.gap_span = max(0.0, (pattern.gap_end - pattern.gap_origin) * direction)
        pattern.ema_at_end = ema[indices[-1]]
        pattern.ema_distance = abs(pattern.gap_end - float(pattern.ema_at_end))
        pattern.gap_candles_pass = len(indices) >= cfg.gap_min_candles
        pattern.gap_pass = pattern.gap_candles_pass and pattern.gap_span >= required

    # Confirmation readings: the run ends `k` candles ago and the last `k` candles oppose it.
    best_reason = None
    for k in range(1, cfg.confirm_max_candles + 1):
        end = last - k
        if end < 0:
            break
        direction, indices, missing = run_ending_at(end)
        if not indices:
            continue
        confirm = list(range(end + 1, last + 1))
        gap_end = closes[indices[-1]]
        # A later candle closing beyond the run end extends the gap instead of confirming it.
        if any((closes[j] - gap_end) * direction > 1e-9 for j in confirm):
            continue
        fill_gap(direction, indices)
        pattern.confirm_indices = confirm
        if not pattern.gap_candles_pass:
            best_reason = best_reason or "gap_too_few"
            continue
        if not pattern.gap_pass:
            best_reason = best_reason or "gap_too_small"
            continue
        pattern.phase = PHASE_CONFIRMATION
        if direction > 0:
            extreme = min(lows[j] for j in confirm)
            retrace = (pattern.gap_end - extreme) / max(pattern.gap_span, 1e-9)
            pattern.pattern_extreme = max(highs[j] for j in [indices[-1], *confirm])
        else:
            extreme = max(highs[j] for j in confirm)
            retrace = (extreme - pattern.gap_end) / max(pattern.gap_span, 1e-9)
            pattern.pattern_extreme = min(lows[j] for j in [indices[-1], *confirm])
        pattern.confirm_extreme = extreme
        pattern.confirm_retrace = retrace
        crossed = [j for j in confirm if side_ok(j, direction) is False]
        if crossed:
            pattern.reason = "confirm_crossed_ema"
            return pattern
        if retrace > cfg.confirm_max_retrace:
            pattern.reason = "confirm_too_deep"
            return pattern
        if retrace < cfg.confirm_min_retrace:
            pattern.reason = "confirm_too_shallow"
            return pattern
        pattern.confirm_pass = True
        pattern.phase = PHASE_ARMED
        pattern.reason = "armed"
        buffer = cfg.trigger_buffer_atr * atr
        stop_buffer = max(cfg.stop_buffer_atr * atr, cfg.stop_min_points)
        ema_last = (
            float(pattern.ema_at_last)
            if pattern.ema_at_last is not None
            else float(pattern.ema_at_end)
        )
        if cfg.entry_mode == "reversal":
            pattern.side = SignalAction.BUY if direction < 0 else SignalAction.SELL
            if direction < 0:
                pattern.trigger_level = extreme + buffer
                pattern.invalidation_level = pattern.pattern_extreme
                pattern.stop_level = pattern.pattern_extreme - stop_buffer
                pattern.target_level = min(pattern.gap_origin, ema_last)
            else:
                pattern.trigger_level = extreme - buffer
                pattern.invalidation_level = pattern.pattern_extreme
                pattern.stop_level = pattern.pattern_extreme + stop_buffer
                pattern.target_level = max(pattern.gap_origin, ema_last)
        else:
            pattern.side = SignalAction.SELL if direction < 0 else SignalAction.BUY
            if direction < 0:
                pattern.trigger_level = pattern.pattern_extreme - buffer
                pattern.invalidation_level = extreme
                pattern.stop_level = extreme + stop_buffer
                pattern.target_level = pattern.pattern_extreme - pattern.gap_span
            else:
                pattern.trigger_level = pattern.pattern_extreme + buffer
                pattern.invalidation_level = extreme
                pattern.stop_level = extreme - stop_buffer
                pattern.target_level = pattern.pattern_extreme + pattern.gap_span
        return pattern

    # No confirmation reading: describe the run ending on the latest candle (phase 1).
    pattern.confirm_indices = []
    pattern.gap_indices = []
    pattern.gap_dir = 0
    direction, indices, missing = run_ending_at(last)
    if missing:
        pattern.reason = "ema_missing"
        return pattern
    if not indices:
        if (
            _dir(opens[last], closes[last]) == 0
            or abs(closes[last] - opens[last]) <= doji
        ):
            pattern.reason = "flat_last"
        else:
            pattern.reason = best_reason or "gap_building"
        return pattern
    fill_gap(direction, indices)
    pattern.phase = PHASE_GAP
    if pattern.gap_pass:
        pattern.reason = "gap_ready"
    elif not pattern.gap_candles_pass:
        pattern.reason = "gap_too_few"
    else:
        pattern.reason = "gap_too_small"
    return pattern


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
    target_distance = abs(float(pattern.target_level) - entry)
    slope = 0.0
    valid = [v for v in ema_series[-6:] if v is not None]
    if len(valid) >= 2:
        slope = (valid[-1] - valid[0]) / atr
    local = now_utc.astimezone(NEW_YORK)
    hour = local.hour + local.minute / 60.0
    return {
        "side": sign,
        "gap_span_atr": pattern.gap_span / atr,
        "gap_candles": float(len(pattern.gap_indices)),
        "gap_speed_atr": pattern.gap_span / atr / max(1, len(pattern.gap_indices)),
        "ema_distance_atr": pattern.ema_distance / atr,
        "retrace": pattern.confirm_retrace,
        "confirm_candles": float(len(pattern.confirm_indices)),
        "stop_atr": stop_distance / atr,
        "reward_multiple": target_distance / max(stop_distance, 1e-9),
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
    """Size an armed pattern under the loss budget and the reward cap."""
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
    raw_target = (float(pattern.target_level) - entry) * sign
    tp_distance = min(raw_target, cfg.max_reward_multiple * stop_distance)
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
    plan = {
        "side": pattern.side.value,
        "entry": entry,
        "sl": stop,
        "tp": entry + sign * tp_distance,
        "lots": lots,
        "reason": "Plan ready",
        "trigger_level": pattern.trigger_level,
        "invalidation_level": pattern.invalidation_level,
        "target_level": pattern.target_level,
        "stop_distance": round(stop_distance, 4),
        "tp_distance": round(tp_distance, 4),
        "reward_multiple": round(tp_distance / stop_distance, 4),
        "max_reward_multiple": cfg.max_reward_multiple,
        "risk_budget": round(budget, 2),
        "planned_loss": round(lots * loss_per_lot, 2),
        "planned_gain": round(
            lots * tp_distance * value - lots * max(0.0, cfg.commission_per_lot_usd), 2
        ),
        "max_loss_pct": cfg.max_loss_pct,
        "max_hold_minutes": cfg.max_hold_minutes,
        "entry_mode": cfg.entry_mode,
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
        return cfg.atr_period + cfg.gap_max_candles + cfg.confirm_max_candles + 8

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
            "entry_mode": cfg.entry_mode,
            "trend": {},
            "pattern": {},
            "model": {},
            "risk": {
                "max_loss_pct": cfg.max_loss_pct,
                "max_reward_multiple": cfg.max_reward_multiple,
                "min_reward_multiple": cfg.min_reward_multiple,
                "risk_budget": round(float(balance) * cfg.max_loss_pct, 2)
                if balance
                else None,
            },
            "trade": {},
            "log": [],
        }
        if open_positions > 0:
            self.state = "POSITION_OPEN"
            self._hold = None
            checklist["log"].append("Position open, waiting for the exit")
            return self._hold_result("Position open", checklist, None)
        if not scheduler_open:
            self.state = "WAIT_SCHEDULER"
            self._hold = None
            checklist["log"].append("Entries paused by the scheduler")
            return self._hold_result("Scheduler closed", checklist, None)

        closed = rates[:-1] if len(rates) > 1 else []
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

        ema_param = self.params.get("ema60_series") or []
        ema_series: list[float | None] = []
        for value in ema_param:
            try:
                ema_series.append(None if value is None else float(value))
            except (TypeError, ValueError):
                ema_series.append(None)
        if len(ema_series) < len(closed):
            ema_series = [None] * (len(closed) - len(ema_series)) + ema_series
        ema_series = ema_series[-len(closed) :]
        ema_last = ema_series[-1] if ema_series else None
        if ema_last is None:
            self._hold = None
            checklist["log"].append("EMA unavailable for the latest candle")
            return self._hold_result("EMA unavailable", checklist, None)

        opens = [float(c.get("open", 0.0)) for c in closed]
        highs = [float(c.get("high", 0.0)) for c in closed]
        lows = [float(c.get("low", 0.0)) for c in closed]
        closes = [float(c.get("close", 0.0)) for c in closed]
        times = [_candle_time(c) for c in closed]
        pattern = detect(opens, highs, lows, closes, ema_series, times, cfg)
        checklist["trend"] = {
            "close": closes[-1],
            "ema60": ema_last,
            "ema_gate_indices": list(pattern.gap_indices),
            "long_all_above": pattern.gap_dir > 0,
            "short_all_below": pattern.gap_dir < 0,
        }
        checklist["pattern"] = {
            **pattern.to_dict(),
            "reason_label": REASONS.get(pattern.reason, pattern.reason),
            "gap_min_candles": cfg.gap_min_candles,
            "gap_max_candles": cfg.gap_max_candles,
            "gap_min_points": cfg.gap_min_points,
            "gap_atr_multiple": cfg.gap_atr_multiple,
            "confirm_max_candles": cfg.confirm_max_candles,
            "confirm_min_retrace": cfg.confirm_min_retrace,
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
            checklist["log"].append(
                "Waiting for the live candle after the confirmation"
            )
            return self._hold_result(
                "Waiting post-confirmation candle", checklist, ema_last
            )
        if self.last_signal_candle_time == pattern.last_candle_time:
            checklist["log"].append("Signal already used for this pattern")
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
                "Live price broke the pattern extreme before the trigger"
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
            "gap_start_time": pattern.gap_start_time,
            "last_candle_time": pattern.last_candle_time,
            "gap_span": round(pattern.gap_span, 4),
            "retrace": round(pattern.confirm_retrace, 4),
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
