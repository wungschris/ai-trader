from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from unittest import TestCase

from core.models import SignalAction
from core.strategies.gapchase import (
    PHASE_ARMED,
    PHASE_CONFIRMATION,
    PHASE_GAP,
    GapChaseConfig,
    GapChaseStrategy,
    build_plan,
    detect,
)

PARAMS = {
    "ema_long": 14,
    "atr_period": 5,
    "gap_min_candles": 2,
    "gap_max_candles": 12,
    "gap_min_points": 2.0,
    "gap_atr_multiple": 1.5,
    "confirm_max_candles": 3,
    "confirm_min_retrace": 0.05,
    "confirm_max_retrace": 0.6,
    "entry_mode": "reversal",
    "post_confirmation_hold_seconds": 3,
    "stop_buffer_atr": 0.5,
    "stop_min_points": 0.5,
    "max_loss_pct": 0.003,
    "max_reward_multiple": 2.0,
    "min_reward_multiple": 1.0,
    "max_lot": 0.10,
    "symbol_config": {
        "mt5_point_to_index_point": 0.1,
        "value_per_index_point_per_lot_usd": 1.51,
    },
}


def candle(ts: int, o: float, h: float, l: float, c: float) -> dict:
    return {"time": ts, "open": o, "high": h, "low": l, "close": c}


def history(
    confirmation: list[dict] | None = None, start: int = 1_700_000_000
) -> list[dict]:
    """Quiet warm-up, a three-candle gap down, then the supplied counter candles."""
    bars = []
    ts = start
    for i in range(30):
        bars.append(candle(ts, 100.0, 100.6, 99.4, 100.2 if i % 2 else 99.8))
        ts += 60
    for o, c in ((100.0, 97.0), (97.0, 94.0), (94.0, 91.0)):
        bars.append(candle(ts, o, o + 0.2, c - 0.2, c))
        ts += 60
    for row in confirmation or []:
        bars.append({**row, "time": ts})
        ts += 60
    bars.append(
        candle(
            ts,
            bars[-1]["close"],
            bars[-1]["close"],
            bars[-1]["close"],
            bars[-1]["close"],
        )
    )
    return bars


def arrays(bars: list[dict]):
    closed = bars[:-1]
    return (
        [b["open"] for b in closed],
        [b["high"] for b in closed],
        [b["low"] for b in closed],
        [b["close"] for b in closed],
        [100.0] * len(closed),
        [b["time"] for b in closed],
    )


BOUNCE = candle(0, 91.0, 93.5, 90.5, 93.0)


class DetectTests(TestCase):
    def test_gap_then_weak_bounce_arms_reversal_buy(self):
        cfg = GapChaseConfig.from_params(PARAMS)
        pattern = detect(*arrays(history([BOUNCE])), cfg)
        self.assertEqual(pattern.phase, PHASE_ARMED)
        self.assertEqual(pattern.side, SignalAction.BUY)
        self.assertEqual(pattern.gap_dir, -1)
        self.assertEqual(len(pattern.gap_indices), 3)
        self.assertAlmostEqual(pattern.gap_span, 9.0)
        self.assertAlmostEqual(pattern.confirm_retrace, 2.5 / 9.0)
        self.assertAlmostEqual(pattern.trigger_level, 93.5)
        self.assertAlmostEqual(pattern.invalidation_level, 90.5)
        self.assertLess(pattern.stop_level, 90.5)
        self.assertAlmostEqual(pattern.target_level, 100.0)

    def test_continuation_mode_sells_below_the_pattern_low(self):
        cfg = GapChaseConfig.from_params({**PARAMS, "entry_mode": "continuation"})
        pattern = detect(*arrays(history([BOUNCE])), cfg)
        self.assertEqual(pattern.phase, PHASE_ARMED)
        self.assertEqual(pattern.side, SignalAction.SELL)
        self.assertAlmostEqual(pattern.trigger_level, 90.5)
        self.assertGreater(pattern.stop_level, 93.5)

    def test_deep_or_crossing_counter_move_is_rejected(self):
        cfg = GapChaseConfig.from_params(PARAMS)
        deep = detect(*arrays(history([candle(0, 91.0, 98.0, 90.8, 97.5)])), cfg)
        self.assertEqual(
            (deep.phase, deep.reason), (PHASE_CONFIRMATION, "confirm_too_deep")
        )
        crossed = detect(*arrays(history([candle(0, 91.0, 101.0, 90.8, 100.5)])), cfg)
        self.assertEqual(crossed.reason, "confirm_crossed_ema")
        self.assertIsNone(crossed.side)

    def test_gap_without_counter_candle_stays_in_phase_one(self):
        cfg = GapChaseConfig.from_params(PARAMS)
        pattern = detect(*arrays(history()), cfg)
        self.assertEqual(pattern.phase, PHASE_GAP)
        self.assertEqual(pattern.reason, "gap_ready")
        self.assertTrue(pattern.gap_pass)
        small = detect(
            *arrays(history()),
            GapChaseConfig.from_params({**PARAMS, "gap_min_points": 50.0}),
        )
        self.assertEqual(small.reason, "gap_too_small")

    def test_second_counter_candle_extends_the_confirmation(self):
        cfg = GapChaseConfig.from_params(PARAMS)
        pattern = detect(
            *arrays(history([BOUNCE, candle(0, 93.0, 94.0, 92.0, 92.5)])), cfg
        )
        self.assertEqual(pattern.phase, PHASE_ARMED)
        self.assertEqual(len(pattern.confirm_indices), 2)
        self.assertAlmostEqual(pattern.trigger_level, 94.0)


