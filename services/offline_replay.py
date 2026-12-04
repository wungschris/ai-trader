"""Offline snapshot storage and replay runner for strategy backtests."""
from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean
from typing import Any, Dict, List, Optional

from core.models import AppSettings, SignalAction, TickData, TradeAction
from core.scheduler import TradingScheduler
from core.strategy_loader import load_strategy


SNAPSHOT_DIR = Path("snapshots")
REPLAY_DIR = SNAPSHOT_DIR / "replays"


@dataclass
class ReplayTrade:
    ticket: int
    symbol: str
    side: str
    volume: float
    entry_time: str
    entry_price: float
    sl: float
    tp: float
    exit_time: str
    exit_price: float
    result: str
    pnl: float
    pnl_pct: float


class SnapshotStore:
    def __init__(self, root: Path = SNAPSHOT_DIR):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)

    def list_snapshots(self) -> List[Dict[str, Any]]:
        snapshots: List[Dict[str, Any]] = []
        for path in sorted(self.root.glob("*.json")):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            meta = payload.get("meta", {})
            if meta:
                meta["id"] = meta.get("id") or path.stem
                meta["file"] = path.name
                snapshots.append(meta)
        return snapshots

    def save_snapshot(
        self,
        meta: Dict[str, Any],
        rates: List[Dict[str, Any]],
        ema60: Optional[List[Optional[float]]] = None,
    ) -> Dict[str, Any]:
        snapshot_id = meta.get("id") or self._build_snapshot_id(meta)
        meta["id"] = snapshot_id
        meta["created_at_utc"] = meta.get("created_at_utc") or datetime.now(timezone.utc).isoformat()
        payload: Dict[str, Any] = {"meta": meta, "rates": rates}
        if ema60 is not None:
            payload["ema60"] = ema60
        path = self.root / f"{snapshot_id}.json"
        path.write_text(json.dumps(payload, indent=2, default=_json_default), encoding="utf-8")
        return meta

    def load_snapshot(self, snapshot_id: str) -> Dict[str, Any]:
        path = self.root / f"{snapshot_id}.json"
        if not path.exists():
            raise FileNotFoundError(f"Snapshot {snapshot_id} not found")
        return json.loads(path.read_text(encoding="utf-8"))

    @staticmethod
    def _build_snapshot_id(meta: Dict[str, Any]) -> str:
        symbol = meta.get("symbol", "SYMBOL")
        timeframe = meta.get("timeframe", "M1")
        start = meta.get("start_utc", "start")
        end = meta.get("end_utc", "end")
        safe_start = "".join(ch for ch in str(start) if ch.isdigit() or ch == "T")
        safe_end = "".join(ch for ch in str(end) if ch.isdigit() or ch == "T")
        return f"{symbol}_{timeframe}_{safe_start}_{safe_end}"


