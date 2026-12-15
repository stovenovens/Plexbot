"""
Request system callback handlers
Handles inline keyboard interactions for movie/TV requests
"""

import asyncio
import logging
from datetime import datetime
from telegram.ext import CallbackContext
from telegram.constants import ParseMode
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from wakeonlan import send_magic_packet
from httpx import AsyncClient, ConnectError, ConnectTimeout, TimeoutException, TransportError

from config import (
    RADARR_URL, RADARR_API_KEY, SONARR_URL, SONARR_API_KEY, MELBOURNE_TZ, TMDB_BEARER_TOKEN,
    PLEX_MAC, PLEX_BROADCAST_IP, SILENT_NOTIFICATIONS
)
from utils.helpers import escape_md, answer_callback_once, forget_callback, edit_card
from utils.request_queue import request_queue, item_title, SEASON_LABELS
from utils.request_tracker import user_mention_md
from utils.schedule import next_scheduled_wake
from commands.request_commands import request_manager, radarr_status

logger = logging.getLogger(__name__)

# Season choice on a button -> Sonarr monitor option
MONITOR_OPTIONS = {"all": "all", "latest": "latestSeason", "first": "firstSeason"}

# Shown when a movie is already in Radarr and needs nothing done
RADARR_STATUS_TEXT = {
    "downloaded": "has already been downloaded\\!\n\n🍿 It should be on Plex shortly\\.",
    "waiting": "is already in Radarr, but hasn't downloaded yet\\.\n\n"
               "⏳ It will download once a release is available\\.",
}


async def build_movie_success_message(movie, title, radarr_id, request_tracker,
                                      outcome="has been added to Radarr"):
    """Build success message for movie add, including release date and search status"""
    release_date = movie.get("release_date")
    is_unreleased = request_tracker.is_release_date_future(release_date) if release_date else False

    if is_unreleased:
        release_display = request_tracker.get_release_date_display(release_date)
        return (
            f"✅ *{escape_md(title)}* {outcome}\\!\n\n"
            f"📅 *Release Date:* {escape_md(release_display)}\n\n"
            f"⏳ This movie hasn't been released yet\\. "
            f"We'll start looking for it closer to the release date\\.\n\n"
            f"📬 You'll be notified when it's available\\."
        )

    # Check if indexers found any results
    result_count, search_done = await request_tracker.check_radarr_indexer_results(radarr_id)

    if search_done and result_count > 0:
        return (
            f"✅ *{escape_md(title)}* {outcome}\\!\n\n"
            f"🔍 Found {result_count} release\\(s\\) \\- downloading now\\!\n\n"
            f"📬 You'll be notified when it's available\\."
        )
    elif search_done and result_count == 0:
        return (
            f"✅ *{escape_md(title)}* {outcome}\\!\n\n"
            f"⚠️ No releases found yet\\. This could mean:\n"
            f"• The movie is older/niche and may be hard to find\n"
            f"• It may take time for releases to appear\n\n"
            f"📬 We'll keep checking and notify you if it becomes available\\."
        )
    else:
        return (
            f"✅ *{escape_md(title)}* {outcome}\\!\n\n"
            f"📬 You'll be notified when it's available\\."
        )


async def build_tv_success_message(show, title, sonarr_id, request_tracker):
    """Build success message for TV add, including release date and search status"""
    first_air_date = show.get("first_air_date")
    is_unreleased = request_tracker.is_release_date_future(first_air_date) if first_air_date else False

    if is_unreleased:
        release_display = request_tracker.get_release_date_display(first_air_date)
        return (
            f"✅ *{escape_md(title)}* has been added to Sonarr\\!\n\n"
            f"📅 *First Air Date:* {escape_md(release_display)}\n\n"
            f"⏳ This series hasn't aired yet\\. "
            f"We'll start looking for episodes closer to the premiere\\.\n\n"
            f"📬 You'll be notified when episodes are available\\."
        )

    # Check if any monitored episodes have actually aired yet
    # This prevents a false "downloading now" when only future episodes are monitored
    any_aired = await request_tracker.check_sonarr_monitored_episodes_aired(sonarr_id)

    if not any_aired:
        season_num, premiere_date = await request_tracker.get_sonarr_upcoming_premiere(sonarr_id)
        if premiere_date and season_num:
            season_label = escape_md(f"Season {season_num}")
            return (
                f"✅ *{escape_md(title)}* has been added to Sonarr\\!\n\n"
                f"📅 *{season_label} premieres {escape_md(premiere_date)}*\n\n"
                f"Sonarr will automatically grab episodes as they become available\\.\n\n"
                f"📬 You'll be notified when episodes are available\\.\n\n"
                f"💡 Want previous seasons? Use `/moreeps` to request them\\."
            )
        else:
            return (
                f"✅ *{escape_md(title)}* has been added to Sonarr\\!\n\n"
                f"⏳ The latest season hasn't started airing yet\\. "
                f"Sonarr will automatically grab episodes as they become available\\.\n\n"
                f"📬 You'll be notified when episodes are available\\.\n\n"
                f"💡 Want previous seasons? Use `/moreeps` to request them\\."
            )

    # Check if indexers found any results
    result_count, search_done = await request_tracker.check_sonarr_indexer_results(sonarr_id)

    if search_done and result_count > 0:
        return (
            f"✅ *{escape_md(title)}* has been added to Sonarr\\!\n\n"
            f"🔍 Found {result_count} release\\(s\\) \\- downloading now\\!\n\n"
            f"📬 You'll be notified when episodes are available\\."
        )
    elif search_done and result_count == 0:
        return (
            f"✅ *{escape_md(title)}* has been added to Sonarr\\!\n\n"
            f"⚠️ No releases found yet for the latest season\\. This could mean:\n"
            f"• Episodes may not be available yet\n"
            f"• It may take time for releases to appear\n\n"
            f"📬 We'll keep checking and notify you when available\\."
        )
    else:
        return (
            f"✅ *{escape_md(title)}* has been added to Sonarr\\!\n\n"
            f"📬 You'll be notified when episodes are available\\."
        )


def _search_id_from_callback(callback_data: str):
    """
    Pull the parent search session id out of a request button's callback data.

    Formats:
      movie_nav_/tv_nav_/add_movie_/add_tv_/monitor_movie_/sonarr_partial_{search_id}_{index}
      wake_server_/later_{option}_{search_id}_{index}
      cancel_search_{search_id}
      select_season_{option}_{search_id}
      select_root_/select_quality_{media_type}_{search_id}_{id}
    Returns None for buttons that don't belong to a search session.
    """
    parts = callback_data.split("_")
    if callback_data.startswith(("movie_nav_", "tv_nav_", "add_movie_", "add_tv_", "monitor_movie_",
                                 "sonarr_partial_",
                                 "wake_server_", "later_")):
        return "_".join(parts[2:-1]) if len(parts) >= 4 else None
    if callback_data.startswith("cancel_search_"):
        return "_".join(parts[2:]) if len(parts) >= 3 else None
    if callback_data.startswith("select_season_"):
        return "_".join(parts[3:]) if len(parts) >= 4 else None
    if callback_data.startswith(("select_root_", "select_quality_")):
        return "_".join(parts[3:-1]) if len(parts) >= 5 else None
    return None


EXPIRED_SEARCH_TEXT = "⌛ This search has expired\. Please search again\."


async def handle_request_callback(update, context: CallbackContext):
    """Handle all request-related callback queries"""
    query = update.callback_query
    callback_data = query.data
    user_id = update.effective_user.id

    logger.info("🔄 Request callback from user %s: %s", user_id, callback_data)

    try:
        # Central session checks, done before any slow work so alerts show instantly
        search_id = _search_id_from_callback(callback_data)
        if search_id is not None and not callback_data.startswith("cancel_search_"):
            search_data = request_manager.active_searches.get(search_id)
            if not search_data:
                # Session gone (expired, or the bot restarted) - say so and drop the dead buttons
                await answer_callback_once(query, "This search has expired. Please search again.")
                await edit_card(query, EXPIRED_SEARCH_TEXT, parse_mode=ParseMode.MARKDOWN_V2)
                return
            if search_data.get("user_id") != user_id:
                await answer_callback_once(query, "❌ This is not your search.", show_alert=True)
                return

        if callback_data.startswith("unsave_"):
            await handle_unsave(query, callback_data)  # May answer with an alert
            return

        await answer_callback_once(query)  # Acknowledge the press before slow work
        await _dispatch_request_callback(query, callback_data, context)

    except Exception as e:
        logger.error("❌ Request callback handler error: %s", e)
        try:
            await edit_card(query, f"❌ Error: {escape_md(str(e))}", parse_mode=ParseMode.MARKDOWN_V2)
        except Exception:
            pass
    finally:
        await answer_callback_once(query)
        forget_callback(query)


