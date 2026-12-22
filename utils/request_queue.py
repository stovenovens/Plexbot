"""
Saved requests
Holds requests made while the server is off and adds them once it's back on
"""

import json
import logging
import os
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from httpx import AsyncClient
from telegram import Bot
from telegram.constants import ParseMode

from config import RADARR_URL, RADARR_API_KEY, SONARR_URL, SONARR_API_KEY, MELBOURNE_TZ
from utils.arr_api import OFFLINE_ERROR
from utils.helpers import escape_md, send_to_bot_topic
from utils.request_tracker import request_tracker, user_mention_md

logger = logging.getLogger(__name__)

QUEUE_FILE = Path(__file__).parent.parent / "data" / "saved_requests.json"

# Give up on a request that Radarr/Sonarr keeps rejecting
MAX_ATTEMPTS = 3

SEASON_LABELS = {"all": "all seasons", "latestSeason": "latest season", "firstSeason": "season 1"}


def item_title(item: Dict) -> str:
    """Title of a TMDB movie or show"""
    return item.get("title") or item.get("name") or "Unknown"


def item_year(item: Dict) -> Optional[int]:
    """Release year of a TMDB movie or show"""
    try:
        return int((item.get("release_date") or item.get("first_air_date") or "")[:4])
    except ValueError:
        return None


class RequestQueue:
    """Saved requests, kept on disk so they survive a bot restart"""

    def __init__(self):
        self.entries: List[Dict] = self._load()

    def _load(self) -> List[Dict]:
        if not QUEUE_FILE.exists():
            return []
        try:
            return json.loads(QUEUE_FILE.read_text(encoding="utf-8"))["requests"]
        except Exception as e:
            logger.error("❌ Failed to load saved requests: %s", e)
            # Keep the unreadable file so the next save doesn't destroy it
            try:
                QUEUE_FILE.rename(QUEUE_FILE.with_name(f"saved_requests.corrupt-{int(datetime.now().timestamp())}.json"))
            except OSError:
                pass
            return []

    def _save(self):
        """Write to disk. Raises on failure, so nobody is told a request was saved when it wasn't."""
        QUEUE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp_file = QUEUE_FILE.with_suffix(".json.tmp")
        tmp_file.write_text(json.dumps({"requests": self.entries}, indent=2), encoding="utf-8")
        os.replace(tmp_file, QUEUE_FILE)

    def find(self, media_type: str, tmdb_id: int) -> Optional[Dict]:
        return next((e for e in self.entries
                     if e["media_type"] == media_type and e["item"]["id"] == tmdb_id), None)

    def for_user(self, user_id: int) -> List[Dict]:
        return [e for e in self.entries if any(u["user_id"] == user_id for u in e["users"])]

    def add(self, media_type: str, item: Dict, user_id: int, username: str,
            monitor_option: str = None) -> Tuple[Dict, bool]:
        """
        Save a request, or join one already saved for the same title (keeping its
        season choice). Returns (entry, created).
        """
        user = {"user_id": user_id, "username": username}
        entry = self.find(media_type, item["id"])
        if entry:
            if not any(u["user_id"] == user_id for u in entry["users"]):
                entry["users"].append(user)
                self._save()
            return entry, False

        fields = ("id", "title", "name", "release_date", "first_air_date")
        entry = {
            "media_type": media_type,
            "item": {k: item[k] for k in fields if k in item},
            "monitor_option": monitor_option,
            "users": [user],
            "saved_at": datetime.now(MELBOURNE_TZ).isoformat(),
            "attempts": 0,
        }
        self.entries.append(entry)
        try:
            self._save()
        except Exception:
            self.entries.remove(entry)
            raise
        logger.info("🕓 Saved request for later: %s by %s", item_title(item), username)
        return entry, True

    def remove_user(self, entry: Dict, user_id: int):
        """Withdraw one person's interest, dropping the request if nobody is left"""
        entry["users"] = [u for u in entry["users"] if u["user_id"] != user_id]
        if not entry["users"]:
            self.remove(entry)
        else:
            self._save()

    def remove(self, entry: Dict):
        if entry in self.entries:
            self.entries.remove(entry)
            self._save()


request_queue = RequestQueue()


async def _choose_defaults(media_type: str) -> Tuple[Optional[Dict], Optional[Dict], Optional[str]]:
    """
    Pick the folder and quality for a saved request: the combination used by most
    of the existing library. Returns (root_folder, quality_profile, error).
    """
    from commands.request_commands import request_manager

    if media_type == "movie":
        folders, error1 = await request_manager.get_radarr_root_folders()
        profiles, error2 = await request_manager.get_radarr_quality_profiles()
        url, key, resource = RADARR_URL, RADARR_API_KEY, "movie"
    else:
        folders, error1 = await request_manager.get_sonarr_root_folders()
        profiles, error2 = await request_manager.get_sonarr_quality_profiles()
        url, key, resource = SONARR_URL, SONARR_API_KEY, "series"

    if error1 or error2:
        return None, None, error1 or error2
    if not folders or not profiles:
        return None, None, "No root folder or quality profile is set up"
    if len(folders) == 1 and len(profiles) == 1:
        return folders[0], profiles[0], None

    folders_by_path = {f["path"].rstrip("/\\"): f for f in folders}
    profiles_by_id = {p["id"]: p for p in profiles}
    try:
        async with AsyncClient(timeout=30.0) as client:
            resp = await client.get(f"{url.rstrip('/')}/api/v3/{resource}", headers={"X-Api-Key": key})
            resp.raise_for_status()
        used = Counter(
            ((i.get("rootFolderPath") or "").rstrip("/\\"), i.get("qualityProfileId")) for i in resp.json()
        )
        for (path, profile_id), _ in used.most_common():
            if path in folders_by_path and profile_id in profiles_by_id:
                return folders_by_path[path], profiles_by_id[profile_id], None
    except Exception as e:
        logger.warning("⚠️ Couldn't read the library to choose defaults: %s", e or type(e).__name__)
    return folders[0], profiles[0], None


