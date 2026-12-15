"""
Server schedule helpers
Works out when the server is meant to be on, from the wake and shutdown times in config
"""

from datetime import datetime, timedelta

from config import (
    WEEKDAY_WAKE_HOUR, WEEKDAY_WAKE_MINUTE, WEEKEND_WAKE_HOUR, WEEKEND_WAKE_MINUTE,
    AUTO_SHUTDOWN_HOUR, AUTO_SHUTDOWN_MINUTE
)


def wake_time_on(day: datetime) -> datetime:
    """The scheduled wake time on the same date as day"""
    weekend = day.weekday() >= 5
    return day.replace(
        hour=WEEKEND_WAKE_HOUR if weekend else WEEKDAY_WAKE_HOUR,
        minute=WEEKEND_WAKE_MINUTE if weekend else WEEKDAY_WAKE_MINUTE,
        second=0, microsecond=0
    )


def in_scheduled_hours(now: datetime) -> bool:
    """
    True between a scheduled wake and the AUTO_SHUTDOWN time that follows it
    (e.g. 4:30pm to 1:00am), when people expect the server to be on.
    """
    # Yesterday's wake matters after midnight
    for day in (now, now - timedelta(days=1)):
        start = wake_time_on(day)
        end = start.replace(hour=AUTO_SHUTDOWN_HOUR, minute=AUTO_SHUTDOWN_MINUTE)
        if end <= start:
            end += timedelta(days=1)
        if start <= now < end:
            return True
    return False


def next_scheduled_wake(now: datetime) -> datetime:
    """The next scheduled wake after now"""
    today = wake_time_on(now)
    return today if today > now else wake_time_on(now + timedelta(days=1))
