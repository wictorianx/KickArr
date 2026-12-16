"""Daily archive-job window. In-progress jobs are never interrupted by this gate."""
from datetime import datetime, time
from typing import Any, Dict, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def within_active_hours(config: Dict[str, Any], now: Optional[datetime] = None) -> bool:
    settings = config.get("archive", {}).get("active_hours", {})
    if not settings.get("enabled", False):
        return True

    try:
        start = time.fromisoformat(str(settings.get("start", "00:00")))
        end = time.fromisoformat(str(settings.get("end", "00:00")))
    except ValueError as exc:
        raise ValueError("archive.active_hours start/end must use HH:MM") from exc

    timezone_name = settings.get("timezone", "system")
    if timezone_name == "system":
        current = now or datetime.now().astimezone()
        if current.tzinfo is None:
            current = current.astimezone()
    else:
        try:
            timezone = ZoneInfo(timezone_name)
        except ZoneInfoNotFoundError as exc:
            raise ValueError("Unknown active-hours timezone: %s" % timezone_name) from exc
        current = (now or datetime.now(timezone)).astimezone(timezone)

    current_time = current.timetz().replace(tzinfo=None)
    if start == end:
        return True  # Equal endpoints mean an all-day window.
    if start < end:
        return start <= current_time < end
    # An overnight interval, e.g. 22:00–06:00.
    return current_time >= start or current_time < end
