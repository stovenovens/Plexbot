"""
Server status checking and wake functionality
Handles WOL, server status detection, and scheduled tasks
"""

import asyncio
import logging
import paramiko
from datetime import datetime, timedelta
from httpx import AsyncClient
from wakeonlan import send_magic_packet
from telegram import Bot

from config import (
    PLEX_SERVER_IP, PLEX_MAC, PLEX_BROADCAST_IP, MELBOURNE_TZ, BOT_TOPIC_ID,
    PLEX_SSH_USER, PLEX_SSH_PASSWORD, TAUTILLI_URL, TAUTILLI_API_KEY,
    AUTO_SHUTDOWN_RECHECK_MINUTES
)
from utils.helpers import send_to_bot_topic

logger = logging.getLogger(__name__)

async def check_server_status():
    """Check if the Plex server is actually running by testing the actual server IP"""
    try:
        # Check the actual Plex server directly
        if PLEX_SERVER_IP:
            try:
                async with AsyncClient(timeout=5.0) as client:
                    # Try common Plex ports
                    for port in [32400, 32401]:  # Try main port and alt port
                        try:
                            plex_url = f"http://{PLEX_SERVER_IP}:{port}/identity"
                            resp = await client.get(plex_url)
                            if resp.status_code == 200:
                                logger.info("✅ Plex server online - Direct check successful on port %s", port)
                                return True, f"Direct Plex check (port {port})"
                        except Exception:
                            continue  # Try next port

                    # If direct Plex check fails, server is definitely offline
                    logger.info("❌ Plex server offline - Direct check failed on all ports")
                    return False, "Direct Plex check failed"

            except Exception as e:
                logger.debug("❌ Direct Plex check failed: %s", e)
                return False, f"Plex check failed: {str(e)}"

        # If we get here, no server IP configured
        logger.error("❌ No Plex server IP configured")
        return False, "No server IP configured"

    except Exception as e:
        logger.error("❌ Error checking server status: %s", e)
        return False, f"Check failed: {str(e)}"

async def scheduled_wake(bot: Bot):
    """Scheduled wake function called by the scheduler"""
    melbourne_time = datetime.now(MELBOURNE_TZ)
    logger.info("⏰ Auto-wake job triggered at %s (Melbourne time)", melbourne_time.strftime('%Y-%m-%d %H:%M:%S %Z'))
    
    # Log system status
    logger.info("🔍 Pre-wake check - MAC: %s, Broadcast: %s, Topic ID: %s",
                PLEX_MAC, PLEX_BROADCAST_IP, BOT_TOPIC_ID if BOT_TOPIC_ID else "Not configured")
    
    try:
        # Check if server is actually running
        logger.info("🔍 Checking if Plex server (%s) is actually online...", PLEX_SERVER_IP)
        is_online, status_message = await check_server_status()
        
        if is_online:
            # Server is already running - skip wake command and notification
            logger.info("✅ Plex server already online - skipping wake command and notification")
            logger.info("✅ Status: %s", status_message)
            return
        
        # Server is offline - proceed with wake
        logger.info("📤 Plex server offline - sending WOL packet...")
        logger.info("📤 Status: %s", status_message)
        send_magic_packet(PLEX_MAC, ip_address=PLEX_BROADCAST_IP)
        logger.info("✅ WOL packet sent successfully to %s via %s", PLEX_MAC, PLEX_BROADCAST_IP)
        
        # Send Telegram notification to bot topic
        logger.info("📱 Sending Telegram notification to bot topic %s...", BOT_TOPIC_ID)
        message_text = f"🔌 Plex server auto-start at {melbourne_time.strftime('%H:%M')} (Server was offline)"
        await send_to_bot_topic(bot, message_text)
        
    except Exception as e:
        logger.error("❌ Auto-wake failed: %s", e, exc_info=True)  # Include full traceback
        try:
            error_message = f"❌ Auto-wake failed at {melbourne_time.strftime('%H:%M')}: {str(e)}"
            await send_to_bot_topic(bot, error_message)
            logger.info("✅ Error notification sent to bot topic")
        except Exception as telegram_error:
            logger.error("❌ Failed to send error notification to bot topic: %s", telegram_error)

