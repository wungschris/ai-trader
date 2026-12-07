"""Thin wrapper around the MetaTrader5 package with extra safety checks."""
from __future__ import annotations

import math
from time import monotonic
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from .broker_clock import broker_offset_seconds
from .models import AccountData, PositionData, TickData, TradeAction

try:
    import MetaTrader5 as mt5
except ImportError:  # pragma: no cover - package might be missing in dev env
    mt5 = None


TIMEFRAME_MAP = {
    "M1": getattr(mt5, "TIMEFRAME_M1", 1) if mt5 else 1,
    "M5": getattr(mt5, "TIMEFRAME_M5", 5) if mt5 else 5,
    "M15": getattr(mt5, "TIMEFRAME_M15", 15) if mt5 else 15,
    "M30": getattr(mt5, "TIMEFRAME_M30", 30) if mt5 else 30,
    "H1": getattr(mt5, "TIMEFRAME_H1", 60) if mt5 else 60,
    "H4": getattr(mt5, "TIMEFRAME_H4", 240) if mt5 else 240,
    "D1": getattr(mt5, "TIMEFRAME_D1", 1440) if mt5 else 1440,
}


class MT5Client:
    def __init__(self, logger, terminal_path: str | None = None):
        self.logger = logger
        self._fixed_offset: int | None = 0
        self._path = Path(terminal_path).resolve() if terminal_path else None
        self._attached = False
        self.initialized = False
        self.connection_message = "Waiting for MT5"
        self._retry_at = 0.0
        self._delay = 1.0

    @property
    def broker_time_offset(self) -> int:
        """Seconds the broker clock is ahead of UTC; follows New York when auto."""
        if self._fixed_offset is None:
            return broker_offset_seconds()
        return self._fixed_offset

    @broker_time_offset.setter
    def broker_time_offset(self, value: int | None) -> None:
        self._fixed_offset = None if value is None else int(value)

    def _waiting(self, reason: str, *, backoff: bool) -> bool:
        self.initialized = False
        if reason != self.connection_message:
            self.logger.warning("%s", reason)
        self.connection_message = reason
        if backoff:
            self._retry_at = monotonic() + self._delay
            self._delay = min(30.0, self._delay * 2)
        return False

    def initialize(self, path: Optional[str] = None) -> bool:
        if path is not None:
            target = Path(path)
            if self._path != target:
                self.shutdown()
                self._path = target.resolve()
        if monotonic() < self._retry_at:
            return False
        if mt5 is None:
            return self._waiting("MetaTrader5 package unavailable", backoff=True)
        if not self._attached:
            if self._path and not self._path.is_file():
                return self._waiting("Configured MT5 executable unavailable", backoff=True)
            args = (str(self._path),) if self._path else ()
            if not mt5.initialize(*args, timeout=5000):
                return self._waiting(f"MT5 reconnect pending: {mt5.last_error()}", backoff=True)
            self._attached = True
        info = mt5.terminal_info()
        if info is None or (self._path and Path(info.path) != self._path.parent):
            mt5.shutdown()
            self._attached = False
            return self._waiting("Configured MT5 terminal connection unavailable", backoff=True)
        if not info.connected:
            return self._waiting("MT5 is reconnecting to the broker", backoff=False)
        if not self.initialized:
            self.logger.info("Connected to MT5 terminal and broker")
        self.initialized = True
        self.connection_message = "Connected to MT5 terminal and broker"
        self._delay = 1.0
        self._retry_at = 0.0
        return True

    def connect_to_terminal(self, executable: str) -> bool:
        return self.initialize(executable)

    def shutdown(self) -> None:
        if mt5 and self._attached:
            mt5.shutdown()
        self.initialized = False
        self._attached = False
        self._retry_at = 0.0
        self._delay = 1.0

    def ensure_initialized(self) -> bool:
        # In the pinned app only the engine thread owns attach/reconnect.
        if self._path is not None:
            return self.initialized
        return self.initialized or self.initialize()

    def last_error(self) -> Any:
        return mt5.last_error() if mt5 else (0, "mt5 package missing")

    def get_account_info(self) -> Optional[AccountData]:
        if not self.ensure_initialized():
            return None
        info = mt5.account_info()
        if info is None:
            self.logger.warning("account_info() returned None: %s", mt5.last_error())
            return None
        payload = info._asdict()
        return AccountData(
            login=payload.get("login"),
            balance=payload.get("balance"),
            equity=payload.get("equity"),
            currency=payload.get("currency"),
        )

    def list_symbols(self) -> List[str]:
        if not self.ensure_initialized():
            return []
        symbols = mt5.symbols_get()
        return [s.name for s in symbols] if symbols else []

    def symbol_select(self, symbol: str) -> bool:
        if not self.ensure_initialized():
            return False
        if mt5.symbol_select(symbol, True):
            return True
        self.logger.error("symbol_select(%s) failed: %s", symbol, mt5.last_error())
        return False

    def get_tick(self, symbol: str) -> Optional[TickData]:
        if not self.symbol_select(symbol):
            return None
        return self.read_selected_tick(symbol)

    def read_selected_tick(self, symbol: str) -> Optional[TickData]:
        """Read an already selected symbol without changing the terminal connection."""
        if not self._attached:
            return None
        tick = mt5.symbol_info_tick(symbol)
        if tick is None:
            return None
        spread = max(0.0, round(tick.ask - tick.bid, 10))
        ts = datetime.fromtimestamp(tick.time_msc / 1000 - self.broker_time_offset, tz=timezone.utc)
        return TickData(symbol=symbol, bid=tick.bid, ask=tick.ask, spread=spread, timestamp=ts)

    def get_positions(self, symbol: Optional[str] = None) -> List[PositionData]:
        if not self.ensure_initialized():
            return []
        kwargs = {"symbol": symbol} if symbol else {}
        rows = mt5.positions_get(**kwargs)
        positions: List[PositionData] = []
        if rows is None:
            err = mt5.last_error()
            self.logger.debug("positions_get returned None: %s", err)
            return positions
        for row in rows:
            data = row._asdict()
            position = PositionData(
                id=str(data.get("ticket")),
                symbol=data.get("symbol"),
                volume=data.get("volume", 0.0),
                direction=TradeAction.BUY if data.get("type") == mt5.POSITION_TYPE_BUY else TradeAction.SELL,
                open_price=data.get("price_open", 0.0),
                current_price=data.get("price_current", 0.0),
                stop_loss=data.get("sl", data.get("price_sl")),
                take_profit=data.get("tp", data.get("price_tp")),
                pnl=data.get("profit", 0.0),
                broker="live",
                open_time=datetime.fromtimestamp(data.get("time", 0) - self.broker_time_offset, tz=timezone.utc),
            )
            positions.append(position)
        return positions

    def get_rates(self, symbol: str, timeframe: str, count: int) -> List[Dict[str, Any]]:
        if not self.symbol_select(symbol):
            return []
        tf = TIMEFRAME_MAP.get(timeframe.upper(), TIMEFRAME_MAP["M5"])
        rates = mt5.copy_rates_from_pos(symbol, tf, 0, count)
        if rates is None:
            self.logger.warning("copy_rates_from_pos failed for %s %s: %s", symbol, timeframe, mt5.last_error())
            return []
        parsed: List[Dict[str, Any]] = []
        if hasattr(rates, "dtype") and getattr(rates.dtype, "names", None):
            field_names = rates.dtype.names or ()
            for row in rates:
                parsed.append({name: row[name].item() if hasattr(row[name], "item") else row[name] for name in field_names})
        else:
            # Fallback for tuple/list structures
            default_fields = ("time", "open", "high", "low", "close", "tick_volume", "spread", "real_volume")
            for row in rates:
                if isinstance(row, dict):
                    parsed.append(row)
                else:
                    parsed.append({field: value for field, value in zip(default_fields, row)})
        for bar in parsed:
            bar['time'] -= self.broker_time_offset
        return parsed

    def get_rates_range(self, symbol: str, timeframe: str, start: datetime, end: datetime) -> List[Dict[str, Any]]:
        if not self.symbol_select(symbol):
            return []
        tf = TIMEFRAME_MAP.get(timeframe.upper(), TIMEFRAME_MAP["M5"])
        offset = timedelta(seconds=self.broker_time_offset)
        rates = mt5.copy_rates_range(symbol, tf, start + offset, end + offset)
        if rates is None:
            self.logger.warning("copy_rates_range failed for %s %s: %s", symbol, timeframe, mt5.last_error())
            return []
        parsed: List[Dict[str, Any]] = []
        if hasattr(rates, "dtype") and getattr(rates.dtype, "names", None):
            field_names = rates.dtype.names or ()
            for row in rates:
                parsed.append({name: row[name].item() if hasattr(row[name], "item") else row[name] for name in field_names})
        else:
            default_fields = ("time", "open", "high", "low", "close", "tick_volume", "spread", "real_volume")
            for row in rates:
                if isinstance(row, dict):
                    parsed.append(row)
                else:
                    parsed.append({field: value for field, value in zip(default_fields, row)})
        for bar in parsed:
            bar['time'] -= self.broker_time_offset
        return parsed

    def get_ema_series_range(
        self,
        symbol: str,
        timeframe: str,
        period: int,
        start: datetime,
        end: datetime,
        count: int,
    ) -> List[Optional[float]]:
        if mt5 is None:
            return []
        if not self.symbol_select(symbol):
            return []
        if period <= 0 or count <= 0:
            return []
        tf = TIMEFRAME_MAP.get(timeframe.upper(), TIMEFRAME_MAP["M5"])
        if not hasattr(mt5, "iMA"):
            self.logger.warning("MetaTrader5 package lacks iMA; EMA series unavailable")
            return []
        handle = mt5.iMA(symbol, tf, period, 0, mt5.MODE_EMA, mt5.PRICE_CLOSE)
        invalid_handle = getattr(mt5, "INVALID_HANDLE", -1)
        if handle in (None, invalid_handle):
            self.logger.error("iMA handle failed for %s %s: %s", symbol, timeframe, mt5.last_error())
            return []
        values = None
        try:
            values = mt5.copy_buffer(handle, 0, start, count)
        except Exception as exc:
            self.logger.warning("copy_buffer by time failed: %s", exc)
        if values is None or len(values) == 0:
            try:
                values = mt5.copy_buffer(handle, 0, end, count)
            except Exception as exc:
                self.logger.warning("copy_buffer fallback failed: %s", exc)
                values = None
        try:
            mt5.indicator_release(handle)
        except Exception:
            pass
        if values is None:
            return []
        if hasattr(values, "tolist"):
            values = values.tolist()
        if values and isinstance(values[0], (list, tuple)):
            values = [row[0] if row else None for row in values]
        cleaned: List[Optional[float]] = []
        for value in values:
            if value is None:
                cleaned.append(None)
            else:
                try:
                    cleaned.append(float(value))
                except (TypeError, ValueError):
                    cleaned.append(None)
        if len(cleaned) != count:
            self.logger.warning("EMA series length mismatch (%s vs %s)", len(cleaned), count)
            return []
        return cleaned

    def terminal_trading_allowed(self) -> bool:
        if not self.ensure_initialized():
            return False
        terminal_info = mt5.terminal_info()
        if terminal_info is None:
            self.logger.error("terminal_info() failed: %s", mt5.last_error())
            return False
        payload = terminal_info._asdict()
        return bool(payload.get("trade_allowed")) and not bool(payload.get("tradeapi_disabled"))

    def validate_symbol_for_trading(self, symbol: str) -> bool:
        info = mt5.symbol_info(symbol)
        if info is None:
            self.logger.error("symbol_info(%s) failed: %s", symbol, mt5.last_error())
            return False
        if info.trade_mode == 0:
            self.logger.error("Trade disabled for %s", symbol)
            return False
        return True

    def format_last_error(self) -> str:
        code, message = self.last_error()
        return f"{code}: {message}"

    def normalize_volume(self, symbol: str, volume: float) -> Optional[float]:
        if mt5 is None:
            self.logger.error("MetaTrader5 package is not available for volume normalization")
            return None
        info = mt5.symbol_info(symbol)
        if info is None:
            self.logger.error("symbol_info(%s) failed: %s", symbol, mt5.last_error())
            return None
        step = getattr(info, "volume_step", 0.01) or 0.01
        if step <= 0:
            step = 0.01
        minimum = getattr(info, "volume_min", step)
        normalized = max(minimum, math.floor(volume / step) * step)
        return round(normalized, 2)

    def get_symbol_point(self, symbol: str) -> Optional[float]:
        if mt5 is None:
            return None
        if not self.ensure_initialized():
            return None
        info = mt5.symbol_info(symbol)
        if info is None:
            self.logger.error("symbol_info(%s) failed: %s", symbol, mt5.last_error())
            return None
        point = getattr(info, "point", None)
        if point is None or point <= 0:
            return None
        return float(point)

    def get_symbol_trade_tick_size(self, symbol: str) -> Optional[float]:
        if mt5 is None:
            return None
        if not self.ensure_initialized():
            return None
        info = mt5.symbol_info(symbol)
        if info is None:
            self.logger.error("symbol_info(%s) failed: %s", symbol, mt5.last_error())
            return None
        tick_size = getattr(info, "trade_tick_size", None)
        if tick_size is None or tick_size <= 0:
            return None
        return float(tick_size)
