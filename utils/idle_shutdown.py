"""
Smart auto-shutdown
Turns the server off once nobody has streamed or used the bot for a while.
Downloads don't keep it on: they carry on at the next wake.
"""

import logging
from datetime import datetime, timedelta
from typing import Optional

from telegram import Bot

from config import IDLE_SHUTDOWN_MINUTES, MELBOURNE_TZ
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

    active, reason = await check_active_streams()
    if active:
        logger.info("⏳ Server in use: %s", reason)
        note_activity()
        return

    # Read after the check, so a command sent while it ran still counts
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
            f"🌙 Nothing has been streaming for {IDLE_SHUTDOWN_MINUTES} minutes, "
            f"so the server is shutting down.\nUse /on to wake it up."
        )
    else:
        await send_to_bot_topic(bot, f"❌ The server is idle, but it couldn't be shut down: {status}")