async def _dispatch_request_callback(query, callback_data, context):
    """Route a request button press to its handler."""
    # Parse callback data
    if callback_data.startswith(("movie_nav_", "tv_nav_")):
        await handle_navigation(query, callback_data)
    elif callback_data.startswith("wake_server_"):
        await handle_wake_server(query, callback_data, context)
    elif callback_data.startswith("later_"):
        await handle_add_later(query, callback_data)
    elif callback_data.startswith("add_movie_"):
        await handle_add_movie(query, callback_data)
    elif callback_data.startswith("monitor_movie_"):
        await handle_monitor_movie(query, callback_data)
    elif callback_data in ("radarr_downloaded", "radarr_waiting"):
        text = RADARR_STATUS_TEXT[callback_data.removeprefix("radarr_")]
        await edit_card(query, f"This movie {text}", parse_mode=ParseMode.MARKDOWN_V2)
    elif callback_data.startswith("add_tv_"):
        await handle_add_tv(query, callback_data)
    elif callback_data.startswith("cancel_search_"):
        await handle_cancel_search(query, callback_data)
    elif callback_data == "already_added":
        already_text = "✅ This show is already in Sonarr\\!\n\n_It may still be downloading or processing\\._"
        if query.message.photo:
            await query.edit_message_caption(caption=already_text, parse_mode=ParseMode.MARKDOWN_V2)
        else:
            await query.edit_message_text(already_text, parse_mode=ParseMode.MARKDOWN_V2)
    elif callback_data.startswith("sonarr_partial_"):
        await handle_sonarr_partial(query, callback_data)
    elif callback_data == "already_on_plex":
        plex_text = "✅ This content is already available on Plex\\!\n\n🍿 You can watch it right now\\!"
        if query.message.photo:
            await query.edit_message_caption(caption=plex_text, parse_mode=ParseMode.MARKDOWN_V2)
        else:
            await query.edit_message_text(plex_text, parse_mode=ParseMode.MARKDOWN_V2)
    elif callback_data == "not_configured":
        config_text = "❌ Radarr/Sonarr not configured\\. Contact admin\\."
        if query.message.photo:
            await query.edit_message_caption(caption=config_text, parse_mode=ParseMode.MARKDOWN_V2)
        else:
            await query.edit_message_text(config_text, parse_mode=ParseMode.MARKDOWN_V2)
    elif callback_data.startswith("select_season_"):
        await handle_season_selection(query, callback_data)
    elif callback_data.startswith("select_root_"):
        await handle_root_folder_selection(query, callback_data)
    elif callback_data.startswith("select_quality_"):
        await handle_quality_profile_selection(query, callback_data)
    else:
        logger.warning("⚠️ Unknown callback data: %s", callback_data)


async def handle_sonarr_partial(query, callback_data):
    """Handle partial Sonarr button — launch moreeps season UI directly for the show"""
    from datetime import datetime as _dt
    from commands.moreeps_commands import (
        search_sonarr_series, get_sonarr_series_details,
        get_sonarr_episodes, moreeps_sessions
    )

    # Parse: sonarr_partial_{search_id}_{index}
    parts = callback_data.split("_")
    index = int(parts[-1])
    search_id = "_".join(parts[2:-1])

    user_id = query.from_user.id
    is_photo = bool(query.message.photo)

    async def edit_msg(text, **kwargs):
        if is_photo:
            await query.edit_message_caption(caption=text, **kwargs)
        else:
            await query.edit_message_text(text, **kwargs)

    # Look up show name from active search session
    search_data = request_manager.active_searches.get(search_id)
    show_name = ""
    if search_data:
        results = search_data.get("results", [])
        if index < len(results):
            show_name = results[index].get("name", "")

    if not show_name:
        await edit_msg(
            "❌ Session expired\\. Please use `/moreeps <show name>` to manage episodes\\.",
            parse_mode=ParseMode.MARKDOWN_V2
        )
        return

    await edit_msg(
        f"🔍 Loading *{escape_md(show_name)}* season info\\.\\.\\.",
        parse_mode=ParseMode.MARKDOWN_V2
    )

    # Search Sonarr for the show
    matches, error = await search_sonarr_series(show_name)

    if error:
        await edit_msg(f"❌ {escape_md(error)}", parse_mode=ParseMode.MARKDOWN_V2)
        return

    if not matches:
        await edit_msg(
            f"❌ *{escape_md(show_name)}* not found in Sonarr\\.\n\n"
            f"_The show may have been removed from Sonarr\\. "
            f"Use `/moreeps {escape_md(show_name)}` to check manually\\._",
            parse_mode=ParseMode.MARKDOWN_V2
        )
        return

    # Use best match (first result — Sonarr returns exact matches first)
    series = matches[0]
    sonarr_id = series.get("id")
    title = series.get("title", show_name)

    # Fetch full season and episode data
    series_data, err = await get_sonarr_series_details(sonarr_id)
    if err:
        await edit_msg(f"❌ {escape_md(err)}", parse_mode=ParseMode.MARKDOWN_V2)
        return

    episodes, _ = await get_sonarr_episodes(sonarr_id)
    episodes = episodes or []

    # Create a moreeps session so all existing moreeps callbacks work
    session_id = f"moreeps_{user_id}_{int(_dt.now().timestamp())}"
    moreeps_sessions[session_id] = {
        "user_id": user_id,
        "sonarr_id": sonarr_id,
        "title": title,
        "series_data": series_data,
        "episodes": episodes,
    }

    # Build season list (mirrors show_series_seasons logic)
    seasons = series_data.get("seasons", [])
    regular_seasons = [s for s in seasons if s.get("seasonNumber", 0) > 0]

    season_eps = {}
    for ep in episodes:
        sn = ep.get("seasonNumber", 0)
        if sn == 0:
            continue
        if sn not in season_eps:
            season_eps[sn] = {"total": 0, "monitored": 0, "has_file": 0}
        season_eps[sn]["total"] += 1
        if ep.get("monitored"):
            season_eps[sn]["monitored"] += 1
        if ep.get("hasFile"):
            season_eps[sn]["has_file"] += 1

    msg = f"📺 *{escape_md(title)}*\n\nSelect a season to manage episodes:\n\n"
    keyboard = []

    for season in sorted(regular_seasons, key=lambda s: s.get("seasonNumber", 0)):
        sn = season.get("seasonNumber", 0)
        ep_info = season_eps.get(sn, {"total": 0, "monitored": 0, "has_file": 0})
        total_eps = ep_info["total"]
        downloaded = ep_info["has_file"]
        mon_count = ep_info["monitored"]

        if downloaded == total_eps and total_eps > 0:
            status = "✅"
        elif downloaded > 0:
            status = "⏬"
        elif mon_count > 0:
            status = "👁️"
        else:
            status = "⬜"

        keyboard.append([InlineKeyboardButton(
            f"{status} Season {sn} ({downloaded}/{total_eps} eps)",
            callback_data=f"moreeps_season_{session_id}_{sn}"
        )])

    keyboard.append([InlineKeyboardButton(
        "📦 Monitor All Seasons",
        callback_data=f"moreeps_allseasons_{session_id}"
    )])
    keyboard.append([InlineKeyboardButton(
        "❌ Cancel",
        callback_data=f"moreeps_cancel_{session_id}"
    )])

    msg += "_Legend: ✅ Complete ⏬ Partial 👁️ Monitored ⬜ Not monitored_"

    if is_photo:
        # The season list has moreeps buttons whose callbacks call edit_message_text.
        # That fails on photo messages, so delete the photo and send a plain text message
        # instead — all subsequent moreeps interactions will then work correctly.
        chat_id = query.message.chat_id
        thread_id = query.message.message_thread_id
        try:
            await query.message.delete()
        except Exception:
            pass
        await query.get_bot().send_message(
            chat_id=chat_id,
            text=msg,
            message_thread_id=thread_id,
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=InlineKeyboardMarkup(keyboard)
        )
    else:
        await query.edit_message_text(msg, parse_mode=ParseMode.MARKDOWN_V2, reply_markup=InlineKeyboardMarkup(keyboard))


