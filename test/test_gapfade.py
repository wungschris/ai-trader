"""GapFade rule, sizing, live evaluation and the OANDA server clock."""

from __future__ import annotations

import logging
import unittest
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from core.broker_clock import (
    broker_offset_seconds,
    parse_offset_setting,
    server_to_utc_seconds,
)
from core.models import SignalAction
from core.strategies.gapfade import (
    GapFadeConfig,
    GapFadeStrategy,
    gap_setup,
    rsi,
    setup_for_day,
    size_plan,
)

NY = ZoneInfo("America/New_York")


def bar(ny: datetime, o: float, c: float) -> dict:
    return {
        "time": int(ny.replace(tzinfo=NY).timestamp()),
        "open": o,
        "high": max(o, c) + 1,
        "low": min(o, c) - 1,
        "close": c,
    }


def sessions(closes: list[float], start: date) -> list[dict]:
    """One 09:30 bar and one 15:55 bar per weekday, closing at the given prices."""
    out, day = [], start
    for close in closes:
        while day.weekday() >= 5:
            day += timedelta(days=1)
        out.append(
            bar(
                datetime.combine(day, datetime.min.time()).replace(hour=9, minute=30),
                close,
                close,
            )
        )
        out.append(
            bar(
                datetime.combine(day, datetime.min.time()).replace(hour=15, minute=55),
                close,
                close,
            )
        )
        day += timedelta(days=1)
    return out


class BrokerClockTest(unittest.TestCase):
    def test_offset_follows_new_york_daylight_saving(self):
        self.assertEqual(
            broker_offset_seconds(datetime(2026, 1, 15, 12, tzinfo=UTC)), 7200
        )
        self.assertEqual(
            broker_offset_seconds(datetime(2026, 7, 15, 12, tzinfo=UTC)), 10800
        )

    def test_server_time_converts_to_utc(self):
        # Server 16:30 in July is New York 09:30 = 13:30 UTC.
        server = int(datetime(2026, 7, 15, 16, 30, tzinfo=UTC).timestamp())
        self.assertEqual(
            server_to_utc_seconds(server),
            int(datetime(2026, 7, 15, 13, 30, tzinfo=UTC).timestamp()),
        )

    def test_setting_parser(self):
        self.assertIsNone(parse_offset_setting("auto"))
        self.assertEqual(parse_offset_setting(7200), 7200)


class GapRuleTest(unittest.TestCase):
    cfg = GapFadeConfig()

    def test_rsi(self):
        self.assertEqual(rsi([1, 2, 3, 4, 5, 6], 5), 100.0)
        self.assertEqual(rsi([6, 5, 4, 3, 2, 1], 5), 0.0)
        self.assertIsNone(rsi([1, 2], 5))

    def test_gap_up_is_sold_toward_yesterdays_close(self):
        setup = gap_setup(50_000, 50_100, 60, self.cfg)  # 0.2% gap up
        self.assertTrue(setup.ready)
        self.assertEqual(setup.side, "SELL")
        self.assertAlmostEqual(setup.target, 50_000)
        self.assertAlmostEqual(setup.stop, 50_100 + 250)

    def test_gap_down_is_bought(self):
        setup = gap_setup(50_000, 49_900, 60, self.cfg)
        self.assertEqual(setup.side, "BUY")
        self.assertAlmostEqual(setup.target, 50_000)
        self.assertAlmostEqual(setup.stop, 49_900 - 250)

    def test_sold_off_regime_and_gap_size_filters(self):
        self.assertEqual(
            gap_setup(50_000, 50_100, 20, self.cfg).reason, "regime_sold_off"
        )
        self.assertEqual(
            gap_setup(50_000, 50_010, 60, self.cfg).reason, "gap_too_small"
        )
        self.assertEqual(gap_setup(50_000, 50_400, 60, self.cfg).reason, "gap_too_big")
        self.assertEqual(gap_setup(50_000, None, 60, self.cfg).reason, "before_open")

    def test_setup_reads_prior_cash_close_and_todays_open(self):
        rates = sessions([100, 101, 102, 103, 104, 105], date(2026, 12, 1))
        today = date(2026, 12, 9)
        live = bar(datetime(2026, 12, 9, 9, 30), 105.3, 105.2)
        setup = setup_for_day(rates, live, today, self.cfg)
        self.assertEqual(setup.prev_close, 105)
        self.assertEqual(setup.today_open, 105.3)
        self.assertEqual(setup.rsi, 100.0)
        self.assertEqual(setup.prev_day, "2026-12-08")


