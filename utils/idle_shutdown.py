"""
Smart auto-shutdown
Turns the server off once nobody has streamed, downloaded or used the bot for a while
"""

import logging
from datetime import datetime, timedelta
from typing import Optional, Tuple

from httpx import AsyncClient
from telegram import Bot

from config import (
    RADARR_URL, RADARR_API_KEY, SONARR_URL, SONARR_API_KEY,
    IDLE_SHUTDOWN_MINUTES, MELBOURNE_TZ
)
from utils.helpers import send_to_bot_topic
from utils.schedule import in_scheduled_hours
from utils.server_status import check_active_streams, check_server_status, shutdown_server

logger = logging.getLogger(__name__)

# How often the scheduler runs check_idle_shutdown
CHECK_INTERVAL_MINUTES = 5

# When the server was last in use. None = it was off at the last check, or the bot just started.
_last_active: Optional[datetime] = None


def note_activity():
    """Restart the idle countdown"""
    global _last_active
    _last_active = datetime.now(MELBOURNE_TZ)


def _is_active_download(record: dict) -> bool:
    """
    True if a queue item is making progress. Paused, stalled or stuck items
    (which need a person to fix them) mustn't keep the server on forever.
    """
    if (record.get("trackedDownloadStatus") or "ok").lower() != "ok":
        return False
    if (record.get("trackedDownloadState") or "").lower() in ("importpending", "importing"):
        return True
    return (record.get("status") or "").lower() in ("queued", "downloading")


async def check_active_downloads() -> Tuple[bool, str]:
    """
    Check the Radarr/Sonarr queues for downloads in progress.
    If a queue can't be read, assume something is downloading (safe default).
    """
    async with AsyncClient(timeout=10.0) as client:
        for name, url, key in (("Radarr", RADARR_URL, RADARR_API_KEY), ("Sonarr", SONARR_URL, SONARR_API_KEY)):
            if not (url and key):
                continue
            try:
                resp = await client.get(
                    f"{url.rstrip('/')}/api/v3/queue", headers={"X-Api-Key": key}, params={"pageSize": 1000}
                )
                resp.raise_for_status()
                active = sum(_is_active_download(r) for r in resp.json()["records"])
            except Exception as e:
                logger.warning("⚠️ Couldn't read the %s queue, keeping the server on: %s", name, e or type(e).__name__)
                return True, f"{name} queue unreadable"
            if active:
                return True, f"{active} active {name} download(s)"
    return False, "No active downloads"


async def check_idle_shutdown(bot: Bot):
    """Scheduled check: shut the server down after IDLE_SHUTDOWN_MINUTES without use"""
    global _last_active

    is_online, _ = await check_server_status()
    if not is_online:
        _last_active = None
        return

    # Just woken up (or the bot just started): give it the full idle time
    if _last_active is None:
        note_activity()
        return

    for check in (check_active_streams, check_active_downloads):
        active, reason = await check()
        if active:
            logger.info("⏳ Server in use: %s", reason)
            note_activity()
            return

    # Read after the checks, so a command sent while they ran still counts
    now = datetime.now(MELBOURNE_TZ)
    idle = now - _last_active
    if idle < timedelta(minutes=IDLE_SHUTDOWN_MINUTES) or in_scheduled_hours(now):
        return

    logger.info("🌙 Server idle for %d minutes - shutting down", idle.total_seconds() // 60)
    success, status = await shutdown_server()
    # Restart the countdown either way, so a failed shutdown isn't retried every few minutes
    note_activity()
    if success:
        await send_to_bot_topic(
            bot,
            f"🌙 Nothing has been streaming or downloading for {IDLE_SHUTDOWN_MINUTES} minutes, "
            f"so the server is shutting down.\nUse /on to wake it up."
        )
    else:
        await send_to_bot_topic(bot, f"❌ The server is idle, but it couldn't be shut down: {status}")
