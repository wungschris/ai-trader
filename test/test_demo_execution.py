from __future__ import annotations

import tempfile
import unittest
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import MetaTrader5 as mt5

from core.live_broker import LiveBroker
from core.models import AppSettings, SignalAction, TickData
from core.strategies.base import StrategyResult
from core.scheduler import TradingScheduler
from services.demo_execution import SERVER, DemoExecution, fresh
from services.us30_outcomes import Outcomes


class ExecutionTests(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext(ExitStack())
        self.now = datetime(2026, 12, 3, 15, 0, 10, tzinfo=UTC)
        clock = stack.enter_context(
            patch("services.demo_execution.datetime", wraps=datetime)
        )
        clock.now.return_value = self.now
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.execution = DemoExecution("v", root / "decisions.db")
        self.execution.key = "test"
        self.execution.research = Outcomes("v", root / "research.db")
        self.engine = Mock()
        config = Path("config/saved_configs/US30.json").read_text()
        self.engine.settings = AppSettings.model_validate_json(config)
        params = self.engine.settings.strategy.params
        # Pin a tight cap so these tests exercise the volume trimming and daily limit
        # regardless of the preset's own risk setting.
        self.preset_risk = (
            params["max_account_risk_pct"],
            self.engine.settings.risk.daily_loss_limit_pct,
        )
        params["max_account_risk_pct"] = 0.003
        self.engine.settings.risk.daily_loss_limit_pct = 0.006
        self.engine._stop_event.is_set.return_value = False
        self.engine.scheduler.window_end.return_value = self.now + timedelta(hours=1)
        self.engine.scheduler.override_until.return_value = None
        self.engine.scheduler.is_allowed.return_value = True
        self.engine.mt5_client.broker_time_offset = 7200
        self.engine.mt5_client.get_tick.side_effect = lambda s: self.tick()
        self.engine.live_broker = LiveBroker(self.engine.mt5_client, Mock())
        self.engine.latest_live_candle_time = int(self.now.timestamp()) // 60 * 60
        self.engine.latest_rates = [{"high": 99, "low": 90}]
        self.engine.latest_ema_60d = 94
        self.plan = {"side": "BUY", "lots": 0.10, "entry": 101, "sl": 80, "tp": 140}
        self.signal = StrategyResult(SignalAction.BUY, "ready", {"plan": self.plan})

        def mock(name, value):
            return stack.enter_context(patch.object(mt5, name, return_value=value))

        self.account = SimpleNamespace(
            trade_allowed=True,
            trade_expert=True,
            trade_mode=mt5.ACCOUNT_TRADE_MODE_DEMO,
            login=123,
            server=SERVER,
            currency="AUD",
            balance=1000,
        )
        mock("account_info", self.account)
        mock(
            "terminal_info",
            SimpleNamespace(
                path=str(Path(params["terminal_path"]).parent),
                connected=True,
                trade_allowed=True,
                tradeapi_disabled=False,
            ),
        )
        self.info = SimpleNamespace(
            volume_min=0.01,
            volume_step=0.01,
            volume_max=5,
            point=0.1,
            trade_tick_size=0.1,
            trade_stops_level=0,
            trade_mode=mt5.SYMBOL_TRADE_MODE_FULL,
            filling_mode=1,
        )
        mock("symbol_info", self.info)
        self.positions = mock("positions_get", ())
        mock("orders_get", ())
        self.deals = mock("history_deals_get", ())
        mock("order_calc_profit", None).side_effect = lambda typ, s, v, entry, sl: (
            (sl - entry) * v * 2
        )
        self.check = mock("order_check", SimpleNamespace(retcode=0))
        self.send = mock(
            "order_send",
            SimpleNamespace(
                retcode=mt5.TRADE_RETCODE_DONE,
                order=321,
                deal=322,
                price=101,
                volume=0.06,
                comment="done",
            ),
        )
        self.score = stack.enter_context(
            patch(
                "services.demo_execution.score_candidate",
                return_value={"model": "jev", "probability": 0.5},
            )
        )

    def tick(self):
        return TickData(symbol="US30", bid=100, ask=101, spread=1, timestamp=self.now)

    def run_signal(self):
        self.execution.consider(self.engine, self.signal, self.now, self.tick())
        return self.execution.report()["decisions"][0]

    def test_approved_once_after_score_and_risk_checked(self):
        row = self.run_signal()
        self.run_signal()
        self.score.assert_called_once()
        self.send.assert_called_once()
        self.assertEqual(row["state"], "filled")
        self.assertEqual(row["result"]["deal"], 322)
        self.assertEqual(row["request"]["volume"], 0.06)
        self.assertLessEqual((101 + 2 - 80) * 2 * row["request"]["volume"], 3)
        self.assertIn("sl", row["request"])
        self.assertIn("tp", row["request"])

    def test_december_buy_exceeding_old_spread_ratio_can_reach_jev_and_submit(self):
        quote = TickData(
            symbol="US30", bid=50878.4, ask=50881.4, spread=3.0, timestamp=self.now
        )
        self.tick = lambda: quote
        self.plan.update(entry=50881.4, sl=50873.66, tp=50894.558)
        self.engine.latest_rates = [{"high": 50880.0, "low": 50865.0}]
        row = self.run_signal()
        self.score.assert_called_once()
        self.send.assert_called_once()
        self.assertEqual(row["state"], "filled")
        req = row["request"]
        self.assertLessEqual((req["price"] + 2.0 - req["sl"]) * 2 * req["volume"], 3.0)

    def test_spread_above_absolute_ceiling_still_blocks_before_jev(self):
        self.tick = lambda: TickData(
            symbol="US30", bid=95.9, ask=101, spread=5.1, timestamp=self.now
        )
        self.assertIn("5.00-point ceiling", self.run_signal()["reason"])
        self.score.assert_not_called()
        self.send.assert_not_called()

    def test_rejected_score_measured_without_order(self):
        self.engine.settings.strategy.params["min_probability"] = 0.5
        self.score.return_value["probability"] = 0.49
        self.assertEqual(self.run_signal()["state"], "skipped")
        self.assertEqual(self.execution.research.report()["latest"][0]["score"], 0.49)
        self.send.assert_not_called()

    def test_advisory_scores_do_not_block_entries(self):
        self.engine.settings.strategy.params["min_probability"] = 0.0
        self.score.return_value["probability"] = 0.2
        row = self.run_signal()
        self.assertEqual(row["state"], "filled")
        self.assertEqual(row["score"], 0.2)

    def test_account_change_after_score(self):
        def switch(*args):
            self.account.trade_mode = mt5.ACCOUNT_TRADE_MODE_REAL
            return {"model": "jev", "probability": 1}

        self.score.side_effect = switch
        self.assertIn("demo", self.run_signal()["reason"])
        self.send.assert_not_called()

    def test_preset_risk_keeps_plan_volume_within_cap(self):
        params = self.engine.settings.strategy.params
        params["max_account_risk_pct"], self.engine.settings.risk.daily_loss_limit_pct = (
            self.preset_risk
        )
        row = self.run_signal()
        self.assertEqual(row["state"], "filled")
        self.assertEqual(row["request"]["volume"], 0.1)
        self.assertLessEqual(
            (101 + 2 - 80) * 2 * row["request"]["volume"],
            1000 * params["max_account_risk_pct"],
        )

    def test_model_scored_plan_skips_jev(self):
        self.plan.update(
            {"skip_jev": True, "model_score": 0.6, "entry_mode": "adaptive", "entry_limit": 110}
        )
        row = self.run_signal()
        self.score.assert_not_called()
        self.assertEqual(row["state"], "filled")
        self.assertEqual(row["score_source"], "local")

    def test_gap_fade_falls_back_to_history_when_jev_fails(self):
        self.score.side_effect = RuntimeError("timeout")
        self.plan.update({"entry_mode": "gap_fade", "entry_limit": 110})
        with patch(
            "services.demo_execution.evidence_headline", return_value={"win_rate": 0.7}
        ):
            row = self.run_signal()
        self.assertEqual(row["state"], "filled")
        self.assertEqual(row["score_source"], "history")

    def test_daily_loss_blocks(self):
        self.deals.return_value = (
            SimpleNamespace(
                profit=-7,
                commission=0,
                swap=0,
                fee=0,
                type=mt5.DEAL_TYPE_BUY,
                symbol="US30",
                entry=mt5.DEAL_ENTRY_IN,
            ),
        )
        self.assertIn("Daily", self.run_signal()["reason"])
        self.send.assert_not_called()

    def test_exposure_unknown_blocks(self):
        self.positions.return_value = None
        self.assertIn("exposure", self.run_signal()["reason"])
        self.send.assert_not_called()

    def test_unknown_send_never_resubmitted(self):
        self.send.return_value = None
        self.assertEqual(self.run_signal()["state"], "unknown")
        self.run_signal()
        self.send.assert_called_once()

    def test_accepted_is_distinct_from_filled(self):
        self.send.return_value.deal = 0
        self.send.return_value.retcode = mt5.TRADE_RETCODE_PLACED
        self.assertEqual(self.run_signal()["state"], "accepted")

    def test_tick_validity(self):
        tick = self.tick()
        for age in (-7200, 6):
            self.assertFalse(fresh(tick, tick.timestamp + timedelta(seconds=age)))
        tick.bid = 0
        self.assertFalse(fresh(tick, self.now))

    def test_settlement_uses_mt5_exit_and_fees(self):
        row = self.run_signal()
        entry = SimpleNamespace(
            magic=308814,
            comment=f"dee2j-{row['bar']}",
            position_id=321,
            entry=mt5.DEAL_ENTRY_IN,
            profit=0,
            commission=-0.02,
            fee=0,
            swap=0,
        )
        exit_deal = SimpleNamespace(
            ticket=323,
            magic=308814,
            comment="tp",
            entry=mt5.DEAL_ENTRY_OUT,
            volume=0.06,
            price=120,
            time_msc=int(self.now.timestamp() * 1000) + 7200000,
            reason=mt5.DEAL_REASON_TP,
            profit=2.28,
            commission=-0.02,
            fee=0,
            swap=0,
        )
        self.deals.return_value = (entry, exit_deal)
        self.execution.reconcile(self.engine, [entry, exit_deal], self.now, True)
        settled = self.execution.report()["decisions"][0]
        self.assertEqual(settled["state"], "closed")
        self.assertEqual(settled["exit_details"][0]["ticket"], 323)
        self.assertEqual(settled["pnl"], 2.24)

    def test_tick_history_ends_at_first_exit(self):
        outcomes = self.execution.research
        start = datetime(2026, 12, 3, 15, tzinfo=UTC)
        outcomes.track(
            "v",
            "DEE2",
            1,
            "BUY",
            100,
            90,
            110,
            start,
            start + timedelta(hours=1),
            score=0.6,
        )
        # Stop first, target later inside the same minute.
        prices = [99, 89, 111] + [100] * 88
        ticks = [
            {
                "time_msc": round(start.timestamp() * 1000) + 7200000 + i * 10000,
                "bid": px,
                "ask": px + 1,
            }
            for i, px in enumerate(prices)
        ]
        with patch.object(mt5, "copy_ticks_range", return_value=ticks):
            outcomes.settle(7200, start + timedelta(minutes=16))
        report = outcomes.report()
        row = report["latest"][0]
        self.assertEqual((row["outcome"], row["mfe"], row["mae"]), ("stop", 0, 11))
        self.assertEqual(report["baseline_points"], -11)
        self.assertEqual(report["jev_points"], -11)

    def test_ui_test_once_without_jev(self):
        bar = self.execution.queue_test("one-click")
        self.assertEqual(self.execution.queue_test("one-click"), bar)
        with self.assertRaises(RuntimeError):
            self.execution.queue_test("other-click")
        self.execution.process_test(self.engine, self.now, self.tick())
        self.execution.process_test(self.engine, self.now, self.tick())
        self.send.assert_called_once()
        self.score.assert_not_called()
        request = self.send.call_args.args[0]
        self.assertEqual(request["volume"], 0.01)
        self.assertEqual(request["comment"], "ui-test-1")
        self.assertLess(request["sl"], request["price"])
        self.assertGreater(request["tp"], request["price"])
        self.assertEqual(self.execution.report()["dashboard_test"]["state"], "filled")
        self.assertFalse(self.execution.report()["decisions"])

    def test_ui_test_rejects_real_account(self):
        self.account.trade_mode = mt5.ACCOUNT_TRADE_MODE_REAL
        self.execution.queue_test("one-click")
        self.execution.process_test(self.engine, self.now, self.tick())
        self.send.assert_not_called()
        self.assertEqual(self.execution.report()["dashboard_test"]["state"], "skipped")

    def test_trigger_level_in_plan_replaces_shadow_rule(self):
        self.plan["trigger_level"] = 101.5
        self.assertIn("Trigger level lost", self.run_signal()["reason"])
        self.send.assert_not_called()
        self.plan["trigger_level"] = 100.5
        self.execution = DemoExecution("v2", self.execution.path.with_name("second.db"))
        self.execution.key = "test"
        self.assertEqual(self.run_signal()["state"], "filled")

    def test_target_beyond_two_times_stop_is_rejected(self):
        self.plan.update(sl=95, tp=120)
        self.assertIn("2.0x the stop", self.run_signal()["reason"])
        self.send.assert_not_called()

    def test_local_model_blends_with_jev_and_records_both(self):
        self.execution.local_model = Mock()
        self.execution.local_model.predict.return_value = 0.8
        self.execution.local_model.info.return_value = {"trained": True}
        self.plan["features"] = {"gap_span_atr": 3.0}
        row = self.run_signal()
        self.assertEqual(row["state"], "filled")
        self.assertAlmostEqual(row["score"], 0.65)
        self.assertEqual((row["jev_score"], row["local_score"], row["score_source"]), (0.5, 0.8, "jev+local"))
        measured = self.execution.research.report()["latest"][0]
        self.assertEqual(measured["kind"], "ADAPTIVE")
        self.assertEqual(measured["features"], '{"gap_span_atr": 3.0}')

    def test_jev_failure_falls_back_to_local_model_unless_required(self):
        self.execution.local_model = Mock()
        self.execution.local_model.predict.return_value = 0.7
        self.execution.local_model.info.return_value = {"trained": True}
        self.plan["features"] = {"gap_span_atr": 3.0}
        self.score.side_effect = RuntimeError("TypeSafe HTTP 500")
        row = self.run_signal()
        self.assertEqual(row["state"], "filled")
        self.assertEqual(row["score_source"], "local")
        self.engine.settings.strategy.params["jev_required"] = True
        self.execution = DemoExecution("v2", self.execution.path.with_name("second.db"))
        self.execution.key = "test"
        self.execution.local_model = Mock()
        self.execution.local_model.predict.return_value = 0.7
        self.assertIn("Jev score unavailable", self.run_signal()["reason"])
        self.send.assert_called_once()

    def test_untrained_local_model_leaves_jev_alone(self):
        self.execution.local_model = Mock()
        self.execution.local_model.predict.return_value = None
        self.execution.local_model.info.return_value = {"trained": False}
        self.plan["features"] = {"gap_span_atr": 3.0}
        row = self.run_signal()
        self.assertEqual(row["state"], "filled")
        self.assertEqual((row["score"], row["score_source"]), (0.5, "jev"))

    def test_time_stop_closes_an_aged_position(self):
        self.engine.scheduler = TradingScheduler(self.engine.settings.scheduler)
        self.plan["max_hold_minutes"] = 20
        row = self.run_signal()
        opened = int(self.now.timestamp()) + 7200
        entry = SimpleNamespace(
            magic=308814,
            entry=mt5.DEAL_ENTRY_IN,
            position_id=321,
            comment=f"dee2j-{row['bar']}",
            time=opened,
        )
        self.deals.return_value = (entry,)
        self.positions.return_value = (
            SimpleNamespace(
                identifier=321,
                ticket=321,
                magic=308814,
                volume=0.06,
                type=mt5.POSITION_TYPE_BUY,
            ),
        )
        with patch.object(self.execution, "submit") as close:
            self.execution.reconcile(self.engine, [entry], self.now + timedelta(minutes=19), True)
            close.assert_not_called()
            self.execution.reconcile(self.engine, [entry], self.now + timedelta(minutes=21), True)
            close.assert_called_once()
            self.assertEqual(close.call_args.args[2]["comment"], "dee2j-timestop")

    def test_financing_cutoff_while_jev_scores_blocks_send(self):
        self.engine.scheduler.is_allowed.side_effect = [True, False]
        self.assertIn("Financing safeguard", self.run_signal()["reason"])
        self.score.assert_called_once()
        self.send.assert_not_called()

    def test_after_old_window_scores_against_financing_and_can_submit(self):
        self.engine.scheduler = TradingScheduler(self.engine.settings.scheduler)
        self.now = self.now.replace(hour=19)
        self.engine.latest_live_candle_time = int(self.now.timestamp()) // 60 * 60
        with patch("services.demo_execution.datetime", wraps=datetime) as clock:
            clock.now.return_value = self.now
            row = self.run_signal()
        self.assertEqual(row["state"], "filled")
        self.assertEqual(
            self.score.call_args.args[1]["financing_exit_utc"],
            "2026-12-03T21:55:00+00:00",
        )
        self.assertNotIn("session_end_utc", self.score.call_args.args[1])

    def test_financing_close_due_after_restart_and_does_not_close_at_old_window_end(
        self,
    ):
        self.engine.scheduler = TradingScheduler(self.engine.settings.scheduler)
        row = self.run_signal()
        entry = SimpleNamespace(
            magic=308814,
            entry=mt5.DEAL_ENTRY_IN,
            position_id=321,
            comment=f"dee2j-{row['bar']}",
        )
        self.deals.return_value = (entry,)
        self.positions.return_value = (
            SimpleNamespace(
                identifier=321,
                ticket=321,
                magic=308814,
                volume=0.06,
                type=mt5.POSITION_TYPE_BUY,
            ),
        )
        restarted = DemoExecution("another-version", self.execution.path)
        with patch.object(restarted, "submit") as close:
            restarted.reconcile(self.engine, [entry], self.now.replace(hour=17), True)
            close.assert_not_called()
            restarted.reconcile(self.engine, [entry], self.now.replace(hour=23), False)
            close.assert_not_called()
            restarted.reconcile(self.engine, [entry], self.now.replace(hour=23), True)
            close.assert_called_once()
            req = close.call_args.args[2]
            self.assertEqual(
                (req["position"], req["comment"]), (321, "dee2j-financing")
            )

    def test_measurement_stays_open_after_fifteen_minutes(self):
        start = self.now
        outcomes = self.execution.research
        outcomes.track(
            "v",
            "DEE2",
            1,
            "SELL",
            100,
            110,
            90,
            start,
            start + timedelta(hours=1),
            score=0.7,
        )
        stamp = int(start.timestamp() * 1000) + 7200000
        ticks = [
            dict(
                time_msc=stamp + i * 10000,
                bid=99 if i < 99 else 89,
                ask=100 if i < 99 else 90,
            )
            for i in range(102)
        ]
        with patch.object(mt5, "copy_ticks_range", return_value=ticks):
            outcomes.settle(7200, start + timedelta(minutes=16))
            self.assertEqual(outcomes.report()["latest"][0]["status"], "pending")
            outcomes.settle(7200, start + timedelta(minutes=17))
        self.assertEqual(outcomes.report()["latest"][0]["outcome"], "target")