async def _send_result_card(bot, chat_id, thread_id, search_data, card, prefix=""):
    """Send a search result as a new message and remember it as the search's current card"""
    text, keyboard, poster_url = card
    text = prefix + text
    common = dict(
        chat_id=chat_id, message_thread_id=thread_id, parse_mode=ParseMode.MARKDOWN_V2,
        reply_markup=keyboard, disable_notification=SILENT_NOTIFICATIONS
    )
    if poster_url:
        sent = await bot.send_photo(photo=poster_url, caption=text, **common)
    else:
        sent = await bot.send_message(text=text, **common)
    search_data["chat_id"] = sent.chat_id
    search_data["message_id"] = sent.message_id


async def _replace_result_card(query, search_data, card, prefix=""):
    """Swap the card for a new message (a photo message can't change to another poster by editing text)"""
    message = query.message
    await _send_result_card(query.get_bot(), message.chat_id, message.message_thread_id, search_data, card, prefix)
    try:
        await query.delete_message()
    except Exception as e:
        logger.warning("⚠️ Couldn't delete the old result card: %s", e)


def _parse_result_button(callback_data):
    """Split {word}_{word}_{search_id}_{index}. Returns (search_id, index, search_data, item)"""
    parts = callback_data.split("_")
    search_id, index = "_".join(parts[2:-1]), int(parts[-1])
    search_data = request_manager.active_searches[search_id]
    return search_id, index, search_data, search_data["results"][index]


async def handle_navigation(query, callback_data):
    """Show another search result (Previous/Next)"""
    search_id, index, search_data, _ = _parse_result_button(callback_data)
    search_data["current_index"] = index
    search_data.pop("wake_token", None)  # Moving on cancels "bring this card back when awake"
    card = await request_manager.build_result_card(search_id, index)
    await _replace_result_card(query, search_data, card)


# How long to wait for the server to start after "Wake server now"
WAKE_TIMEOUT_SECONDS = 300
WAKE_POLL_SECONDS = 10


async def handle_wake_server(query, callback_data, context):
    """Wake the server, then bring the search back once it's ready"""
    search_id, index, search_data, item = _parse_result_button(callback_data)
    title = escape_md(item_title(item))

    try:
        if not PLEX_MAC:
            raise ValueError("Wake-on-LAN isn't set up")
        send_magic_packet(PLEX_MAC, ip_address=PLEX_BROADCAST_IP)
    except Exception as e:
        logger.error("❌ Wake from request failed: %s", e)
        await edit_card(
            query, f"❌ Couldn't wake the server: {escape_md(str(e))}\n\nYou can still save *{title}* for later\\.",
            parse_mode=ParseMode.MARKDOWN_V2, reply_markup=_wake_keyboard(search_id, index, retry=False)
        )
        return

    logger.info("⚡ Server woken from a request for '%s'", item_title(item))
    token = object()
    search_data["wake_token"] = token
    search_data["created_at"] = datetime.now()  # Don't let the search expire while waiting
    await edit_card(
        query,
        f"⚡ *Waking the server\\.\\.\\.*\n\nThis usually takes a couple of minutes\\. "
        f"I'll tag you here when you can add *{title}*\\.",
        parse_mode=ParseMode.MARKDOWN_V2, reply_markup=_wake_keyboard(search_id, index, retry=False)
    )
    # In the background: updates are handled one at a time, so waiting here would block everyone
    context.application.create_task(_show_card_when_awake(query, search_id, index, search_data["type"], token))


def _wake_keyboard(search_id, index, retry):
    rows = [[InlineKeyboardButton("🕓 Add it later instead", callback_data=f"later_add_{search_id}_{index}")],
            [InlineKeyboardButton("❌ Cancel", callback_data=f"cancel_search_{search_id}")]]
    if retry:
        rows.insert(0, [InlineKeyboardButton("⚡ Try again", callback_data=f"wake_server_{search_id}_{index}")])
    return InlineKeyboardMarkup(rows)


async def _show_card_when_awake(query, search_id, index, media_type, token):
    """Wait for the server, then re-show the result with its normal buttons"""
    def still_waiting():
        # False once the user cancels, saves it for later, moves on or wakes again
        return request_manager.active_searches.get(search_id, {}).get("wake_token") is token

    try:
        deadline = asyncio.get_running_loop().time() + WAKE_TIMEOUT_SECONDS
        ready = False
        while not ready and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(WAKE_POLL_SECONDS)
            if not still_waiting():
                return
            ready = await request_manager.server_ready(media_type)

        card = await request_manager.build_result_card(search_id, index) if ready else None
        if not still_waiting():
            return
        search_data = request_manager.active_searches[search_id]
        search_data.pop("wake_token")
        if ready:
            user = query.from_user
            mention = user_mention_md(user.id, user.username or user.first_name)
            await _replace_result_card(query, search_data, card, prefix=f"⚡ {mention}, the server is awake\\!\n\n")
        else:
            await edit_card(
                query, "😴 *The server hasn't started yet\\.*\n\nTry waking it again, or save this for later\\.",
                parse_mode=ParseMode.MARKDOWN_V2, reply_markup=_wake_keyboard(search_id, index, retry=True)
            )
    except Exception as e:
        logger.error("❌ Couldn't bring back search %s after waking the server: %s", search_id, e)


async def handle_add_later(query, callback_data):
    """Save a request to be added when the server is next on"""
    from utils.request_tracker import request_tracker

    option = callback_data.split("_")[1]  # "add", or a season choice: "all", "latest", "first"
    search_id, index, search_data, item = _parse_result_button(callback_data)
    media_type, title = search_data["type"], escape_md(item_title(item))
    search_data.pop("wake_token", None)

    if not (RADARR_URL and RADARR_API_KEY if media_type == "movie" else SONARR_URL and SONARR_API_KEY):
        await edit_card(query, "❌ Radarr/Sonarr not configured\\. Contact admin\\.", parse_mode=ParseMode.MARKDOWN_V2)
        return

    user_id = query.from_user.id
    username = query.from_user.username or query.from_user.first_name

    # Already added earlier and still on its way: just join its notification list
    existing = request_tracker.find_existing_request(media_type, item.get("id"))
    if existing:
        request_tracker.add_subscriber(existing["id"], user_id, username)
        request_manager.active_searches.pop(search_id, None)
        await edit_card(
            query, f"👥 *{title}* has already been requested\\.\n\n📬 You'll be notified when it's available\\.",
            parse_mode=ParseMode.MARKDOWN_V2
        )
        return

    saved = request_queue.find(media_type, item["id"])
    if media_type == "tv" and option == "add" and not saved:
        keyboard = [
            [InlineKeyboardButton("📦 All Seasons", callback_data=f"later_all_{search_id}_{index}")],
            [InlineKeyboardButton("📺 Latest Season", callback_data=f"later_latest_{search_id}_{index}")],
            [InlineKeyboardButton("🔢 Season 1", callback_data=f"later_first_{search_id}_{index}")],
            [InlineKeyboardButton("❌ Cancel", callback_data=f"cancel_search_{search_id}")]
        ]
        await edit_card(query, f"📺 *How much of {title} would you like\\?*",
                        parse_mode=ParseMode.MARKDOWN_V2, reply_markup=InlineKeyboardMarkup(keyboard))
        return

    entry, created = request_queue.add(media_type, item, user_id, username, MONITOR_OPTIONS.get(option))
    request_manager.active_searches.pop(search_id, None)

    seasons = f" \\({escape_md(SEASON_LABELS[entry['monitor_option']])}\\)" if entry["monitor_option"] else ""
    wake = escape_md(next_scheduled_wake(datetime.now(MELBOURNE_TZ)).strftime("%A %H:%M"))
    intro = f"🕓 *{title}*{seasons} is saved\\!" if created else f"👥 *{title}*{seasons} is already saved, and you're on the list\\."
    await edit_card(
        query,
        f"{intro}\n\nI'll add it when the server is next on and tag you here\\. "
        f"It's scheduled to wake {wake}, or anyone can use /on sooner\\.",
        parse_mode=ParseMode.MARKDOWN_V2,
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(
            "↩️ Undo", callback_data=f"unsave_{media_type}_{item['id']}")]])
    )


