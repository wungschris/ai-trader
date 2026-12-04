"""Simple risk limits for position count and daily PnL limits."""
from __future__ import annotations

import threading
from datetime import datetime, timezone
from typing import Tuple

from .models import RiskSettings


class RiskManager:
    def __init__(self, settings: RiskSettings, logger):
        self.settings = settings
        self.logger = logger
        self._lock = threading.Lock()
        self._daily_trade_counts: dict[str, int] = {}
        self._daily_pnl_total: float = 0.0
        self._daily_start_balance: float | None = None
        self._current_day: str | None = None

    def update_settings(self, settings: RiskSettings) -> None:
        with self._lock:
            self.settings = settings
            self._daily_trade_counts.clear()
            self._daily_pnl_total = 0.0
            self._daily_start_balance = None
            self._current_day = None

    @staticmethod
    def _day_key(now: datetime) -> str:
        return now.astimezone(timezone.utc).strftime("%Y-%m-%d")

    def _reset_day_if_needed(self, day_key: str, balance: float | None) -> None:
        if self._current_day != day_key:
            self._daily_trade_counts.clear()
            self._daily_pnl_total = 0.0
            self._daily_start_balance = balance
            self._current_day = day_key
            self.logger.info("Risk counters reset for %s", day_key)
        elif self._daily_start_balance is None and balance is not None:
            self._daily_start_balance = balance

    def can_open(
        self,
        symbol: str,
        open_positions: int,
        now: datetime,
        balance: float | None = None,
    ) -> Tuple[bool, str]:
        day_key = self._day_key(now)
        with self._lock:
            self._reset_day_if_needed(day_key, balance)
            if open_positions >= self.settings.max_positions_per_symbol:
                return False, "Max positions for symbol reached"
            if self._daily_start_balance is not None:
                loss_limit = self._daily_start_balance * self.settings.daily_loss_limit_pct
                profit_limit = self._daily_start_balance * self.settings.daily_profit_limit_pct
                if loss_limit > 0 and self._daily_pnl_total <= -loss_limit:
                    return False, "Daily loss limit reached"
                if profit_limit > 0 and self._daily_pnl_total >= profit_limit:
                    return False, "Daily profit limit reached"
            return True, "OK"

    def register_trade(self, symbol: str, now: datetime) -> None:
        day_key = self._day_key(now)
        with self._lock:
            self._reset_day_if_needed(day_key, None)
            self._daily_trade_counts[symbol] = self._daily_trade_counts.get(symbol, 0) + 1
            self.logger.info("Trade counter for %s set to %s", symbol, self._daily_trade_counts[symbol])

    def register_trade_result(self, symbol: str, pnl: float, now: datetime) -> None:
        if pnl is None:
            return
        day_key = self._day_key(now)
        with self._lock:
            self._reset_day_if_needed(day_key, None)
            self._daily_pnl_total += float(pnl)
            self.logger.info("Daily PnL total updated to %s", round(self._daily_pnl_total, 2))
