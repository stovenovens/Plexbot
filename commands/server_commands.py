"""
Server control commands
Handles server wake, shutdown, and status commands
Updated for Ubuntu 24.04 compatibility
"""

import logging
from datetime import datetime
from telegram.ext import CallbackContext
from telegram.constants import ParseMode
from telegram.error import BadRequest
from wakeonlan import send_magic_packet

from httpx import AsyncClient

from config import (
    OFF_USER_IDS, PLEX_MAC, PLEX_BROADCAST_IP,
    PLEX_PUBLIC_IP, PLEX_EXTERNAL_PORT,
    RADARR_URL, RADARR_API_KEY, SONARR_URL, SONARR_API_KEY, MELBOURNE_TZ
)
from utils.disk_space import fetch_disk_space, format_drive, get_last_reading
from utils.helpers import send_command_response, escape_md, answer_callback_once, forget_callback
from utils.server_status import check_server_status, shutdown_server
from utils.update_reports import (
    format_backup, format_report, load_backup_state, load_state, refresh_reports, request_update, update_keyboard
)

logger = logging.getLogger(__name__)

async def on_command(update, context: CallbackContext):
    """Manual wake-on-LAN command - checks status first"""
    try:
        is_online, status_message = await check_server_status()

        if is_online:
            logger.info("✅ Server already online - skipping WOL")
            await send_command_response(update, context, "✅ Server is already online\\!", parse_mode=ParseMode.MARKDOWN_V2)
            return

        send_magic_packet(PLEX_MAC, ip_address=PLEX_BROADCAST_IP)
        logger.info("✅ Manual WOL packet sent to %s via %s", PLEX_MAC, PLEX_BROADCAST_IP)
        await send_command_response(update, context, "🔌 Server is currently offline \\- sending wake command\\!", parse_mode=ParseMode.MARKDOWN_V2)
    except Exception as e:
        logger.error("❌ Manual WOL failed: %s", e)
        await send_command_response(update, context, f"❌ Wake\\-on\\-LAN failed: {escape_md(str(e))}", parse_mode=ParseMode.MARKDOWN_V2)

async def off_command(update, context: CallbackContext):
    """Shutdown server command (authorized users only)"""
    user_id = update.effective_user.id
    if user_id not in OFF_USER_IDS:
        return await send_command_response(update, context, "❌ Not authorized.")

    # Runs in a worker thread so the bot keeps answering other users meanwhile
    success, status = await shutdown_server()

    if success:
        await send_command_response(update, context, "🔌 Plex server is shutting down.")
    else:
        await send_command_response(update, context, f"❌ Shutdown failed: {status}")

async def check_status_command(update, context: CallbackContext):
    """Manually check server status without waking"""
    try:
        await send_command_response(update, context, "🔍 Checking server status\\.\\.\\.", parse_mode=ParseMode.MARKDOWN_V2)
        
        is_online, status_message = await check_server_status()
        
        if is_online:
            msg = f"✅ *Server Status: ONLINE*\n\n"
            msg += f"Status: {escape_md(status_message)}\n"
            msg += "Server is responding to requests\\."
        else:
            msg = f"❌ *Server Status: OFFLINE*\n\n"
            msg += f"Status: {escape_md(status_message)}\n"
            msg += "Use `/on` to wake the server\\."
        
        await send_command_response(update, context, msg, parse_mode=ParseMode.MARKDOWN_V2)
        
    except Exception as e:
        logger.error("❌ Status check command failed: %s", e)
        await send_command_response(update, context, f"❌ Status check failed: {escape_md(str(e))}", parse_mode=ParseMode.MARKDOWN_V2)


