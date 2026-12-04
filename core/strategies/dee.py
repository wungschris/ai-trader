"""DEE strategy with a gated state machine and detailed checklist logging."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from math import floor
import statistics
from typing import Any, Dict, List, Optional

from ..models import SignalAction
from .base import Strategy, StrategyResult


STATE_WAIT_SCHEDULER = "WAIT_SCHEDULER"
STATE_WAIT_TREND = "WAIT_TREND"
STATE_WAIT_LONG_CANDLE = "WAIT_LONG_CANDLE"
STATE_WAIT_CONFIRMATION = "WAIT_CONFIRMATION"
STATE_READY_TO_TRADE = "READY_TO_TRADE"
STATE_TRADE_PLACED = "TRADE_PLACED"
STATE_ABORTED = "ABORTED"


@dataclass
class SymbolConfig:
    # YM/US30 defaults (override per symbol if needed)
    mt5_point_to_index_point: float = 0.1
    value_per_index_point_per_lot_usd: float = 1.0

    @classmethod
    def from_params(cls, params: Dict[str, Any]) -> "SymbolConfig":
        cfg = cls()
        for field_name in cfg.__dataclass_fields__:
            if field_name not in params:
                continue
            _apply_param(cfg, field_name, params[field_name])
        return cfg


@dataclass
class StrategyConfig:
    # Core trend settings
    ema_long: int = 60
    ema_short: int = 20
    sma_short: int = 20
    trend_min_separation_points: float = 15.0
    use_short_trend_filters: bool = True
    block_entries_above_ema_long: bool = False

    # Long candle detection
    number_of_check_candles: int = 5
    long_candle_multiplier: float = 2.0
    min_long_candle_points: float = 60.0
    min_body_ratio: float = 0.55

    # Confirmation rules
    number_of_confirmation_candles: int = 1
    confirmation_mode: str = "opposite_weaker"
    percentage_of_long_config: float = 0.5

    # SL/TP rules (points)
    sl_buffer_points: float = 20.0
    min_sl_points: float = 80.0
    max_sl_points: float = 250.0
    tp_r_multiple: float = 2.0
    sl_risk_ratio_enabled: bool = False
    sl_risk_ratio: float = 1.0

    # Risk and sizing (kept for plan/lots calculation)
    risk_pct: float = 0.003
    commission_per_lot_usd: float = 5.0
    lots_step: float = 0.01
    min_lot: float = 0.01
    max_lot: float = 2.0

    # Symbol-specific defaults (grouped separately for overrides)
    symbol_config: SymbolConfig = field(default_factory=SymbolConfig)

    @classmethod
    def from_params(cls, params: Dict[str, Any]) -> "StrategyConfig":
        cfg = cls()
        symbol_params = params.get("symbol_config")
        if isinstance(symbol_params, dict):
            cfg.symbol_config = SymbolConfig.from_params(symbol_params)

        aliases = {
            "Long_candle_multiplier": "long_candle_multiplier",
            "min_long_candle_size_points_mt5": "min_long_candle_points",
            "sl_buffer_points_mt5": "sl_buffer_points",
            "min_sl_points_mt5": "min_sl_points",
            "max_sl_points_mt5": "max_sl_points",
            "ema_period": "ema_long",
            "entry_delay_candles": "number_of_confirmation_candles",
        }

        for field_name in cfg.__dataclass_fields__:
            if field_name in {"symbol_config"}:
                continue
            value = None
            if field_name in params:
                value = params[field_name]
            else:
                alias_key = next((key for key, mapped in aliases.items() if mapped == field_name and key in params), None)
                if alias_key:
                    value = params[alias_key]
            if value is None:
                continue
            _apply_param(cfg, field_name, value)

        for field_name in cfg.symbol_config.__dataclass_fields__:
            if field_name not in params:
                continue
            _apply_param(cfg.symbol_config, field_name, params[field_name])
        return cfg


@dataclass
class TradePlan:
    side: str
    entry: float
    sl: float
    tp: float
    lots: float
    reason: str


def _coerce_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y", "on"}
    return bool(value)


def _apply_param(target: Any, field_name: str, value: Any) -> None:
    current = getattr(target, field_name)
    if isinstance(current, bool):
        setattr(target, field_name, _coerce_bool(value))
    elif isinstance(current, int):
        setattr(target, field_name, int(value))
    elif isinstance(current, float):
        setattr(target, field_name, float(value))
    else:
        setattr(target, field_name, value)


def _sma_series(values: List[float], window: int) -> List[Optional[float]]:
    if window <= 0:
        return [None for _ in values]
    if len(values) < window:
        return [None for _ in values]
    series: List[Optional[float]] = []
    running_sum = 0.0
    for idx, value in enumerate(values):
        running_sum += value
        if idx >= window:
            running_sum -= values[idx - window]
        if idx + 1 < window:
            series.append(None)
        else:
            series.append(running_sum / window)
    return series


def _ema_series(values: List[float], period: int) -> List[Optional[float]]:
    if period <= 0 or len(values) < period:
        return [None for _ in values]
    out: List[Optional[float]] = [None for _ in values]
    smoothing = 2 / (period + 1)
    ema = sum(values[:period]) / period
    out[period - 1] = ema
    for idx in range(period, len(values)):
        ema = (values[idx] - ema) * smoothing + ema
        out[idx] = ema
    return out


def _median(values: List[float]) -> float:
    if not values:
        return 0.0
    return float(statistics.median(values))


def _mean(values: List[float]) -> float:
    if not values:
        return 0.0
    return float(statistics.mean(values))


def _stdev(values: List[float]) -> float:
    if len(values) < 2:
        return 0.0
    return float(statistics.pstdev(values))


def _candle_time(candle: Dict[str, Any]) -> int:
    ts = candle.get("time")
    if isinstance(ts, datetime):
        return int(ts.timestamp())
    if ts is None:
        return 0
    return int(ts)


def _candle_direction(candle: Dict[str, float]) -> str:
    open_price = candle.get("open", 0.0)
    close_price = candle.get("close", 0.0)
    if close_price > open_price:
        return "LONG"
    if close_price < open_price:
        return "SHORT"
    return "FLAT"


def _get_tick_value(tick: Any, name: str, default: float = 0.0) -> float:
    if isinstance(tick, dict):
        return float(tick.get(name, default) or 0.0)
    return float(getattr(tick, name, default) or 0.0)


@dataclass
class LongCandleInfo:
    time: int
    open: float
    high: float
    low: float
    close: float
    range_points: float
    body_ratio: float


class DeeStrategy(Strategy):
    def __init__(self, symbol: str, params: Dict[str, Any], logger):
        super().__init__(symbol, params, logger)
        self.state = STATE_WAIT_SCHEDULER
        self.locked_direction: Optional[str] = None
        self.long_candle_wait_counter = 0
        self.confirmations_seen = 0
        self.candles_since_long = 0
        self.long_candle: Optional[LongCandleInfo] = None
        self.last_signal_candle_time: Optional[int] = None
        self.last_confirmation_time: Optional[int] = None
        self.long_candle_history: List[Dict[str, Any]] = []
        self.confirmation_history: List[Dict[str, Any]] = []
        self.confirmation_stage: str = "await_opposite"
        self.opposite_confirmed_time: Optional[int] = None
        self.sequence_count = 0
        self.sequence_complete_time: Optional[int] = None

    def _reset_long_candle(self) -> None:
        self.long_candle = None
        self.confirmations_seen = 0
        self.candles_since_long = 0
        self.last_confirmation_time = None
        self.confirmation_history = []
        self.confirmation_stage = "await_opposite"
        self.opposite_confirmed_time = None
        self.sequence_count = 0
        self.sequence_complete_time = None

    def _reset_direction(self) -> None:
        self.locked_direction = None
        self.long_candle_wait_counter = 0
        self.long_candle_history = []
        self._reset_long_candle()

    def _trend_snapshot(
        self,
        closes: List[float],
        cfg: StrategyConfig,
        ema_override: Optional[float],
    ) -> Dict[str, Any]:
        ema60_series = _ema_series(closes, cfg.ema_long)
        ema_short_series = _ema_series(closes, cfg.ema_short)
        sma_short_series = _sma_series(closes, cfg.sma_short)
        ema60_now = ema_override if ema_override is not None else (ema60_series[-1] if ema60_series else None)
        ema_short_now = ema_short_series[-1] if ema_short_series else None
        sma_short_now = sma_short_series[-1] if sma_short_series else None
        close_now = closes[-1] if closes else None

        close_vs_ema60_long = close_now is not None and ema60_now is not None and close_now >= ema60_now
        close_vs_ema60_short = close_now is not None and ema60_now is not None and close_now < ema60_now
        ema_vs_sma_long = ema_short_now is not None and sma_short_now is not None and ema_short_now >= sma_short_now
        ema_vs_sma_short = ema_short_now is not None and sma_short_now is not None and ema_short_now < sma_short_now
        if cfg.use_short_trend_filters:
            agreement_long = close_vs_ema60_long and ema_vs_sma_long
            agreement_short = close_vs_ema60_short and ema_vs_sma_short
        else:
            agreement_long = close_vs_ema60_long
            agreement_short = close_vs_ema60_short

        return {
            "close": close_now,
            "ema60": ema60_now,
            "ema_short": ema_short_now,
            "sma_short": sma_short_now,
            "close_vs_ema60_long": close_vs_ema60_long,
            "close_vs_ema60_short": close_vs_ema60_short,
            "ema_vs_sma_long": ema_vs_sma_long,
            "ema_vs_sma_short": ema_vs_sma_short,
            "short_filters_enabled": cfg.use_short_trend_filters,
            "agreement_long": agreement_long,
            "agreement_short": agreement_short,
            "long_ok": agreement_long,
            "short_ok": agreement_short,
        }


    def evaluate(self, rates: List[Dict[str, float]], tick) -> StrategyResult:
        cfg = StrategyConfig.from_params(self.params)
        balance = self.params.get("balance")
        scheduler_open = bool(self.params.get("scheduler_open", False))
        open_positions = int(self.params.get("open_positions", 0) or 0)
        symbol_cfg = cfg.symbol_config
        point_size = symbol_cfg.mt5_point_to_index_point

        checklist: Dict[str, Any] = {
            "state": self.state,
            "locked_direction": "NONE",
            "scheduler_open": scheduler_open,
            "trend": {},
            "pattern": {},
            "trade": {},
            "log": [],
        }

        if open_positions > 0:
            self.state = STATE_TRADE_PLACED
            checklist["state"] = self.state
            checklist["log"].append("Position open, waiting for trade to finish")
            metadata = {
                "ema_60d": None,
                "ema_period": cfg.ema_long,
                "ema_timeframe": self.get_param("timeframe", "M1"),
                "plan": None,
                "checklist": checklist,
            }
            return StrategyResult(SignalAction.HOLD, "Position open", metadata)

        if not scheduler_open:
            self.state = STATE_WAIT_SCHEDULER
            checklist["state"] = self.state
            checklist["log"].append("Scheduler closed, no evaluation")
            metadata = {
                "ema_60d": None,
                "ema_period": cfg.ema_long,
                "ema_timeframe": self.get_param("timeframe", "M1"),
                "plan": None,
                "checklist": checklist,
            }
            return StrategyResult(SignalAction.HOLD, "Scheduler closed", metadata)

        closed_candles = rates[:-1] if len(rates) > 1 else []
        if not closed_candles:
            checklist["log"].append("No closed candles available")
            metadata = {
                "ema_60d": None,
                "ema_period": cfg.ema_long,
                "ema_timeframe": self.get_param("timeframe", "M1"),
                "plan": None,
                "checklist": checklist,
            }
            return StrategyResult(SignalAction.HOLD, "No closed candles", metadata)

        last_trade_close_time = self.get_param("last_trade_close_time", None)
        try:
            last_trade_close_time = int(last_trade_close_time) if last_trade_close_time is not None else None
        except (TypeError, ValueError):
            last_trade_close_time = None
        current_candle = rates[-1] if rates else closed_candles[-1]
        current_candle_time = _candle_time(current_candle)
        if last_trade_close_time is not None and current_candle_time <= last_trade_close_time:
            checklist["log"].append("Waiting for next candle after last close")
            checklist["pattern"] = {
                "last_trade_close_time": last_trade_close_time,
                "current_candle_time": current_candle_time,
            }
            metadata = {
                "ema_60d": None,
                "ema_period": cfg.ema_long,
                "ema_timeframe": self.get_param("timeframe", "M1"),
                "plan": None,
                "checklist": checklist,
            }
            return StrategyResult(SignalAction.HOLD, "Waiting for next candle after close", metadata)
        post_close_start_index = 0
        if last_trade_close_time:
            post_close_start_index = next(
                (idx for idx, candle in enumerate(closed_candles) if _candle_time(candle) > last_trade_close_time),
                None,
            )
            if post_close_start_index is None:
                checklist["log"].append("Waiting for candles after last close")
                metadata = {
                    "ema_60d": None,
                    "ema_period": cfg.ema_long,
                    "ema_timeframe": self.get_param("timeframe", "M1"),
                    "plan": None,
                    "checklist": checklist,
                }
                return StrategyResult(SignalAction.HOLD, "Waiting for post-close candle", metadata)
            if post_close_start_index > 0:
                closed_candles = closed_candles[post_close_start_index:]

        closes = [float(rate.get("close", 0.0)) for rate in closed_candles]
        opens = [float(rate.get("open", 0.0)) for rate in closed_candles]
        ema_override = self.get_param("ema60_value", None)
        ema_last = float(ema_override) if ema_override is not None else None
        if ema_last is None:
            checklist["log"].append("EMA60 unavailable (MQL5)")
            metadata = {
                "ema_60d": None,
                "ema_period": cfg.ema_long,
                "ema_timeframe": self.get_param("timeframe", "M1"),
                "plan": None,
                "checklist": checklist,
            }
            return StrategyResult(SignalAction.HOLD, "EMA60 unavailable (MQL5)", metadata)

        if point_size <= 0:
            checklist["log"].append("Invalid point size")
            metadata = {
                "ema_60d": ema_last,
                "ema_period": cfg.ema_long,
                "ema_timeframe": self.get_param("timeframe", "M1"),
                "plan": None,
                "checklist": checklist,
            }
            return StrategyResult(SignalAction.HOLD, "Invalid point size", metadata)

        n = max(1, int(cfg.number_of_check_candles))
        i = len(closed_candles) - 1
        if i < n + 1:
            checklist["log"].append("Not enough candles for pattern")
            checklist["pattern"] = {"n": n, "needed": n + 2, "available": i + 1}
            metadata = {
                "ema_60d": ema_last,
                "ema_period": cfg.ema_long,
                "ema_timeframe": self.get_param("timeframe", "M1"),
                "plan": None,
                "checklist": checklist,
            }
            return StrategyResult(SignalAction.HOLD, "Not enough candles", metadata)

        directions = [1 if close > open_ else 0 for close, open_ in zip(closes, opens)]
        start_idx = i - (n + 1)
        run_slice = directions[start_idx : i - 1]
        pivot_dir = directions[i - 1]
        final_dir = directions[i]
        last_candle_time = _candle_time(closed_candles[-1])

        pattern_indices = list(range(start_idx, i + 1))
        short_trend_ok = all(closes[idx] < ema_last for idx in pattern_indices)
        long_trend_ok = all(closes[idx] > ema_last for idx in pattern_indices)

        short_pattern = (
            short_trend_ok
            and final_dir == 0
            and pivot_dir == 1
            and all(val == 0 for val in run_slice)
        )
        long_pattern = (
            long_trend_ok
            and final_dir == 1
            and pivot_dir == 0
            and all(val == 1 for val in run_slice)
        )

        checklist["trend"] = {
            "close": closes[i],
            "ema60": ema_last,
            "ema_gate_indices": pattern_indices,
            "short_all_below": short_trend_ok,
            "long_all_above": long_trend_ok,
        }
        checklist["pattern"] = {
            "n": n,
            "start_index": start_idx,
            "run": list(run_slice),
            "pivot": pivot_dir,
            "final": final_dir,
            "short_pattern": short_pattern,
            "long_pattern": long_pattern,
            "last_candle_time": last_candle_time,
            "last_trade_close_time": last_trade_close_time,
            "post_close_start_index": post_close_start_index,
        }

        if not (short_pattern or long_pattern):
            self.state = STATE_WAIT_TREND
            checklist["state"] = self.state
            checklist["log"].append("Pattern not met")
            metadata = {
                "ema_60d": ema_last,
                "ema_period": cfg.ema_long,
                "ema_timeframe": self.get_param("timeframe", "M1"),
                "plan": None,
                "checklist": checklist,
            }
            return StrategyResult(SignalAction.HOLD, "Pattern not met", metadata)

        if self.last_signal_candle_time is not None and last_candle_time == self.last_signal_candle_time:
            checklist["log"].append("Signal already used for this candle")
            metadata = {
                "ema_60d": ema_last,
                "ema_period": cfg.ema_long,
                "ema_timeframe": self.get_param("timeframe", "M1"),
                "plan": None,
                "checklist": checklist,
            }
            return StrategyResult(SignalAction.HOLD, "Already signaled", metadata)

        bid = _get_tick_value(tick, "bid")
        ask = _get_tick_value(tick, "ask")
        if bid <= 0 or ask <= 0:
            checklist["log"].append("Invalid tick price")
            metadata = {
                "ema_60d": ema_last,
                "ema_period": cfg.ema_long,
                "ema_timeframe": self.get_param("timeframe", "M1"),
                "plan": None,
                "checklist": checklist,
            }
            return StrategyResult(SignalAction.HOLD, "Invalid tick", metadata)

        side = SignalAction.SELL if short_pattern else SignalAction.BUY
        entry_price = ask if side == SignalAction.BUY else bid
        signal_candle = closed_candles[-1]
        sl_base = signal_candle.get("low", 0.0) if side == SignalAction.BUY else signal_candle.get("high", 0.0)
        sl_mode = "default"
        sl_buffer_price = cfg.sl_buffer_points * point_size
        base_sl_price = sl_base - sl_buffer_price if side == SignalAction.BUY else sl_base + sl_buffer_price
        base_sl_points = abs(entry_price - base_sl_price) / point_size
        sl_adjusted = False
        sl_original = base_sl_price
        if base_sl_points <= 0:
            checklist["log"].append("Invalid SL distance")
            metadata = {
                "ema_60d": ema_last,
                "ema_period": cfg.ema_long,
                "ema_timeframe": self.get_param("timeframe", "M1"),
                "plan": None,
                "checklist": checklist,
            }
            return StrategyResult(SignalAction.HOLD, "Invalid SL distance", metadata)

        if base_sl_points < cfg.min_sl_points:
            sl_adjusted = True
            adjust = cfg.min_sl_points * point_size
            base_sl_price = entry_price - adjust if side == SignalAction.BUY else entry_price + adjust
            base_sl_points = cfg.min_sl_points
        if base_sl_points > cfg.max_sl_points:
            self.state = STATE_WAIT_TREND
            checklist["state"] = self.state
            checklist["log"].append("SL too large, trade aborted")
            checklist["trade"] = {
                "entry": round(entry_price, 5),
                "sl": round(base_sl_price, 5),
                "sl_points": round(base_sl_points, 2),
                "tp_points": None,
                "sl_mode": sl_mode,
                "reason": "SL too large",
            }
            metadata = {
                "ema_60d": ema_last,
                "ema_period": cfg.ema_long,
                "ema_timeframe": self.get_param("timeframe", "M1"),
                "plan": None,
                "checklist": checklist,
            }
            return StrategyResult(SignalAction.HOLD, "SL too large", metadata)

        sl_price = base_sl_price
        sl_points = base_sl_points
        risk_ratio_used: Optional[float] = None
        if cfg.sl_risk_ratio_enabled:
            sl_mode = "risk_ratio"
            risk_ratio_used = max(0.1, min(1.0, cfg.sl_risk_ratio))
            sl_points = base_sl_points * risk_ratio_used
            sl_price = (
                entry_price - (sl_points * point_size)
                if side == SignalAction.BUY
                else entry_price + (sl_points * point_size)
            )
            if sl_points <= 0:
                checklist["log"].append("Invalid scaled SL distance")
                metadata = {
                    "ema_60d": ema_last,
                    "ema_period": cfg.ema_long,
                    "ema_timeframe": self.get_param("timeframe", "M1"),
                    "plan": None,
                    "checklist": checklist,
                }
                return StrategyResult(SignalAction.HOLD, "Invalid SL distance", metadata)

        tp_points = cfg.tp_r_multiple * base_sl_points
        tp_price = entry_price + (tp_points * point_size if side == SignalAction.BUY else -tp_points * point_size)

        lots = cfg.min_lot
        if balance is not None and balance > 0 and point_size > 0:
            sl_distance_index = base_sl_points * point_size
            loss_per_lot = (sl_distance_index * symbol_cfg.value_per_index_point_per_lot_usd) + cfg.commission_per_lot_usd
            if loss_per_lot > 0:
                risk_amount = balance * cfg.risk_pct
                lots = _floor_to_step(risk_amount / loss_per_lot, cfg.lots_step, cfg.min_lot)
        if cfg.max_lot > 0:
            lots = min(lots, max(cfg.max_lot, cfg.min_lot))

        plan = TradePlan(
            side="BUY" if side == SignalAction.BUY else "SELL",
            entry=entry_price,
            sl=sl_price,
            tp=tp_price,
            lots=lots,
            reason="Plan ready",
        )

        checklist["trade"] = {
            "entry": round(entry_price, 5),
            "sl": round(sl_price, 5),
            "tp": round(tp_price, 5),
            "sl_points": round(sl_points, 2),
            "sl_points_base": round(base_sl_points, 2),
            "tp_points": round(tp_points, 2),
            "tp_points_basis": round(base_sl_points, 2),
            "sl_adjusted": sl_adjusted,
            "sl_original": round(sl_original, 5),
            "sl_adjusted_to": round(base_sl_price, 5) if sl_adjusted else None,
            "sl_base": round(base_sl_price, 5),
            "sl_mode": sl_mode,
            "sl_risk_ratio_enabled": cfg.sl_risk_ratio_enabled,
            "sl_risk_ratio": round(cfg.sl_risk_ratio, 3),
            "sl_risk_ratio_used": round(risk_ratio_used, 3) if risk_ratio_used is not None else None,
        }
        checklist["state"] = STATE_READY_TO_TRADE
        checklist["log"].append("Trade ready with SL/TP")

        self.state = STATE_TRADE_PLACED
        self.last_signal_candle_time = last_candle_time
        metadata = {
            "ema_60d": ema_last,
            "ema_period": cfg.ema_long,
            "ema_timeframe": self.get_param("timeframe", "M1"),
            "plan": plan.__dict__,
            "checklist": checklist,
        }
        return StrategyResult(side, plan.reason, metadata)


def _floor_to_step(value: float, step: float, minimum: float) -> float:
    if step <= 0:
        return max(minimum, value)
    return max(minimum, floor(value / step) * step)
