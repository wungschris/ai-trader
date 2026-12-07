"""Trading scheduler with daily windows and allowed weekdays."""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta

from zoneinfo import ZoneInfo

from .models import DAY_NAMES, SchedulerSettings


NEW_YORK = ZoneInfo("America/New_York")


class TradingScheduler:
    def __init__(self, settings: SchedulerSettings):
        self.settings = settings
        self._override_until: datetime | None = None

    def update(self, settings: SchedulerSettings) -> None:
        self._override_until = None
        self.settings = settings

    def financing_exit_at(self, opened: datetime) -> datetime:
        """Deadline for an order opened at this instant, retained after rollover."""
        local = self._utc(opened).astimezone(NEW_YORK)
        day = local.date()
        if local.time() >= time(17):
            day += timedelta(days=1)
        while day.weekday() >= 5:
            day += timedelta(days=1)
        close = min(
            time(17), self.settings.oanda_early_closes_new_york.get(day, time(17))
        )
        settlement = datetime.combine(day, close, NEW_YORK).astimezone(UTC)
        return settlement - timedelta(
            minutes=self.settings.oanda_financing_buffer_minutes
        )

    def estimated_broker_open(self, now: datetime) -> datetime | None:
        """Next regular US30 reopening, for display only. Orders follow MT5 quotes."""
        local = self._utc(now).astimezone(NEW_YORK)
        for offset in range(-1, 8):
            day = local.date() + timedelta(days=offset)
            if day.weekday() in (4, 5):
                continue
            start = datetime.combine(day, time(18, 1), NEW_YORK)
            close_day = day + timedelta(days=1)
            close = self.settings.oanda_early_closes_new_york.get(
                close_day, time(16, 59)
            )
            if start <= local < datetime.combine(close_day, close, NEW_YORK):
                return None
            if start > local:
                return start.astimezone(UTC)
        return None

    def _iter_windows(self):
        yield (
            self.settings.start_time,
            self.settings.end_time,
            self.settings.allowed_days,
        )
        if self.settings.window2_enabled:
            yield (
                self.settings.start_time_2,
                self.settings.end_time_2,
                self.settings.allowed_days_2,
            )

    @staticmethod
    def _parse_time(value: str) -> time:
        return datetime.strptime(value, "%H:%M").time()

    @staticmethod
    def _utc(value: datetime) -> datetime:
        return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)

    def override_until(self, now_utc: datetime) -> datetime | None:
        until = self._override_until
        return until if until and self._utc(now_utc) < until else None

    def set_override(self, enabled: bool, now_utc: datetime) -> None:
        now = self._utc(now_utc)
        if self.settings.oanda_financing_buffer_minutes is not None:
            raise ValueError(
                "US30 follows broker quotes. The financing safeguard cannot be overridden."
            )
        if not enabled:
            self._override_until = None
            return
        if self.override_until(now):
            return
        if not any(
            DAY_NAMES[now.weekday()] in days for _, _, days in self._iter_windows()
        ):
            raise ValueError("Today is outside the configured UTC trading days")
        midnight = datetime.combine(now.date() + timedelta(days=1), time.min, UTC)
        self._override_until = min(now + timedelta(hours=1), midnight)

    def window_end(self, now_utc: datetime) -> datetime | None:
        """End of the continuous window available for this decision, in UTC."""
        now = self._utc(now_utc)
        if self.settings.oanda_financing_buffer_minutes is not None:
            deadline = self.financing_exit_at(now)
            return deadline if now < deadline else None
        end = self.override_until(now)
        windows = []
        for start_value, end_value, days in self._iter_windows():
            start_time, end_time = (
                self._parse_time(start_value),
                self._parse_time(end_value),
            )
            for offset in (-1, 0, 1):
                day = now.date() + timedelta(days=offset)
                if DAY_NAMES[day.weekday()] not in days:
                    continue
                start = datetime.combine(day, start_time, UTC)
                finish = datetime.combine(day, end_time, UTC)
                if end_time < start_time:
                    finish += timedelta(days=1)
                windows.append((start, finish))
        for start, finish in sorted(windows):
            if start <= (end or now) and finish >= now:
                end = max(finish, end) if end else finish
        return end

    def is_allowed(self, now_utc: datetime) -> bool:
        return self.window_end(now_utc) is not None

    def next_open(self, now_utc: datetime) -> datetime | None:
        """Return the next scheduled opening once the current window is closed."""
        now_utc = (
            now_utc.replace(tzinfo=UTC)
            if now_utc.tzinfo is None
            else now_utc.astimezone(UTC)
        )
        if self.is_allowed(now_utc):
            return None

        if self.settings.oanda_financing_buffer_minutes is not None:
            return self.estimated_broker_open(now_utc)

        windows = [
            (self._parse_time(start), days) for start, _, days in self._iter_windows()
        ]
        for offset in range(8):
            date = now_utc.date() + timedelta(days=offset)
            weekday = DAY_NAMES[date.weekday()]
            for start, days in sorted(windows, key=lambda window: window[0]):
                opening = datetime.combine(date, start, tzinfo=UTC)
                if weekday in days and opening > now_utc:
                    return opening
        return None

    def describe_window_local(self) -> str:
        if self.settings.oanda_financing_buffer_minutes is not None:
            return "Whenever OANDA US30 is tradable"
        descriptions = [
            f"{start} - {end} ({', '.join(days) if days else 'No days'})"
            for start, end, days in self._iter_windows()
        ]
        return " | ".join(descriptions)
