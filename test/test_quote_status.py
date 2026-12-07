from datetime import UTC, datetime, timedelta
from unittest import TestCase

from core.models import TickData
from services.engine import TradingEngine


class QuoteStatusTests(TestCase):
    def test_active_quotes_on_both_sides_of_local_clock(self):
        now = datetime(2026, 12, 3, tzinfo=UTC)
        for age in (0.8, -0.18, 0.02, -0.05, 0, -1.0, 299.99):
            with self.subTest(age=age):
                tick = TickData(
                    symbol="US30",
                    bid=100,
                    ask=101,
                    spread=1,
                    timestamp=now - timedelta(seconds=age),
                )
                self.assertEqual(TradingEngine._quote_status(tick, now), "Open")

    def test_stale_missing_invalid_and_future_quotes(self):
        now = datetime(2026, 12, 3, tzinfo=UTC)
        self.assertEqual(TradingEngine._quote_status(None, now), "Awaiting quotes")
        for age, bid, ask, expected in (
            (300, 100, 101, "No recent quotes"),
            (-2, 100, 101, "Quote clock mismatch"),
            (-7200, 100, 101, "Quote clock mismatch"),
            (0, 101, 100, "Invalid quote"),
            (0, 0, 100, "Invalid quote"),
            (0, 100, 0, "Invalid quote"),
        ):
            with self.subTest(age=age, bid=bid, ask=ask):
                tick = TickData(
                    symbol="US30",
                    bid=bid,
                    ask=ask,
                    spread=1,
                    timestamp=now - timedelta(seconds=age),
                )
                self.assertEqual(TradingEngine._quote_status(tick, now), expected)
