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
    "atr_period": 5,
    "trend_min_candles": 3,
    "trend_max_candles": 20,
    "trend_atr_multiple": 2.0,
    "confirm_max_candles": 2,
    "confirm_max_retrace": 0.6,
    "resume_max_candles": 1,
    "post_confirmation_hold_seconds": 3,
    "stop_buffer_atr": 0.5,
    "stop_min_points": 0.5,
    "max_loss_pct": 0.003,
    "max_reward_multiple": 2.0,
    "min_reward_multiple": 1.0,
    "breakeven_after_r": 1.0,
    "max_lot": 0.10,
    "symbol_config": {
        "mt5_point_to_index_point": 0.1,
        "value_per_index_point_per_lot_usd": 1.51,
    },
}


def candle(ts: int, o: float, h: float, l: float, c: float) -> dict:
    return {"time": ts, "open": o, "high": h, "low": l, "close": c}


def history(
    tail: list[dict] | None = None, run: int = 4, start: int = 1_700_000_000
) -> list[dict]:
    """Choppy warm-up, a green run from 100 up by 3 per candle, then the tail and a live stub."""
    bars = []
    ts = start
    for i in range(20):
        bars.append(candle(ts, 100.0, 100.8, 99.2, 100.3 if i % 2 else 99.7))
        ts += 60
    price = 100.0
    for _ in range(run):
        bars.append(candle(ts, price, price + 3.3, price - 0.3, price + 3.0))
        price += 3.0
        ts += 60
    for row in tail or []:
        bars.append({**row, "time": ts})
        ts += 60
    last = bars[-1]["close"]
    bars.append(candle(ts, last, last, last, last))
    return bars


def arrays(bars: list[dict]):
    closed = bars[:-1]
    return (
        [b["open"] for b in closed],
        [b["high"] for b in closed],
        [b["low"] for b in closed],
        [b["close"] for b in closed],
        [b["time"] for b in closed],
    )


SMALL_RED = candle(0, 112.0, 112.4, 109.5, 110.0)


class DetectTests(TestCase):
    def test_green_run_small_red_arms_a_buy(self):
        pattern = detect(
            *arrays(history([SMALL_RED])), GapChaseConfig.from_params(PARAMS)
        )
        self.assertEqual((pattern.phase, pattern.side), (PHASE_ARMED, SignalAction.BUY))
        self.assertEqual(len(pattern.trend_indices), 5)
        self.assertEqual(len(pattern.pullback_indices), 1)
        self.assertAlmostEqual(pattern.trend_span, 12.0)
        self.assertAlmostEqual(pattern.pullback_retrace, 2.5 / 12.0)
        self.assertAlmostEqual(pattern.trigger_level, 112.4)
        self.assertAlmostEqual(pattern.invalidation_level, 109.5)
        self.assertLess(pattern.stop_level, 109.5)

    def test_resume_candle_already_closed_keeps_it_armed(self):
        tail = [SMALL_RED, candle(0, 110.0, 111.5, 109.8, 111.2)]
        pattern = detect(*arrays(history(tail)), GapChaseConfig.from_params(PARAMS))
        self.assertEqual(pattern.phase, PHASE_ARMED)
        self.assertEqual(len(pattern.resume_indices), 1)
        self.assertAlmostEqual(pattern.trigger_level, 111.5)
        two = tail + [candle(0, 111.2, 113.0, 111.0, 112.8)]
        pattern = detect(*arrays(history(two)), GapChaseConfig.from_params(PARAMS))
        self.assertNotEqual(pattern.phase, PHASE_ARMED)

    def test_red_run_small_green_arms_a_sell(self):
        bars = history([SMALL_RED])
        mirrored = [
            {
                **b,
                "open": 220 - b["open"],
                "high": 220 - b["low"],
                "low": 220 - b["high"],
                "close": 220 - b["close"],
            }
            for b in bars
        ]
        pattern = detect(*arrays(mirrored), GapChaseConfig.from_params(PARAMS))
        self.assertEqual(
            (pattern.phase, pattern.side), (PHASE_ARMED, SignalAction.SELL)
        )
        self.assertAlmostEqual(pattern.trigger_level, 220 - 112.4)
        self.assertGreater(pattern.stop_level, 220 - 109.5)

    def test_deep_pullback_is_rejected(self):
        deep = detect(
            *arrays(history([candle(0, 112.0, 112.2, 102.0, 102.5)])),
            GapChaseConfig.from_params(PARAMS),
        )
        self.assertEqual(
            (deep.phase, deep.reason), (PHASE_CONFIRMATION, "pullback_too_deep")
        )
        self.assertIsNone(deep.side)

    def test_long_pullback_is_rejected(self):
        tail = [candle(0, 112.0 - i, 112.3 - i, 111.0 - i, 111.5 - i) for i in range(3)]
        pattern = detect(*arrays(history(tail)), GapChaseConfig.from_params(PARAMS))
        self.assertEqual(pattern.reason, "pullback_too_long")

    def test_run_without_pullback_waits(self):
        pattern = detect(*arrays(history()), GapChaseConfig.from_params(PARAMS))
        self.assertEqual((pattern.phase, pattern.reason), (PHASE_GAP, "trend_ready"))
        short = detect(*arrays(history(run=2)), GapChaseConfig.from_params(PARAMS))
        self.assertEqual(short.reason, "trend_too_short")
        small = detect(
            *arrays(history()),
            GapChaseConfig.from_params({**PARAMS, "trend_atr_multiple": 50.0}),
        )
        self.assertEqual(small.reason, "trend_too_small")

    def test_prominence_compares_the_run_with_the_candles_before_it(self):
        cfg = GapChaseConfig.from_params(
            {**PARAMS, "trend_prominence": 10.0, "context_candles": 20}
        )
        pattern = detect(*arrays(history([SMALL_RED])), cfg)
        self.assertEqual(pattern.reason, "trend_not_prominent")
        loose = GapChaseConfig.from_params(
            {**PARAMS, "trend_prominence": 0.5, "context_candles": 20}
        )
        pattern = detect(*arrays(history([SMALL_RED])), loose)
        self.assertEqual(pattern.phase, PHASE_ARMED)
        self.assertGreater(pattern.trend_prominence, 0.5)

    def test_chop_has_no_trend(self):
        pattern = detect(*arrays(history(run=0)), GapChaseConfig.from_params(PARAMS))
        self.assertNotEqual(pattern.phase, PHASE_ARMED)