class SizingTest(unittest.TestCase):
    def setUp(self):
        self.cfg = GapFadeConfig.from_params(
            {"symbol_config": {"value_per_index_point_per_lot_usd": 1.5}}
        )

    def test_loss_never_exceeds_budget(self):
        setup = gap_setup(50_000, 50_040, 60, self.cfg)  # 40 pt gap, 100 pt stop
        plan, note = size_plan(setup, 50_040, 50_043.5, 10_000, self.cfg)
        self.assertIsNotNone(plan, note)
        self.assertLessEqual(plan["planned_loss"], 30.0 + 1e-9)
        self.assertEqual(plan["lots"], 0.1)  # capped by max_lot
        self.assertEqual(plan["entry_mode"], "gap_fade")

    def test_small_account_skips_wide_stop(self):
        setup = gap_setup(50_000, 50_250, 60, self.cfg)  # 625 pt stop
        plan, note = size_plan(setup, 50_250, 50_253.5, 1_000, self.cfg)
        self.assertIsNone(plan)
        self.assertIn("needs balance", note)

    def test_too_late_once_gap_mostly_filled(self):
        setup = gap_setup(50_000, 50_100, 60, self.cfg)
        plan, note = size_plan(setup, 50_030, 50_033.5, 10_000, self.cfg)
        self.assertIsNone(plan)
        self.assertIn("too late", note)


class StrategyTest(unittest.TestCase):
    def make(self, now_ny: datetime, **extra) -> GapFadeStrategy:
        params = {
            "balance": 10_000,
            "scheduler_open": True,
            "open_positions": 0,
            "now_utc": now_ny.replace(tzinfo=NY).astimezone(UTC),
            "symbol_config": {"value_per_index_point_per_lot_usd": 1.5},
            **extra,
        }
        return GapFadeStrategy("US30", params, logging.getLogger("test"))

    def rates(self, open_price: float) -> list[dict]:
        rates = sessions([50_000 + i for i in range(6)], date(2026, 12, 1))
        rates.append(bar(datetime(2026, 12, 9, 9, 30), open_price, open_price))
        return rates

    def test_signals_inside_the_window(self):
        strategy = self.make(datetime(2026, 12, 9, 9, 31))
        result = strategy.evaluate(self.rates(50_105), {"bid": 50_105, "ask": 50_108.5})
        self.assertEqual(result.action, SignalAction.SELL, result.reason)
        plan = result.metadata["plan"]
        self.assertAlmostEqual(plan["tp"], 50_005)
        self.assertEqual(plan["max_hold_minutes"], 359)
        # One signal per candle.
        again = strategy.evaluate(self.rates(50_105), {"bid": 50_105, "ask": 50_108.5})
        self.assertEqual(again.action, SignalAction.HOLD)

    def test_holds_outside_window_and_on_zero_quotes(self):
        late = self.make(datetime(2026, 12, 9, 9, 40))
        self.assertEqual(
            late.evaluate(self.rates(50_105), {"bid": 50_105, "ask": 50_108}).action,
            SignalAction.HOLD,
        )
        zero = self.make(datetime(2026, 12, 9, 9, 31))
        result = zero.evaluate(self.rates(50_105), {"bid": 0, "ask": 0})
        self.assertEqual(result.action, SignalAction.HOLD)
        self.assertIn("zero", result.reason)

    def test_checklist_carries_levels_for_the_chart(self):
        result = self.make(datetime(2026, 12, 9, 9, 0)).evaluate(
            self.rates(50_105), {"bid": 50_105, "ask": 50_108}
        )
        checklist = result.metadata["checklist"]
        self.assertEqual(checklist["strategy"], "gapfade")
        self.assertEqual(checklist["setup"]["window_state"], "before")


if __name__ == "__main__":
    unittest.main()