async def handle_unsave(query, callback_data):
    """Undo a saved request"""
    _, media_type, tmdb_id = callback_data.split("_")
    entry = request_queue.find(media_type, int(tmdb_id))
    if not entry:
        await answer_callback_once(query, "This request isn't waiting any more.", show_alert=True)
        await query.edit_message_reply_markup(reply_markup=None)
        return
    if not any(u["user_id"] == query.from_user.id for u in entry["users"]):
        await answer_callback_once(query, "❌ This is not your request.", show_alert=True)
        return
    request_queue.remove_user(entry, query.from_user.id)
    await edit_card(query, f"↩️ *{escape_md(item_title(entry['item']))}* won't be added for you\\.", parse_mode=ParseMode.MARKDOWN_V2)


async def handle_add_movie(query, callback_data):
    """Handle adding movie to Radarr"""
    from utils.request_tracker import request_tracker

    parts = callback_data.split("_")
    if len(parts) < 4:
        return

    search_id = "_".join(parts[2:-1])  # Reconstruct search_id
    index = int(parts[-1])

    # Get search data
    search_data = request_manager.active_searches.get(search_id)
    if not search_data:
        await edit_card(query, EXPIRED_SEARCH_TEXT, parse_mode=ParseMode.MARKDOWN_V2)
        return

    # Check user permission
    if search_data["user_id"] != query.from_user.id:
        await answer_callback_once(query, "❌ This is not your search.", show_alert=True)
        return

    movie = search_data["results"][index]
    tmdb_id = movie.get("id")
    title = movie.get("title", "Unknown")
    year = None
    if movie.get("release_date"):
        try:
            year = int(movie["release_date"][:4])
        except (ValueError, IndexError):
            pass
    user_id = query.from_user.id
    username = query.from_user.username or query.from_user.first_name

    # Check if already on Plex before adding
    on_plex, _ = await request_manager.check_exists_in_plex(title, year, "movie", tmdb_id=tmdb_id)
    if on_plex is None:
        text, keyboard, _ = request_manager.build_offline_card(search_id, index)
        await edit_card(query, text, parse_mode=ParseMode.MARKDOWN_V2, reply_markup=keyboard)
        return
    if on_plex:
        msg = f"✅ *{escape_md(title)}* is already available on Plex\\!\n\n🍿 You can watch it right now\\!"
        if query.message.photo:
            await query.edit_message_caption(caption=msg, parse_mode=ParseMode.MARKDOWN_V2)
        else:
            await query.edit_message_text(msg, parse_mode=ParseMode.MARKDOWN_V2)
        request_manager.active_searches.pop(search_id, None)
        return

    # Check if already in Radarr
    if tmdb_id:
        in_radarr, radarr_movie = await request_manager.check_movie_exists_in_radarr(tmdb_id)
        if in_radarr:
            await _handle_movie_in_radarr(query, search_id, movie, radarr_movie)
            return

    # Check for duplicate request
    existing_request = request_tracker.find_existing_request("movie", tmdb_id)
    if existing_request:
        # Add user as subscriber to existing request
        added = request_tracker.add_subscriber(existing_request["id"], user_id, username)
        title = movie.get("title", "Unknown")
        original_user = existing_request.get("username", "someone")

        if added:
            msg = (f"👥 *{escape_md(title)}* was already requested by @{escape_md(original_user)}\\!\n\n"
                   f"✅ You've been added to the notification list\\.\n"
                   f"📬 You'll be notified when it's available\\.")
        else:
            msg = (f"ℹ️ You've already requested *{escape_md(title)}*\\!\n\n"
                   f"📬 You'll be notified when it's available\\.")

        if query.message.photo:
            await query.edit_message_caption(caption=msg, parse_mode=ParseMode.MARKDOWN_V2)
        else:
            await query.edit_message_text(msg, parse_mode=ParseMode.MARKDOWN_V2)

        # Clean up
        request_manager.active_searches.pop(search_id, None)
        return

    # Get root folders and quality profiles
    if query.message.photo:
        await query.edit_message_caption(caption="🔍 Checking Radarr configuration\\.\\.\\.", parse_mode=ParseMode.MARKDOWN_V2)
    else:
        await query.edit_message_text("🔍 Checking Radarr configuration\\.\\.\\.", parse_mode=ParseMode.MARKDOWN_V2)
    
    root_folders, root_error = await request_manager.get_radarr_root_folders()
    quality_profiles, quality_error = await request_manager.get_radarr_quality_profiles()
    
    if root_error or quality_error:
        error_msg = root_error or quality_error
        error_text = f"❌ Radarr configuration error: {escape_md(error_msg)}"
        if query.message.photo:
            await query.edit_message_caption(caption=error_text, parse_mode=ParseMode.MARKDOWN_V2)
        else:
            await query.edit_message_text(error_text, parse_mode=ParseMode.MARKDOWN_V2)
        return
    
    if not root_folders or not quality_profiles:
        error_text = "❌ No root folders or quality profiles configured in Radarr"
        if query.message.photo:
            await query.edit_message_caption(caption=error_text)
        else:
            await query.edit_message_text(error_text)
        return
    
    # Store movie data for later use
    movie_data = {
        "movie": movie,
        "search_id": search_id,
        "root_folders": root_folders,
        "quality_profiles": quality_profiles
    }
    
    # Store in active searches for callback access
    request_manager.active_searches[f"add_movie_{search_id}"] = movie_data
    
    # If only one root folder and one quality profile, add directly
    if len(root_folders) == 1 and len(quality_profiles) == 1:
        root_folder = root_folders[0]
        quality_profile = quality_profiles[0]

        success, error, radarr_id = await add_movie_to_radarr(movie, root_folder, quality_profile, user_id, username)
        if success:
            title = movie.get("title", "Unknown")
            success_text = await build_movie_success_message(movie, title, radarr_id, request_tracker)
            if query.message.photo:
                await query.edit_message_caption(caption=success_text, parse_mode=ParseMode.MARKDOWN_V2)
            else:
                await query.edit_message_text(success_text, parse_mode=ParseMode.MARKDOWN_V2)
            # Clean up
            request_manager.active_searches.pop(search_id, None)
            request_manager.active_searches.pop(f"add_movie_{search_id}", None)
        else:
            error_text = f"❌ Failed to add movie: {escape_md(error)}"
            if query.message.photo:
                await query.edit_message_caption(caption=error_text, parse_mode=ParseMode.MARKDOWN_V2)
            else:
                await query.edit_message_text(error_text, parse_mode=ParseMode.MARKDOWN_V2)
    else:
        # Show root folder selection
        await show_root_folder_selection(query, movie_data, "movie")

async def handle_monitor_movie(query, callback_data):
    """Start monitoring a movie that's in Radarr but being ignored"""
    search_id, _, _, movie = _parse_result_button(callback_data)
    # Look again: it may have changed since the card was shown
    in_radarr, radarr_movie = await request_manager.check_movie_exists_in_radarr(movie.get("id"))
    if not in_radarr:
        await edit_card(
            query, "❌ Couldn't find this movie in Radarr\\. The server may be offline, or it was removed\\. "
                   "Please search again\\.", parse_mode=ParseMode.MARKDOWN_V2)
        return
    await _handle_movie_in_radarr(query, search_id, movie, radarr_movie)