async def remote_check_command(update, context: CallbackContext):
    """Check if Plex server is accessible to external/remote users"""
    if not PLEX_PUBLIC_IP:
        await send_command_response(update, context, "❌ Remote check not configured\\. Set `PLEX_PUBLIC_IP` in \\.env\\.", parse_mode=ParseMode.MARKDOWN_V2)
        return

    try:
        await send_command_response(update, context, "🌐 Checking remote access\\.\\.\\.", parse_mode=ParseMode.MARKDOWN_V2)

        # First check if server is online locally
        is_online, local_status = await check_server_status()

        if not is_online:
            msg = (
                "❌ *Remote Access: UNAVAILABLE*\n\n"
                "The server is currently offline\\.\n"
                "Use `/on` to wake the server first\\."
            )
            await send_command_response(update, context, msg, parse_mode=ParseMode.MARKDOWN_V2)
            return

        # Check external access via public IP and port
        external_url = f"http://{PLEX_PUBLIC_IP}:{PLEX_EXTERNAL_PORT}/identity"
        remote_accessible = False
        remote_error = None

        try:
            async with AsyncClient(timeout=10.0) as client:
                resp = await client.get(external_url)
                if resp.status_code == 200:
                    remote_accessible = True
                else:
                    remote_error = f"HTTP {resp.status_code}"
        except Exception as e:
            remote_error = str(e)

        if remote_accessible:
            msg = (
                "✅ *Remote Access: AVAILABLE*\n\n"
                "🏠 Local: Online\n"
                f"🌐 External: Accessible on port {PLEX_EXTERNAL_PORT}\n\n"
                "Outside users can connect to Plex\\!"
            )
            logger.info("✅ Remote access check passed - %s:%s is accessible", PLEX_PUBLIC_IP, PLEX_EXTERNAL_PORT)
        else:
            msg = (
                "⚠️ *Remote Access: BLOCKED*\n\n"
                "🏠 Local: Online\n"
                f"🌐 External: Not reachable on port {PLEX_EXTERNAL_PORT}\n\n"
                "Outside users *cannot* connect\\. Possible causes:\n"
                "• Port forwarding not configured on router\n"
                "• Firewall blocking the port\n"
                "• ISP blocking incoming connections\n"
                "• Plex remote access disabled in settings"
            )
            logger.warning("⚠️ Remote access check failed - %s:%s - %s", PLEX_PUBLIC_IP, PLEX_EXTERNAL_PORT, remote_error)

        await send_command_response(update, context, msg, parse_mode=ParseMode.MARKDOWN_V2)

    except Exception as e:
        logger.error("❌ Remote check failed: %s", e)
        await send_command_response(update, context, f"❌ Remote check failed: {escape_md(str(e))}", parse_mode=ParseMode.MARKDOWN_V2)


async def disk_command(update, context: CallbackContext):
    """Show free space on the media drives, or the last reading if the server is off"""
    if not ((RADARR_URL and RADARR_API_KEY) or (SONARR_URL and SONARR_API_KEY)):
        await send_command_response(update, context, "❌ Radarr/Sonarr not configured\\.", parse_mode=ParseMode.MARKDOWN_V2)
        return

    try:
        drives, failed = await fetch_disk_space()
        note = ""
        if drives:
            if failed:
                note = f"_Couldn't reach {escape_md(' or '.join(failed))}, so some drives may be missing\\._"
        else:
            reading = get_last_reading()
            if not reading:
                await send_command_response(
                    update, context,
                    "❌ Couldn't reach Radarr/Sonarr, and there's no earlier reading to show\\.\n\n"
                    "If the server is off, use `/on` to wake it, then try again\\.",
                    parse_mode=ParseMode.MARKDOWN_V2
                )
                return
            drives = reading["drives"]
            taken = datetime.fromisoformat(reading["time"]).astimezone(MELBOURNE_TZ)
            note = f"_Couldn't get a live reading, the server may be off\\. Last checked {escape_md(taken.strftime('%a %d %b, %H:%M'))}\\._"

        msg = "💾 *Disk Space*\n\n" + "\n\n".join(format_drive(d) for d in drives)
        if note:
            msg += f"\n\n{note}"
        await send_command_response(update, context, msg, parse_mode=ParseMode.MARKDOWN_V2)

    except Exception as e:
        logger.error("❌ Disk command failed: %s", e)
        await send_command_response(update, context, f"❌ Disk check failed: {escape_md(str(e))}", parse_mode=ParseMode.MARKDOWN_V2)


async def updates_command(update, context: CallbackContext):
    """Show what the last daily update did on each machine, and the last backup (authorized users only)"""
    if update.effective_user.id not in OFF_USER_IDS:
        return await send_command_response(update, context, "❌ Not authorized.")

    try:
        state = await refresh_reports()
        backup = load_backup_state().get("status")
        now = datetime.now(MELBOURNE_TZ)
        sections = [format_report(entry["report"], now) for _, entry in sorted(state.items())]
        if backup:
            sections.append(format_backup(backup, now))
        if not sections:
            msg = "🔄 No update reports yet\\. They need the latest `scripts/auto-update` on each machine\\."
        else:
            msg = "🔄 *Daily Updates*\n\n" + "\n\n".join(sections)
        await send_command_response(update, context, msg, parse_mode=ParseMode.MARKDOWN_V2, reply_markup=update_keyboard(state))

    except Exception as e:
        logger.error("❌ Updates command failed: %s", e)
        await send_command_response(update, context, f"❌ Updates check failed: {escape_md(str(e))}", parse_mode=ParseMode.MARKDOWN_V2)


async def handle_update_now(update, context: CallbackContext):
    """The "Update now" buttons under /updates (authorized users only)"""
    query = update.callback_query
    try:
        if query.from_user.id not in OFF_USER_IDS:
            await answer_callback_once(query, "❌ Not authorized.", show_alert=True)
            return
        text = await request_update(context.bot, query.data.split("_", 1)[1])
        await answer_callback_once(query, text, show_alert=True)
        try:
            await query.edit_message_reply_markup(reply_markup=update_keyboard(load_state()))
        except BadRequest as e:
            logger.debug("Update buttons not changed: %s", e)  # they already show this
    finally:
        await answer_callback_once(query)
        forget_callback(query)
