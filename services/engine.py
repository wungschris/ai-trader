"""Trading engine coordinating MT5 client, strategies, and brokers."""
from __future__ import annotations

import json
import math
import os
import re
import threading
import time
from bisect import bisect_right
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.live_broker import LiveBroker
from core.logging_utils import InMemoryLogStore
from core.models import (
    AppSettings,
    EngineStatus,
    ManualCloseRequest,
    ManualTradeRequest,
    PositionData,
    SettingsStore,
    SignalAction,
    TickData,
    TradeAction,
)
from core.mt5_client import MT5Client
from core.risk import RiskManager
from core.scheduler import TradingScheduler
from core.strategy_loader import load_strategy


class TradingEngine:
    def __init__(
        self,
        settings_store: SettingsStore,
        mt5_client: MT5Client,
        live_broker: LiveBroker,
        scheduler: TradingScheduler,
        risk_manager: RiskManager,
        log_store: InMemoryLogStore,
        logger,
    ):
        self.monitor = None
        self.execution = None
        self._logged_hold = None
        self.settings_store = settings_store
        self.settings = self.settings_store.load()
        self.mt5_client = mt5_client
        self.live_broker = live_broker
        self.scheduler = scheduler
        self.risk_manager = risk_manager
        self.log_store = log_store
        self.logger = logger

        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._running = False

        self.latest_tick: Optional[TickData] = None
        self.live_positions: List[PositionData] = []
        self.account_info = None
        self.last_heartbeat: Optional[datetime] = None
        self.engine_message: str = ""
        self._broker_disconnected = False
        self.latest_ema_60d: Optional[float] = None
        self.latest_rates: List[Dict[str, Any]] = []
        self.latest_rates_timeframe: Optional[str] = None
        self.latest_rates_lookback: Optional[int] = None
        self.latest_rates_at: Optional[datetime] = None
        self.latest_trend_window: Optional[str] = None
        self.latest_trend_ema: Optional[float] = None
        self.latest_trend_sma: Optional[float] = None
        self.latest_trend_sentiment: Optional[str] = None
        self.latest_trend_ema_series: List[Optional[float]] = []
        self.latest_trend_sma_series: List[Optional[float]] = []
        self.latest_ema60_sentiment: Optional[str] = None
        self.latest_sentiment_agree: Optional[bool] = None
        self.latest_last_close: Optional[float] = None
        self.latest_strategy_action: Optional[str] = None
        self.latest_strategy_reason: Optional[str] = None
        self.latest_strategy_plan: Optional[Dict[str, Any]] = None
        self.latest_strategy_checklist: Optional[Dict[str, Any]] = None
        self.latest_strategy_at: Optional[datetime] = None
        self.latest_trade_close_time: Optional[int] = None
        self.latest_live_candle_time: Optional[int] = None
        self._strategy_instance = None
        self._strategy_name = None
        self._strategy_symbol = None
        self._trade_journal_root = Path("trade_journal")
        self._trade_journal_root.mkdir(parents=True, exist_ok=True)
        self.latest_trade_close_time = self._load_latest_trade_close_time()
        self._trade_folders: Dict[int, Path] = {}
        self._last_positions_by_ticket: Dict[int, PositionData] = {}
        self._ema60_by_candle_ts: Dict[int, float] = {}

    # region engine lifecycle
    def start(self) -> None:
        with self._lock:
            if self._running:
                self.logger.info("Engine already running")
                return
            self._running = True
            self._stop_event.clear()
            self._thread = threading.Thread(target=self._run_loop, daemon=True)
            self._thread.start()
            self.logger.info("Engine started")

    def stop(self) -> None:
        with self._lock:
            if not self._running:
                return
            self._stop_event.set()
            self._running = False
            if self._thread:
                self._thread.join()
            self.logger.info("Engine stopped")

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self._iterate()
            except Exception as exc:  # pragma: no cover - safety net
                self.logger.exception("Engine loop error: %s", exc)
                self.engine_message = f"Error: {exc}"
            time.sleep(1)

    # endregion

    def _iterate(self) -> None:
        now = datetime.now(timezone.utc)
        self.last_heartbeat = now
        symbol = self.settings.symbol
        params = self.settings.strategy.params or {}
        terminal_path = params.get("terminal_path")
        if terminal_path and not self.mt5_client.connect_to_terminal(str(terminal_path)):
            self._broker_disconnected = True
            self.latest_tick = None
            self._strategy_instance = None
            self.engine_message = self.mt5_client.connection_message
            if self.execution is not None:
                self.execution.status = self.engine_message
            if self.monitor:
                self.monitor.status(now, self.engine_message)
            return
        tick = self.mt5_client.get_tick(symbol)
        self.latest_tick = tick
        self._broker_disconnected = False
        self.account_info = self.mt5_client.get_account_info()
        self.live_positions = self.mt5_client.get_positions(symbol)
        if self.execution is None:
            self._sync_trade_journal(now, tick)

        ema_source = params.get("ema_source_timeframe")
        file_ema = None if ema_source else self._read_external_ema()
        if file_ema is not None:
            self.latest_ema_60d = file_ema
        else:
            self.latest_ema_60d = None

        allowed = self.scheduler.is_allowed(now)
        if self.settings.scheduler.oanda_financing_buffer_minutes is not None:
            self.engine_message = "Watching US30 for a setup" if allowed else "Financing safeguard active"
            if allowed and (self._quote_status(tick, now) != "Open" or not 0 <= (now - tick.timestamp).total_seconds() <= 5):
                self.engine_message = "Waiting for US30 quotes"
                allowed = False
        else:
            self.engine_message = "Scheduler open" if allowed else "Outside trading window"

        if self.monitor:
            self.monitor.status(now, self.engine_message if tick else "US30 quote unavailable")
        if self.execution is not None:
            self.execution.refresh(self, now, tick, allowed)
        if not tick:
            return

        strategy_params = dict(self.settings.strategy.params or {})
        lookback = int(strategy_params.get("lookback", 200))
        timeframe = strategy_params.get("timeframe", "M1")
        ema_long = int(strategy_params.get("ema_long", strategy_params.get("ema_period", 60)))
        ema_short = int(strategy_params.get("ema_short", strategy_params.get("trend_window", 20)))
        sma_short = int(strategy_params.get("sma_short", ema_short))
        check_candles = int(strategy_params.get("number_of_check_candles", 5))
        confirm_needed = int(strategy_params.get("number_of_confirmation_candles", 1))
        gap_threshold_mode = str(strategy_params.get("gap_threshold_mode", "absolute")).strip().lower()
        reference_candles = int(strategy_params.get("gap_relative_reference_candles", 3))
        extra_gap_lookback = check_candles + max(1, reference_candles) if gap_threshold_mode == "relative" else check_candles
        lookback = max(
            lookback,
            ema_long + 2,
            ema_short + 2,
            sma_short + 2,
            extra_gap_lookback + confirm_needed + 2,
        )
        balance = None
        if self.account_info and self.account_info.balance is not None:
            balance = self.account_info.balance
        paper_positions = 0
        last_close = self.latest_trade_close_time
        daily_pnl = 0.0
        if self.execution is not None:
            last_close = self.execution.last_close
        elif self.monitor:
            balance, paper_positions, last_close, daily_pnl = self.monitor.mark(now, tick, allowed)
        if balance is not None:
            strategy_params["balance"] = balance
        strategy_params["timeframe"] = timeframe
        strategy_params["fixed_lot"] = float(self.settings.volume)
        open_positions = len([pos for pos in self.live_positions if pos.symbol == symbol])
        strategy_params["open_positions"] = paper_positions if self.monitor and self.execution is None else open_positions
        strategy_params["scheduler_open"] = allowed
        strategy_params["last_trade_close_time"] = last_close
        strategy_params["now_utc"] = now
        own = [pos for pos in self.live_positions if pos.symbol == symbol]
        strategy_params["position_side"] = own[0].direction.value if own else None
        if (
            self._strategy_instance is None
            or self._strategy_name != self.settings.strategy.name
            or self._strategy_symbol != symbol
        ):
            self._strategy_instance = load_strategy(self.settings.strategy.name, symbol, strategy_params, self.logger)
            self._strategy_name = self.settings.strategy.name
            self._strategy_symbol = symbol
        else:
            self._strategy_instance.params = strategy_params
        strategy = self._strategy_instance
        lookback = max(lookback, int(type(strategy).required_lookback(strategy_params)))
        rates = self.mt5_client.get_rates(symbol, timeframe, lookback)
        if not rates:
            if self.monitor:
                self.monitor.status(now, "No rates for strategy evaluation")
            self.logger.debug("No rates for strategy evaluation")
            return
        live_bar = rates[-1]
        live_ts_raw = live_bar.get("time")
        live_ts: Optional[int] = None
        if isinstance(live_ts_raw, datetime):
            live_ts = int(live_ts_raw.timestamp())
        elif live_ts_raw is not None:
            live_ts = int(live_ts_raw)
        self.latest_live_candle_time = live_ts
        if file_ema is not None and live_ts is not None:
                self._ema60_by_candle_ts[live_ts] = float(file_ema)

        rate_times: set[int] = set()
        for bar in rates:
            ts_raw = bar.get("time")
            ts: Optional[int] = None
            if isinstance(ts_raw, datetime):
                ts = int(ts_raw.timestamp())
            elif ts_raw is not None:
                ts = int(ts_raw)
            if ts is not None:
                rate_times.add(ts)
        if rate_times:
            for ts in list(self._ema60_by_candle_ts.keys()):
                if ts not in rate_times:
                    self._ema60_by_candle_ts.pop(ts, None)

        closed_rates = rates[:-1] if len(rates) > 1 else list(rates)
        ema_series: List[Optional[float]] = []
        for bar in closed_rates:
            ts_raw = bar.get("time")
            ts: Optional[int] = None
            if isinstance(ts_raw, datetime):
                ts = int(ts_raw.timestamp())
            elif ts_raw is not None:
                ts = int(ts_raw)
            ema_series.append(self._ema60_by_candle_ts.get(ts) if ts is not None else None)

        if ema_source:
            ema_series, file_ema = self._aligned_close_ema(
                symbol, timeframe, str(ema_source), ema_long, closed_rates, live_ts
            )
        self.latest_ema_60d = float(file_ema) if file_ema is not None else None
        strategy_params["ema60_series"] = ema_series
        strategy_params["ema60_value"] = self.latest_ema_60d

        self.latest_rates = list(closed_rates)
        self.latest_rates_timeframe = timeframe
        self.latest_rates_lookback = lookback
        self.latest_rates_at = datetime.now(timezone.utc)
        trend_window_label = f"EMA{ema_long} ({ema_source or 'file'})"
        self._update_trend_snapshot(
            closed_rates,
            ema_long,
            None,
            trend_window_label,
            ema_override=self.latest_ema_60d,
            ema_series_override=ema_series,
        )
        strategy.params = strategy_params
        result = strategy.evaluate(rates, tick)
        self.latest_strategy_action = result.action.value
        self.latest_strategy_reason = result.reason
        self.latest_strategy_plan = result.metadata.get("plan")
        self.latest_strategy_checklist = result.metadata.get("checklist")
        self.latest_strategy_at = datetime.now(timezone.utc)
        self._update_ema60_alignment()
        if self.execution is not None:
            if allowed and result.action != SignalAction.HOLD:
                self.execution.consider(self, result, now, tick)
            elif result.metadata.get("exit"):
                self.execution.request_exit(self, now, tick, result.metadata["exit"].get("reason", "Strategy exit"))
            elif allowed and self.monitor and (live_ts, result.reason) != self._logged_hold:
                with closing(self.monitor.connect()) as db, db:
                    self.monitor.event(db, now, "Strategy hold", result.metadata)
                self._logged_hold = (live_ts, result.reason)
            if self.execution.research:
                try:
                    quotes_active = self._quote_status(tick, datetime.now(timezone.utc)) == "Open"
                    self.execution.research.observe(self, now, tick, allowed and quotes_active)
                except Exception:
                    self.logger.exception("Forward outcome measurement failed")
            return
        if self.monitor:
            if allowed:
                self.monitor.evaluate(now, tick, live_ts, result, balance, daily_pnl, self.latest_ema_60d)
            return
        if not allowed:
            return
        if result.action == SignalAction.HOLD:
            return

        self.logger.info("Strategy %s signaled %s (%s)", self.settings.strategy.name.value, result.action.value, result.reason)
        self._execute_signal(result.action, tick)

    @staticmethod
    def _quote_status(tick: Optional[TickData], now: datetime) -> str:
        if tick is None:
            return "Awaiting quotes"
        if not (0 < tick.bid <= tick.ask and math.isfinite(tick.ask)):
            return "Invalid quote"
        age = (now - tick.timestamp).total_seconds()
        # MT5 and the local clock can differ by a fraction of a second.
        if age < -1:
            return "Quote clock mismatch"
        if age >= 300:
            return "No recent quotes"
        return "Open"

    def _execute_signal(self, action: SignalAction, tick: TickData) -> None:
        if action not in (SignalAction.BUY, SignalAction.SELL):
            return
        if not self.settings.is_live_enabled():
            self.logger.warning("Live trading disabled; signal ignored")
            self.engine_message = "Live trading disabled"
            return
        if (
            self.latest_trade_close_time is not None
            and self.latest_live_candle_time is not None
            and self.latest_live_candle_time <= self.latest_trade_close_time
        ):
            self.logger.warning(
                "Blocked %s: waiting for next candle after close (close=%s, live=%s)",
                action.value,
                self.latest_trade_close_time,
                self.latest_live_candle_time,
            )
            self.engine_message = "Waiting for next candle after close"
            return
        symbol = self.settings.symbol
        now = datetime.now(timezone.utc)

        spread_ok, spread_reason = self._spread_allowed(tick)
        if not spread_ok:
            self.logger.warning("Spread filter blocked trade: %s", spread_reason)
            self.engine_message = f"Spread too wide ({spread_reason})"
            return

        broker_label = "live"
        open_positions = len([pos for pos in self.live_positions if pos.symbol == symbol])
        balance = None
        if self.account_info and self.account_info.balance is not None:
            balance = float(self.account_info.balance)
        can_trade, reason = self.risk_manager.can_open(symbol, open_positions, now, balance)
        if not can_trade:
            self.logger.warning("Risk check blocked %s trade: %s", action.value, reason)
            return

        try:
            plan = self.latest_strategy_plan or {}
            plan_side = str(plan.get("side") or "").upper()
            action_side = "BUY" if action == SignalAction.BUY else "SELL"
            volume = self.settings.volume
            stop_loss = None
            take_profit = None
            if plan_side == action_side:
                if plan.get("lots") is not None:
                    volume = float(plan.get("lots"))
                stop_loss = plan.get("sl")
                take_profit = plan.get("tp")
            max_account_risk_pct = (self.settings.strategy.params or {}).get(
                "max_account_risk_pct"
            )
            risk_options = {}
            if max_account_risk_pct is not None:
                volume = min(volume, self.settings.volume)
                risk_options["max_account_risk_pct"] = float(max_account_risk_pct)
            trade_action = TradeAction.BUY if action == SignalAction.BUY else TradeAction.SELL
            self.live_broker.execute_trade(
                symbol,
                trade_action,
                volume,
                deviation=self.settings.live_order_deviation,
                stop_loss=stop_loss,
                take_profit=take_profit,
                **risk_options,
            )
            self.engine_message = f"{broker_label.title()} {action.value} executed"
            self.risk_manager.register_trade(symbol, now)
        except Exception as exc:
            self.logger.error("Failed to execute %s trade: %s", broker_label, exc)
            self.engine_message = f"Error executing trade: {exc}"

    def _sync_trade_journal(self, now: datetime, tick: Optional[TickData]) -> None:
        current: Dict[int, PositionData] = {}
        for pos in self.live_positions:
            try:
                ticket = int(pos.id)
            except (TypeError, ValueError):
                continue
            current[ticket] = pos

        for ticket, pos in current.items():
            if ticket in self._last_positions_by_ticket:
                continue
            entry_tick = tick if tick and tick.symbol == pos.symbol else self.mt5_client.get_tick(pos.symbol)
            self._journal_entry(ticket, pos, entry_tick, now)

        for ticket, pos in list(self._last_positions_by_ticket.items()):
            if ticket in current:
                continue
            close_tick = tick if tick and tick.symbol == pos.symbol else self.mt5_client.get_tick(pos.symbol)
            self._journal_close(ticket, pos, close_tick, now, reason="position_closed_detected")
            self._trade_folders.pop(ticket, None)

        self._last_positions_by_ticket = current

    def _journal_entry(
        self,
        ticket: int,
        position: PositionData,
        tick: Optional[TickData],
        now: datetime,
    ) -> None:
        folder = self._trade_folders.get(ticket)
        if folder is None:
            folder = self._build_trade_folder(ticket, position, now)
            self._trade_folders[ticket] = folder
        entry_path = folder / "entry.json"
        if not entry_path.exists():
            payload = {
                "timestamp_utc": now,
                "ticket": ticket,
                "symbol": position.symbol,
                "side": position.direction.value,
                "volume": position.volume,
                "entry_price": position.open_price,
                "stop_loss": position.stop_loss,
                "take_profit": position.take_profit,
                "open_time": position.open_time,
                "pnl": position.pnl,
                "position_snapshot": position.model_dump(),
                "tick_snapshot": tick.model_dump() if tick else None,
            }
            self._write_journal_file(entry_path, payload)
        settings_path = folder / "settings.json"
        if not settings_path.exists():
            self._write_journal_file(settings_path, self.settings.model_dump())

    def _journal_close(
        self,
        ticket: int,
        position: PositionData,
        tick: Optional[TickData],
        now: datetime,
        reason: str,
        result: Optional[Dict[str, Any]] = None,
    ) -> None:
        close_time_epoch = int(now.timestamp())
        if tick and isinstance(tick.timestamp, datetime):
            close_time_epoch = int(tick.timestamp.astimezone(timezone.utc).timestamp())
        folder = self._trade_folders.get(ticket)
        if folder is None:
            folder = self._build_trade_folder(ticket, position, now)
            self._trade_folders[ticket] = folder
        close_path = folder / "close.json"
        if close_path.exists():
            self.latest_trade_close_time = close_time_epoch
            return
        close_price = None
        if tick:
            close_price = tick.bid if position.direction == TradeAction.BUY else tick.ask
        if position.symbol and position.pnl is not None:
            self.risk_manager.register_trade_result(position.symbol, position.pnl, now)
        payload = {
            "timestamp_utc": now,
            "ticket": ticket,
            "symbol": position.symbol,
            "side": position.direction.value,
            "volume": position.volume,
            "entry_price": position.open_price,
            "stop_loss": position.stop_loss,
            "take_profit": position.take_profit,
            "pnl": position.pnl,
            "close_price_estimate": close_price,
            "close_reason": reason,
            "close_result": result,
            "last_position_snapshot": position.model_dump(),
            "tick_snapshot": tick.model_dump() if tick else None,
        }
        self._write_journal_file(close_path, payload)
        self.latest_trade_close_time = close_time_epoch

    def _build_trade_folder(self, ticket: int, position: PositionData, now: datetime) -> Path:
        stamp = (position.open_time or now).astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        symbol = position.symbol or "UNKNOWN"
        side = position.direction.value
        folder = self._trade_journal_root / f"{stamp}_{symbol}_{side}_{ticket}"
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    @staticmethod
    def _json_default(value: object) -> str:
        if isinstance(value, datetime):
            return value.astimezone(timezone.utc).isoformat()
        return str(value)

    def _write_journal_file(self, path: Path, payload: Dict[str, Any]) -> None:
        path.write_text(json.dumps(payload, indent=2, default=self._json_default), encoding="utf-8")

    @staticmethod
    def _parse_epoch(value: Any) -> Optional[int]:
        if isinstance(value, datetime):
            return int(value.astimezone(timezone.utc).timestamp())
        if isinstance(value, (int, float)):
            return int(value)
        if isinstance(value, str):
            cleaned = value.strip()
            if not cleaned:
                return None
            if cleaned.endswith("Z"):
                cleaned = f"{cleaned[:-1]}+00:00"
            try:
                parsed = datetime.fromisoformat(cleaned)
            except ValueError:
                return None
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return int(parsed.astimezone(timezone.utc).timestamp())
        return None

    def _load_latest_trade_close_time(self) -> Optional[int]:
        latest: Optional[int] = None
        for close_path in self._trade_journal_root.glob("*/close.json"):
            try:
                payload = json.loads(close_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            candidate: Optional[int] = None
            tick_snapshot = payload.get("tick_snapshot")
            if isinstance(tick_snapshot, dict):
                candidate = self._parse_epoch(tick_snapshot.get("timestamp"))
            if candidate is None:
                candidate = self._parse_epoch(payload.get("timestamp_utc"))
            if candidate is None:
                continue
            if latest is None or candidate > latest:
                latest = candidate
        return latest

    def manual_trade(self, request: ManualTradeRequest) -> Dict[str, object]:
        if not self.settings.is_live_enabled():
            raise RuntimeError("Live trading disabled")
        if (self.settings.strategy.params or {}).get("max_account_risk_pct") is not None:
            raise RuntimeError("Manual entry requires a stop to enforce this preset's risk cap")
        symbol = request.symbol or self.settings.symbol
        volume = request.volume or self.settings.volume
        tick = self.latest_tick or self.mt5_client.get_tick(symbol)
        if not tick:
            raise RuntimeError("Tick data unavailable for manual trade")
        sentiment_ok, sentiment_reason = self._sentiment_allowed(request.action)
        if not sentiment_ok:
            raise RuntimeError(f"Sentiment blocked: {sentiment_reason}")
        spread_ok, spread_reason = self._spread_allowed(tick)
        if not spread_ok:
            raise RuntimeError(f"Spread filter blocked trade: {spread_reason}")
        action = request.action
        now = datetime.now(timezone.utc)
        open_positions = len([pos for pos in self.live_positions if pos.symbol == symbol])
        balance = None
        if self.account_info and self.account_info.balance is not None:
            balance = float(self.account_info.balance)
        can_trade, reason = self.risk_manager.can_open(symbol, open_positions, now, balance)
        if not can_trade:
            raise RuntimeError(f"Risk blocked trade: {reason}")
        result = self.live_broker.execute_trade(
            symbol,
            action,
            volume,
            deviation=self.settings.live_order_deviation,
        )
        self.risk_manager.register_trade(symbol, now)
        return {"mode": "live", "result": result}

    def manual_close(self, request: ManualCloseRequest) -> Dict[str, object]:
        if not self.settings.is_live_enabled():
            raise RuntimeError("Live trading disabled")
        ticket = int(request.ticket)
        position = next((pos for pos in self.live_positions if int(pos.id) == ticket), None)
        if position is None:
            for pos in self.mt5_client.get_positions():
                if int(pos.id) == ticket:
                    position = pos
                    break
        if position is None:
            raise RuntimeError(f"Position {ticket} not found")
        symbol = request.symbol or position.symbol
        if not symbol:
            raise RuntimeError("Symbol required to close position")
        volume = request.volume if request.volume is not None else position.volume
        if volume <= 0:
            raise RuntimeError("Invalid volume for close request")
        now = datetime.now(timezone.utc)
        tick = self.mt5_client.get_tick(symbol)
        result = self.live_broker.close_position(
            ticket,
            symbol,
            volume,
            deviation=self.settings.live_order_deviation,
        )
        self.engine_message = f"Live close requested for {symbol} ({ticket})"
        self._journal_close(ticket, position, tick, now, reason="manual_close_request", result=result)
        return {"mode": "live", "result": result}

    def get_status(self) -> EngineStatus:
        now = datetime.now(timezone.utc)
        allowed = self.scheduler.is_allowed(now)
        market_status = "Disconnected" if self._broker_disconnected else self._quote_status(self.latest_tick, now)
        return EngineStatus(
            running=self._running,
            last_heartbeat=self.last_heartbeat,
            scheduler_allowed=allowed,
            scheduler_override_until_utc=self.scheduler.override_until(now),
            next_window_open_utc=None if allowed else self.scheduler.next_open(now),
            financing_exit_utc=self.scheduler.financing_exit_at(now) if self.settings.scheduler.oanda_financing_buffer_minutes is not None else None,
            estimated_broker_open_utc=self.scheduler.estimated_broker_open(now) if self.settings.scheduler.oanda_financing_buffer_minutes is not None and market_status != "Open" else None,
            market_open=market_status == "Open",
            market_status=market_status,
            message=self.engine_message,
        )

    def get_tick_snapshot(self) -> Optional[TickData]:
        return self.latest_tick

    def get_indicator_snapshot(self) -> Dict[str, Optional[float]]:
        return {"ema_60d": self.latest_ema_60d}

    def get_rates_snapshot(self) -> Dict[str, object]:
        return {
            "rates": list(self.latest_rates),
            "timeframe": self.latest_rates_timeframe,
            "lookback": self.latest_rates_lookback,
            "updated_at": self.latest_rates_at.isoformat() if self.latest_rates_at else None,
            "trend_window": self.latest_trend_window,
            "trend_ema": self.latest_trend_ema,
            "trend_sma": self.latest_trend_sma,
            "trend_sentiment": self.latest_trend_sentiment,
            "trend_ema_series": list(self.latest_trend_ema_series),
            "trend_sma_series": list(self.latest_trend_sma_series),
            "ema60_value": self.latest_ema_60d,
            "ema60_sentiment": self.latest_ema60_sentiment,
            "sentiment_agree": self.latest_sentiment_agree,
            "last_close": self.latest_last_close,
            "strategy_action": self.latest_strategy_action,
            "strategy_reason": self.latest_strategy_reason,
            "strategy_plan": self.latest_strategy_plan,
            "strategy_checklist": self.latest_strategy_checklist,
            "strategy_at": self.latest_strategy_at.isoformat() if self.latest_strategy_at else None,
        }

    def _update_trend_snapshot(
        self,
        rates: List[Dict[str, Any]],
        ema_window: int,
        sma_window: Optional[int],
        window_label: str,
        ema_override: Optional[float] = None,
        ema_series_override: Optional[List[Optional[float]]] = None,
    ) -> None:
        closes = [rate.get("close", 0.0) for rate in rates]
        if ema_series_override is not None and len(ema_series_override) == len(closes):
            ema_series = list(ema_series_override)
        elif ema_override is not None:
            ema_series = [ema_override for _ in closes]
        else:
            ema_series = self._ema_series([float(value or 0.0) for value in closes], ema_window)
        if sma_window is None:
            sma_series = [None for _ in closes]
        else:
            sma_series = self._sma_series(closes, sma_window)
        self.latest_trend_window = window_label
        self.latest_trend_ema_series = ema_series
        self.latest_trend_sma_series = sma_series
        self.latest_trend_ema = ema_series[-1] if ema_series else None
        self.latest_trend_sma = sma_series[-1] if sma_series else None
        if sma_window is None:
            self.latest_trend_sentiment = None
        elif self.latest_trend_ema is not None and self.latest_trend_sma is not None:
            self.latest_trend_sentiment = "Long" if self.latest_trend_ema >= self.latest_trend_sma else "Short"
        else:
            self.latest_trend_sentiment = None

    def _update_ema60_alignment(self) -> None:
        last_close = None
        if self.latest_rates:
            last_close = self.latest_rates[-1].get("close")
        self.latest_last_close = last_close
        ema60 = self.latest_ema_60d
        if last_close is None or ema60 is None:
            self.latest_ema60_sentiment = None
            self.latest_sentiment_agree = None
            return
        ema60_sentiment = "Long" if last_close >= ema60 else "Short"
        self.latest_ema60_sentiment = ema60_sentiment
        trend = self.latest_trend_sentiment
        if trend is None:
            self.latest_sentiment_agree = None
        else:
            self.latest_sentiment_agree = trend == ema60_sentiment

    @staticmethod
    def _sma_series(values: List[float], window: int) -> List[Optional[float]]:
        if window <= 0:
            return [None for _ in values]
        series: List[Optional[float]] = []
        running_sum = 0.0
        for idx, value in enumerate(values):
            running_sum += value
            if idx >= window:
                running_sum -= values[idx - window]
            if idx + 1 < window:
                series.append(None)
            else:
                series.append(running_sum / window)
        return series

    @staticmethod
    def _ema_series(values: List[float], window: int) -> List[Optional[float]]:
        if window <= 0:
            return [None for _ in values]
        if len(values) < window:
            return [None for _ in values]
        ema_series: List[Optional[float]] = [None for _ in values]
        smoothing = 2 / (window + 1)
        ema = sum(values[:window]) / window
        ema_series[window - 1] = ema
        for idx in range(window, len(values)):
            ema = (values[idx] - ema) * smoothing + ema
            ema_series[idx] = ema
        return ema_series

    def _spread_allowed(self, tick: TickData) -> tuple[bool, str]:
        max_spread = float(self.settings.strategy.params.get("max_spread", 0.0))
        if max_spread <= 0:
            return True, "Spread filter disabled"
        tick_size = self.mt5_client.get_symbol_trade_tick_size(tick.symbol)
        if tick_size and tick_size > 0:
            spread_index_points = tick.spread / tick_size
            if spread_index_points <= max_spread:
                return True, "Spread OK"
            return False, f"{spread_index_points:.2f} idx pts > {max_spread:.2f} idx pts"
        if tick.spread <= max_spread:
            return True, "Spread OK"
        return False, f"{tick.spread:.5f} > {max_spread:.5f}"

    def _sentiment_allowed(self, action) -> tuple[bool, str]:
        checklist = self.latest_strategy_checklist or {}
        locked = checklist.get("locked_direction")
        if isinstance(locked, str) and locked.upper() in {"LONG", "SHORT"}:
            desired = "LONG" if str(action).upper().endswith("BUY") else "SHORT"
            if desired != locked.upper():
                return False, f"Locked direction is {locked}"
            return True, "Locked direction OK"
        return True, "No locked direction"

    def _aligned_close_ema(
        self,
        symbol: str,
        timeframe: str,
        source_timeframe: str,
        period: int,
        closed_rates: list[dict[str, Any]],
        live_ts: int | None,
    ) -> tuple[list[float | None], float | None]:
        durations = {"M1": 60, "M5": 300, "M15": 900, "M30": 1800, "H1": 3600}
        source_duration = durations.get(source_timeframe)
        candle_duration = durations.get(timeframe)
        if source_duration is None or candle_duration is None or live_ts is None or period < 1:
            return [None] * len(closed_rates), None

        source = self.mt5_client.get_rates(
            symbol, source_timeframe, max(250, period * 10 + len(closed_rates))
        )
        if not source:
            return [None] * len(closed_rates), None
        confirmed = source[:-1]
        ends = [int(bar["time"]) + source_duration for bar in confirmed]
        values = self._ema_series([float(bar["close"]) for bar in confirmed], period)

        def at(cutoff: int) -> float | None:
            index = bisect_right(ends, cutoff) - 1
            if index < 0 or cutoff - ends[index] >= source_duration:
                return None
            return values[index]

        return [at(int(bar["time"]) + candle_duration) for bar in closed_rates], at(live_ts)

    def _read_external_ema(self) -> Optional[float]:
        appdata = os.environ.get("APPDATA")
        if not appdata:
            return None
        path = Path(appdata) / "MetaQuotes" / "Terminal" / "Common" / "Files" / "dee_ema60.csv"
        try:
            raw_bytes = path.read_bytes()
        except OSError:
            return None
        if not raw_bytes:
            return None
        for encoding in ("utf-8", "utf-16", "utf-16-le", "utf-16-be"):
            try:
                raw = raw_bytes.decode(encoding, errors="ignore").replace("\x00", "").strip()
            except (UnicodeDecodeError, ValueError):
                continue
            if not raw:
                continue
            match = re.search(r"(-?\d+(?:\.\d+)?)\s*$", raw)
            if not match:
                continue
            try:
                return float(match.group(1))
            except ValueError:
                continue
        return None

    def get_positions_snapshot(self) -> Dict[str, List[PositionData]]:
        return {
            "live": self.live_positions,
        }

    def get_account_snapshot(self) -> Dict[str, Optional[float]]:
        account = self.account_info
        payload = account.model_dump() if account else {}
        payload["mode"] = self.settings.trading_mode_label()
        return payload

    def update_settings(self, new_settings: AppSettings) -> AppSettings:
        self.settings = new_settings
        self.scheduler.update(new_settings.scheduler)
        self.risk_manager.update_settings(new_settings.risk)
        saved = self.settings_store.save(new_settings)
        self.logger.info("Settings updated (mode: %s)", new_settings.trading_mode_label())
        return saved

    def reload_settings(self) -> AppSettings:
        self.settings = self.settings_store.load()
        self.scheduler.update(self.settings.scheduler)
        self.risk_manager.update_settings(self.settings.risk)
        return self.settings

    def get_settings(self) -> AppSettings:
        return self.settings