async def _handle_movie_in_radarr(query, search_id, movie, radarr_movie):
    """Finish a request for a movie already in Radarr, monitoring it first if needed"""
    from utils.request_tracker import request_tracker

    title = movie.get("title", "Unknown")
    status = radarr_status(radarr_movie)
    if status != "unmonitored":
        text = f"*{escape_md(title)}* {RADARR_STATUS_TEXT[status]}"
    else:
        await edit_card(query, "🔍 Asking Radarr to look for it\\.\\.\\.", parse_mode=ParseMode.MARKDOWN_V2)
        username = query.from_user.username or query.from_user.first_name
        success, error = await monitor_movie_in_radarr(movie, radarr_movie["id"], query.from_user.id, username)
        if success:
            text = await build_movie_success_message(
                movie, title, radarr_movie["id"], request_tracker, outcome="is now monitored in Radarr")
        else:
            text = f"❌ Failed to monitor movie: {escape_md(error)}"

    await edit_card(query, text, parse_mode=ParseMode.MARKDOWN_V2)
    request_manager.active_searches.pop(search_id, None)


async def handle_add_tv(query, callback_data):
    """Handle adding TV series to Sonarr"""
    from utils.request_tracker import request_tracker

    parts = callback_data.split("_")
    if len(parts) < 4:
        return

    search_id = "_".join(parts[2:-1])  # Reconstruct search_id
    index = int(parts[-1])

    # Get search data
    search_data = request_manager.active_searches.get(search_id)
    if not search_data:
        await edit_card(query, EXPIRED_SEARCH_TEXT, parse_mode=ParseMode.MARKDOWN_V2)
        return

    # Check user permission
    if search_data["user_id"] != query.from_user.id:
        await answer_callback_once(query, "❌ This is not your search.", show_alert=True)
        return

    show = search_data["results"][index]
    tmdb_id = show.get("id")
    name = show.get("name", "Unknown")
    year = None
    if show.get("first_air_date"):
        try:
            year = int(show["first_air_date"][:4])
        except (ValueError, IndexError):
            pass
    user_id = query.from_user.id
    username = query.from_user.username or query.from_user.first_name

    # Check if already on Plex before adding
    tvdb_id = await request_manager.get_tvdb_id_from_tmdb(tmdb_id) if tmdb_id else None
    on_plex, _ = await request_manager.check_exists_in_plex(name, year, "show", tmdb_id=tmdb_id, tvdb_id=tvdb_id)
    if on_plex is None:
        text, keyboard, _ = request_manager.build_offline_card(search_id, index)
        await edit_card(query, text, parse_mode=ParseMode.MARKDOWN_V2, reply_markup=keyboard)
        return
    if on_plex:
        msg = f"✅ *{escape_md(name)}* is already available on Plex\\!\n\n🍿 You can watch it right now\\!"
        if query.message.photo:
            await query.edit_message_caption(caption=msg, parse_mode=ParseMode.MARKDOWN_V2)
        else:
            await query.edit_message_text(msg, parse_mode=ParseMode.MARKDOWN_V2)
        request_manager.active_searches.pop(search_id, None)
        return

    # Check if already in Sonarr
    if tvdb_id:
        in_sonarr, _ = await request_manager.check_series_exists_in_sonarr(tvdb_id)
        if in_sonarr:
            msg = (f"✅ *{escape_md(name)}* is already in Sonarr\\!\n\n"
                   f"_It may still be downloading or processing\\._")
            if query.message.photo:
                await query.edit_message_caption(caption=msg, parse_mode=ParseMode.MARKDOWN_V2)
            else:
                await query.edit_message_text(msg, parse_mode=ParseMode.MARKDOWN_V2)
            request_manager.active_searches.pop(search_id, None)
            return

    # Check for duplicate request
    existing_request = request_tracker.find_existing_request("tv", tmdb_id)
    if existing_request:
        # Add user as subscriber to existing request
        added = request_tracker.add_subscriber(existing_request["id"], user_id, username)
        title = show.get("name", "Unknown")
        original_user = existing_request.get("username", "someone")

        if added:
            msg = (f"👥 *{escape_md(title)}* was already requested by @{escape_md(original_user)}\\!\n\n"
                   f"✅ You've been added to the notification list\\.\n"
                   f"📬 You'll be notified when episodes are available\\.")
        else:
            msg = (f"ℹ️ You've already requested *{escape_md(title)}*\\!\n\n"
                   f"📬 You'll be notified when episodes are available\\.")

        if query.message.photo:
            await query.edit_message_caption(caption=msg, parse_mode=ParseMode.MARKDOWN_V2)
        else:
            await query.edit_message_text(msg, parse_mode=ParseMode.MARKDOWN_V2)

        # Clean up
        request_manager.active_searches.pop(search_id, None)
        return

    # Get root folders and quality profiles
    if query.message.photo:
        await query.edit_message_caption(caption="🔍 Checking Sonarr configuration\\.\\.\\.", parse_mode=ParseMode.MARKDOWN_V2)
    else:
        await query.edit_message_text("🔍 Checking Sonarr configuration\\.\\.\\.", parse_mode=ParseMode.MARKDOWN_V2)
    
    root_folders, root_error = await request_manager.get_sonarr_root_folders()
    quality_profiles, quality_error = await request_manager.get_sonarr_quality_profiles()
    
    if root_error or quality_error:
        error_msg = root_error or quality_error
        error_text = f"❌ Sonarr configuration error: {escape_md(error_msg)}"
        if query.message.photo:
            await query.edit_message_caption(caption=error_text, parse_mode=ParseMode.MARKDOWN_V2)
        else:
            await query.edit_message_text(error_text, parse_mode=ParseMode.MARKDOWN_V2)
        return
    
    if not root_folders or not quality_profiles:
        error_text = "❌ No root folders or quality profiles configured in Sonarr"
        if query.message.photo:
            await query.edit_message_caption(caption=error_text)
        else:
            await query.edit_message_text(error_text)
        return
    
    # Store show data for later use
    show_data = {
        "show": show,
        "search_id": search_id,
        "root_folders": root_folders,
        "quality_profiles": quality_profiles
    }

    # Store in active searches for callback access
    request_manager.active_searches[f"add_tv_{search_id}"] = show_data

    # Show season selection prompt before proceeding
    await show_season_selection(query, show_data)

async def handle_cancel_search(query, callback_data):
    """Handle search cancellation"""
    parts = callback_data.split("_")
    if len(parts) < 3:
        logger.warning("⚠️ Invalid cancel callback data: %s", callback_data)
        return

    search_id = "_".join(parts[2:])  # Reconstruct search_id

    # Get search data
    search_data = request_manager.active_searches.get(search_id)
    if search_data and search_data["user_id"] != query.from_user.id:
        logger.warning("⚠️ User %s tried to cancel search %s owned by %s",
                      query.from_user.id, search_id, search_data["user_id"])
        return

    # Clean up search data
    request_manager.active_searches.pop(search_id, None)

    # Handle both photo and text messages
    cancel_text = "❌ Search cancelled\\."
    try:
        if query.message.photo:
            await query.edit_message_caption(caption=cancel_text, parse_mode=ParseMode.MARKDOWN_V2)
        else:
            await query.edit_message_text(cancel_text, parse_mode=ParseMode.MARKDOWN_V2)
        logger.info("✅ Search cancelled: %s", search_id)
    except Exception as e:
        # Message may have already been edited or deleted
        logger.warning("⚠️ Could not update message for cancelled search %s: %s", search_id, e)

async def show_season_selection(query, show_data):
    """Show season monitoring selection for TV series"""
    show = show_data["show"]
    search_id = show_data["search_id"]
    title = show.get("name", "Unknown")

    msg = f"📺 *How much of {escape_md(title)} would you like\\?*"

    keyboard = [
        [InlineKeyboardButton("📦 All Seasons", callback_data=f"select_season_all_{search_id}")],
        [InlineKeyboardButton("📺 Latest Season", callback_data=f"select_season_latest_{search_id}")],
        [InlineKeyboardButton("🔢 Season 1", callback_data=f"select_season_first_{search_id}")],
        [InlineKeyboardButton("❌ Cancel", callback_data=f"cancel_search_{search_id}")]
    ]

    if query.message.photo:
        await query.edit_message_caption(
            caption=msg,
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=InlineKeyboardMarkup(keyboard)
        )
    else:
        await query.edit_message_text(
            msg,
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=InlineKeyboardMarkup(keyboard)
        )


