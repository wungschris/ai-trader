from datetime import UTC, datetime, timedelta
from unittest import TestCase

from core.models import SchedulerSettings
from core.scheduler import TradingScheduler


class SchedulerOverrideTests(TestCase):
    def setUp(self):
        self.scheduler = TradingScheduler(
            SchedulerSettings(
                start_time="14:30", end_time="16:30", allowed_days=["Thu", "Fri"]
            )
        )
        self.after = datetime(2026, 12, 3, 20, tzinfo=UTC)

    def test_override_expires_and_can_be_restored(self):
        scheduler = self.scheduler
        self.assertFalse(scheduler.is_allowed(self.after))
        scheduler.set_override(True, self.after)
        scheduler.set_override(True, self.after + timedelta(minutes=5))
        self.assertEqual(
            scheduler.window_end(self.after), self.after + timedelta(hours=1)
        )
        self.assertFalse(scheduler.is_allowed(self.after + timedelta(hours=1)))
        scheduler.set_override(False, self.after)
        self.assertFalse(scheduler.is_allowed(self.after))
        self.assertEqual(
            scheduler.next_open(self.after), datetime(2026, 12, 4, 14, 30, tzinfo=UTC)
        )

    def test_trading_days_and_midnight_are_respected(self):
        friday = datetime(2026, 12, 4, 23, 40, tzinfo=UTC)
        saturday = datetime(2026, 12, 5, tzinfo=UTC)
        self.scheduler.set_override(True, friday)
        self.assertEqual(self.scheduler.window_end(friday), saturday)
        self.assertFalse(self.scheduler.is_allowed(saturday))
        with self.assertRaises(ValueError):
            self.scheduler.set_override(True, saturday)

    def test_override_flows_into_regular_session(self):
        now = self.after.replace(hour=14)
        self.scheduler.set_override(True, now)
        self.assertEqual(
            self.scheduler.window_end(now), now.replace(hour=16, minute=30)
        )
        self.scheduler.set_override(False, now)
        self.assertTrue(self.scheduler.is_allowed(now + timedelta(minutes=45)))

    def test_overnight_config_remains_open_on_following_day(self):
        scheduler = TradingScheduler(
            SchedulerSettings(
                start_time="22:00", end_time="02:00", allowed_days=["Fri"]
            )
        )
        saturday = datetime(2026, 12, 5, 1, tzinfo=UTC)
        self.assertEqual(scheduler.window_end(saturday), saturday.replace(hour=2))


class FinancingTests(TestCase):
    def test_broker_hours_and_dst(self):
        scheduler = TradingScheduler(
            SchedulerSettings(oanda_financing_buffer_minutes=5)
        )
        for month, hour in ((7, 20), (12, 21)):
            morning = datetime(2026, month, 2, 5, tzinfo=UTC)
            due = morning.replace(hour=hour, minute=55)
            self.assertTrue(scheduler.is_allowed(morning))
            self.assertEqual(scheduler.window_end(morning), due)
            self.assertTrue(scheduler.is_allowed(due - timedelta(microseconds=1)))
            self.assertFalse(scheduler.is_allowed(due))
            self.assertTrue(scheduler.is_allowed(due + timedelta(minutes=5)))
            with self.assertRaises(ValueError):
                scheduler.set_override(True, due)
        sunday = datetime(2026, 12, 6, 23, 5, tzinfo=UTC)
        self.assertEqual(
            scheduler.financing_exit_at(sunday),
            datetime(2026, 12, 7, 21, 55, tzinfo=UTC),
        )

    def test_early_close_blocks_until_rollover(self):
        scheduler = TradingScheduler(
            SchedulerSettings(
                oanda_financing_buffer_minutes=5,
                oanda_early_closes_new_york={"2026-12-03": "13:00"},
            )
        )
        now = datetime(2026, 12, 3, 16, tzinfo=UTC)
        self.assertEqual(
            scheduler.financing_exit_at(now), now.replace(hour=17, minute=55)
        )
        self.assertFalse(scheduler.is_allowed(now.replace(hour=19)))