class PlanTests(TestCase):
    def test_plan_respects_loss_budget_and_reward_cap(self):
        cfg = GapChaseConfig.from_params(PARAMS)
        pattern = detect(*arrays(history([BOUNCE])), cfg)
        plan, note = build_plan(pattern, 93.4, 93.6, 1000.0, cfg, 0.10)
        self.assertEqual(note, "Plan ready")
        stop_distance = plan["entry"] - plan["sl"]
        self.assertLessEqual(plan["tp"] - plan["entry"], 2.0 * stop_distance + 1e-9)
        self.assertLessEqual(plan["lots"] * stop_distance * 1.51, 3.0 + 1e-9)
        self.assertGreaterEqual(plan["lots"], 0.01)
        self.assertLessEqual(plan["tp"], 100.0)
        self.assertEqual(plan["trigger_level"], 93.5)

    def test_plan_rejects_poor_reward_and_wide_stops(self):
        cfg = GapChaseConfig.from_params({**PARAMS, "min_reward_multiple": 2.0})
        pattern = detect(*arrays(history([BOUNCE])), cfg)
        plan, note = build_plan(pattern, 97.0, 97.2, 1000.0, cfg, 0.10)
        self.assertIsNone(plan)
        self.assertIn("Reward", note)
        tiny = GapChaseConfig.from_params(PARAMS)
        plan, note = build_plan(
            detect(*arrays(history([BOUNCE])), tiny), 93.4, 93.6, 1.0, tiny, 0.10
        )
        self.assertIsNone(plan)
        self.assertIn("loss budget", note)

    def test_caps_cannot_be_loosened_by_params(self):
        cfg = GapChaseConfig.from_params(
            {**PARAMS, "max_loss_pct": 0.05, "max_reward_multiple": 5.0}
        )
        self.assertEqual(cfg.max_loss_pct, 0.003)
        self.assertEqual(cfg.max_reward_multiple, 2.0)


class StrategyTests(TestCase):
    def setUp(self):
        self.bars = history([BOUNCE])
        self.now = datetime(2026, 12, 7, 15, 0, tzinfo=UTC)
        self.strategy = GapChaseStrategy("US30", {}, logging.getLogger("test"))

    def params(self, now: datetime, **extra) -> dict:
        closed = len(self.bars) - 1
        return {
            **PARAMS,
            "balance": 1000.0,
            "scheduler_open": True,
            "open_positions": 0,
            "fixed_lot": 0.10,
            "ema60_series": [100.0] * closed,
            "now_utc": now,
            **extra,
        }

    def test_trigger_hold_then_signal(self):
        self.strategy.params = self.params(self.now)
        waiting = self.strategy.evaluate(self.bars, {"bid": 93.0, "ask": 93.4})
        self.assertEqual(waiting.reason, "Waiting for trigger")
        holding = self.strategy.evaluate(self.bars, {"bid": 93.4, "ask": 93.6})
        self.assertEqual(holding.reason, "Waiting hold seconds")
        self.strategy.params = self.params(self.now + timedelta(seconds=4))
        signal = self.strategy.evaluate(self.bars, {"bid": 93.4, "ask": 93.6})
        self.assertEqual(signal.action, SignalAction.BUY)
        plan = signal.metadata["plan"]
        self.assertEqual(plan["side"], "BUY")
        self.assertIn("features", plan)
        self.assertEqual(signal.metadata["checklist"]["pattern"]["phase"], "armed")
        again = self.strategy.evaluate(self.bars, {"bid": 93.4, "ask": 93.6})
        self.assertEqual(again.reason, "Already signaled")

    def test_hold_resets_when_price_drops_back(self):
        self.strategy.params = self.params(self.now)
        self.strategy.evaluate(self.bars, {"bid": 93.4, "ask": 93.6})
        self.strategy.params = self.params(self.now + timedelta(seconds=2))
        self.strategy.evaluate(self.bars, {"bid": 93.0, "ask": 93.2})
        self.strategy.params = self.params(self.now + timedelta(seconds=4))
        result = self.strategy.evaluate(self.bars, {"bid": 93.4, "ask": 93.6})
        self.assertEqual(result.reason, "Waiting hold seconds")

    def test_break_of_the_pattern_low_invalidates(self):
        self.strategy.params = self.params(self.now)
        result = self.strategy.evaluate(self.bars, {"bid": 90.2, "ask": 90.4})
        self.assertEqual(result.reason, "Pattern invalidated")

    def test_waits_for_candle_after_last_close(self):
        self.strategy.params = self.params(
            self.now, last_trade_close_time=self.bars[-1]["time"]
        )
        result = self.strategy.evaluate(self.bars, {"bid": 93.4, "ask": 93.6})
        self.assertEqual(result.reason, "Waiting for next candle after close")

    def test_required_lookback_covers_pattern(self):
        self.assertGreaterEqual(GapChaseStrategy.required_lookback(PARAMS), 5 + 12 + 3)
