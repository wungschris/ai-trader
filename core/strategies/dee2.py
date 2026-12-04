from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from math import floor
from typing import Any, Dict, List, Optional

from ..models import SignalAction
from .base import Strategy, StrategyResult


STATE_WAIT_SCHEDULER = "WAIT_SCHEDULER"
STATE_WAIT_TREND = "WAIT_TREND"
STATE_READY_TO_TRADE = "READY_TO_TRADE"
STATE_TRADE_PLACED = "TRADE_PLACED"


@dataclass
class SymbolConfig:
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
    ema_long: int = 60
    number_of_check_candles: int = 5
    minimum_gap_candles: int = 2
    minimum_reference_gap_candles: int = 2
    confirmation_gap_direction_mode: str = "opposite_only"
    gap_threshold: float = 100.0
    gap_threshold_mode: str = "absolute"
    gap_relative_multiplier: float = 1.0
    gap_relative_reference_candles: int = 3
    gap_directional_shadow_overlap: bool = False
    confirmation_retention_ratio: float = 0.5
    post_confirmation_hold_seconds: int = 15
    sl_balance_pct: float = 0.0003
    tp_balance_pct: float = 0.0004
    sl_points_target: float = 60.0
    use_dynamic_sl_distance: bool = False
    dynamic_sl_mode: str = "confirmation_shadow"
    dynamic_sl_gap_percent: float = 55.0
    tp_percent_more_when_sl_dynamic: float = 0.1
    commission_per_lot_usd: float = 0.0
    min_lot: float = 0.01
    symbol_config: SymbolConfig = field(default_factory=SymbolConfig)

    @classmethod
    def from_params(cls, params: Dict[str, Any]) -> "StrategyConfig":
        cfg = cls()
        symbol_params = params.get("symbol_config")
        if isinstance(symbol_params, dict):
            cfg.symbol_config = SymbolConfig.from_params(symbol_params)

        aliases = {
            "ema_period": "ema_long",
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


@dataclass
class GapCandidate:
    side: SignalAction
    confirmation_time: int
    gap_start_index: int
    gap_end_index: int
    gap_count: int
    gap_body_sizes: List[float]
    original_gap: float
    opposite_spike: float
    confirmation_subtraction_total: float
    retained_gap: float


@dataclass
class GapDiagnostics:
    reason: str = "init"
    side: Optional[SignalAction] = None
    confirmation_time: Optional[int] = None
    confirmation_direction: int = 0
    confirmation_body_size: float = 0.0
    expected_gap_dir: int = 0
    gap_indices: List[int] = field(default_factory=list)
    gap_body_sizes: List[float] = field(default_factory=list)
    gap_body_ranges: List[tuple[float, float]] = field(default_factory=list)
    merged_ranges: List[tuple[float, float]] = field(default_factory=list)
    gap_raw_sum: float = 0.0
    gap_absolute: float = 0.0
    overlap_removed: float = 0.0
    shadow_overlap_removed: float = 0.0
    gap_overlap_mode: str = "body_only"
    gap_threshold: float = 0.0
    gap_threshold_mode: str = "absolute"
    gap_relative_multiplier: float = 1.0
    gap_relative_reference_candles: int = 0
    minimum_gap_candles: int = 0
    minimum_reference_gap_candles: int = 0
    required_gap_threshold: float = 0.0
    threshold_pass: bool = False
    reference_reason: str = ""
    reference_indices: List[int] = field(default_factory=list)
    reference_gap_body_sizes: List[float] = field(default_factory=list)
    reference_gap_body_ranges: List[tuple[float, float]] = field(default_factory=list)
    reference_merged_ranges: List[tuple[float, float]] = field(default_factory=list)
    reference_gap_raw_sum: float = 0.0
    reference_gap_absolute: float = 0.0
    reference_overlap_removed: float = 0.0
    reference_shadow_overlap_removed: float = 0.0
    gap_anchor_index: Optional[int] = None
    gap_anchor_price: Optional[float] = None
    opposite_spike: float = 0.0
    confirmation_subtraction_total: float = 0.0
    retained_gap: float = 0.0
    retained_min_required: float = 0.0
    retention_pass: bool = False
    n_limit: int = 0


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


def _get_tick_value(tick: Any, name: str, default: float = 0.0) -> float:
    if isinstance(tick, dict):
        return float(tick.get(name, default) or 0.0)
    return float(getattr(tick, name, default) or 0.0)


def _candle_time(candle: Dict[str, Any]) -> int:
    ts = candle.get("time")
    if isinstance(ts, datetime):
        return int(ts.timestamp())
    if ts is None:
        return 0
    return int(ts)


def _floor_to_step(value: float, step: float, minimum: float) -> float:
    if step <= 0:
        return max(minimum, value)
    return max(minimum, floor(value / step) * step)


def _candle_direction(open_price: float, close_price: float) -> int:
    if close_price > open_price:
        return 1
    if close_price < open_price:
        return -1
    return 0


def _direction_label(direction: int) -> str:
    if direction > 0:
        return "UP"
    if direction < 0:
        return "DOWN"
    return "FLAT"


class Dee2Strategy(Strategy):
    def __init__(self, symbol: str, params: Dict[str, Any], logger):
        super().__init__(symbol, params, logger)
        self.state = STATE_WAIT_SCHEDULER
        self.last_signal_candle_time: Optional[int] = None
        self._pending_entry: Optional[Dict[str, Any]] = None
        self._invalidated_confirmation_time: Optional[int] = None

    def _clear_pending_entry(self) -> None:
        self._pending_entry = None

    def _mark_confirmation_invalid(self, confirmation_time: int) -> None:
        self._invalidated_confirmation_time = confirmation_time
        self._clear_pending_entry()

    @staticmethod
    def _merge_ranges(ranges: List[tuple[float, float]]) -> List[tuple[float, float]]:
        if not ranges:
            return []
        sorted_ranges = sorted(ranges, key=lambda item: (item[0], item[1]))
        merged_ranges: List[tuple[float, float]] = []
        for start, end in sorted_ranges:
            if not merged_ranges:
                merged_ranges.append((start, end))
                continue
            last_start, last_end = merged_ranges[-1]
            if start <= last_end:
                if end > last_end:
                    merged_ranges[-1] = (last_start, end)
            else:
                merged_ranges.append((start, end))
        return merged_ranges

    @staticmethod
    def _range_length(start: float, end: float) -> float:
        return max(0.0, end - start)

    @classmethod
    def _uncovered_range_length(
        cls,
        target_range: tuple[float, float],
        covered_ranges: List[tuple[float, float]],
    ) -> float:
        start, end = target_range
        if end <= start:
            return 0.0
        remaining: List[tuple[float, float]] = [(start, end)]
        for cover_start, cover_end in covered_ranges:
            next_remaining: List[tuple[float, float]] = []
            for current_start, current_end in remaining:
                if cover_end <= current_start or cover_start >= current_end:
                    next_remaining.append((current_start, current_end))
                    continue
                if cover_start > current_start:
                    next_remaining.append((current_start, min(cover_start, current_end)))
                if cover_end < current_end:
                    next_remaining.append((max(cover_end, current_start), current_end))
            remaining = next_remaining
            if not remaining:
                break
        return sum(cls._range_length(current_start, current_end) for current_start, current_end in remaining)

    @staticmethod
    def _directional_shadow_range(
        open_price: float,
        close_price: float,
        high_price: float,
        low_price: float,
        side: SignalAction,
    ) -> Optional[tuple[float, float]]:
        body_low = min(open_price, close_price)
        body_high = max(open_price, close_price)
        if side == SignalAction.BUY:
            if high_price <= body_high:
                return None
            return (body_high, high_price)
        if low_price >= body_low:
            return None
        return (low_price, body_low)

    @staticmethod
    def _gap_threshold_mode_label(mode: str) -> str:
        return "relative" if str(mode).strip().lower() == "relative" else "absolute"

    @staticmethod
    def _gap_overlap_mode_label(gap_directional_shadow_overlap: bool) -> str:
        return "body_plus_directional_shadow" if gap_directional_shadow_overlap else "body_only"

    @staticmethod
    def _gap_direction_for_side(side: SignalAction) -> int:
        return 1 if side == SignalAction.BUY else -1

    @classmethod
    def _gap_anchor_from_prior_opposite(
        cls,
        indices: List[int],
        opens: List[float],
        closes: List[float],
        highs: List[float],
        lows: List[float],
        side: SignalAction,
    ) -> tuple[Optional[int], Optional[float]]:
        if not indices or indices[0] <= 0:
            return None, None
        anchor_idx = indices[0] - 1
        expected_gap_dir = cls._gap_direction_for_side(side)
        prior_dir = _candle_direction(opens[anchor_idx], closes[anchor_idx])
        if prior_dir == 0 or prior_dir == expected_gap_dir:
            return None, None
        if side == SignalAction.BUY:
            return anchor_idx, highs[anchor_idx]
        return anchor_idx, lows[anchor_idx]

    @staticmethod
    def _clip_range_to_gap_anchor(
        target_range: tuple[float, float],
        side: SignalAction,
        gap_anchor_price: Optional[float],
    ) -> Optional[tuple[float, float]]:
        start, end = target_range
        if gap_anchor_price is None:
            return target_range if end > start else None
        if side == SignalAction.BUY:
            start = max(start, gap_anchor_price)
        else:
            end = min(end, gap_anchor_price)
        if end <= start:
            return None
        return start, end

    @classmethod
    def _collect_gap_indices(
        cls,
        opens: List[float],
        closes: List[float],
        ema_series: List[Optional[float]],
        side: SignalAction,
        start_idx: int,
        limit: int,
        min_idx: int = 0,
    ) -> tuple[List[int], bool]:
        indices: List[int] = []
        idx = start_idx
        gap_missing_ema = False
        expected_gap_dir = cls._gap_direction_for_side(side)
        while idx >= min_idx and len(indices) < limit:
            if idx >= len(ema_series) or ema_series[idx] is None:
                gap_missing_ema = True
                break
            ema_value = float(ema_series[idx])
            candle_dir = _candle_direction(opens[idx], closes[idx])
            if candle_dir != expected_gap_dir:
                break
            if side == SignalAction.BUY and closes[idx] <= ema_value:
                break
            if side == SignalAction.SELL and closes[idx] >= ema_value:
                break
            indices.append(idx)
            idx -= 1
        indices.reverse()
        return indices, gap_missing_ema

    @classmethod
    def _collect_gap_indices_until_opposite(
        cls,
        opens: List[float],
        closes: List[float],
        side: SignalAction,
        start_idx: int,
    ) -> List[int]:
        indices: List[int] = []
        idx = start_idx
        expected_gap_dir = cls._gap_direction_for_side(side)
        while idx >= 0:
            candle_dir = _candle_direction(opens[idx], closes[idx])
            if candle_dir != expected_gap_dir:
                break
            indices.append(idx)
            idx -= 1
        indices.reverse()
        return indices

    @classmethod
    def _gap_metrics_from_indices(
        cls,
        indices: List[int],
        opens: List[float],
        closes: List[float],
        highs: List[float],
        lows: List[float],
        side: SignalAction,
        gap_directional_shadow_overlap: bool,
        gap_anchor_price: Optional[float] = None,
    ) -> tuple[List[float], List[tuple[float, float]], List[tuple[float, float]], float, float, float, float]:
        if not indices:
            return [], [], [], 0.0, 0.0, 0.0, 0.0
        gap_body_sizes = [abs(closes[i] - opens[i]) for i in indices]
        body_ranges = [(min(opens[i], closes[i]), max(opens[i], closes[i])) for i in indices]
        clipped_body_ranges = [
            clipped
            for body_range in body_ranges
            if (clipped := cls._clip_range_to_gap_anchor(body_range, side, gap_anchor_price)) is not None
        ]
        merged_ranges = cls._merge_ranges(clipped_body_ranges)
        raw_gap = sum(gap_body_sizes)
        body_only_gap = sum(cls._range_length(start, end) for start, end in merged_ranges)
        if not gap_directional_shadow_overlap:
            absolute_gap = body_only_gap
            shadow_overlap_removed = 0.0
        else:
            occupied_ranges: List[tuple[float, float]] = []
            absolute_gap = 0.0
            for idx, body_range in zip(indices, body_ranges):
                clipped_body_range = cls._clip_range_to_gap_anchor(body_range, side, gap_anchor_price)
                if clipped_body_range is not None:
                    absolute_gap += cls._uncovered_range_length(clipped_body_range, occupied_ranges)
                    occupied_ranges = cls._merge_ranges(occupied_ranges + [clipped_body_range])
                shadow_range = cls._directional_shadow_range(
                    open_price=opens[idx],
                    close_price=closes[idx],
                    high_price=highs[idx],
                    low_price=lows[idx],
                    side=side,
                )
                if shadow_range is not None:
                    clipped_shadow_range = cls._clip_range_to_gap_anchor(shadow_range, side, gap_anchor_price)
                    if clipped_shadow_range is not None:
                        occupied_ranges = cls._merge_ranges(occupied_ranges + [clipped_shadow_range])
            shadow_overlap_removed = max(0.0, body_only_gap - absolute_gap)
        overlap_removed = max(0.0, raw_gap - absolute_gap)
        return gap_body_sizes, body_ranges, merged_ranges, raw_gap, absolute_gap, overlap_removed, shadow_overlap_removed

    @classmethod
    def _resolve_reference_gap(
        cls,
        opens: List[float],
        closes: List[float],
        highs: List[float],
        lows: List[float],
        ema_series: List[Optional[float]],
        side: SignalAction,
        gap_directional_shadow_overlap: bool,
        reference_candles: int,
        reference_end_idx: int,
    ) -> tuple[str, List[int], List[float], List[tuple[float, float]], List[tuple[float, float]], float, float, float, float]:
        if reference_candles < 1:
            return "reference_not_enough_candles", [], [], [], [], 0.0, 0.0, 0.0, 0.0
        reference_start_idx = reference_end_idx - reference_candles + 1
        if reference_end_idx < 0 or reference_start_idx < 0:
            return "reference_not_enough_candles", [], [], [], [], 0.0, 0.0, 0.0, 0.0
        reference_indices, reference_missing_ema = cls._collect_gap_indices(
            opens=opens,
            closes=closes,
            ema_series=ema_series,
            side=side,
            start_idx=reference_end_idx,
            limit=reference_candles,
            min_idx=reference_start_idx,
        )
        if not reference_indices:
            if reference_missing_ema:
                return "ema_missing_reference", [], [], [], [], 0.0, 0.0, 0.0, 0.0
            return "reference_gap_not_ready", [], [], [], [], 0.0, 0.0, 0.0, 0.0
        _reference_anchor_idx, reference_anchor_price = cls._gap_anchor_from_prior_opposite(
            indices=reference_indices,
            opens=opens,
            closes=closes,
            highs=highs,
            lows=lows,
            side=side,
        )

        (
            reference_body_sizes,
            reference_body_ranges,
            reference_merged_ranges,
            reference_raw_sum,
            reference_absolute,
            reference_overlap_removed,
            reference_shadow_overlap_removed,
        ) = cls._gap_metrics_from_indices(
            indices=reference_indices,
            opens=opens,
            closes=closes,
            highs=highs,
            lows=lows,
            side=side,
            gap_directional_shadow_overlap=gap_directional_shadow_overlap,
            gap_anchor_price=reference_anchor_price,
        )
        return (
            "reference_ready",
            reference_indices,
            reference_body_sizes,
            reference_body_ranges,
            reference_merged_ranges,
            reference_raw_sum,
            reference_absolute,
            reference_overlap_removed,
            reference_shadow_overlap_removed,
        )

    @classmethod
    def _build_live_gap_progress(
        cls,
        opens: List[float],
        closes: List[float],
        highs: List[float],
        lows: List[float],
        ema_series: List[Optional[float]],
        n: int,
        gap_threshold: float,
        gap_threshold_mode: str,
        gap_relative_multiplier: float,
        gap_relative_reference_candles: int,
        minimum_gap_candles: int,
        minimum_reference_gap_candles: int,
        gap_directional_shadow_overlap: bool,
    ) -> Dict[str, Any]:
        threshold_mode = cls._gap_threshold_mode_label(gap_threshold_mode)
        progress: Dict[str, Any] = {
            "direction": "FLAT",
            "side": "--",
            "candle_count": 0,
            "indices": [],
            "body_sizes": [],
            "body_ranges": [],
            "merged_ranges": [],
            "raw_gap": 0.0,
            "absolute_gap": 0.0,
            "overlap_removed": 0.0,
            "shadow_overlap_removed": 0.0,
            "gap_overlap_mode": cls._gap_overlap_mode_label(gap_directional_shadow_overlap),
            "gap_threshold": gap_threshold,
            "gap_threshold_mode": threshold_mode,
            "gap_relative_multiplier": gap_relative_multiplier,
            "gap_relative_reference_candles": gap_relative_reference_candles,
            "minimum_gap_candles": minimum_gap_candles,
            "minimum_reference_gap_candles": minimum_reference_gap_candles,
            "required_gap_threshold": gap_threshold,
            "reference_reason": "",
            "reference_indices": [],
            "reference_body_sizes": [],
            "reference_merged_ranges": [],
            "reference_raw_gap": 0.0,
            "reference_absolute_gap": 0.0,
            "reference_overlap_removed": 0.0,
            "reference_shadow_overlap_removed": 0.0,
            "gap_anchor_index": None,
            "gap_anchor_price": None,
            "threshold_pass": False,
            "note": "No gap candles tracked",
        }
        if not closes:
            progress["note"] = "No candles available"
            return progress

        last_idx = len(closes) - 1
        tail_dir = _candle_direction(opens[last_idx], closes[last_idx])
        progress["direction"] = _direction_label(tail_dir)
        if tail_dir == 0:
            progress["note"] = "Latest closed candle is flat"
            return progress

        if last_idx >= len(ema_series) or ema_series[last_idx] is None:
            progress["note"] = "EMA60 missing for latest closed candle"
            return progress
        ema_last = float(ema_series[last_idx])

        side = SignalAction.BUY if tail_dir > 0 else SignalAction.SELL
        progress["side"] = side.value
        if side == SignalAction.BUY and closes[last_idx] <= ema_last:
            progress["note"] = "Latest up candle is not above EMA60"
            return progress
        if side == SignalAction.SELL and closes[last_idx] >= ema_last:
            progress["note"] = "Latest down candle is not below EMA60"
            return progress

        indices, _ = cls._collect_gap_indices(
            opens=opens,
            closes=closes,
            ema_series=ema_series,
            side=side,
            start_idx=last_idx,
            limit=n,
        )
        gap_anchor_index, gap_anchor_price = cls._gap_anchor_from_prior_opposite(
            indices=indices,
            opens=opens,
            closes=closes,
            highs=highs,
            lows=lows,
            side=side,
        )
        gap_count_pass = len(indices) >= minimum_gap_candles
        reference_count_pass = threshold_mode != "relative"
        (
            body_sizes,
            body_ranges,
            merged_ranges,
            raw_gap,
            absolute_gap,
            overlap_removed,
            shadow_overlap_removed,
        ) = cls._gap_metrics_from_indices(
            indices=indices,
            opens=opens,
            closes=closes,
            highs=highs,
            lows=lows,
            side=side,
            gap_directional_shadow_overlap=gap_directional_shadow_overlap,
            gap_anchor_price=gap_anchor_price,
        )
        required_gap_threshold = gap_threshold
        if threshold_mode == "relative":
            (
                reference_reason,
                reference_indices,
                reference_body_sizes,
                _reference_body_ranges,
                reference_merged_ranges,
                reference_raw_gap,
                reference_absolute_gap,
                reference_overlap_removed,
                reference_shadow_overlap_removed,
            ) = cls._resolve_reference_gap(
                opens=opens,
                closes=closes,
                highs=highs,
                lows=lows,
                ema_series=ema_series,
                side=side,
                gap_directional_shadow_overlap=gap_directional_shadow_overlap,
                reference_candles=gap_relative_reference_candles,
                reference_end_idx=last_idx - n,
            )
            if (
                reference_reason == "reference_ready"
                and len(reference_indices) < minimum_reference_gap_candles
            ):
                reference_reason = "reference_not_enough_composition_candles"
            progress["reference_reason"] = reference_reason
            progress["reference_indices"] = reference_indices
            progress["reference_body_sizes"] = [round(value, 5) for value in reference_body_sizes]
            progress["reference_merged_ranges"] = [
                [round(low, 5), round(high, 5)] for low, high in reference_merged_ranges
            ]
            progress["reference_raw_gap"] = round(reference_raw_gap, 5)
            progress["reference_absolute_gap"] = round(reference_absolute_gap, 5)
            progress["reference_overlap_removed"] = round(reference_overlap_removed, 5)
            progress["reference_shadow_overlap_removed"] = round(reference_shadow_overlap_removed, 5)
            if reference_reason == "reference_ready":
                reference_count_pass = True
                required_gap_threshold = max(0.0, gap_relative_multiplier) * reference_absolute_gap

        progress.update(
            {
                "candle_count": len(indices),
                "indices": indices,
                "body_sizes": [round(value, 5) for value in body_sizes],
                "body_ranges": [[round(low, 5), round(high, 5)] for low, high in body_ranges],
                "merged_ranges": [[round(low, 5), round(high, 5)] for low, high in merged_ranges],
                "raw_gap": round(raw_gap, 5),
                "absolute_gap": round(absolute_gap, 5),
                "overlap_removed": round(overlap_removed, 5),
                "shadow_overlap_removed": round(shadow_overlap_removed, 5),
                "gap_anchor_index": gap_anchor_index,
                "gap_anchor_price": round(gap_anchor_price, 5) if gap_anchor_price is not None else None,
                "required_gap_threshold": round(required_gap_threshold, 5),
                "gap_count_pass": gap_count_pass,
                "reference_count_pass": reference_count_pass,
                "threshold_pass": gap_count_pass and reference_count_pass and absolute_gap >= required_gap_threshold,
                "note": (
                    "Need more gap candles"
                    if not gap_count_pass
                    else "Reference gap not ready"
                    if not reference_count_pass
                    else "Gap threshold met"
                    if absolute_gap >= required_gap_threshold
                    else "Tracking gap build-up"
                ),
            }
        )
        return progress

    @staticmethod
    def _find_gap_candidate(
        opens: List[float],
        closes: List[float],
        highs: List[float],
        lows: List[float],
        ema_series: List[Optional[float]],
        n: int,
        gap_threshold: float,
        gap_threshold_mode: str,
        gap_relative_multiplier: float,
        gap_relative_reference_candles: int,
        minimum_gap_candles: int,
        minimum_reference_gap_candles: int,
        gap_directional_shadow_overlap: bool,
        retention_ratio: float,
        last_candle_time: int,
        confirmation_gap_direction_mode: str,
    ) -> tuple[Optional[GapCandidate], GapDiagnostics]:
        threshold_mode = Dee2Strategy._gap_threshold_mode_label(gap_threshold_mode)
        diagnostics = GapDiagnostics(
            reason="init",
            confirmation_time=last_candle_time,
            gap_overlap_mode=Dee2Strategy._gap_overlap_mode_label(gap_directional_shadow_overlap),
            gap_threshold=gap_threshold,
            gap_threshold_mode=threshold_mode,
            gap_relative_multiplier=gap_relative_multiplier,
            gap_relative_reference_candles=gap_relative_reference_candles,
            minimum_gap_candles=minimum_gap_candles,
            minimum_reference_gap_candles=minimum_reference_gap_candles,
            required_gap_threshold=gap_threshold,
            n_limit=n,
        )
        if len(closes) < 2:
            diagnostics.reason = "not_enough_candles"
            return None, diagnostics
        confirmation_idx = len(closes) - 1
        confirmation_open = opens[confirmation_idx]
        confirmation_close = closes[confirmation_idx]
        confirmation_high = highs[confirmation_idx]
        confirmation_low = lows[confirmation_idx]
        confirmation_dir = _candle_direction(confirmation_open, confirmation_close)
        diagnostics.confirmation_direction = confirmation_dir
        diagnostics.confirmation_body_size = abs(confirmation_close - confirmation_open)
        if confirmation_dir == 0:
            diagnostics.reason = "confirmation_flat"
            return None, diagnostics
        if confirmation_idx >= len(ema_series) or ema_series[confirmation_idx] is None:
            diagnostics.reason = "ema_missing_confirmation"
            return None, diagnostics
        confirmation_ema = float(ema_series[confirmation_idx])

        # Sequential gating:
        # 1) Build/validate pre-confirmation gap from candles before the last candle.
        # 2) Only if gap passes threshold, validate confirmation EMA/retention.
        mode = str(confirmation_gap_direction_mode).strip().lower()
        allow_same_direction = mode == "opposite_or_same"
        expected_gap_dirs = [-confirmation_dir]
        if allow_same_direction:
            expected_gap_dirs.append(confirmation_dir)

        # Prefer legacy behavior first (gap opposite confirmation), then same-direction when enabled.
        for expected_gap_dir in expected_gap_dirs:
            diagnostics.reference_reason = ""
            diagnostics.reference_indices = []
            diagnostics.reference_gap_body_sizes = []
            diagnostics.reference_gap_body_ranges = []
            diagnostics.reference_merged_ranges = []
            diagnostics.reference_gap_raw_sum = 0.0
            diagnostics.reference_gap_absolute = 0.0
            diagnostics.reference_overlap_removed = 0.0
            diagnostics.reference_shadow_overlap_removed = 0.0

            side = SignalAction.BUY if expected_gap_dir > 0 else SignalAction.SELL
            diagnostics.side = side
            diagnostics.expected_gap_dir = expected_gap_dir

            gap_indices, gap_missing_ema = Dee2Strategy._collect_gap_indices(
                opens=opens,
                closes=closes,
                ema_series=ema_series,
                side=side,
                start_idx=confirmation_idx - 1,
                limit=n,
            )
            if not gap_indices:
                diagnostics.reason = "ema_missing_gap" if gap_missing_ema else "gap_not_ready"
                continue
            diagnostics.gap_indices = gap_indices
            diagnostics.gap_anchor_index, diagnostics.gap_anchor_price = Dee2Strategy._gap_anchor_from_prior_opposite(
                indices=gap_indices,
                opens=opens,
                closes=closes,
                highs=highs,
                lows=lows,
                side=side,
            )

            (
                gap_body_sizes,
                body_ranges,
                merged_ranges,
                raw_gap,
                absolute_gap,
                overlap_removed,
                shadow_overlap_removed,
            ) = Dee2Strategy._gap_metrics_from_indices(
                indices=gap_indices,
                opens=opens,
                closes=closes,
                highs=highs,
                lows=lows,
                side=side,
                gap_directional_shadow_overlap=gap_directional_shadow_overlap,
                gap_anchor_price=diagnostics.gap_anchor_price,
            )
            diagnostics.gap_body_sizes = gap_body_sizes
            diagnostics.gap_body_ranges = body_ranges
            diagnostics.merged_ranges = merged_ranges
            diagnostics.gap_raw_sum = raw_gap
            diagnostics.gap_absolute = absolute_gap
            diagnostics.overlap_removed = overlap_removed
            diagnostics.shadow_overlap_removed = shadow_overlap_removed
            if len(gap_indices) < minimum_gap_candles:
                diagnostics.reason = "gap_not_enough_composition_candles"
                continue

            required_gap_threshold = gap_threshold
            if threshold_mode == "relative":
                (
                    diagnostics.reference_reason,
                    diagnostics.reference_indices,
                    diagnostics.reference_gap_body_sizes,
                    diagnostics.reference_gap_body_ranges,
                    diagnostics.reference_merged_ranges,
                    diagnostics.reference_gap_raw_sum,
                    diagnostics.reference_gap_absolute,
                    diagnostics.reference_overlap_removed,
                    diagnostics.reference_shadow_overlap_removed,
                ) = Dee2Strategy._resolve_reference_gap(
                    opens=opens,
                    closes=closes,
                    highs=highs,
                    lows=lows,
                    ema_series=ema_series,
                    side=side,
                    gap_directional_shadow_overlap=gap_directional_shadow_overlap,
                    reference_candles=gap_relative_reference_candles,
                    reference_end_idx=confirmation_idx - n - 1,
                )
                if diagnostics.reference_reason != "reference_ready":
                    diagnostics.reason = diagnostics.reference_reason
                    continue
                if len(diagnostics.reference_indices) < minimum_reference_gap_candles:
                    diagnostics.reason = "reference_not_enough_composition_candles"
                    continue
                required_gap_threshold = max(0.0, gap_relative_multiplier) * diagnostics.reference_gap_absolute
            diagnostics.required_gap_threshold = required_gap_threshold
            diagnostics.threshold_pass = absolute_gap >= required_gap_threshold

            if absolute_gap < required_gap_threshold:
                diagnostics.reason = (
                    "gap_below_relative_threshold" if threshold_mode == "relative" else "gap_below_threshold"
                )
                continue

            if side == SignalAction.BUY and confirmation_close <= confirmation_ema:
                diagnostics.reason = "confirmation_not_above_ema"
                continue
            if side == SignalAction.SELL and confirmation_close >= confirmation_ema:
                diagnostics.reason = "confirmation_not_below_ema"
                continue

            body_low = min(confirmation_open, confirmation_close)
            body_high = max(confirmation_open, confirmation_close)
            if side == SignalAction.BUY:
                opposite_spike = max(0.0, body_low - confirmation_low)
            else:
                opposite_spike = max(0.0, confirmation_high - body_high)

            confirmation_subtraction_total = diagnostics.confirmation_body_size + opposite_spike
            retained_gap = absolute_gap - confirmation_subtraction_total
            retained_min_required = absolute_gap * retention_ratio
            diagnostics.opposite_spike = opposite_spike
            diagnostics.confirmation_subtraction_total = confirmation_subtraction_total
            diagnostics.retained_gap = retained_gap
            diagnostics.retained_min_required = retained_min_required
            diagnostics.retention_pass = retained_gap >= retained_min_required

            if retained_gap < retained_min_required:
                diagnostics.reason = "retention_below_min"
                continue

            diagnostics.reason = "candidate_ready"
            return (
                GapCandidate(
                    side=side,
                    confirmation_time=last_candle_time,
                    gap_start_index=gap_indices[0],
                    gap_end_index=gap_indices[-1],
                    gap_count=len(gap_indices),
                    gap_body_sizes=gap_body_sizes,
                    original_gap=absolute_gap,
                    opposite_spike=opposite_spike,
                    confirmation_subtraction_total=confirmation_subtraction_total,
                    retained_gap=retained_gap,
                ),
                diagnostics,
            )

        return None, diagnostics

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
            self._clear_pending_entry()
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
            self._clear_pending_entry()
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
            self._clear_pending_entry()
            checklist["log"].append("No closed candles available")
            metadata = {
                "ema_60d": None,
                "ema_period": cfg.ema_long,
                "ema_timeframe": self.get_param("timeframe", "M1"),
                "plan": None,
                "checklist": checklist,
            }
            return StrategyResult(SignalAction.HOLD, "No closed candles", metadata)

        ema_series_param = self.get_param("ema60_series", None)
        ema_series_full: List[Optional[float]] = []
        if isinstance(ema_series_param, list):
            for value in ema_series_param:
                if value is None:
                    ema_series_full.append(None)
                    continue
                try:
                    ema_series_full.append(float(value))
                except (TypeError, ValueError):
                    ema_series_full.append(None)

        last_trade_close_time = self.get_param("last_trade_close_time", None)
        try:
            last_trade_close_time = int(last_trade_close_time) if last_trade_close_time is not None else None
        except (TypeError, ValueError):
            last_trade_close_time = None
        current_candle = rates[-1] if rates else closed_candles[-1]
        current_candle_time = _candle_time(current_candle)
        if last_trade_close_time is not None and current_candle_time <= last_trade_close_time:
            self._clear_pending_entry()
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
                self._clear_pending_entry()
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
                if ema_series_full:
                    if post_close_start_index < len(ema_series_full):
                        ema_series_full = ema_series_full[post_close_start_index:]
                    else:
                        ema_series_full = []

        closes = [float(rate.get("close", 0.0)) for rate in closed_candles]
        opens = [float(rate.get("open", 0.0)) for rate in closed_candles]
        ema_series: List[Optional[float]] = []
        if ema_series_full:
            if len(ema_series_full) >= len(closed_candles):
                ema_series = list(ema_series_full[-len(closed_candles):])
            else:
                pad_count = len(closed_candles) - len(ema_series_full)
                ema_series = ([None] * pad_count) + list(ema_series_full)

        if not ema_series or len(ema_series) != len(closed_candles):
            self._clear_pending_entry()
            checklist["log"].append("EMA60 series unavailable")
            metadata = {
                "ema_60d": None,
                "ema_period": cfg.ema_long,
                "ema_timeframe": self.get_param("timeframe", "M1"),
                "plan": None,
                "checklist": checklist,
            }
            return StrategyResult(SignalAction.HOLD, "EMA60 series unavailable", metadata)
        ema_last_value = ema_series[-1]
        ema_last = float(ema_last_value) if ema_last_value is not None else None
        if ema_last is None:
            self._clear_pending_entry()
            checklist["log"].append("EMA60 unavailable for latest candle")
            metadata = {
                "ema_60d": None,
                "ema_period": cfg.ema_long,
                "ema_timeframe": self.get_param("timeframe", "M1"),
                "plan": None,
                "checklist": checklist,
            }
            return StrategyResult(SignalAction.HOLD, "EMA60 unavailable", metadata)

        if point_size <= 0:
            self._clear_pending_entry()
            checklist["log"].append("Invalid point size")
            metadata = {
                "ema_60d": ema_last,
                "ema_period": cfg.ema_long,
                "ema_timeframe": self.get_param("timeframe", "M1"),
                "plan": None,
                "checklist": checklist,
            }
            return StrategyResult(SignalAction.HOLD, "Invalid point size", metadata)

        highs = [float(rate.get("high", 0.0)) for rate in closed_candles]
        lows = [float(rate.get("low", 0.0)) for rate in closed_candles]
        n = max(1, int(cfg.number_of_check_candles))
        minimum_gap_candles = max(1, int(cfg.minimum_gap_candles))
        if minimum_gap_candles > n:
            minimum_gap_candles = n
        gap_threshold = max(0.0, float(cfg.gap_threshold))
        gap_threshold_mode = self._gap_threshold_mode_label(cfg.gap_threshold_mode)
        gap_relative_multiplier = max(0.0, float(cfg.gap_relative_multiplier))
        gap_relative_reference_candles = max(1, int(cfg.gap_relative_reference_candles))
        minimum_reference_gap_candles = max(1, int(cfg.minimum_reference_gap_candles))
        if minimum_reference_gap_candles > gap_relative_reference_candles:
            minimum_reference_gap_candles = gap_relative_reference_candles
        gap_directional_shadow_overlap = bool(cfg.gap_directional_shadow_overlap)
        confirmation_gap_direction_mode = str(cfg.confirmation_gap_direction_mode).strip().lower()
        if confirmation_gap_direction_mode not in {"opposite_only", "opposite_or_same"}:
            confirmation_gap_direction_mode = "opposite_only"
        retention_ratio = float(cfg.confirmation_retention_ratio)
        retention_ratio = min(1.0, max(0.0, retention_ratio))
        hold_seconds = max(0, int(cfg.post_confirmation_hold_seconds))

        i = len(closed_candles) - 1
        if i < 1:
            checklist["log"].append("Not enough candles for pattern")
            checklist["pattern"] = {
                "n": n,
                "needed": 2,
                "available": i + 1,
                "gap_threshold": gap_threshold,
                "gap_threshold_mode": gap_threshold_mode,
                "gap_relative_multiplier": gap_relative_multiplier,
                "gap_relative_reference_candles": gap_relative_reference_candles,
                "minimum_gap_candles": minimum_gap_candles,
                "minimum_reference_gap_candles": minimum_reference_gap_candles,
                "confirmation_gap_direction_mode": confirmation_gap_direction_mode,
                "gap_overlap_mode": "body_plus_directional_shadow" if gap_directional_shadow_overlap else "body_only",
                "gap_progress": self._build_live_gap_progress(
                    opens=opens,
                    closes=closes,
                    highs=highs,
                    lows=lows,
                    ema_series=ema_series,
                    n=n,
                    gap_threshold=gap_threshold,
                    gap_threshold_mode=gap_threshold_mode,
                    gap_relative_multiplier=gap_relative_multiplier,
                    gap_relative_reference_candles=gap_relative_reference_candles,
                    minimum_gap_candles=minimum_gap_candles,
                    minimum_reference_gap_candles=minimum_reference_gap_candles,
                    gap_directional_shadow_overlap=gap_directional_shadow_overlap,
                ),
            }
            metadata = {
                "ema_60d": ema_last,
                "ema_period": cfg.ema_long,
                "ema_timeframe": self.get_param("timeframe", "M1"),
                "plan": None,
                "checklist": checklist,
            }
            return StrategyResult(SignalAction.HOLD, "Not enough candles", metadata)

        last_candle_time = _candle_time(closed_candles[-1])
        if self._invalidated_confirmation_time is not None and self._invalidated_confirmation_time != last_candle_time:
            self._invalidated_confirmation_time = None

        gap_progress = self._build_live_gap_progress(
            opens=opens,
            closes=closes,
            highs=highs,
            lows=lows,
            ema_series=ema_series,
            n=n,
            gap_threshold=gap_threshold,
            gap_threshold_mode=gap_threshold_mode,
            gap_relative_multiplier=gap_relative_multiplier,
            gap_relative_reference_candles=gap_relative_reference_candles,
            minimum_gap_candles=minimum_gap_candles,
            minimum_reference_gap_candles=minimum_reference_gap_candles,
            gap_directional_shadow_overlap=gap_directional_shadow_overlap,
        )

        candidate, diagnostics = self._find_gap_candidate(
            opens=opens,
            closes=closes,
            highs=highs,
            lows=lows,
            ema_series=ema_series,
            n=n,
            gap_threshold=gap_threshold,
            gap_threshold_mode=gap_threshold_mode,
            gap_relative_multiplier=gap_relative_multiplier,
            gap_relative_reference_candles=gap_relative_reference_candles,
            minimum_gap_candles=minimum_gap_candles,
            minimum_reference_gap_candles=minimum_reference_gap_candles,
            gap_directional_shadow_overlap=gap_directional_shadow_overlap,
            retention_ratio=retention_ratio,
            last_candle_time=last_candle_time,
            confirmation_gap_direction_mode=confirmation_gap_direction_mode,
        )
        if diagnostics.gap_indices:
            gap_progress = {
                "direction": _direction_label(diagnostics.expected_gap_dir),
                "side": diagnostics.side.value if diagnostics.side else "--",
                "candle_count": len(diagnostics.gap_indices),
                "indices": diagnostics.gap_indices,
                "body_sizes": [round(value, 5) for value in diagnostics.gap_body_sizes],
                "body_ranges": [[round(low, 5), round(high, 5)] for low, high in diagnostics.gap_body_ranges],
                "merged_ranges": [[round(low, 5), round(high, 5)] for low, high in diagnostics.merged_ranges],
                "raw_gap": round(diagnostics.gap_raw_sum, 5),
                "absolute_gap": round(diagnostics.gap_absolute, 5),
                "overlap_removed": round(diagnostics.overlap_removed, 5),
                "shadow_overlap_removed": round(diagnostics.shadow_overlap_removed, 5),
                "gap_anchor_index": diagnostics.gap_anchor_index,
                "gap_anchor_price": (
                    round(diagnostics.gap_anchor_price, 5)
                    if diagnostics.gap_anchor_price is not None
                    else None
                ),
                "gap_overlap_mode": diagnostics.gap_overlap_mode,
                "gap_threshold": gap_threshold,
                "gap_threshold_mode": diagnostics.gap_threshold_mode,
                "gap_relative_multiplier": round(diagnostics.gap_relative_multiplier, 5),
                "gap_relative_reference_candles": diagnostics.gap_relative_reference_candles,
                "minimum_gap_candles": diagnostics.minimum_gap_candles,
                "minimum_reference_gap_candles": diagnostics.minimum_reference_gap_candles,
                "required_gap_threshold": round(diagnostics.required_gap_threshold, 5),
                "reference_reason": diagnostics.reference_reason,
                "reference_indices": diagnostics.reference_indices,
                "reference_body_sizes": [round(value, 5) for value in diagnostics.reference_gap_body_sizes],
                "reference_merged_ranges": [[round(low, 5), round(high, 5)] for low, high in diagnostics.reference_merged_ranges],
                "reference_raw_gap": round(diagnostics.reference_gap_raw_sum, 5),
                "reference_absolute_gap": round(diagnostics.reference_gap_absolute, 5),
                "reference_overlap_removed": round(diagnostics.reference_overlap_removed, 5),
                "reference_shadow_overlap_removed": round(diagnostics.reference_shadow_overlap_removed, 5),
                "threshold_pass": diagnostics.threshold_pass,
                "note": "Gap measured from candles before confirmation",
            }

        pattern_indices: List[int] = []
        if candidate is not None:
            pattern_indices = list(range(candidate.gap_start_index, i + 1))

        checklist["trend"] = {
            "close": closes[i],
            "ema60": ema_last,
            "ema_gate_indices": pattern_indices,
            "short_all_below": candidate is not None and candidate.side == SignalAction.SELL,
            "long_all_above": candidate is not None and candidate.side == SignalAction.BUY,
        }
        checklist["pattern"] = {
            "n": n,
            "gap_threshold": gap_threshold,
            "gap_threshold_mode": diagnostics.gap_threshold_mode,
            "gap_relative_multiplier": round(diagnostics.gap_relative_multiplier, 5),
            "gap_relative_reference_candles": diagnostics.gap_relative_reference_candles,
            "minimum_gap_candles": diagnostics.minimum_gap_candles,
            "minimum_reference_gap_candles": diagnostics.minimum_reference_gap_candles,
            "confirmation_gap_direction_mode": confirmation_gap_direction_mode,
            "required_gap_threshold": round(diagnostics.required_gap_threshold, 5),
            "gap_overlap_mode": diagnostics.gap_overlap_mode,
            "confirmation_retention_ratio": retention_ratio,
            "post_confirmation_hold_seconds": hold_seconds,
            "candidate_found": candidate is not None,
            "last_candle_time": last_candle_time,
            "last_trade_close_time": last_trade_close_time,
            "post_close_start_index": post_close_start_index,
            "gap_progress": gap_progress,
            "confirmation_analysis": {
                "reason": diagnostics.reason,
                "side": diagnostics.side.value if diagnostics.side else "--",
                "confirmation_time": diagnostics.confirmation_time,
                "confirmation_direction": _direction_label(diagnostics.confirmation_direction),
                "confirmation_body_size": round(diagnostics.confirmation_body_size, 5),
                "expected_gap_direction": _direction_label(diagnostics.expected_gap_dir),
                "gap_indices": diagnostics.gap_indices,
                "gap_body_sizes": [round(value, 5) for value in diagnostics.gap_body_sizes],
                "gap_body_ranges": [[round(low, 5), round(high, 5)] for low, high in diagnostics.gap_body_ranges],
                "gap_merged_ranges": [[round(low, 5), round(high, 5)] for low, high in diagnostics.merged_ranges],
                "gap_count": len(diagnostics.gap_indices),
                "raw_gap": round(diagnostics.gap_raw_sum, 5),
                "absolute_gap": round(diagnostics.gap_absolute, 5),
                "overlap_removed": round(diagnostics.overlap_removed, 5),
                "shadow_overlap_removed": round(diagnostics.shadow_overlap_removed, 5),
                "gap_anchor_index": diagnostics.gap_anchor_index,
                "gap_anchor_price": (
                    round(diagnostics.gap_anchor_price, 5)
                    if diagnostics.gap_anchor_price is not None
                    else None
                ),
                "gap_overlap_mode": diagnostics.gap_overlap_mode,
                "gap_threshold_mode": diagnostics.gap_threshold_mode,
                "gap_relative_multiplier": round(diagnostics.gap_relative_multiplier, 5),
                "gap_relative_reference_candles": diagnostics.gap_relative_reference_candles,
                "minimum_gap_candles": diagnostics.minimum_gap_candles,
                "minimum_reference_gap_candles": diagnostics.minimum_reference_gap_candles,
                "confirmation_gap_direction_mode": confirmation_gap_direction_mode,
                "required_gap_threshold": round(diagnostics.required_gap_threshold, 5),
                "reference_reason": diagnostics.reference_reason,
                "reference_indices": diagnostics.reference_indices,
                "reference_gap_body_sizes": [round(value, 5) for value in diagnostics.reference_gap_body_sizes],
                "reference_gap_merged_ranges": [[round(low, 5), round(high, 5)] for low, high in diagnostics.reference_merged_ranges],
                "reference_raw_gap": round(diagnostics.reference_gap_raw_sum, 5),
                "reference_absolute_gap": round(diagnostics.reference_gap_absolute, 5),
                "reference_overlap_removed": round(diagnostics.reference_overlap_removed, 5),
                "reference_shadow_overlap_removed": round(diagnostics.reference_shadow_overlap_removed, 5),
                "threshold_pass": diagnostics.threshold_pass,
                "opposite_spike": round(diagnostics.opposite_spike, 5),
                "confirmation_subtraction_total": round(diagnostics.confirmation_subtraction_total, 5),
                "retained_gap": round(diagnostics.retained_gap, 5),
                "retained_min_required": round(diagnostics.retained_min_required, 5),
                "retention_pass": diagnostics.retention_pass,
                "n_limit": diagnostics.n_limit,
            },
        }

        if candidate is None:
            self._clear_pending_entry()
            self.state = STATE_WAIT_TREND
            checklist["state"] = self.state
            reason_labels = {
                "not_enough_candles": "Not enough candles for confirmation check",
                "confirmation_flat": "Latest closed candle is flat, waiting for opposite confirmation",
                "ema_missing_confirmation": "EMA60 missing for confirmation candle",
                "ema_missing_gap": "EMA60 missing for gap candle(s)",
                "ema_missing_reference": "EMA60 missing for reference candle(s)",
                "confirmation_not_above_ema": "Opposite down candle closed below EMA60",
                "confirmation_not_below_ema": "Opposite up candle closed above EMA60",
                "gap_not_ready": "Waiting for a valid pre-confirmation gap",
                "gap_not_enough_composition_candles": "Need more candles in the gap composition",
                "gap_below_threshold": "Absolute gap below configured threshold",
                "reference_not_enough_candles": "Need more candles before the gap window for relative threshold",
                "reference_not_enough_composition_candles": (
                    "Need more candles in the reference gap composition"
                ),
                "reference_gap_not_ready": "Reference gap before the gap window is not ready",
                "gap_below_relative_threshold": "Gap below dynamic relative threshold",
                "retention_below_min": "Confirmation body+spike removed too much of the gap",
            }
            checklist["log"].append(reason_labels.get(diagnostics.reason, "Gap pattern not met"))
            metadata = {
                "ema_60d": ema_last,
                "ema_period": cfg.ema_long,
                "ema_timeframe": self.get_param("timeframe", "M1"),
                "plan": None,
                "checklist": checklist,
            }
            return StrategyResult(SignalAction.HOLD, "Pattern not met", metadata)

        checklist["pattern"].update(
            {
                "side": candidate.side.value,
                "gap_start_index": candidate.gap_start_index,
                "gap_end_index": candidate.gap_end_index,
                "gap_count": candidate.gap_count,
                "gap_body_sizes": [round(value, 5) for value in candidate.gap_body_sizes],
                "gap_raw_sum": round(diagnostics.gap_raw_sum, 5),
                "original_gap": round(candidate.original_gap, 5),
                "absolute_gap": round(candidate.original_gap, 5),
                "overlap_removed": round(diagnostics.overlap_removed, 5),
                "shadow_overlap_removed": round(diagnostics.shadow_overlap_removed, 5),
                "gap_anchor_index": diagnostics.gap_anchor_index,
                "gap_anchor_price": (
                    round(diagnostics.gap_anchor_price, 5)
                    if diagnostics.gap_anchor_price is not None
                    else None
                ),
                "gap_merged_ranges": [[round(low, 5), round(high, 5)] for low, high in diagnostics.merged_ranges],
                "required_gap_threshold": round(diagnostics.required_gap_threshold, 5),
                "opposite_spike": round(candidate.opposite_spike, 5),
                "confirmation_subtraction_total": round(candidate.confirmation_subtraction_total, 5),
                "retained_gap": round(candidate.retained_gap, 5),
                "retained_min_required": round(diagnostics.retained_min_required, 5),
                "confirmation_time": candidate.confirmation_time,
            }
        )

        if self._invalidated_confirmation_time is not None and candidate.confirmation_time == self._invalidated_confirmation_time:
            self.state = STATE_WAIT_TREND
            checklist["state"] = self.state
            checklist["log"].append("Confirmation invalidated after direction change")
            metadata = {
                "ema_60d": ema_last,
                "ema_period": cfg.ema_long,
                "ema_timeframe": self.get_param("timeframe", "M1"),
                "plan": None,
                "checklist": checklist,
            }
            return StrategyResult(SignalAction.HOLD, "Direction changed", metadata)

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

        side = candidate.side
        confirmation_open = opens[i]
        confirmation_close = closes[i]
        confirmation_low = lows[i]
        confirmation_high = highs[i]
        confirmation_body_low = min(confirmation_open, confirmation_close)
        confirmation_body_high = max(confirmation_open, confirmation_close)
        checklist["pattern"]["confirmation_body_low"] = round(confirmation_body_low, 5)
        checklist["pattern"]["confirmation_body_high"] = round(confirmation_body_high, 5)
        checklist["pattern"]["confirmation_shadow_low"] = round(confirmation_low, 5)
        checklist["pattern"]["confirmation_shadow_high"] = round(confirmation_high, 5)
        checklist["pattern"]["hold_rule"] = (
            "live ask > confirmation shadow high" if side == SignalAction.BUY else "live bid < confirmation shadow low"
        )
        if hold_seconds <= 0:
            self._clear_pending_entry()
            checklist["pattern"]["hold_condition_met"] = "SKIPPED"
            checklist["pattern"]["hold_candle_time"] = None
            checklist["pattern"]["hold_elapsed_seconds"] = 0.0
            checklist["pattern"]["hold_started_at_utc"] = None
            checklist["log"].append("Post-confirmation shadow hold disabled (0s)")
        else:
            pending = self._pending_entry
            if (
                pending is None
                or pending.get("confirmation_time") != candidate.confirmation_time
                or pending.get("side") != candidate.side.value
            ):
                pending = {
                    "confirmation_time": candidate.confirmation_time,
                    "side": candidate.side.value,
                    "hold_started_at_utc": None,
                    "hold_candle_time": None,
                }
                self._pending_entry = pending

            current_candle = rates[-1] if rates else closed_candles[-1]
            current_candle_time = _candle_time(current_candle)

            if current_candle_time <= candidate.confirmation_time:
                self.state = STATE_WAIT_TREND
                checklist["state"] = self.state
                checklist["log"].append("Waiting for post-confirmation candle")
                metadata = {
                    "ema_60d": ema_last,
                    "ema_period": cfg.ema_long,
                    "ema_timeframe": self.get_param("timeframe", "M1"),
                    "plan": None,
                    "checklist": checklist,
                }
                return StrategyResult(SignalAction.HOLD, "Waiting post-confirmation candle", metadata)

            hold_live_price = ask if side == SignalAction.BUY else bid
            hold_condition_met = hold_live_price > confirmation_high if side == SignalAction.BUY else hold_live_price < confirmation_low
            checklist["pattern"]["hold_live_price"] = round(hold_live_price, 5)
            checklist["pattern"]["hold_condition_met"] = hold_condition_met
            checklist["pattern"]["hold_candle_time"] = current_candle_time

            hold_candle_time = pending.get("hold_candle_time")
            if hold_candle_time is None:
                pending["hold_candle_time"] = current_candle_time
                hold_candle_time = current_candle_time
                checklist["pattern"]["hold_candle_time"] = current_candle_time
            elif int(hold_candle_time) != current_candle_time:
                self._mark_confirmation_invalid(candidate.confirmation_time)
                self.state = STATE_WAIT_TREND
                checklist["state"] = self.state
                checklist["log"].append("Post-confirmation candle changed before hold completed")
                metadata = {
                    "ema_60d": ema_last,
                    "ema_period": cfg.ema_long,
                    "ema_timeframe": self.get_param("timeframe", "M1"),
                    "plan": None,
                    "checklist": checklist,
                }
                return StrategyResult(SignalAction.HOLD, "Direction changed", metadata)

            if not hold_condition_met:
                pending["hold_started_at_utc"] = None
                self.state = STATE_WAIT_TREND
                checklist["state"] = self.state
                checklist["pattern"]["hold_elapsed_seconds"] = 0.0
                checklist["pattern"]["hold_started_at_utc"] = None
                if side == SignalAction.BUY:
                    checklist["log"].append("Waiting for live ask above confirmation shadow high")
                else:
                    checklist["log"].append("Waiting for live bid below confirmation shadow low")
                metadata = {
                    "ema_60d": ema_last,
                    "ema_period": cfg.ema_long,
                    "ema_timeframe": self.get_param("timeframe", "M1"),
                    "plan": None,
                    "checklist": checklist,
                }
                return StrategyResult(SignalAction.HOLD, "Waiting confirmation shadow hold", metadata)

            now_utc = datetime.now(timezone.utc)
            hold_started_at_utc = pending.get("hold_started_at_utc")
            if not isinstance(hold_started_at_utc, datetime):
                hold_started_at_utc = now_utc
                pending["hold_started_at_utc"] = hold_started_at_utc
            hold_elapsed = (now_utc - hold_started_at_utc).total_seconds()
            checklist["pattern"]["hold_elapsed_seconds"] = round(hold_elapsed, 3)
            checklist["pattern"]["hold_started_at_utc"] = hold_started_at_utc.isoformat()

            if hold_elapsed < hold_seconds:
                self.state = STATE_WAIT_TREND
                checklist["state"] = self.state
                checklist["log"].append(f"Holding confirmation shadow condition ({hold_elapsed:.1f}/{hold_seconds}s)")
                metadata = {
                    "ema_60d": ema_last,
                    "ema_period": cfg.ema_long,
                    "ema_timeframe": self.get_param("timeframe", "M1"),
                    "plan": None,
                    "checklist": checklist,
                }
                return StrategyResult(SignalAction.HOLD, "Waiting hold seconds", metadata)

        if self.last_signal_candle_time is not None and candidate.confirmation_time == self.last_signal_candle_time:
            checklist["log"].append("Signal already used for this confirmation candle")
            metadata = {
                "ema_60d": ema_last,
                "ema_period": cfg.ema_long,
                "ema_timeframe": self.get_param("timeframe", "M1"),
                "plan": None,
                "checklist": checklist,
            }
            return StrategyResult(SignalAction.HOLD, "Already signaled", metadata)

        if balance is None or balance <= 0:
            checklist["log"].append("Balance unavailable")
            metadata = {
                "ema_60d": ema_last,
                "ema_period": cfg.ema_long,
                "ema_timeframe": self.get_param("timeframe", "M1"),
                "plan": None,
                "checklist": checklist,
            }
            return StrategyResult(SignalAction.HOLD, "Balance unavailable", metadata)

        side = candidate.side
        entry_price = ask if side == SignalAction.BUY else bid
        extended_gap_indices = self._collect_gap_indices_until_opposite(
            opens=opens,
            closes=closes,
            side=side,
            start_idx=i - 1,
        )
        extended_gap_anchor_index, extended_gap_anchor_price = self._gap_anchor_from_prior_opposite(
            indices=extended_gap_indices,
            opens=opens,
            closes=closes,
            highs=highs,
            lows=lows,
            side=side,
        )
        (
            _extended_gap_body_sizes,
            _extended_gap_body_ranges,
            _extended_gap_merged_ranges,
            _extended_gap_raw_sum,
            extended_gap_absolute,
            _extended_gap_overlap_removed,
            _extended_gap_shadow_overlap_removed,
        ) = self._gap_metrics_from_indices(
            indices=extended_gap_indices,
            opens=opens,
            closes=closes,
            highs=highs,
            lows=lows,
            side=side,
            gap_directional_shadow_overlap=gap_directional_shadow_overlap,
            gap_anchor_price=extended_gap_anchor_price,
        )

        dynamic_sl_mode = str(cfg.dynamic_sl_mode).strip().lower()
        if dynamic_sl_mode not in {"confirmation_shadow", "gap_percent"}:
            dynamic_sl_mode = "confirmation_shadow"
        dynamic_sl_gap_percent = max(0.0, float(cfg.dynamic_sl_gap_percent))

        sl_target_usd = balance * cfg.sl_balance_pct
        tp_target_mode = "balance_pct"
        tp_target_usd: Optional[float]
        if cfg.use_dynamic_sl_distance and dynamic_sl_mode == "gap_percent":
            # In gap-percent mode, TP uses the same distance as SL (from gap%), not USD targeting.
            tp_target_mode = "gap_percent_distance"
            tp_target_usd = None
        elif cfg.use_dynamic_sl_distance:
            tp_target_usd = sl_target_usd * (1.0 + max(0.0, float(cfg.tp_percent_more_when_sl_dynamic)))
            tp_target_mode = "sl_usd_plus_pct"
        else:
            tp_target_usd = balance * cfg.tp_balance_pct
        if sl_target_usd <= 0 or (tp_target_usd is not None and tp_target_usd <= 0):
            checklist["log"].append("Invalid SL/TP balance percent")
            metadata = {
                "ema_60d": ema_last,
                "ema_period": cfg.ema_long,
                "ema_timeframe": self.get_param("timeframe", "M1"),
                "plan": None,
                "checklist": checklist,
            }
            return StrategyResult(SignalAction.HOLD, "Invalid SL/TP", metadata)

        sl_distance_mode = "fixed"
        sl_gap_source = "entry_window"
        sl_gap_used_index = candidate.original_gap
        confirmation_extreme_price: Optional[float] = None
        dynamic_sl_price: Optional[float] = None
        if cfg.use_dynamic_sl_distance:
            if dynamic_sl_mode == "gap_percent":
                sl_distance_mode = "dynamic_gap_percent"
                sl_gap_source = "extended_until_opposite"
                sl_gap_used_index = extended_gap_absolute
                sl_distance_index = sl_gap_used_index * (dynamic_sl_gap_percent / 100.0)
            else:
                sl_distance_mode = "dynamic_confirmation_shadow"
                if side == SignalAction.SELL:
                    confirmation_extreme_price = highs[i]
                    # For SELL, anchor SL at confirmation high shadow.
                    dynamic_sl_price = confirmation_extreme_price
                else:
                    confirmation_extreme_price = lows[i]
                    # For BUY, anchor SL at confirmation low shadow.
                    dynamic_sl_price = confirmation_extreme_price
                sl_distance_index = abs(entry_price - dynamic_sl_price)
        else:
            if cfg.sl_points_target <= 0:
                checklist["log"].append("Invalid SL points target")
                metadata = {
                    "ema_60d": ema_last,
                    "ema_period": cfg.ema_long,
                    "ema_timeframe": self.get_param("timeframe", "M1"),
                    "plan": None,
                    "checklist": checklist,
                }
                return StrategyResult(SignalAction.HOLD, "Invalid SL points target", metadata)
            sl_distance_index = cfg.sl_points_target * point_size

        if sl_distance_index <= 0:
            checklist["log"].append("Invalid SL distance")
            metadata = {
                "ema_60d": ema_last,
                "ema_period": cfg.ema_long,
                "ema_timeframe": self.get_param("timeframe", "M1"),
                "plan": None,
                "checklist": checklist,
            }
            return StrategyResult(SignalAction.HOLD, "Invalid SL distance", metadata)

        value_per_index_point = symbol_cfg.value_per_index_point_per_lot_usd
        if value_per_index_point <= 0:
            checklist["log"].append("Invalid point value")
            metadata = {
                "ema_60d": ema_last,
                "ema_period": cfg.ema_long,
                "ema_timeframe": self.get_param("timeframe", "M1"),
                "plan": None,
                "checklist": checklist,
            }
            return StrategyResult(SignalAction.HOLD, "Invalid point value", metadata)

        commission_per_lot = max(0.0, cfg.commission_per_lot_usd)
        loss_per_lot_usd = (sl_distance_index * value_per_index_point) + commission_per_lot
        if loss_per_lot_usd <= 0:
            checklist["log"].append("Invalid loss per lot")
            metadata = {
                "ema_60d": ema_last,
                "ema_period": cfg.ema_long,
                "ema_timeframe": self.get_param("timeframe", "M1"),
                "plan": None,
                "checklist": checklist,
            }
            return StrategyResult(SignalAction.HOLD, "Invalid loss per lot", metadata)

        lots = sl_target_usd / loss_per_lot_usd
        if lots <= 0:
            checklist["log"].append("Invalid lot size")
            metadata = {
                "ema_60d": ema_last,
                "ema_period": cfg.ema_long,
                "ema_timeframe": self.get_param("timeframe", "M1"),
                "plan": None,
                "checklist": checklist,
            }
            return StrategyResult(SignalAction.HOLD, "Invalid lot size", metadata)
        if lots < cfg.min_lot:
            checklist["log"].append("Lot below minimum for risk target")
            metadata = {
                "ema_60d": ema_last,
                "ema_period": cfg.ema_long,
                "ema_timeframe": self.get_param("timeframe", "M1"),
                "plan": None,
                "checklist": checklist,
            }
            return StrategyResult(SignalAction.HOLD, "Lot below minimum", metadata)

        commission_total = commission_per_lot * lots
        if cfg.use_dynamic_sl_distance and dynamic_sl_mode == "gap_percent":
            tp_multiplier = 1.0 + max(0.0, float(cfg.tp_percent_more_when_sl_dynamic))
            tp_distance_index = sl_distance_index * tp_multiplier
            tp_target_usd_effective = (tp_distance_index * value_per_index_point * lots) - commission_total
            tp_target_mode = "gap_percent_distance_plus_tp_pct"
        else:
            # mypy/linters: tp_target_usd must be set in non-gap-percent modes.
            tp_target_usd_value = float(tp_target_usd or 0.0)
            tp_distance_index = (tp_target_usd_value + commission_total) / (value_per_index_point * lots)
            tp_target_usd_effective = tp_target_usd_value
        if tp_distance_index <= 0:
            checklist["log"].append("Invalid TP distance")
            metadata = {
                "ema_60d": ema_last,
                "ema_period": cfg.ema_long,
                "ema_timeframe": self.get_param("timeframe", "M1"),
                "plan": None,
                "checklist": checklist,
            }
            return StrategyResult(SignalAction.HOLD, "Invalid TP distance", metadata)

        tp_distance = tp_distance_index
        if dynamic_sl_price is not None:
            sl_price = dynamic_sl_price
            sl_distance = abs(entry_price - sl_price)
            if (side == SignalAction.BUY and sl_price >= entry_price) or (
                side == SignalAction.SELL and sl_price <= entry_price
            ):
                checklist["log"].append("Dynamic SL level invalid for entry side")
                metadata = {
                    "ema_60d": ema_last,
                    "ema_period": cfg.ema_long,
                    "ema_timeframe": self.get_param("timeframe", "M1"),
                    "plan": None,
                    "checklist": checklist,
                }
                return StrategyResult(SignalAction.HOLD, "Invalid dynamic SL level", metadata)
            if side == SignalAction.BUY:
                tp_price = entry_price + tp_distance
            else:
                tp_price = entry_price - tp_distance
        else:
            sl_distance = sl_distance_index
            if side == SignalAction.BUY:
                sl_price = entry_price - sl_distance
                tp_price = entry_price + tp_distance
            else:
                sl_price = entry_price + sl_distance
                tp_price = entry_price - tp_distance

        sl_points = sl_distance / point_size
        tp_points = tp_distance / point_size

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
            "tp_points": round(tp_points, 2),
            "sl_usd": round(sl_target_usd, 2),
            "tp_usd": round(tp_target_usd_effective, 2),
            "tp_target_mode": tp_target_mode,
            "tp_percent_more_when_sl_dynamic": round(max(0.0, float(cfg.tp_percent_more_when_sl_dynamic)), 4),
            "sl_distance_mode": sl_distance_mode,
            "sl_gap_source": sl_gap_source,
            "entry_gap_absolute": round(candidate.original_gap, 4),
            "sl_gap_absolute_used": round(sl_gap_used_index, 4),
            "extended_gap_count": len(extended_gap_indices),
            "extended_gap_indices": extended_gap_indices,
            "extended_gap_anchor_index": extended_gap_anchor_index,
            "extended_gap_anchor_price": (
                round(extended_gap_anchor_price, 5) if extended_gap_anchor_price is not None else None
            ),
            "dynamic_sl_mode": dynamic_sl_mode if cfg.use_dynamic_sl_distance else "disabled",
            "dynamic_sl_gap_percent": round(dynamic_sl_gap_percent, 4) if cfg.use_dynamic_sl_distance else None,
            "confirmation_extreme_price": round(confirmation_extreme_price, 5) if confirmation_extreme_price is not None else None,
            "commission_total": round(commission_total, 2),
            "sl_distance_index": round(sl_distance_index, 4),
            "tp_distance_index": round(tp_distance_index, 4),
            "loss_per_lot_usd": round(loss_per_lot_usd, 4),
            "lots": round(lots, 2),
        }
        checklist["state"] = STATE_READY_TO_TRADE
        checklist["log"].append("Trade ready with balance % SL/TP")

        self.state = STATE_TRADE_PLACED
        self._clear_pending_entry()
        self.last_signal_candle_time = candidate.confirmation_time
        metadata = {
            "ema_60d": ema_last,
            "ema_period": cfg.ema_long,
            "ema_timeframe": self.get_param("timeframe", "M1"),
            "plan": plan.__dict__,
            "checklist": checklist,
        }
        return StrategyResult(side, plan.reason, metadata)