class OfflineReplayManager:
    def __init__(self, snapshot_store: SnapshotStore, logger):
        self.snapshot_store = snapshot_store
        self.logger = logger
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._state: Dict[str, Any] = {
            "running": False,
            "progress": {},
            "summary": {},
            "trades": [],
            "message": "Idle",
            "snapshot": None,
        }
        self._ticket_seed = 900000
        self._balance_start = 10000.0
        self._balance = 10000.0
        self._settings_snapshot: Optional[Dict[str, Any]] = None
        REPLAY_DIR.mkdir(parents=True, exist_ok=True)

    def start(self, snapshot_id: str, settings: AppSettings, starting_balance: float, speed: float) -> None:
        with self._lock:
            if self._state.get("running"):
                raise RuntimeError("Replay already running")
            payload = self.snapshot_store.load_snapshot(snapshot_id)
            rates = payload.get("rates", [])
            meta = payload.get("meta", {})
            ema_series = payload.get("ema60")
            if not rates:
                raise RuntimeError("Snapshot has no rates")
            if not ema_series:
                raise RuntimeError("Snapshot missing EMA60 series; please re-download")
            if len(ema_series) != len(rates):
                raise RuntimeError("Snapshot EMA60 length mismatch; please re-download")
            self._settings_snapshot = settings.model_dump()
            self._balance_start = max(0.0, float(starting_balance))
            self._balance = self._balance_start
            self._state = {
                "running": True,
                "progress": {"index": 0, "total": len(rates)},
                "summary": {},
                "trades": [],
                "message": "Running",
                "snapshot": meta,
            }
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run_replay,
                args=(snapshot_id, rates, ema_series, meta, settings, speed),
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        with self._lock:
            if self._state.get("running"):
                self._state["message"] = "Stopping"

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return json.loads(json.dumps(self._state, default=_json_default))

    def _run_replay(
        self,
        snapshot_id: str,
        rates: List[Dict[str, Any]],
        ema_series: List[Optional[float]],
        meta: Dict[str, Any],
        settings: AppSettings,
        speed: float,
    ) -> None:
        symbol = meta.get("symbol") or settings.symbol
        timeframe = meta.get("timeframe") or settings.strategy.params.get("timeframe", "M1")
        scheduler = TradingScheduler(settings.scheduler)
        strategy_params = dict(settings.strategy.params or {})
        strategy = load_strategy(settings.strategy.name, symbol, strategy_params, self.logger)
        symbol_config = dict(strategy_params.get("symbol_config", {}) or {})
        commission_per_lot = float(strategy_params.get("commission_per_lot_usd", 0.0) or 0.0)
        sleep_s = 0 if speed <= 0 else 1 / max(speed, 1)
        open_trade: Optional[Dict[str, Any]] = None
        trades: List[ReplayTrade] = []
        last_trade_close_time: Optional[int] = None

        for idx in range(len(rates)):
            if self._stop_event.is_set():
                break
            if idx < 2:
                self._update_progress(idx, rates)
                if sleep_s:
                    time.sleep(sleep_s)
                continue

            bar = rates[idx]
            bar_time = _bar_time(bar)
            if bar_time is None:
                self._update_progress(idx, rates)
                if sleep_s:
                    time.sleep(sleep_s)
                continue
            bar_dt = datetime.fromtimestamp(bar_time, tz=timezone.utc)

            if open_trade is not None:
                close_result = _check_exit(open_trade, bar)
                if close_result is not None:
                    exit_price, result = close_result
                    trade = self._finalize_trade(open_trade, exit_price, bar_dt, result)
                    trades.append(trade)
                    open_trade = None
                    last_trade_close_time = bar_time

            lookback = int(strategy_params.get("lookback", 200))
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
            start_idx = max(0, idx - lookback + 1)
            closed_rates = rates[start_idx : idx + 1]
            if closed_rates:
                rates_for_strategy = closed_rates + [closed_rates[-1]]
            else:
                rates_for_strategy = []

            tick_price = bar.get("close", 0.0) or 0.0
            tick = TickData(
                symbol=symbol,
                bid=float(tick_price),
                ask=float(tick_price),
                spread=0.0,
                timestamp=bar_dt,
            )
            scheduler_open = scheduler.is_allowed(bar_dt)
            strategy.params = dict(strategy_params)
            ema_window = ema_series[start_idx : idx + 1] if ema_series else []
            ema_value = ema_window[-1] if ema_window else None
            strategy.params.update(
                {
                    "timeframe": timeframe,
                    "ema60_series": ema_window,
                    "ema60_value": ema_value,
                    "fixed_lot": float(settings.volume),
                    "balance": self._balance,
                    "open_positions": 1 if open_trade else 0,
                    "scheduler_open": scheduler_open,
                    "last_trade_close_time": last_trade_close_time,
                }
            )
            result = strategy.evaluate(rates_for_strategy, tick)
            if open_trade is None and result.action in (SignalAction.BUY, SignalAction.SELL):
                plan = result.metadata.get("plan") or {}
                open_trade = self._open_trade_from_plan(
                    symbol,
                    bar_dt,
                    plan,
                    result.action,
                    symbol_config,
                    commission_per_lot,
                )

            self._update_state(idx, rates, bar_dt, open_trade, trades)
            if sleep_s:
                time.sleep(sleep_s)

        self._update_state(len(rates), rates, None, open_trade, trades)
        self._finalize_state(snapshot_id, trades)

    def _open_trade_from_plan(
        self,
        symbol: str,
        bar_dt: datetime,
        plan: Dict[str, Any],
        action: SignalAction,
        symbol_config: Dict[str, Any],
        commission_per_lot: float,
    ) -> Optional[Dict[str, Any]]:
        entry = plan.get("entry")
        sl = plan.get("sl")
        tp = plan.get("tp")
        lots = plan.get("lots")
        if entry is None or sl is None or tp is None or lots is None:
            return None
        self._ticket_seed += 1
        return {
            "ticket": self._ticket_seed,
            "symbol": symbol,
            "side": "BUY" if action == SignalAction.BUY else "SELL",
            "volume": float(lots),
            "entry_time": bar_dt,
            "entry_price": float(entry),
            "sl": float(sl),
            "tp": float(tp),
            "symbol_config": symbol_config,
            "commission_per_lot_usd": commission_per_lot,
        }

    def _finalize_trade(self, trade: Dict[str, Any], exit_price: float, exit_dt: datetime, result: str) -> ReplayTrade:
        entry_price = float(trade["entry_price"])
        side = trade["side"]
        volume = float(trade["volume"])
        point_value = _point_value_from_settings(trade.get("symbol_config"))
        commission_per_lot = float(trade.get("commission_per_lot_usd", 0.0) or 0.0)
        commission = commission_per_lot * volume
        delta = exit_price - entry_price
        if side == "SELL":
            delta = -delta
        pnl = (delta * point_value * volume) - commission
        self._balance += pnl
        pnl_pct = (pnl / self._balance_start) * 100 if self._balance_start else 0.0
        return ReplayTrade(
            ticket=int(trade["ticket"]),
            symbol=trade["symbol"],
            side=side,
            volume=volume,
            entry_time=trade["entry_time"].isoformat(),
            entry_price=entry_price,
            sl=float(trade["sl"]),
            tp=float(trade["tp"]),
            exit_time=exit_dt.isoformat(),
            exit_price=exit_price,
            result=result,
            pnl=round(pnl, 2),
            pnl_pct=round(pnl_pct, 2),
        )

    def _update_progress(self, idx: int, rates: List[Dict[str, Any]]) -> None:
        with self._lock:
            self._state["progress"] = {"index": idx, "total": len(rates)}

    def _update_state(
        self,
        idx: int,
        rates: List[Dict[str, Any]],
        bar_dt: Optional[datetime],
        open_trade: Optional[Dict[str, Any]],
        trades: List[ReplayTrade],
    ) -> None:
        summary = _build_summary(trades, self._balance_start, self._balance)
        with self._lock:
            self._state["progress"] = {
                "index": idx,
                "total": len(rates),
                "current_time": bar_dt.isoformat() if bar_dt else None,
            }
            self._state["open_trade"] = _trade_state(open_trade)
            self._state["trades"] = [t.__dict__ for t in trades]
            self._state["summary"] = summary

    def _finalize_state(self, snapshot_id: str, trades: List[ReplayTrade]) -> None:
        summary = _build_summary(trades, self._balance_start, self._balance)
        with self._lock:
            self._state["running"] = False
            self._state["summary"] = summary
            self._state["message"] = "Stopped" if self._stop_event.is_set() else "Completed"
        self._save_replay_result(snapshot_id, trades, summary)

    def _save_replay_result(self, snapshot_id: str, trades: List[ReplayTrade], summary: Dict[str, Any]) -> None:
        payload = {
            "snapshot_id": snapshot_id,
            "finished_at_utc": datetime.now(timezone.utc).isoformat(),
            "balance_start": self._balance_start,
            "balance_end": self._balance,
            "summary": summary,
            "trades": [t.__dict__ for t in trades],
            "settings_snapshot": self._settings_snapshot,
        }
        filename = f"{snapshot_id}_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.json"
        path = REPLAY_DIR / filename
        path.write_text(json.dumps(payload, indent=2, default=_json_default), encoding="utf-8")