async def _process_entry(entry: Dict) -> Optional[str]:
    """
    Try to add one saved request.
    Returns the MarkdownV2 outcome to announce, or None to try again later.
    """
    from commands.request_commands import request_manager, radarr_status
    from commands.request_callbacks import (
        RADARR_STATUS_TEXT, add_movie_to_radarr, add_tv_to_sonarr, monitor_movie_in_radarr
    )

    item, is_movie = entry["item"], entry["media_type"] == "movie"
    title = item_title(item)
    bold_title = f"*{escape_md(title)}*"

    tvdb_id = None
    if is_movie:
        exists, radarr_movie = await request_manager.check_movie_exists_in_radarr(item["id"])
        status = radarr_status(radarr_movie) if exists else None
        in_library_text = f"{bold_title} {RADARR_STATUS_TEXT.get(status, '')}"
    else:
        tvdb_id = await request_manager.get_tvdb_id_from_tmdb(item["id"])
        exists = False
        if tvdb_id:
            exists, _ = await request_manager.check_series_exists_in_sonarr(tvdb_id)
        in_library_text = f"{bold_title} is already in Sonarr\\. Use `/moreeps` if you want more seasons\\."

    on_plex, _ = await request_manager.check_exists_in_plex(
        title, item_year(item), "movie" if is_movie else "show", tmdb_id=item["id"], tvdb_id=tvdb_id)
    if on_plex is None:
        return None
    # Same priority as a live search: for shows, being in Sonarr comes first
    if on_plex and (is_movie or not exists):
        return f"🍿 {bold_title} is already on Plex, so you can watch it now\\!"
    if is_movie and status == "unmonitored":
        first = entry["users"][0]
        success, error = await monitor_movie_in_radarr(
            item, radarr_movie["id"], first["user_id"], first["username"])
        if success:
            tracked = request_tracker.find_existing_request("movie", item["id"])
            for user in entry["users"][1:]:
                if tracked:
                    request_tracker.add_subscriber(tracked["id"], user["user_id"], user["username"])
            if not request_tracker.is_release_date_future(item.get("release_date")):
                await request_tracker.check_radarr_indexer_results(radarr_movie["id"])  # Starts a search
            return (f"✅ Your saved request {bold_title} is now monitored in Radarr\\!\n\n"
                    f"📬 You'll be notified when it's available\\.")
        return _failed_attempt(entry, title, bold_title, error, OFFLINE_ERROR)
    if exists:
        tracked = request_tracker.find_existing_request(entry["media_type"], item["id"])
        if tracked:
            for user in entry["users"]:
                request_tracker.add_subscriber(tracked["id"], user["user_id"], user["username"])
        return f"ℹ️ {in_library_text}"

    root_folder, profile, error = await _choose_defaults(entry["media_type"])
    if not error:
        first = entry["users"][0]
        if is_movie:
            success, error, _ = await add_movie_to_radarr(
                item, root_folder, profile, first["user_id"], first["username"])
        else:
            success, error, _ = await add_tv_to_sonarr(
                item, root_folder, profile, first["user_id"], first["username"],
                entry["monitor_option"] or "latestSeason")
        if success:
            tracked = request_tracker.find_existing_request(entry["media_type"], item["id"])
            for user in entry["users"][1:]:
                if tracked:
                    request_tracker.add_subscriber(tracked["id"], user["user_id"], user["username"])
            details = escape_md(f"{root_folder.get('path')}, {profile.get('name', 'default quality')}")
            return (f"✅ Your saved request {bold_title} has been added\\!\n_{details}_\n\n"
                    f"📬 You'll be notified when it's available\\.")

    return _failed_attempt(entry, title, bold_title, error, OFFLINE_ERROR)


def _failed_attempt(entry: Dict, title: str, bold_title: str, error: str, offline_error: str) -> Optional[str]:
    """Count a failed add. Returns the message to announce, or None to try again later"""
    if error == offline_error:
        return None
    entry["attempts"] += 1
    logger.warning("⚠️ Saved request '%s' failed (attempt %d): %s", title, entry["attempts"], error)
    if entry["attempts"] < MAX_ATTEMPTS:
        return None
    return f"❌ Your saved request {bold_title} couldn't be added: {escape_md(error)}"


async def process_saved_requests(bot: Bot):
    """Scheduled job: add saved requests once the server is up"""
    if not request_queue.entries:
        return

    from commands.request_commands import request_manager
    from utils.idle_shutdown import note_activity

    ready = {}
    for entry in list(request_queue.entries):
        media_type = entry["media_type"]
        if media_type not in ready:
            ready[media_type] = await request_manager.server_ready(media_type)
        if not ready[media_type] or entry not in request_queue.entries:
            continue
        try:
            outcome = await _process_entry(entry)
            if outcome is None:
                continue
            note_activity()  # Give the download time to start before smart shutdown acts
            users = list(entry["users"])
            request_queue.remove(entry)
            mentions = " ".join(user_mention_md(u["user_id"], u["username"]) for u in users)
            await send_to_bot_topic(bot, f"{mentions}\n{outcome}", parse_mode=ParseMode.MARKDOWN_V2)
        except Exception as e:
            logger.error("❌ Error processing saved request '%s': %s", item_title(entry["item"]), e)