async def handle_season_selection(query, callback_data):
    """Handle season monitoring selection and proceed to add TV series"""
    from utils.request_tracker import request_tracker

    # Parse: select_season_{option}_{search_id}
    parts = callback_data.split("_")
    if len(parts) < 4:
        return

    # option is parts[2], search_id is the rest
    option = parts[2]  # "all", "latest", or "first"
    search_id = "_".join(parts[3:])

    monitor_option = MONITOR_OPTIONS.get(option, "latestSeason")

    # Get show data
    show_data = request_manager.active_searches.get(f"add_tv_{search_id}")
    if not show_data:
        await edit_card(query, EXPIRED_SEARCH_TEXT, parse_mode=ParseMode.MARKDOWN_V2)
        return

    # Store the selected monitor option
    show_data["monitor_option"] = monitor_option

    show = show_data["show"]
    root_folders = show_data["root_folders"]
    quality_profiles = show_data["quality_profiles"]

    user_id = query.from_user.id
    username = query.from_user.username or query.from_user.first_name

    # If only one root folder and one quality profile, add directly
    if len(root_folders) == 1 and len(quality_profiles) == 1:
        root_folder = root_folders[0]
        quality_profile = quality_profiles[0]

        if query.message.photo:
            await query.edit_message_caption(caption="➕ Adding to library\\.\\.\\.", parse_mode=ParseMode.MARKDOWN_V2)
        else:
            await query.edit_message_text("➕ Adding to library\\.\\.\\.", parse_mode=ParseMode.MARKDOWN_V2)

        success, error, sonarr_id = await add_tv_to_sonarr(show, root_folder, quality_profile, user_id, username, monitor_option)
        if success:
            title = show.get("name", "Unknown")
            success_text = await build_tv_success_message(show, title, sonarr_id, request_tracker)
            if query.message.photo:
                await query.edit_message_caption(caption=success_text, parse_mode=ParseMode.MARKDOWN_V2)
            else:
                await query.edit_message_text(success_text, parse_mode=ParseMode.MARKDOWN_V2)
            # Clean up
            request_manager.active_searches.pop(search_id, None)
            request_manager.active_searches.pop(f"add_tv_{search_id}", None)
        else:
            error_text = f"❌ Failed to add series: {escape_md(error)}"
            if query.message.photo:
                await query.edit_message_caption(caption=error_text, parse_mode=ParseMode.MARKDOWN_V2)
            else:
                await query.edit_message_text(error_text, parse_mode=ParseMode.MARKDOWN_V2)
    else:
        # Show root folder selection
        await show_root_folder_selection(query, show_data, "tv")


async def show_root_folder_selection(query, media_data, media_type):
    """Show root folder selection keyboard"""
    root_folders = media_data["root_folders"]
    search_id = media_data["search_id"]
    
    if media_type == "movie":
        title = media_data["movie"].get("title", "Unknown")
    else:
        title = media_data["show"].get("name", "Unknown")
    
    msg = f"📁 *Select Root Folder for:*\n{escape_md(title)}"
    
    keyboard = []
    for folder in root_folders:
        folder_path = folder.get("path", "Unknown Path")
        folder_id = folder.get("id")
        free_space = folder.get("freeSpace", 0)
        
        # Format free space
        if free_space > 0:
            free_gb = free_space / (1024**3)
            if free_gb > 1024:
                free_str = f" ({free_gb/1024:.1f}TB free)"
            else:
                free_str = f" ({free_gb:.1f}GB free)"
        else:
            free_str = ""
        
        button_text = f"{folder_path}{free_str}"
        if len(button_text) > 50:
            button_text = folder_path[:47] + "..."
        
        keyboard.append([InlineKeyboardButton(
            button_text, 
            callback_data=f"select_root_{media_type}_{search_id}_{folder_id}"
        )])
    
    keyboard.append([InlineKeyboardButton("❌ Cancel", callback_data=f"cancel_search_{search_id}")])
    
    await edit_card(query, msg, parse_mode=ParseMode.MARKDOWN_V2, reply_markup=InlineKeyboardMarkup(keyboard))

async def handle_root_folder_selection(query, callback_data):
    """Handle root folder selection"""
    parts = callback_data.split("_")
    if len(parts) < 5:
        return
    
    media_type = parts[2]  # "movie" or "tv"
    search_id = "_".join(parts[3:-1])  # Reconstruct search_id
    folder_id = int(parts[-1])
    
    # Get media data
    media_data = request_manager.active_searches.get(f"add_{media_type}_{search_id}")
    if not media_data:
        await edit_card(query, EXPIRED_SEARCH_TEXT, parse_mode=ParseMode.MARKDOWN_V2)
        return
    
    # Find selected root folder
    selected_folder = None
    for folder in media_data["root_folders"]:
        if folder.get("id") == folder_id:
            selected_folder = folder
            break
    
    if not selected_folder:
        await query.edit_message_text("❌ Invalid root folder selection\\.")
        return
    
    # Store selected root folder
    media_data["selected_root_folder"] = selected_folder
    
    # Show quality profile selection
    await show_quality_profile_selection(query, media_data, media_type)

async def show_quality_profile_selection(query, media_data, media_type):
    """Show quality profile selection keyboard"""
    quality_profiles = media_data["quality_profiles"]
    search_id = media_data["search_id"]
    
    if media_type == "movie":
        title = media_data["movie"].get("title", "Unknown")
    else:
        title = media_data["show"].get("name", "Unknown")
    
    msg = f"⚙️ *Select Quality Profile for:*\n{escape_md(title)}"
    
    keyboard = []
    for profile in quality_profiles:
        profile_name = profile.get("name", "Unknown Profile")
        profile_id = profile.get("id")
        
        keyboard.append([InlineKeyboardButton(
            profile_name, 
            callback_data=f"select_quality_{media_type}_{search_id}_{profile_id}"
        )])
    
    keyboard.append([InlineKeyboardButton("❌ Cancel", callback_data=f"cancel_search_{search_id}")])
    
    await edit_card(query, msg, parse_mode=ParseMode.MARKDOWN_V2, reply_markup=InlineKeyboardMarkup(keyboard))

async def handle_quality_profile_selection(query, callback_data):
    """Handle quality profile selection and add media"""
    from utils.request_tracker import request_tracker

    parts = callback_data.split("_")
    if len(parts) < 5:
        return

    media_type = parts[2]  # "movie" or "tv"
    search_id = "_".join(parts[3:-1])  # Reconstruct search_id
    profile_id = int(parts[-1])

    # Get media data
    media_data = request_manager.active_searches.get(f"add_{media_type}_{search_id}")
    if not media_data:
        await edit_card(query, EXPIRED_SEARCH_TEXT, parse_mode=ParseMode.MARKDOWN_V2)
        return

    # Find selected quality profile
    selected_profile = None
    for profile in media_data["quality_profiles"]:
        if profile.get("id") == profile_id:
            selected_profile = profile
            break

    if not selected_profile:
        await query.edit_message_text("❌ Invalid quality profile selection\\.")
        return

    # Add media to Radarr/Sonarr
    if query.message.photo:
        await query.edit_message_caption(caption="➕ Adding to library\\.\\.\\.", parse_mode=ParseMode.MARKDOWN_V2)
    else:
        await query.edit_message_text("➕ Adding to library\\.\\.\\.", parse_mode=ParseMode.MARKDOWN_V2)

    root_folder = media_data["selected_root_folder"]

    # Get user info for tracking
    user_id = query.from_user.id
    username = query.from_user.username or query.from_user.first_name

    if media_type == "movie":
        movie = media_data["movie"]
        success, error, media_id = await add_movie_to_radarr(movie, root_folder, selected_profile, user_id, username)
        title = movie.get("title", "Unknown")
    else:
        show = media_data["show"]
        monitor_option = media_data.get("monitor_option", "latestSeason")
        success, error, media_id = await add_tv_to_sonarr(show, root_folder, selected_profile, user_id, username, monitor_option)
        title = show.get("name", "Unknown")

    if success:
        if media_type == "movie":
            success_text = await build_movie_success_message(movie, title, media_id, request_tracker)
        else:
            success_text = await build_tv_success_message(show, title, media_id, request_tracker)
        if query.message.photo:
            await query.edit_message_caption(caption=success_text, parse_mode=ParseMode.MARKDOWN_V2)
        else:
            await query.edit_message_text(success_text, parse_mode=ParseMode.MARKDOWN_V2)
    else:
        error_text = f"❌ Failed to add {media_type}: {escape_md(error)}"
        if query.message.photo:
            await query.edit_message_caption(caption=error_text, parse_mode=ParseMode.MARKDOWN_V2)
        else:
            await query.edit_message_text(error_text, parse_mode=ParseMode.MARKDOWN_V2)
    
    # Clean up
    request_manager.active_searches.pop(search_id, None)
    request_manager.active_searches.pop(f"add_{media_type}_{search_id}", None)

