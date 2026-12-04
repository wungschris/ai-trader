"""Trading scheduler with daily windows and allowed weekdays."""
from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from typing import List

from .models import DAY_NAMES, SchedulerSettings


class TradingScheduler:
    def __init__(self, settings: SchedulerSettings):
        self.settings = settings

    def update(self, settings: SchedulerSettings) -> None:
        self.settings = settings

    @staticmethod
    def _in_time_window(now_utc: datetime, start: time, end: time) -> bool:
        current_time = now_utc.time()
        if start <= end:
            return start <= current_time <= end
        # window crosses midnight
        return current_time >= start or current_time <= end

    @staticmethod
    def _day_allowed(now_utc: datetime, start: time, end: time, allowed_days: List[str]) -> bool:
        weekday = DAY_NAMES[now_utc.weekday()]
        if start <= end:
            return weekday in allowed_days
        current_time = now_utc.time()
        if current_time >= start:
            return weekday in allowed_days
        previous_weekday = DAY_NAMES[(now_utc.weekday() - 1) % len(DAY_NAMES)]
        return previous_weekday in allowed_days

    def _iter_windows(self):
        yield self.settings.start_time, self.settings.end_time, self.settings.allowed_days
        if self.settings.window2_enabled:
            yield self.settings.start_time_2, self.settings.end_time_2, self.settings.allowed_days_2

    @staticmethod
    def _parse_time(value: str) -> time:
        return datetime.strptime(value, "%H:%M").time()

    def is_allowed(self, now_utc: datetime) -> bool:
        if now_utc.tzinfo is None:
            now_utc = now_utc.replace(tzinfo=timezone.utc)
        for start_value, end_value, allowed_days in self._iter_windows():
            start = self._parse_time(start_value)
            end = self._parse_time(end_value)
            if self._day_allowed(now_utc, start, end, allowed_days) and self._in_time_window(now_utc, start, end):
                return True
        return False

    def next_open(self, now_utc: datetime) -> datetime | None:
        """Return the next scheduled opening once the current window is closed."""
        now_utc = (
            now_utc.replace(tzinfo=timezone.utc)
            if now_utc.tzinfo is None
            else now_utc.astimezone(timezone.utc)
        )
        if self.is_allowed(now_utc):
            return None

        windows = [
            (self._parse_time(start), days)
            for start, _, days in self._iter_windows()
        ]
        for offset in range(8):
            date = now_utc.date() + timedelta(days=offset)
            weekday = DAY_NAMES[date.weekday()]
            for start, days in sorted(windows, key=lambda window: window[0]):
                opening = datetime.combine(date, start, tzinfo=timezone.utc)
                if weekday in days and opening > now_utc:
                    return opening
        return None

    def describe_window_local(self) -> str:
        descriptions = [
            f"{start} - {end} ({', '.join(days) if days else 'No days'})"
            for start, end, days in self._iter_windows()
        ]
        return " | ".join(descriptions)
