"""
Helper functions and utilities
Shared functionality used across the bot
"""

import asyncio
import logging
from telegram.error import BadRequest, NetworkError
from telegram.ext import CallbackContext
from telegram.constants import ParseMode
from telegram import Bot
from config import GROUP_CHAT_ID, BOT_TOPIC_ID, SILENT_NOTIFICATIONS, OFF_USER_IDS

logger = logging.getLogger(__name__)

# Seconds to wait before each retry when Telegram can't be reached
TOPIC_RETRY_DELAYS = (2, 5)

def is_bot_topic(update) -> bool:
    """Check if message is from the bot topic"""
    if not update.message:
        return False

    # If no topic configured, allow all messages
    if BOT_TOPIC_ID is None:
        return True

    # Check if message has message_thread_id (topic ID)
    if hasattr(update.message, 'message_thread_id'):
        thread_id = update.message.message_thread_id
        # Allow if in bot topic or no topic (backwards compatibility)
        is_valid = thread_id == BOT_TOPIC_ID or thread_id is None
        if not is_valid:
            logger.info("⛔ Command ignored - not from bot topic (thread_id: %s)", thread_id)
        return is_valid

    # If no thread_id attribute, allow (backwards compatibility)
    return True

def escape_md(text: str) -> str:
    """Escape markdown V2 special characters"""
    if text is None:
        return ""
    text = str(text)  # Convert to string in case it's a number
    for ch in ['_', '*', '[', ']', '(', ')', '~', '`', '>', '#', '+', '-', '=', '|', '{', '}', '.', '!']:
        text = text.replace(ch, f"\\{ch}")
    return text

def safe_format_number(number, decimal_places=1):
    """Safely format a number for Markdown V2"""
    try:
        if decimal_places == 0:
            formatted = f"{number:.0f}"
        else:
            formatted = f"{number:.{decimal_places}f}"
        return escape_md(formatted)
    except (ValueError, TypeError):
        return escape_md(str(number))

def format_duration(seconds):
    """Convert seconds to human readable duration"""
    if not seconds or seconds == 0:
        return "0m"
    
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    
    if hours > 0:
        return f"{hours}h {minutes}m"
    else:
        return f"{minutes}m"

async def send_command_response(update, context: CallbackContext, message: str, parse_mode=None, silent=None, reply_markup=None):
    """Send command response to bot topic

    Note: Commands are now filtered to only work in bot topic (ID 15980),
    so this will always send to the bot topic where the command originated.
    Returns the sent message, or None if it couldn't be delivered.
    """
    # Use config setting if not explicitly specified
    if silent is None:
        silent = SILENT_NOTIFICATIONS

    try:
        # Send to bot topic
        sent = await context.bot.send_message(
            chat_id=GROUP_CHAT_ID,
            text=message,
            message_thread_id=BOT_TOPIC_ID,
            parse_mode=parse_mode,
            disable_notification=silent,
            reply_markup=reply_markup
        )
        logger.info("✅ Command response sent to bot topic (silent: %s)", silent)
        return sent

    except Exception as e:
        logger.error("❌ Failed to send command response: %s", e)
        # Fallback: send to where command was issued
        try:
            if update.message and hasattr(update.message, 'reply_text'):
                sent = await update.message.reply_text(message, parse_mode=parse_mode, disable_notification=silent, reply_markup=reply_markup)
                logger.info("✅ Command response sent as fallback to original location (silent: %s)", silent)
                return sent
            else:
                # Last resort: send to main group without topic
                sent = await context.bot.send_message(
                    chat_id=GROUP_CHAT_ID,
                    text=message,
                    parse_mode=parse_mode,
                    disable_notification=silent,
                    reply_markup=reply_markup
                )
                logger.info("✅ Command response sent to main group as last resort (silent: %s)", silent)
                return sent
        except Exception as fallback_error:
            logger.error("❌ Failed to send response even as fallback: %s", fallback_error)

