"""Adaptive: GapFade at the New York open, a market-reading model the rest of the time.

GapFade keeps priority: from one hold period before 09:30 New York until its entry window
closes, the model stays flat so the account is free for the gap trade. At every other
5-minute bar while the market is open, the model (core/strategies/adaptive_model.py)
reads the last closed bars and predicts the points a buy and a sell would make. It trades
the better side when the prediction clears the threshold the training set for about
``per_day`` trades a day. Target and stop are ATR multiples, so they widen and shrink with
volatility. The model is retrained daily on the most recent days.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np

from ..models import MAX_TRADE_RISK_PCT, SignalAction
from . import adaptive_model as am
from .base import Strategy, StrategyResult
from .gapfade import CASH_OPEN, NEW_YORK, GapFadeStrategy, _bar_time, _tick_value


def ny_minute(stamp: int) -> int:
    local = datetime.fromtimestamp(stamp, UTC).astimezone(NEW_YORK)
    return local.hour * 60 + local.minute


class AdaptiveStrategy(Strategy):
    def __init__(self, symbol: str, params: dict[str, Any], logger):
        super().__init__(symbol, params, logger)
        self.gapfade = GapFadeStrategy(symbol, params, logger)
        self.state = "WAIT"
        self.signalled_bars: set[int] = set()
        self._cache: tuple[int, dict[str, Any]] | None = None

    @classmethod
    def required_lookback(cls, params: dict[str, Any]) -> int:
        return max(GapFadeStrategy.required_lookback(params), am.WARMUP + 60)

    def _read_market(
        self, closed: list[dict[str, Any]], model: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Model view of the last closed bar, cached until a new bar closes."""
        last = _bar_time(closed[-1])
        stamp = model.get("trained_utc", "")
        if (
            self._cache
            and self._cache[0] == last
            and self._cache[1].get("model") == stamp
        ):
            return self._cache[1]
        bars = closed[-(am.WARMUP + 50) :]
        minutes = np.array([ny_minute(_bar_time(b)) for b in bars])
        raw = am.feature_matrix(
            np.array([float(b["open"]) for b in bars]),
            np.array([float(b["high"]) for b in bars]),
            np.array([float(b["low"]) for b in bars]),
            np.array([float(b["close"]) for b in bars]),
            np.array([float(b.get("tick_volume") or 0.0) for b in bars]),
            minutes,
        )
        features = raw[-1]
        if not np.all(np.isfinite(features)) or features[-1] <= 0:
            return None
        buy, sell = am.predict(model, features)
        view = {
            "model": stamp,
            "features": {
                n: round(float(v), 4)
                for n, v in zip(am.FEATURES, features, strict=True)
            },
            "atr": float(features[-1]),
            "buy_points": round(buy, 2),
            "sell_points": round(sell, 2),
            "last_minute": int(minutes[-1]),
        }
        self._cache = (last, view)
        return view

    def evaluate(self, rates: list[dict[str, Any]], tick) -> StrategyResult:
        self.gapfade.params = self.params
        gap = self.gapfade.evaluate(rates, tick)
        gap_checklist = gap.metadata.get("checklist") or {}
        if gap.action in (SignalAction.BUY, SignalAction.SELL):
            gap_checklist["source"] = "gapfade"
            return gap

        model = am.load_model()
        now: datetime = self.params.get("now_utc") or datetime.now(UTC)
        lots = float(self.params.get("adaptive_lots", 0.01))
        entry_seconds = int(self.params.get("adaptive_entry_seconds", 120))
        checklist: dict[str, Any] = {
            "strategy": "adaptive",
            "state": self.state,
            "gapfade": gap_checklist,
            "model": {
                "trained_utc": model.get("trained_utc") if model else None,
                "samples": model.get("samples") if model else None,
                "threshold_points": round(model.get("threshold_points", 0.0), 2)
                if model
                else None,
                "settings": {
                    k: model.get(k)
                    for k in ("tp_atr", "sl_atr", "hold_bars", "train_days", "per_day")
                }
                if model
                else None,
                "evidence": (am.load_report() or {}).get("best"),
            },
            "trade": {},
            "log": [],
        }

        def hold(reason: str, state: str) -> StrategyResult:
            self.state = state
            checklist["state"] = state
            checklist["log"].append(reason)
            return StrategyResult(
                SignalAction.HOLD, reason, {"plan": None, "checklist": checklist}
            )

        if int(self.params.get("open_positions", 0) or 0) > 0:
            return hold(
                "In a trade: waiting for target, stop or time exit", "POSITION_OPEN"
            )
        if not self.params.get("scheduler_open", False):
            return hold(
                "Market closed or entries paused by the scheduler", "WAIT_SCHEDULER"
            )
        if model is None:
            return hold(
                "Model not trained yet: run tools/train_adaptive.py", "NO_MODEL"
            )
        if len(rates) < am.WARMUP + 2:
            return hold("Loading candles", "WAIT")

        hold_minutes = int(model["hold_bars"]) * 5
        now_ny = now.astimezone(NEW_YORK)
        open_at = datetime.combine(now_ny.date(), CASH_OPEN, NEW_YORK)
        quiet_from = open_at - timedelta(minutes=hold_minutes + 5)
        quiet_to = open_at + timedelta(minutes=self.gapfade_window_minutes())
        if now_ny.weekday() < 5 and quiet_from <= now_ny < quiet_to:
            return hold(
                "Keeping the account free for the 09:30 gap trade", "WAIT_GAPFADE"
            )

        live, closed = rates[-1], rates[:-1]
        bar = _bar_time(live)
        if bar in self.signalled_bars:
            return hold("Signal already sent for this candle", "SIGNAL_SENT")
        if now.timestamp() - bar > entry_seconds:
            return hold("Waiting for the next candle to open", "WAIT_BAR")
        live_minute = ny_minute(bar)
        view = self._read_market(closed, model)
        if view is None:
            return hold("Not enough clean candles to read the market", "WAIT")
        if not am.tradable(np.array([live_minute]), np.array([view["last_minute"]]))[0]:
            return hold("Candle gap or daily break: no entry", "WAIT_BAR")
        checklist["model"].update(
            {k: view[k] for k in ("buy_points", "sell_points", "atr", "features")}
        )
        buy = view["buy_points"] >= view["sell_points"]
        best = max(view["buy_points"], view["sell_points"])
        if best <= model["threshold_points"]:
            return hold(
                f"No edge on this candle (best {best:+.1f} pts, needs "
                f"{model['threshold_points']:+.1f})",
                "NO_EDGE",
            )

        bid, ask = _tick_value(tick, "bid"), _tick_value(tick, "ask")
        if bid <= 0 or ask <= 0 or ask < bid:
            return hold(
                "No valid quote: never trade on a zero bid or ask", "WAIT_QUOTE"
            )
        atr = view["atr"]
        tp_dist = float(model["tp_atr"]) * atr
        sl_dist = float(model["sl_atr"]) * atr
        if ask - bid > 0.5 * tp_dist:
            return hold("Spread too wide for this candle's target", "WAIT_QUOTE")
        sign = 1.0 if buy else -1.0
        entry = ask if buy else bid
        plan = {
            "side": "BUY" if buy else "SELL",
            "entry": entry,
            "sl": round(entry - sign * sl_dist, 2),
            "tp": round(entry + sign * tp_dist, 2),
            "lots": lots,
            "reason": "Model edge",
            "entry_mode": "adaptive",
            # Do not chase: refuse the fill once price has run 30% of the target away.
            "entry_limit": round(entry + sign * 0.3 * tp_dist, 2),
            "trigger_level": None,
            "target_level": round(entry + sign * tp_dist, 2),
            "stop_distance": round(sl_dist, 2),
            "tp_distance": round(tp_dist, 2),
            "reward_multiple": round(tp_dist / sl_dist, 3),
            "max_reward_multiple": 2.0,
            "breakeven_after_r": 0.0,
            "max_hold_minutes": hold_minutes,
            "max_loss_pct": MAX_TRADE_RISK_PCT,
            "predicted_points": best,
            "model_score": round(am.edge_score(best, tp_dist), 4),
            "skip_jev": True,
            "features": view["features"],
        }
        checklist["trade"] = {
            k: plan[k]
            for k in (
                "side",
                "entry",
                "sl",
                "tp",
                "lots",
                "stop_distance",
                "tp_distance",
            )
        }
        checklist["trade"]["hold_minutes"] = hold_minutes
        self.signalled_bars = {bar}
        self.state = "SIGNAL"
        checklist["state"] = "SIGNAL"
        checklist["log"].append(
            f"{plan['side']} {lots} lot: model expects {best:+.1f} pts"
        )
        return StrategyResult(
            SignalAction(plan["side"]),
            "Model edge",
            {"plan": plan, "checklist": checklist},
        )

    def gapfade_window_minutes(self) -> int:
        return int(self.params.get("entry_window_minutes", 5))
