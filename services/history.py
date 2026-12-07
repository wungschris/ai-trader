"""Cached MT5 history (M1, M5 and ticks) for research, backtests and model training.

All timestamps are UTC epoch seconds (or milliseconds for ticks). The broker clock
offset from the preset is removed on load so cached data lines up with the engine.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np

from core.broker_clock import broker_offset_seconds

NEW_YORK = ZoneInfo("America/New_York")
CACHE_DIR = Path("data/cache")
BAR_FIELDS = ("time", "open", "high", "low", "close")


@dataclass(frozen=True)
class Session:
    """One OANDA US30 trading day: 17:00 New York the previous day to 17:00 today."""

    day: date
    start: datetime
    end: datetime

    @classmethod
    def for_day(cls, day: date) -> Session:
        end = datetime.combine(day, time(17), NEW_YORK).astimezone(UTC)
        start = datetime.combine(
            day - timedelta(days=1), time(17), NEW_YORK
        ).astimezone(UTC)
        return cls(day, start, end)


def trading_days(last: date, count: int) -> list[date]:
    """The most recent `count` weekdays ending on `last` (inclusive), oldest first."""
    days: list[date] = []
    day = last
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day)
        day -= timedelta(days=1)
    return list(reversed(days))


def _mt5():
    import MetaTrader5 as mt5

    return mt5


class HistoryStore:
    def __init__(
        self,
        symbol: str = "US30",
        broker_offset_seconds: int | None = None,
        cache_dir: Path = CACHE_DIR,
        terminal_path: str | None = None,
    ):
        self.symbol = symbol
        # None follows the OANDA server clock (New York + 7 h) day by day.
        self.fixed_offset = (
            None if broker_offset_seconds is None else int(broker_offset_seconds)
        )
        self.cache_dir = cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.terminal_path = terminal_path
        self._connected = False

    # region MT5 connection
    def connect(self) -> None:
        if self._connected:
            return
        mt5 = _mt5()
        args = (self.terminal_path,) if self.terminal_path else ()
        if not mt5.initialize(*args, timeout=5000):
            raise RuntimeError(f"MT5 initialize failed: {mt5.last_error()}")
        if not mt5.symbol_select(self.symbol, True):
            raise RuntimeError(
                f"symbol_select({self.symbol}) failed: {mt5.last_error()}"
            )
        self._connected = True

    def close(self) -> None:
        if self._connected:
            _mt5().shutdown()
            self._connected = False

    # endregion

    def offset_for(self, day: date) -> int:
        if self.fixed_offset is not None:
            return self.fixed_offset
        return broker_offset_seconds(datetime.combine(day, time(12), UTC))

    def _bars_path(self, timeframe: str, day: date) -> Path:
        return self.cache_dir / f"{self.symbol}_{timeframe}_{day.isoformat()}.npy"

    def _ticks_path(self, day: date) -> Path:
        return self.cache_dir / f"{self.symbol}_ticks_{day.isoformat()}.npz"

    def bars(self, timeframe: str, start: datetime, end: datetime) -> np.ndarray:
        """Structured array of closed bars with UTC epoch `time`; fetched day by day."""
        chunks = []
        day = start.date()
        while day <= end.date():
            chunks.append(self._bars_day(timeframe, day))
            day += timedelta(days=1)
        if not chunks:
            return np.zeros(0, dtype=self._bar_dtype())
        data = np.concatenate(chunks)
        data = data[
            (data["time"] >= start.timestamp()) & (data["time"] < end.timestamp())
        ]
        _, keep = np.unique(data["time"], return_index=True)
        return data[np.sort(keep)]

    @staticmethod
    def _bar_dtype() -> np.dtype:
        return np.dtype(
            [
                ("time", "i8"),
                ("open", "f8"),
                ("high", "f8"),
                ("low", "f8"),
                ("close", "f8"),
            ]
        )

    def _bars_day(self, timeframe: str, day: date) -> np.ndarray:
        path = self._bars_path(timeframe, day)
        complete = day < datetime.now(UTC).date()
        if path.exists() and complete:
            return np.load(path)
        self.connect()
        mt5 = _mt5()
        tf = {"M1": mt5.TIMEFRAME_M1, "M5": mt5.TIMEFRAME_M5}[timeframe]
        begin = datetime.combine(day, time.min, UTC)
        offset = self.offset_for(day)
        raw = mt5.copy_rates_range(
            self.symbol,
            tf,
            begin + timedelta(seconds=offset),
            begin + timedelta(days=1, seconds=offset),
        )
        out = np.zeros(0 if raw is None else len(raw), dtype=self._bar_dtype())
        if raw is not None and len(raw):
            out["time"] = raw["time"].astype("i8") - offset
            for field in BAR_FIELDS[1:]:
                out[field] = raw[field]
        if complete:
            np.save(path, out)
        return out

    def ticks(self, day: date) -> dict[str, np.ndarray]:
        """Quotes for one UTC calendar day: ms timestamps and bid/ask, duplicates removed."""
        path = self._ticks_path(day)
        complete = day < datetime.now(UTC).date()
        if path.exists() and complete:
            with np.load(path) as data:
                return {k: data[k] for k in ("ms", "bid", "ask")}
        self.connect()
        mt5 = _mt5()
        begin = datetime.combine(day, time.min, UTC)
        offset = self.offset_for(day)
        raw = mt5.copy_ticks_range(
            self.symbol,
            begin + timedelta(seconds=offset),
            begin + timedelta(days=1, seconds=offset),
            mt5.COPY_TICKS_ALL,
        )
        if raw is None or not len(raw):
            result = {
                k: np.zeros(0, dtype="i8" if k == "ms" else "f8")
                for k in ("ms", "bid", "ask")
            }
        else:
            valid = (raw["bid"] > 0) & (raw["ask"] >= raw["bid"])
            ms = raw["time_msc"][valid].astype("i8") - offset * 1000
            bid = raw["bid"][valid].astype("f8")
            ask = raw["ask"][valid].astype("f8")
            order = np.argsort(ms, kind="stable")
            ms, bid, ask = ms[order], bid[order], ask[order]
            changed = np.ones(len(ms), dtype=bool)
            changed[1:] = (bid[1:] != bid[:-1]) | (ask[1:] != ask[:-1])
            result = {"ms": ms[changed], "bid": bid[changed], "ask": ask[changed]}
        if complete:
            np.savez_compressed(path, **result)
        return result

    def session_ticks(self, session: Session) -> dict[str, np.ndarray]:
        parts = [self.ticks(session.start.date() + timedelta(days=n)) for n in range(2)]
        ms = np.concatenate([p["ms"] for p in parts])
        bid = np.concatenate([p["bid"] for p in parts])
        ask = np.concatenate([p["ask"] for p in parts])
        lo, hi = (
            int(session.start.timestamp() * 1000),
            int(session.end.timestamp() * 1000),
        )
        keep = (ms >= lo) & (ms < hi)
        return {"ms": ms[keep], "bid": bid[keep], "ask": ask[keep]}


def bars_to_dicts(bars: np.ndarray) -> list[dict[str, float]]:
    return [
        {"time": int(row["time"]), **{k: float(row[k]) for k in BAR_FIELDS[1:]}}
        for row in bars
    ]


def preset_params(path: Path = Path("config/saved_configs/US30.json")) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))["strategy"]["params"]