async def send_to_bot_topic(bot: Bot, message: str, parse_mode=None, silent=None):
    """Send a message to the dedicated bot topic. Returns True if it was delivered."""
    # Use config setting if not explicitly specified
    if silent is None:
        silent = SILENT_NOTIFICATIONS
        
    try:
        for delay in (*TOPIC_RETRY_DELAYS, None):
            try:
                await bot.send_message(
                    chat_id=GROUP_CHAT_ID,
                    text=message,
                    message_thread_id=BOT_TOPIC_ID,
                    parse_mode=parse_mode,
                    disable_notification=silent  # Make notifications silent
                )
                break
            except NetworkError as e:
                # BadRequest is a NetworkError too, but retrying can't fix a rejected message
                if delay is None or isinstance(e, BadRequest):
                    raise
                logger.warning("⚠️ Couldn't reach Telegram, retrying bot topic in %ds: %s", delay, e)
                await asyncio.sleep(delay)
        logger.info("✅ Message sent to bot topic successfully (silent: %s)", silent)
        return True
    except Exception as e:
        logger.error("❌ Failed to send message to bot topic: %s", e)
        # Fallback: send to main group without topic
        try:
            await bot.send_message(
                chat_id=GROUP_CHAT_ID,
                text=message,
                parse_mode=parse_mode,
                disable_notification=silent  # Make notifications silent
            )
            logger.info("✅ Message sent to main group as fallback (silent: %s)", silent)
            return True
        except Exception as fallback_error:
            logger.error("❌ Failed to send message even as fallback: %s", fallback_error)
            return False

async def send_admin_alert(bot: Bot, message: str, silent: bool = False) -> bool:
    """
    DM every admin a MarkdownV2 message. Returns True if it was delivered.

    Telegram blocks DMs to anyone who hasn't started a private chat with the bot, so
    if an admin can't be reached it goes to the group, tagging them unless it's silent.
    """
    unreachable = []
    for user_id in OFF_USER_IDS:
        try:
            await bot.send_message(
                chat_id=user_id, text=message, parse_mode=ParseMode.MARKDOWN_V2, disable_notification=silent
            )
        except Exception as e:
            logger.warning("⚠️ Couldn't DM admin %s: %s", user_id, e)
            unreachable.append(user_id)

    if OFF_USER_IDS and not unreachable:
        return True
    mentions = "" if silent else " ".join(f"[admin](tg://user?id={uid})" for uid in unreachable)
    sent_to_group = await send_to_bot_topic(
        bot, f"{mentions} {message}".strip(), parse_mode=ParseMode.MARKDOWN_V2, silent=silent
    )
    return sent_to_group or len(unreachable) < len(OFF_USER_IDS)


# --- Callback query helpers ---
# Telegram only accepts one answer per button press. Handlers answer through
# answer_callback_once() so a specific alert ("This is not your search") can be
# shown, and the dispatcher's final catch-all answer becomes a no-op.
_answered_callbacks: set = set()


async def answer_callback_once(query, text: str = None, show_alert: bool = False):
    """Answer a callback query at most once; later calls are ignored."""
    if query.id in _answered_callbacks:
        return
    _answered_callbacks.add(query.id)
    try:
        await query.answer(text=text, show_alert=show_alert)
    except Exception as e:
        logger.debug("Callback answer failed (query may be too old): %s", e)


def forget_callback(query):
    """Drop answer tracking for a finished callback query."""
    _answered_callbacks.discard(query.id)


async def edit_card(query, text: str, parse_mode=None, reply_markup=None):
    """Edit a bot message whether it is a photo card (caption) or plain text."""
    if query.message and query.message.photo:
        await query.edit_message_caption(caption=text, parse_mode=parse_mode, reply_markup=reply_markup)
    else:
        await query.edit_message_text(text, parse_mode=parse_mode, reply_markup=reply_markup)
