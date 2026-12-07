"""OANDA MT5 server clock.

The OANDA server clock runs at New York wall-clock time plus 7 hours (GMT+2 in the
northern winter, GMT+3 while the US is on daylight saving), so New York 17:00 is
server midnight. A fixed offset is wrong for half the year; derive it from New York.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

NEW_YORK = ZoneInfo("America/New_York")
SERVER_AHEAD_OF_NEW_YORK = timedelta(hours=7)


def broker_offset_seconds(at_utc: datetime | None = None) -> int:
    """Seconds the server clock is ahead of UTC at the given UTC instant."""
    moment = (at_utc or datetime.now(UTC)).astimezone(NEW_YORK)
    ny_offset = moment.utcoffset() or timedelta(0)
    return int((ny_offset + SERVER_AHEAD_OF_NEW_YORK).total_seconds())


def server_to_utc_seconds(server_epoch: int) -> int:
    """Convert a server-clock epoch (as MT5 reports it) to a real UTC epoch."""
    # Server wall clock minus 7 h is New York wall clock.
    ny_naive = datetime.fromtimestamp(int(server_epoch), UTC).replace(tzinfo=None)
    ny_local = (ny_naive - SERVER_AHEAD_OF_NEW_YORK).replace(tzinfo=NEW_YORK)
    return int(ny_local.timestamp())


def parse_offset_setting(value: object) -> int | None:
    """None means "auto" (follow New York); a number is a fixed legacy offset."""
    if value is None:
        return None
    if isinstance(value, str) and value.strip().lower() in {"", "auto"}:
        return None
    return int(value)  # type: ignore[arg-type]