# Adding a title makes Radarr/Sonarr fetch metadata and start a search, which can
# take well over httpx's default 5s. Too short a timeout made adds "fail" even
# though they went through.
ADD_TIMEOUT = 30.0
OFFLINE_ERROR = "Couldn't reach the server. It may be offline - use /on to wake it, then try again."


def _arr_error_message(resp) -> str:
    """Turn a Radarr/Sonarr error response into a short human-readable reason."""
    try:
        data = resp.json()
        if isinstance(data, list):
            msgs = [d.get("errorMessage") for d in data if isinstance(d, dict) and d.get("errorMessage")]
            if msgs:
                return "; ".join(dict.fromkeys(msgs))[:300]
        elif isinstance(data, dict):
            msg = data.get("message") or data.get("errorMessage")
            if msg:
                return str(msg)[:300]
    except Exception:
        pass
    return f"HTTP {resp.status_code}"


async def monitor_movie_in_radarr(movie, radarr_id, user_id, username):
    """
    Set an existing Radarr movie to monitored and track the request.
    Doesn't start a search. Returns (success, error).
    """
    from utils.request_tracker import request_tracker

    title = movie.get("title", "Unknown")
    try:
        async with AsyncClient(timeout=ADD_TIMEOUT) as client:
            resp = await client.put(
                f"{RADARR_URL.rstrip('/')}/api/v3/movie/editor",
                headers={"X-Api-Key": RADARR_API_KEY},
                json={"movieIds": [radarr_id], "monitored": True}
            )
    except (ConnectError, ConnectTimeout) as e:
        logger.warning("⚠️ Couldn't connect to Radarr: %s", e)
        return False, OFFLINE_ERROR
    except (TimeoutException, TransportError) as e:
        logger.warning("⚠️ Radarr didn't respond when monitoring '%s': %s", title, type(e).__name__)
        return False, "Radarr took too long to respond. Please try again in a minute."
    if resp.status_code not in (200, 202):
        logger.error("❌ Radarr returned %d when monitoring '%s': %s", resp.status_code, title, resp.text)
        return False, _arr_error_message(resp)

    logger.info("👁️ Now monitoring '%s' in Radarr (ID: %s) for %s", title, radarr_id, username)
    existing = request_tracker.find_existing_request("movie", movie.get("id"))
    if existing:
        request_tracker.add_subscriber(existing["id"], user_id, username)
    else:
        release_date = movie.get("release_date") or ""
        request_tracker.add_request(
            media_type="movie", title=title, year=int(release_date[:4]) if release_date else 0,
            user_id=user_id, username=username, tmdb_id=movie.get("id"),
            radarr_id=radarr_id, release_date=movie.get("release_date")
        )
    return True, None


async def add_movie_to_radarr(movie, root_folder, quality_profile, user_id=None, username=None):
    """Add movie to Radarr and track the request"""
    if not (RADARR_URL and RADARR_API_KEY):
        return False, "Radarr not configured", None

    try:
        base_url = RADARR_URL.rstrip('/')
        headers = {"X-Api-Key": RADARR_API_KEY, "Content-Type": "application/json"}

        # Get or create user tag for tracking
        tag_ids = []
        if username:
            tag_id = await get_or_create_radarr_tag(username)
            if tag_id:
                tag_ids.append(tag_id)

        # Prepare movie data
        movie_data = {
            "title": movie.get("title", ""),
            "year": 0,
            "tmdbId": movie.get("id"),
            "titleSlug": "",
            "monitored": True,
            "minimumAvailability": "announced",
            "rootFolderPath": root_folder.get("path"),
            "qualityProfileId": quality_profile.get("id"),
            "tags": tag_ids,
            "addOptions": {
                "searchForMovie": True
            }
        }

        # Extract year from release date
        if movie.get("release_date"):
            try:
                movie_data["year"] = int(movie["release_date"][:4])
            except:
                pass

        # Generate title slug (simple version)
        title = movie.get("title", "")
        year = movie_data["year"]
        movie_data["titleSlug"] = f"{title.lower().replace(' ', '-')}-{year}".replace("'", "").replace(":", "")

        def track(radarr_id):
            if user_id and username and radarr_id:
                from utils.request_tracker import request_tracker
                request_tracker.add_request(
                    media_type="movie",
                    title=title,
                    year=year,
                    user_id=user_id,
                    username=username,
                    tmdb_id=movie.get("id"),
                    radarr_id=radarr_id,
                    release_date=movie.get("release_date")
                )

        async def added_anyway():
            """After a timeout, check whether Radarr actually added the movie."""
            exists, existing = await request_manager.check_movie_exists_in_radarr(movie.get("id"))
            return existing.get("id") if exists and existing else None

        last_error = None
        reached_server = False
        async with AsyncClient(timeout=ADD_TIMEOUT) as client:
            for api_version in ["v3", "v2", "v1"]:
                url = f"{base_url}/api/{api_version}/movie"
                try:
                    resp = await client.post(url, headers=headers, json=movie_data)
                except (TimeoutException, TransportError) as e:
                    if isinstance(e, (ConnectError, ConnectTimeout)):
                        logger.warning("⚠️ Couldn't connect to Radarr: %s", e)
                        break  # server unreachable - nothing was added
                    logger.warning("⚠️ Radarr add via API %s didn't respond (%s) - checking if it went through", api_version, type(e).__name__)
                    radarr_id = await added_anyway()
                    if radarr_id:
                        logger.info("✅ Movie was added to Radarr despite the timeout: %s (ID: %s)", title, radarr_id)
                        track(radarr_id)
                        return True, None, radarr_id
                    reached_server = True
                    last_error = ("Radarr took too long to respond. Please try again in a minute."
                                  if isinstance(e, TimeoutException)
                                  else f"Lost connection to Radarr: {type(e).__name__}")
                    break  # a timeout/connection error won't be fixed by trying older API versions

                reached_server = True
                if resp.status_code in [200, 201]:
                    radarr_id = resp.json().get("id")
                    logger.info("✅ Movie added to Radarr using API %s: %s (ID: %s)", api_version, title, radarr_id)
                    track(radarr_id)
                    return True, None, radarr_id
                if resp.status_code == 404:
                    continue  # this API version doesn't exist - try the next one
                last_error = _arr_error_message(resp)
                logger.error("❌ Radarr API %s returned %d: %s", api_version, resp.status_code, resp.text)
                break

        if not reached_server:
            return False, OFFLINE_ERROR, None
        return False, last_error or "API not found - check the server URL in .env", None

    except Exception as e:
        logger.error("❌ Failed to add movie to Radarr: %s", e)
        return False, str(e), None