async def check_active_streams():
    """Check if there are any active streams on Plex via Tautulli"""
    try:
        if not (TAUTILLI_URL and TAUTILLI_API_KEY):
            logger.warning("⚠️ Tautulli not configured - cannot check for active streams")
            return False, "Tautulli not configured"

        async with AsyncClient(timeout=10.0) as client:
            taut_url = TAUTILLI_URL.rstrip('/') + f"/api/v2?apikey={TAUTILLI_API_KEY}&cmd=get_activity"
            resp = await client.get(taut_url)
            resp.raise_for_status()
            taut_data = resp.json().get("response", {}).get("data") or {}
            if "sessions" not in taut_data:
                # Tautulli answered without stream data (e.g. it lost its connection to Plex)
                raise ValueError("Tautulli returned no stream information")
            sessions = taut_data["sessions"]

            stream_count = len(sessions)

            if stream_count > 0:
                # Get details of active streams
                stream_details = []
                for s in sessions[:3]:  # Show first 3 streams
                    user = s.get("username", "Unknown")
                    title = s.get("title", "Unknown")
                    stream_details.append(f"{user} watching {title}")

                logger.info("🎥 Active streams detected: %d stream(s)", stream_count)
                for detail in stream_details:
                    logger.info("   - %s", detail)

                return True, f"{stream_count} active stream(s)"
            else:
                logger.info("✅ No active streams detected")
                return False, "No active streams"

    except Exception as e:
        logger.error("❌ Failed to check active streams: %s", e)
        # On error, assume there might be streams (safe default)
        return True, f"Error checking streams: {str(e)}"

# sudo replies that mean the password/permissions are wrong - retrying other commands won't help
_SUDO_AUTH_ERRORS = ("incorrect password", "sorry, try again", "is not in the sudoers",
                     "not allowed to execute", "a password is required", "authentication failure")


def execute_shutdown():
    """
    Shut the server down over SSH. Blocking - call via shutdown_server() from async code.

    Success is judged from sudo's exit status, not from output length:
      - exit 0                  -> shutdown accepted
      - connection dropped (-1) -> the server went down mid-command, also success
      - sudo auth error         -> fail immediately with a clear message
    """
    if not (PLEX_SERVER_IP and PLEX_SSH_USER):
        return False, "SSH shutdown not configured"

    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        logger.info("🔌 Attempting to shutdown server %s", PLEX_SERVER_IP)
        ssh.connect(
            PLEX_SERVER_IP,
            username=PLEX_SSH_USER,
            password=PLEX_SSH_PASSWORD,
            timeout=10
        )

        shutdown_commands = ['shutdown -h now', 'poweroff', 'systemctl poweroff']
        last_error = "unknown error"

        for i, cmd in enumerate(shutdown_commands, start=1):
            try:
                logger.info("🔌 Trying shutdown method %d: sudo %s", i, cmd)
                # No PTY, so stderr stays separate; -p '' stops sudo printing a prompt
                stdin, stdout, stderr = ssh.exec_command(f"sudo -S -p '' {cmd}", timeout=20)
                stdin.write((PLEX_SSH_PASSWORD or "") + "\n")
                stdin.flush()
                stdin.channel.shutdown_write()

                channel = stdout.channel
                if not channel.status_event.wait(15):
                    # Command accepted but still running - shutdown is underway
                    logger.info("✅ Shutdown method %d still running after 15s - assuming shutdown underway", i)
                    return True, "Shutdown initiated"

                exit_code = channel.recv_exit_status()
                error_output = stderr.read().decode('utf-8', 'replace').strip()
                logger.info("🔌 Method %d exit=%s stderr='%s'", i, exit_code, error_output)

                if exit_code in (0, -1):
                    logger.info("✅ Shutdown command successful with method %d", i)
                    return True, "Shutdown initiated"

                if any(marker in error_output.lower() for marker in _SUDO_AUTH_ERRORS):
                    logger.error("❌ sudo rejected the password/permissions: %s", error_output)
                    return False, "sudo password rejected or user not allowed to shut down"

                last_error = error_output or f"exit code {exit_code}"
                logger.warning("⚠️ Method %d failed: %s", i, last_error)

            except Exception as cmd_error:
                # Connection dropping mid-command usually means the server is going down
                if not (ssh.get_transport() and ssh.get_transport().is_active()):
                    logger.info("✅ SSH connection closed during method %d - server shutting down", i)
                    return True, "Shutdown initiated"
                last_error = str(cmd_error)
                logger.warning("⚠️ Shutdown method %d failed: %s", i, cmd_error)

        logger.error("❌ All shutdown methods failed")
        return False, f"All shutdown methods failed ({last_error})"

    except paramiko.AuthenticationException:
        logger.error("❌ SSH authentication failed")
        return False, "SSH authentication failed"
    except Exception as e:
        logger.error("❌ Shutdown execution failed: %s", e)
        return False, f"Shutdown failed: {e}"
    finally:
        ssh.close()


