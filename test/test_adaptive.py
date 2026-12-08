"""Adaptive strategy: model decisions, GapFade priority, and live/training feature parity."""

from __future__ import annotations

import logging
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import numpy as np

from core.models import SignalAction
from core.strategies import adaptive_model as am
from core.strategies.adaptive import AdaptiveStrategy

NY = ZoneInfo("America/New_York")


class FixedModel:
    def __init__(self, value: float):
        self.value = value

    def predict(self, x):
        return np.full(len(x), self.value)


def model(buy: float, sell: float) -> dict:
    return {
        "buy": FixedModel(buy),
        "sell": FixedModel(sell),
        "threshold_points": 1.0,
        "tp_atr": 1.0,
        "sl_atr": 2.0,
        "hold_bars": 12,
        "train_days": 40,
        "per_day": 12,
        "trained_utc": "2026-12-09T00:00:00+00:00",
        "samples": 1000,
    }


def rates(end_ny: datetime, count: int = 400) -> list[dict]:
    rng = np.random.default_rng(1)
    price = 50000.0
    out = []
    for k in range(count):
        t = end_ny - timedelta(minutes=5 * (count - 1 - k))
        move = float(rng.normal(0, 8))
        o, c = price, price + move
        out.append(
            {
                "time": int(t.astimezone(UTC).timestamp()),
                "open": o,
                "high": max(o, c) + 3,
                "low": min(o, c) - 3,
                "close": c,
                "tick_volume": 100 + k % 7,
            }
        )
        price = c
    return out


class Tick:
    bid = 50000.0
    ask = 50003.0


def strategy(now_ny: datetime, **extra) -> AdaptiveStrategy:
    params = {
        "now_utc": now_ny.astimezone(UTC),
        "scheduler_open": True,
        "open_positions": 0,
        "balance": 1000.0,
        "adaptive_lots": 0.01,
        **extra,
    }
    return AdaptiveStrategy("US30", params, logging.getLogger("test"))


class AdaptiveTests(unittest.TestCase):
    # A Tuesday at 11:00:30 New York: inside a candle's first two minutes.
    live = datetime(2026, 12, 8, 11, 0, tzinfo=NY)
    now = live + timedelta(seconds=30)

    def run_with(self, m, now=None, **extra):
        now = now or self.now
        with patch.object(am, "load_model", return_value=m):
            return strategy(now, **extra).evaluate(rates(self.live), Tick())

    def test_buys_when_buy_edge_clears_threshold(self):
        result = self.run_with(model(4.0, -2.0))
        self.assertEqual(result.action, SignalAction.BUY)
        plan = result.metadata["plan"]
        self.assertEqual(plan["lots"], 0.01)
        self.assertTrue(plan["skip_jev"])
        self.assertEqual(plan["entry"], Tick.ask)
        self.assertLess(plan["sl"], plan["entry"])
        self.assertGreater(plan["tp"], plan["entry"])
        self.assertAlmostEqual(plan["stop_distance"], 2 * plan["tp_distance"], places=1)
        self.assertEqual(plan["max_hold_minutes"], 60)

    def test_sells_when_sell_edge_is_larger(self):
        result = self.run_with(model(1.5, 3.0))
        self.assertEqual(result.action, SignalAction.SELL)
        plan = result.metadata["plan"]
        self.assertEqual(plan["entry"], Tick.bid)
        self.assertGreater(plan["sl"], plan["entry"])

    def test_holds_without_edge(self):
        result = self.run_with(model(0.5, 0.2))
        self.assertEqual(result.action, SignalAction.HOLD)
        self.assertEqual(result.metadata["checklist"]["state"], "NO_EDGE")

    def test_holds_late_in_candle(self):
        result = self.run_with(model(4.0, -2.0), now=self.live + timedelta(minutes=3))
        self.assertEqual(result.action, SignalAction.HOLD)

    def test_stays_flat_before_the_gap_trade(self):
        live = datetime(2026, 12, 8, 9, 0, tzinfo=NY)
        with patch.object(am, "load_model", return_value=model(4.0, -2.0)):
            result = strategy(live + timedelta(seconds=30)).evaluate(
                rates(live), Tick()
            )
        self.assertEqual(result.metadata["checklist"]["state"], "WAIT_GAPFADE")

    def test_holds_with_open_position_or_zero_quote(self):
        self.assertEqual(
            self.run_with(model(4.0, -2.0), open_positions=1).action, SignalAction.HOLD
        )

        class Zero:
            bid = 0.0
            ask = 0.0

        with patch.object(am, "load_model", return_value=model(4.0, -2.0)):
            result = strategy(self.now).evaluate(rates(self.live), Zero())
        self.assertEqual(result.action, SignalAction.HOLD)

    def test_one_signal_per_candle(self):
        with patch.object(am, "load_model", return_value=model(4.0, -2.0)):
            s = strategy(self.now)
            first = s.evaluate(rates(self.live), Tick())
            second = s.evaluate(rates(self.live), Tick())
        self.assertEqual(first.action, SignalAction.BUY)
        self.assertEqual(second.action, SignalAction.HOLD)

    def test_live_features_match_training_rows(self):
        bars = rates(self.live)
        closed = bars[:-1]
        minutes = np.array(
            [
                datetime.fromtimestamp(b["time"], UTC).astimezone(NY).hour * 60
                + datetime.fromtimestamp(b["time"], UTC).astimezone(NY).minute
                for b in closed
            ]
        )
        cols = [
            np.array([b[k] for b in closed], dtype=float)
            for k in ("open", "high", "low", "close", "tick_volume")
        ]
        full = am.feature_matrix(*cols, minutes)
        s = strategy(self.now)
        view = s._read_market(closed, model(0, 0))
        live = np.array([view["features"][n] for n in am.FEATURES])
        np.testing.assert_allclose(live, np.round(full[-1], 4), atol=1e-3)


if __name__ == "__main__":
    unittest.main()
