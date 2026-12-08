"""Shared pydantic models and settings helpers."""
from __future__ import annotations

import json
import re
import threading
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field, field_validator


DAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
DEFAULT_CONFIG_NAME = "default"
CONFIG_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class StrategyName(str, Enum):
    """Supported strategy identifiers."""

    DEE = "dee"
    DEE2 = "dee2"
    GAPCHASE = "gapchase"
    GAPFADE = "gapfade"
    ADAPTIVE = "adaptive"


class TradeAction(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


class SignalAction(str, Enum):
    BUY = "BUY"
    SELL = "SELL"
    HOLD = "HOLD"


class StrategySettings(BaseModel):
    name: StrategyName = StrategyName.DEE
    params: Dict[str, Any] = Field(
        default_factory=lambda: {
            "lookback": 200,
            "timeframe": "M1",
            "ema_period": 60,
            "ema_long": 60,
            "ema_short": 20,
            "sma_short": 20,
            "trend_min_separation_points": 15,
            "use_short_trend_filters": True,
            "block_entries_above_ema_long": False,
            "trend_window": 20,
            "max_spread": 0.0,
            "number_of_check_candles": 5,
            "minimum_gap_candles": 2,
            "minimum_reference_gap_candles": 2,
            "confirmation_gap_direction_mode": "opposite_only",
            "long_candle_multiplier": 2.0,
            "min_long_candle_points": 60,
            "min_body_ratio": 0.55,
            "number_of_confirmation_candles": 1,
            "confirmation_mode": "opposite_weaker",
            "percentage_of_long_config": 0.5,
            "sl_buffer_points": 20,
            "min_sl_points": 80,
            "max_sl_points": 250,
            "tp_r_multiple": 2.0,
            "sl_risk_ratio_enabled": False,
            "sl_risk_ratio": 1.0,
            "max_lot": 2.0,
            "risk_pct": 0.003,
            "commission_per_lot_usd": 5.0,
            "sl_balance_pct": 0.0003,
            "tp_balance_pct": 0.0004,
            "sl_points_target": 60.0,
            "use_dynamic_sl_distance": False,
            "dynamic_sl_mode": "confirmation_shadow",
            "dynamic_sl_gap_percent": 55.0,
            "tp_percent_more_when_sl_dynamic": 0.1,
            "gap_threshold": 100.0,
            "gap_threshold_mode": "absolute",
            "gap_relative_multiplier": 1.0,
            "gap_relative_reference_candles": 3,
            "gap_directional_shadow_overlap": False,
            "confirmation_retention_ratio": 0.5,
            "post_confirmation_hold_seconds": 15,
            "symbol_config": {
                "mt5_point_to_index_point": 0.1,
                "value_per_index_point_per_lot_usd": 1.0,
            },
        }
    )


class SchedulerSettings(BaseModel):
    oanda_financing_buffer_minutes: int | None = Field(default=None, ge=2, le=60)
    oanda_early_closes_new_york: dict[date, time] = Field(default_factory=dict)

    start_time: str = "00:00"
    end_time: str = "23:59"
    allowed_days: List[str] = Field(default_factory=lambda: DAY_NAMES[:5])
    window2_enabled: bool = False
    start_time_2: str = "00:00"
    end_time_2: str = "23:59"
    allowed_days_2: List[str] = Field(default_factory=list)

    @field_validator("start_time", "end_time", "start_time_2", "end_time_2")
    @classmethod
    def _validate_time(cls, value: str) -> str:
        datetime.strptime(value, "%H:%M")
        return value

    @field_validator("allowed_days", "allowed_days_2")
    @classmethod
    def _validate_days(cls, value: List[str]) -> List[str]:
        cleaned = [day[:3].title() for day in value]
        for day in cleaned:
            if day not in DAY_NAMES:
                raise ValueError(f"Invalid day '{day}', expected abbreviated weekday name")
        return cleaned

    def start_time_obj(self) -> time:
        return datetime.strptime(self.start_time, "%H:%M").time()

    def end_time_obj(self) -> time:
        return datetime.strptime(self.end_time, "%H:%M").time()

    def start_time_2_obj(self) -> time:
        return datetime.strptime(self.start_time_2, "%H:%M").time()

    def end_time_2_obj(self) -> time:
        return datetime.strptime(self.end_time_2, "%H:%M").time()


# Hard ceiling on the share of the balance one position may lose at its stop.
# Every strategy and the final MT5 order check clamp to this.
MAX_TRADE_RISK_PCT = 0.05


class RiskSettings(BaseModel):
    max_positions_per_symbol: int = 5
    daily_loss_limit_pct: float = 0.003
    daily_profit_limit_pct: float = 0.005

    @field_validator("max_positions_per_symbol")
    @classmethod
    def _positive(cls, value: int) -> int:
        if value < 1:
            raise ValueError("Risk limits must be >= 1")
        return value

    @field_validator("daily_loss_limit_pct", "daily_profit_limit_pct")
    @classmethod
    def _non_negative(cls, value: float) -> float:
        value = float(value)
        if value < 0:
            raise ValueError("Daily limits must be >= 0")
        return value


class AppSettings(BaseModel):
    symbol: str = "EURUSD"
    volume: float = 0.1
    live_order_deviation: int = 20
    live_trading: bool = False
    live_confirmation: str = ""
    strategy: StrategySettings = Field(default_factory=StrategySettings)
    scheduler: SchedulerSettings = Field(default_factory=SchedulerSettings)
    risk: RiskSettings = Field(default_factory=RiskSettings)

    @field_validator("volume")
    @classmethod
    def _volume_positive(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("Volume must be positive")
        return round(float(value), 2)

    @field_validator("live_order_deviation")
    @classmethod
    def _deviation_non_negative(cls, value: int) -> int:
        if value < 0:
            raise ValueError("Deviation must be zero or positive")
        return value

    def is_live_enabled(self) -> bool:
        return self.live_trading and self.live_confirmation.strip().upper() == "ENABLE LIVE"

    def trading_mode_label(self) -> str:
        if self.strategy.params.get("execution") == "oanda_demo_jev":
            return "OANDA DEMO"
        return "LIVE" if self.is_live_enabled() else "DISABLED"


class TickData(BaseModel):
    symbol: str
    bid: float
    ask: float
    spread: float
    timestamp: datetime


class PositionData(BaseModel):
    id: str
    symbol: str
    volume: float
    direction: TradeAction
    open_price: float
    current_price: float
    stop_loss: Optional[float] = None
    take_profit: Optional[float] = None
    pnl: float
    broker: str = Field(description="live broker identifier")
    open_time: datetime


class AccountData(BaseModel):
    login: Optional[int]
    balance: Optional[float]
    equity: Optional[float]
    currency: Optional[str]




class EngineStatus(BaseModel):
    running: bool
    last_heartbeat: Optional[datetime]
    scheduler_allowed: bool
    scheduler_override_until_utc: datetime | None = None
    next_window_open_utc: datetime | None = None
    financing_exit_utc: datetime | None = None
    estimated_broker_open_utc: datetime | None = None
    market_open: bool = False
    market_status: str = "Awaiting quotes"
    message: str = ""


class ManualTradeRequest(BaseModel):
    action: TradeAction
    symbol: Optional[str] = None
    volume: Optional[float] = None


class ManualCloseRequest(BaseModel):
    ticket: int
    symbol: Optional[str] = None
    volume: Optional[float] = None


@dataclass
class SettingsPayload:
    settings: AppSettings


class SettingsStore:
    """Simple JSON-backed settings repository."""

    def __init__(self, path: Path, saved_dir: Path | None = None):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.saved_dir = saved_dir or (self.path.parent / "saved_configs")
        self.saved_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        if not self.path.exists():
            self.save(AppSettings())

    @staticmethod
    def _serialize(settings: AppSettings) -> str:
        return json.dumps(settings.model_dump(), indent=2)

    @staticmethod
    def _normalize_config_name(name: str) -> str:
        cleaned = str(name or "").strip()
        if not cleaned:
            raise ValueError("Config name is required")
        if cleaned.lower() == DEFAULT_CONFIG_NAME:
            raise ValueError("'default' is reserved for the active config")
        if not CONFIG_NAME_PATTERN.fullmatch(cleaned):
            raise ValueError("Use only letters, numbers, underscores, or hyphens for config names")
        return cleaned

    def _saved_path(self, name: str) -> Path:
        normalized = self._normalize_config_name(name)
        return self.saved_dir / f"{normalized}.json"

    def load(self) -> AppSettings:
        with self._lock:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        return AppSettings.model_validate(data)

    def save(self, settings: AppSettings) -> AppSettings:
        payload = self._serialize(settings)
        with self._lock:
            self.path.write_text(payload, encoding="utf-8")
        return settings

    def list_saved_configs(self) -> List[str]:
        with self._lock:
            names = [
                path.stem
                for path in self.saved_dir.glob("*.json")
                if path.is_file() and CONFIG_NAME_PATTERN.fullmatch(path.stem)
            ]
        return sorted(name for name in names if name.lower() != DEFAULT_CONFIG_NAME)

    def load_saved(self, name: str) -> AppSettings:
        path = self._saved_path(name)
        with self._lock:
            if not path.exists():
                raise FileNotFoundError(f"Saved config '{name}' was not found")
            data = json.loads(path.read_text(encoding="utf-8"))
        return AppSettings.model_validate(data)

    def save_saved(self, name: str, settings: AppSettings) -> str:
        path = self._saved_path(name)
        payload = self._serialize(settings)
        with self._lock:
            path.write_text(payload, encoding="utf-8")
        return path.stem


DEFAULT_SETTINGS_PATH = Path("config/default_settings.json")