async def shutdown_server():
    """Run the blocking SSH shutdown in a worker thread so the bot stays responsive."""
    return await asyncio.to_thread(execute_shutdown)


async def scheduled_shutdown(bot: Bot, app):
    """Scheduled shutdown function - checks for active streams before shutting down"""
    melbourne_time = datetime.now(MELBOURNE_TZ)
    logger.info("⏰ Auto-shutdown job triggered at %s (Melbourne time)", melbourne_time.strftime('%Y-%m-%d %H:%M:%S %Z'))

    try:
        # Check if server is actually online
        logger.info("🔍 Checking if Plex server is online...")
        is_online, status_message = await check_server_status()

        if not is_online:
            logger.info("✅ Server already offline - no shutdown needed")
            logger.info("✅ Status: %s", status_message)
            return

        logger.info("🔍 Server is online - checking for active streams...")

        # Check for active streams
        has_streams, stream_status = await check_active_streams()

        if has_streams:
            # There are active streams - schedule recheck
            logger.info("⏸️ Active streams detected - delaying shutdown")
            logger.info("⏸️ Stream status: %s", stream_status)
            logger.info("⏸️ Will recheck in %d minutes", AUTO_SHUTDOWN_RECHECK_MINUTES)

            # Send notification about delayed shutdown
            message_text = f"⏸️ Auto-shutdown delayed at {melbourne_time.strftime('%H:%M')}\n{stream_status}\nWill check again in {AUTO_SHUTDOWN_RECHECK_MINUTES} minutes"
            await send_to_bot_topic(bot, message_text)

            # Schedule a one-off recheck on the bot's scheduler (stored in bot_data at startup)
            recheck_time = datetime.now(MELBOURNE_TZ) + timedelta(minutes=AUTO_SHUTDOWN_RECHECK_MINUTES)
            scheduler = app.bot_data.get("scheduler")
            if scheduler:
                scheduler.add_job(
                    scheduled_shutdown,
                    'date',
                    run_date=recheck_time,
                    args=[bot, app],
                    id='auto_shutdown_recheck',
                    replace_existing=True,
                    misfire_grace_time=1800
                )
                logger.info("📅 Shutdown recheck scheduled at %s", recheck_time.strftime('%Y-%m-%d %H:%M:%S %Z'))
            else:
                logger.error("❌ Scheduler not available - cannot schedule shutdown recheck")

            return

        # No active streams - proceed with shutdown
        logger.info("✅ No active streams - proceeding with shutdown")
        logger.info("✅ Stream status: %s", stream_status)

        # Execute shutdown
        success, shutdown_status = await shutdown_server()

        if success:
            message_text = f"🔌 Auto-shutdown at {melbourne_time.strftime('%H:%M')}\nNo active streams detected\nServer shutting down..."
            logger.info("✅ Shutdown successful - sending notification")
        else:
            message_text = f"❌ Auto-shutdown failed at {melbourne_time.strftime('%H:%M')}\n{shutdown_status}"
            logger.error("❌ Shutdown failed: %s", shutdown_status)

        await send_to_bot_topic(bot, message_text)

    except Exception as e:
        logger.error("❌ Auto-shutdown failed: %s", e, exc_info=True)
        try:
            error_message = f"❌ Auto-shutdown error at {melbourne_time.strftime('%H:%M')}: {str(e)}"
            await send_to_bot_topic(bot, error_message)
            logger.info("✅ Error notification sent to bot topic")
        except Exception as telegram_error:
            logger.error("❌ Failed to send error notification: %s", telegram_error)