async def add_tv_to_sonarr(show, root_folder, quality_profile, user_id=None, username=None, monitor_option="latestSeason"):
    """Add TV series to Sonarr with selected season monitoring and track the request"""
    if not (SONARR_URL and SONARR_API_KEY):
        return False, "Sonarr not configured", None

    try:
        # First, we need to get TVDB ID from TMDB
        tmdb_id = show.get("id")
        tvdb_id = await get_tvdb_id_from_tmdb(tmdb_id)

        if not tvdb_id:
            return False, "Could not find TVDB ID for this series", None

        base_url = SONARR_URL.rstrip('/')
        headers = {"X-Api-Key": SONARR_API_KEY, "Content-Type": "application/json"}

        # Get or create user tag for tracking
        tag_ids = []
        if username:
            tag_id = await get_or_create_sonarr_tag(username)
            if tag_id:
                tag_ids.append(tag_id)

        # Prepare series data
        series_data = {
            "title": show.get("name", ""),
            "tvdbId": tvdb_id,
            "titleSlug": "",
            "monitored": True,
            "seasonFolder": True,
            "rootFolderPath": root_folder.get("path"),
            "qualityProfileId": quality_profile.get("id"),
            "tags": tag_ids,
            "addOptions": {
                "searchForMissingEpisodes": True,
                "monitor": monitor_option
            }
        }

        # Generate title slug (simple version)
        title = show.get("name", "")
        series_data["titleSlug"] = title.lower().replace(' ', '-').replace("'", "").replace(":", "")

        # Get year from first air date
        year = 0
        if show.get("first_air_date"):
            try:
                year = int(show["first_air_date"][:4])
            except:
                pass

        def track(sonarr_id):
            if user_id and username and sonarr_id:
                from utils.request_tracker import request_tracker
                request_tracker.add_request(
                    media_type="tv",
                    title=title,
                    year=year,
                    user_id=user_id,
                    username=username,
                    tmdb_id=tmdb_id,
                    tvdb_id=tvdb_id,
                    sonarr_id=sonarr_id,
                    release_date=show.get("first_air_date")
                )

        async def added_anyway():
            """After a timeout, check whether Sonarr actually added the series."""
            exists, existing = await request_manager.check_series_exists_in_sonarr(tvdb_id)
            return existing.get("id") if exists and existing else None

        last_error = None
        reached_server = False
        async with AsyncClient(timeout=ADD_TIMEOUT) as client:
            for api_version in ["v3", "v2", "v1"]:
                url = f"{base_url}/api/{api_version}/series"
                try:
                    resp = await client.post(url, headers=headers, json=series_data)
                except (TimeoutException, TransportError) as e:
                    if isinstance(e, (ConnectError, ConnectTimeout)):
                        logger.warning("⚠️ Couldn't connect to Sonarr: %s", e)
                        break  # server unreachable - nothing was added
                    logger.warning("⚠️ Sonarr add via API %s didn't respond (%s) - checking if it went through", api_version, type(e).__name__)
                    sonarr_id = await added_anyway()
                    if sonarr_id:
                        logger.info("✅ Series was added to Sonarr despite the timeout: %s (ID: %s)", title, sonarr_id)
                        track(sonarr_id)
                        return True, None, sonarr_id
                    reached_server = True
                    last_error = ("Sonarr took too long to respond. Please try again in a minute."
                                  if isinstance(e, TimeoutException)
                                  else f"Lost connection to Sonarr: {type(e).__name__}")
                    break  # a timeout/connection error won't be fixed by trying older API versions

                reached_server = True
                if resp.status_code in [200, 201]:
                    sonarr_id = resp.json().get("id")
                    logger.info("✅ Series added to Sonarr using API %s: %s (ID: %s, monitor: %s)", api_version, title, sonarr_id, monitor_option)
                    track(sonarr_id)
                    return True, None, sonarr_id
                if resp.status_code == 404:
                    continue  # this API version doesn't exist - try the next one
                last_error = _arr_error_message(resp)
                logger.error("❌ Sonarr API %s returned %d: %s", api_version, resp.status_code, resp.text)
                break

        if not reached_server:
            return False, OFFLINE_ERROR, None
        return False, last_error or "API not found - check the server URL in .env", None

    except Exception as e:
        logger.error("❌ Failed to add series to Sonarr: %s", e)
        return False, str(e), None

async def get_tvdb_id_from_tmdb(tmdb_id):
    """Get TVDB ID from TMDB external IDs endpoint"""
    if not TMDB_BEARER_TOKEN:
        return None
    
    try:
        headers = {"Authorization": f"Bearer {TMDB_BEARER_TOKEN}", "accept": "application/json"}
        async with AsyncClient() as client:
            url = f"https://api.themoviedb.org/3/tv/{tmdb_id}/external_ids"
            resp = await client.get(url, headers=headers)
            
            if resp.status_code == 200:
                external_ids = resp.json()
                tvdb_id = external_ids.get("tvdb_id")
                return tvdb_id
            else:
                logger.error("❌ TMDB external IDs fetch failed: %d", resp.status_code)
                return None
                
    except Exception as e:
        logger.error("❌ Error getting TVDB ID from TMDB: %s", e)
        return None


async def get_or_create_radarr_tag(username: str) -> int:
    """
    Get or create a tag in Radarr for tracking who requested the content.
    Tag format: plexbot-username

    Returns:
        Tag ID if successful, None otherwise
    """
    if not (RADARR_URL and RADARR_API_KEY):
        return None

    tag_label = f"plexbot-{username.lower()}"

    try:
        base_url = RADARR_URL.rstrip('/')
        headers = {"X-Api-Key": RADARR_API_KEY, "Content-Type": "application/json"}

        async with AsyncClient(timeout=10.0) as client:
            for api_version in ["v3", "v2", "v1"]:
                try:
                    # First, get existing tags
                    tags_url = f"{base_url}/api/{api_version}/tag"
                    resp = await client.get(tags_url, headers=headers)

                    if resp.status_code == 200:
                        tags = resp.json()
                        # Check if tag already exists
                        for tag in tags:
                            if tag.get("label", "").lower() == tag_label:
                                logger.debug("Found existing Radarr tag: %s (ID: %d)", tag_label, tag["id"])
                                return tag["id"]

                        # Tag doesn't exist, create it
                        create_resp = await client.post(
                            tags_url,
                            headers=headers,
                            json={"label": tag_label}
                        )

                        if create_resp.status_code in [200, 201]:
                            new_tag = create_resp.json()
                            logger.info("✅ Created Radarr tag: %s (ID: %d)", tag_label, new_tag["id"])
                            return new_tag["id"]
                        else:
                            logger.error("❌ Failed to create Radarr tag: %d", create_resp.status_code)
                            return None

                    elif resp.status_code == 404:
                        continue
                except Exception as e:
                    logger.debug("Radarr tag API %s failed: %s", api_version, e)
                    continue

            return None

    except Exception as e:
        logger.error("❌ Error getting/creating Radarr tag: %s", e)
        return None


async def get_or_create_sonarr_tag(username: str) -> int:
    """
    Get or create a tag in Sonarr for tracking who requested the content.
    Tag format: plexbot-username

    Returns:
        Tag ID if successful, None otherwise
    """
    if not (SONARR_URL and SONARR_API_KEY):
        return None

    tag_label = f"plexbot-{username.lower()}"

    try:
        base_url = SONARR_URL.rstrip('/')
        headers = {"X-Api-Key": SONARR_API_KEY, "Content-Type": "application/json"}

        async with AsyncClient(timeout=10.0) as client:
            for api_version in ["v3", "v2", "v1"]:
                try:
                    # First, get existing tags
                    tags_url = f"{base_url}/api/{api_version}/tag"
                    resp = await client.get(tags_url, headers=headers)

                    if resp.status_code == 200:
                        tags = resp.json()
                        # Check if tag already exists
                        for tag in tags:
                            if tag.get("label", "").lower() == tag_label:
                                logger.debug("Found existing Sonarr tag: %s (ID: %d)", tag_label, tag["id"])
                                return tag["id"]

                        # Tag doesn't exist, create it
                        create_resp = await client.post(
                            tags_url,
                            headers=headers,
                            json={"label": tag_label}
                        )

                        if create_resp.status_code in [200, 201]:
                            new_tag = create_resp.json()
                            logger.info("✅ Created Sonarr tag: %s (ID: %d)", tag_label, new_tag["id"])
                            return new_tag["id"]
                        else:
                            logger.error("❌ Failed to create Sonarr tag: %d", create_resp.status_code)
                            return None

                    elif resp.status_code == 404:
                        continue
                except Exception as e:
                    logger.debug("Sonarr tag API %s failed: %s", api_version, e)
                    continue

            return None

    except Exception as e:
        logger.error("❌ Error getting/creating Sonarr tag: %s", e)
        return None