class PlanTests(TestCase):
    def test_plan_targets_two_r_within_the_loss_budget(self):
        cfg = GapChaseConfig.from_params(PARAMS)
        pattern = detect(*arrays(history([SMALL_RED])), cfg)
        plan, note = build_plan(pattern, 112.4, 112.6, 1000.0, cfg, 0.10)
        self.assertEqual(note, "Plan ready")
        stop_distance = plan["entry"] - plan["sl"]
        self.assertAlmostEqual(plan["tp"] - plan["entry"], 2.0 * stop_distance)
        self.assertLessEqual(plan["lots"] * stop_distance * 1.51, 3.0 + 1e-9)
        self.assertGreaterEqual(plan["lots"], 0.01)
        self.assertEqual(plan["breakeven_after_r"], 1.0)

    def test_plan_rejects_wide_stops(self):
        cfg = GapChaseConfig.from_params(PARAMS)
        plan, note = build_plan(
            detect(*arrays(history([SMALL_RED])), cfg), 112.4, 112.6, 1.0, cfg, 0.10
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
        self.bars = history([SMALL_RED])
        self.now = datetime(2026, 12, 7, 15, 0, tzinfo=UTC)
        self.strategy = GapChaseStrategy("US30", {}, logging.getLogger("test"))

    def params(self, now: datetime, **extra) -> dict:
        return {
            **PARAMS,
            "balance": 1000.0,
            "scheduler_open": True,
            "open_positions": 0,
            "fixed_lot": 0.10,
            "ema60_series": [None] * (len(self.bars) - 1),
            "now_utc": now,
            **extra,
        }

    def test_trigger_hold_then_signal(self):
        self.strategy.params = self.params(self.now)
        waiting = self.strategy.evaluate(self.bars, {"bid": 111.8, "ask": 112.0})
        self.assertEqual(waiting.reason, "Waiting for trigger")
        holding = self.strategy.evaluate(self.bars, {"bid": 112.4, "ask": 112.6})
        self.assertEqual(holding.reason, "Waiting hold seconds")
        self.strategy.params = self.params(self.now + timedelta(seconds=4))
        signal = self.strategy.evaluate(self.bars, {"bid": 112.4, "ask": 112.6})
        self.assertEqual(signal.action, SignalAction.BUY)
        plan = signal.metadata["plan"]
        self.assertEqual(plan["side"], "BUY")
        self.assertIn("features", plan)
        self.assertEqual(signal.metadata["checklist"]["pattern"]["phase"], "armed")
        again = self.strategy.evaluate(self.bars, {"bid": 112.4, "ask": 112.6})
        self.assertEqual(again.reason, "Already signaled")

    def test_hold_resets_when_price_drops_back(self):
        self.strategy.params = self.params(self.now)
        self.strategy.evaluate(self.bars, {"bid": 112.4, "ask": 112.6})
        self.strategy.params = self.params(self.now + timedelta(seconds=2))
        self.strategy.evaluate(self.bars, {"bid": 111.8, "ask": 112.0})
        self.strategy.params = self.params(self.now + timedelta(seconds=4))
        result = self.strategy.evaluate(self.bars, {"bid": 112.4, "ask": 112.6})
        self.assertEqual(result.reason, "Waiting hold seconds")

    def test_break_of_the_pullback_low_invalidates(self):
        self.strategy.params = self.params(self.now)
        result = self.strategy.evaluate(self.bars, {"bid": 109.2, "ask": 109.4})
        self.assertEqual(result.reason, "Pattern invalidated")

    def test_open_position_just_waits(self):
        self.strategy.params = self.params(
            self.now, open_positions=1, position_side="BUY"
        )
        result = self.strategy.evaluate(self.bars, {"bid": 112.4, "ask": 112.6})
        self.assertEqual(result.reason, "Position open")
        self.assertEqual(result.metadata["checklist"]["pattern"]["phase"], "in_trade")

    def test_waits_for_candle_after_last_close(self):
        self.strategy.params = self.params(
            self.now, last_trade_close_time=self.bars[-1]["time"]
        )
        result = self.strategy.evaluate(self.bars, {"bid": 112.4, "ask": 112.6})
        self.assertEqual(result.reason, "Waiting for next candle after close")

    def test_required_lookback_covers_the_pattern(self):
        self.assertGreaterEqual(
            GapChaseStrategy.required_lookback(PARAMS), 20 + 2 + 1 + 5
        )