def _bar_time(bar: Dict[str, Any]) -> Optional[int]:
    ts = bar.get("time")
    if ts is None:
        return None
    try:
        return int(ts)
    except (TypeError, ValueError):
        return None


def _check_exit(trade: Dict[str, Any], bar: Dict[str, Any]) -> Optional[tuple[float, str]]:
    high = float(bar.get("high", 0.0))
    low = float(bar.get("low", 0.0))
    side = trade["side"]
    sl = float(trade["sl"])
    tp = float(trade["tp"])
    if side == "BUY":
        sl_hit = low <= sl
        tp_hit = high >= tp
        if sl_hit:
            return sl, "SL"
        if tp_hit:
            return tp, "TP"
    else:
        sl_hit = high >= sl
        tp_hit = low <= tp
        if sl_hit:
            return sl, "SL"
        if tp_hit:
            return tp, "TP"
    return None


def _point_value_from_settings(symbol_config: Optional[Dict[str, Any]]) -> float:
    if not symbol_config:
        return 1.0
    return float(symbol_config.get("value_per_index_point_per_lot_usd", 1.0))


def _trade_state(open_trade: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not open_trade:
        return None
    return {
        "ticket": open_trade["ticket"],
        "symbol": open_trade["symbol"],
        "side": open_trade["side"],
        "volume": open_trade["volume"],
        "entry_time": open_trade["entry_time"].isoformat(),
        "entry_price": open_trade["entry_price"],
        "sl": open_trade["sl"],
        "tp": open_trade["tp"],
    }


def _build_summary(trades: List[ReplayTrade], balance_start: float, balance_end: float) -> Dict[str, Any]:
    pnls = [t.pnl for t in trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    win_rate = (len(wins) / len(pnls) * 100) if pnls else 0.0
    return {
        "trades": len(pnls),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": round(win_rate, 2),
        "net_pnl": round(sum(pnls), 2) if pnls else 0.0,
        "avg_win": round(mean(wins), 2) if wins else 0.0,
        "avg_loss": round(mean(losses), 2) if losses else 0.0,
        "balance_start": round(balance_start, 2),
        "balance_end": round(balance_end, 2),
    }


def _json_default(value: object) -> str:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    return str(value)
