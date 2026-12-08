"""Market-reading model for the Adaptive strategy.

Every closed 5-minute bar is described by 19 numbers: recent returns over 1-48 bars,
volatility regime (short vs long ATR), tick-volume surge, candle shape, distance from a
rolling VWAP, EMA trend and slope, position in the 1-hour range, time of day and spread.
Two gradient-boosted regressors predict the points a buy and a sell would make with a
target and stop sized in ATRs and a time exit, after OANDA's spread and slippage.
tools/train_adaptive.py searches those settings walk-forward, trains on the most recent
days and saves the model; the live strategy loads it. ``feature_matrix`` feeds both, so
training and live decisions always see identical inputs.
"""

from __future__ import annotations

import json
import math
import pickle
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np

NEW_YORK_ZONE = ZoneInfo("America/New_York")
MODEL_PATH = Path("data/research/adaptive_model.pkl")
REPORT_PATH = Path("data/research/adaptive_evidence.json")
SLIPPAGE = 0.5
DAILY_BREAK = (16 * 60 + 50, 18 * 60 + 5)  # New York minutes with no new entries
FEATURES = [
    "ret_1",
    "ret_3",
    "ret_6",
    "ret_12",
    "ret_48",
    "atr_regime",
    "volume_surge",
    "volume_surge_6",
    "body",
    "upper_wick",
    "lower_wick",
    "vwap_distance",
    "ema_trend",
    "ema_slope",
    "range_position",
    "hour_sin",
    "hour_cos",
    "spread_over_atr",
    "atr_points",
]
WARMUP = 300  # bars before the 288-bar averages are defined


def spread_at(ny_minute: int) -> float:
    """Typical OANDA US30 spread in index points by New York minute of day."""
    if 9 * 60 + 30 <= ny_minute < 14 * 60 + 30:
        return 3.5
    if 14 * 60 + 30 <= ny_minute < 16 * 60:
        return 2.5
    return 4.0


def _roll_mean(x: np.ndarray, window: int) -> np.ndarray:
    out = np.full(len(x), np.nan)
    if len(x) >= window:
        c = np.cumsum(np.insert(x, 0, 0.0))
        out[window - 1 :] = (c[window:] - c[:-window]) / window
    return out


def _ema(x: np.ndarray, span: int) -> np.ndarray:
    alpha = 2.0 / (span + 1)
    out = np.empty_like(x)
    if len(x):
        out[0] = x[0]
        for i in range(1, len(x)):
            out[i] = alpha * x[i] + (1 - alpha) * out[i - 1]
    return out


def _lag(x: np.ndarray, k: int) -> np.ndarray:
    out = np.full(len(x), np.nan)
    if k < len(x):
        out[k:] = x[:-k]
    return out


def _rolling_extreme(x: np.ndarray, window: int, fn) -> np.ndarray:
    out = np.full(len(x), np.nan)
    if len(x) >= window:
        view = np.lib.stride_tricks.sliding_window_view(x, window)
        out[window - 1 :] = fn(view, axis=1)
    return out


def feature_matrix(
    o: np.ndarray,
    h: np.ndarray,
    low: np.ndarray,
    c: np.ndarray,
    volume: np.ndarray,
    ny_minute: np.ndarray,
) -> np.ndarray:
    """Row j describes the market after bar j closed (no look-ahead)."""
    o, h, low, c = (np.asarray(a, dtype=float) for a in (o, h, low, c))
    v = np.maximum(np.asarray(volume, dtype=float), 1.0)
    minute = np.asarray(ny_minute, dtype=float)
    prev_close = np.concatenate([[c[0]], c[:-1]]) if len(c) else c
    tr = np.maximum(h - low, np.maximum(abs(h - prev_close), abs(low - prev_close)))
    atr = _roll_mean(tr, 14)
    atr_long = _roll_mean(tr, 288)
    typical = (h + low + c) / 3
    vwap = _roll_mean(typical * v, 288) / _roll_mean(v, 288)
    vol_mean = _roll_mean(v, 288)
    e20, e60 = _ema(c, 20), _ema(c, 60)
    hi12 = _rolling_extreme(h, 12, np.max)
    lo12 = _rolling_extreme(low, 12, np.min)
    span = np.maximum(h - low, 1e-9)
    spread = np.array([spread_at(int(m)) for m in minute])
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.column_stack(
            [
                (c - _lag(c, 1)) / atr,
                (c - _lag(c, 3)) / atr,
                (c - _lag(c, 6)) / atr,
                (c - _lag(c, 12)) / atr,
                (c - _lag(c, 48)) / atr,
                atr / atr_long,
                v / vol_mean,
                _roll_mean(v, 6) / vol_mean,
                (c - o) / span,
                (h - np.maximum(o, c)) / span,
                (np.minimum(o, c) - low) / span,
                (c - vwap) / atr,
                (e20 - e60) / atr,
                (e20 - _lag(e20, 6)) / atr,
                (c - lo12) / np.maximum(hi12 - lo12, 1e-9),
                np.sin(2 * np.pi * minute / 1440),
                np.cos(2 * np.pi * minute / 1440),
                spread / atr,
                atr,
            ]
        )


def tradable(ny_minute: np.ndarray, prev_minute: np.ndarray) -> np.ndarray:
    """Bars that directly follow the previous 5-minute bar, outside the daily break."""
    follows = (np.asarray(ny_minute) - np.asarray(prev_minute)) % 1440 == 5
    lo, hi = DAILY_BREAK
    return follows & ~((ny_minute >= lo) & (ny_minute < hi))


def regressor():
    from sklearn.ensemble import HistGradientBoostingRegressor

    return HistGradientBoostingRegressor(
        max_iter=200,
        learning_rate=0.05,
        max_leaf_nodes=15,
        min_samples_leaf=200,
        l2_regularization=1.0,
    )


def save(model: dict[str, Any], path: Path = MODEL_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(pickle.dumps(model))
    tmp.replace(path)


_cache: tuple[float, dict[str, Any] | None] = (0.0, None)


def load_model(path: Path = MODEL_PATH) -> dict[str, Any] | None:
    """The trained model, re-read whenever the daily retrain replaces the file."""
    global _cache
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    if _cache[0] != mtime:
        try:
            _cache = (mtime, pickle.loads(path.read_bytes()))
        except (OSError, pickle.UnpicklingError, EOFError, AttributeError):
            _cache = (mtime, None)
    return _cache[1]


def load_report(path: Path = REPORT_PATH) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def predict(model: dict[str, Any], features: np.ndarray) -> tuple[float, float]:
    row = np.asarray(features, dtype=float)[None, :]
    return float(model["buy"].predict(row)[0]), float(model["sell"].predict(row)[0])


def edge_score(points: float, distance: float) -> float:
    """Predicted points as a 0-1 score for the dashboard and the execution log."""
    scale = max(distance, 1.0) / 2
    return 1.0 / (1.0 + math.exp(-points / scale))
