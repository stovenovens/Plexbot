"""
Disk space monitoring
Reads free space from Radarr/Sonarr and alerts admins when a drive runs low
"""

import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from httpx import AsyncClient
from telegram import Bot
from telegram.constants import ParseMode

from config import (
    RADARR_URL, RADARR_API_KEY, SONARR_URL, SONARR_API_KEY,
    OFF_USER_IDS, DISK_ALERT_GB, MELBOURNE_TZ
)
from utils.helpers import escape_md, send_to_bot_topic

logger = logging.getLogger(__name__)

GB = 1024 ** 3

# Last reading (shown by /disk while the server is off) and which alerts were already sent
DISK_STATE_FILE = Path(__file__).parent.parent / "data" / "disk_space.json"

# Ignore tiny system mounts (/boot, snap images, tmpfs) unless media is stored there
MIN_DRIVE_BYTES = 10 * GB

# Alert levels
OK, LOW, CRITICAL = 0, 1, 2


def _load_state() -> Dict:
    try:
        if DISK_STATE_FILE.exists():
            state = json.loads(DISK_STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(state, dict):
                return state
    except Exception as e:
        logger.error("❌ Failed to load disk space state: %s", e)
    return {}


def _save_state(state: Dict):
    try:
        DISK_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp_file = DISK_STATE_FILE.with_suffix(".json.tmp")
        tmp_file.write_text(json.dumps(state, indent=2), encoding="utf-8")
        os.replace(tmp_file, DISK_STATE_FILE)
    except Exception as e:
        logger.error("❌ Failed to save disk space state: %s", e)


def format_size(num_bytes: float) -> str:
    """Format bytes as GB or TB"""
    gb = num_bytes / GB
    return f"{gb / 1024:.2f} TB" if gb >= 1024 else f"{gb:.1f} GB"


def _contains(drive_path: str, folder: str) -> bool:
    """True if folder is on the drive mounted at drive_path (Linux or Windows paths)"""
    drive = drive_path.replace("\\", "/").rstrip("/").lower()
    target = folder.replace("\\", "/").rstrip("/").lower()
    return target == drive or target.startswith(drive + "/")


async def _fetch_service(client: AsyncClient, url: str, api_key: str) -> List[Dict]:
    """Get one service's drives, marking those that hold its root (media) folders"""
    base_url = url.rstrip("/")
    headers = {"X-Api-Key": api_key}

    resp = await client.get(f"{base_url}/api/v3/diskspace", headers=headers)
    resp.raise_for_status()
    drives = [
        {"paths": [d["path"]], "free": d.get("freeSpace") or 0, "total": d["totalSpace"], "media": False}
        for d in resp.json() if d.get("path") and d.get("totalSpace")
    ]

    resp = await client.get(f"{base_url}/api/v3/rootfolder", headers=headers)
    resp.raise_for_status()
    for folder in resp.json():
        # The longest matching mount is the drive the folder really lives on
        matches = [d for d in drives if _contains(d["paths"][0], folder.get("path") or "")]
        if matches:
            max(matches, key=lambda d: len(d["paths"][0]))["media"] = True

    return drives


def _merge_drives(drives: List[Dict]) -> List[Dict]:
    """
    Combine entries that are the same physical drive.

    Radarr and Sonarr (and Docker mounts) report one drive under several paths.
    Same total size and near-identical free space means it's the same drive;
    the 1 GB allowance covers downloads writing between the two readings.
    """
    merged: List[Dict] = []
    for drive in drives:
        same = next((m for m in merged if m["total"] == drive["total"]
                     and abs(m["free"] - drive["free"]) < GB), None)
        if same:
            same["paths"] += [p for p in drive["paths"] if p not in same["paths"]]
            same["free"] = min(same["free"], drive["free"])
            same["media"] = same["media"] or drive["media"]
        else:
            merged.append(dict(drive))
    merged = [d for d in merged if d["media"] or d["total"] >= MIN_DRIVE_BYTES]
    return sorted(merged, key=lambda d: (not d["media"], d["paths"][0]))


async def fetch_disk_space() -> Tuple[List[Dict], List[str]]:
    """
    Read current disk space.

    Returns (drives, failed) where failed names any configured service that
    couldn't be read. No drives means there is no live reading.
    """
    drives: List[Dict] = []
    failed: List[str] = []
    async with AsyncClient(timeout=15.0) as client:
        for name, url, key in (("Radarr", RADARR_URL, RADARR_API_KEY), ("Sonarr", SONARR_URL, SONARR_API_KEY)):
            if not (url and key):
                continue
            try:
                drives += await _fetch_service(client, url, key)
            except Exception as e:
                logger.warning("⚠️ Couldn't read disk space from %s: %s", name, e or type(e).__name__)
                failed.append(name)

    drives = _merge_drives(drives)
    # Keep the last complete reading so /disk still works while the server is off
    if drives and not failed:
        state = _load_state()
        state["last_reading"] = {"time": datetime.now(MELBOURNE_TZ).isoformat(), "drives": drives}
        _save_state(state)
    return drives, failed


def get_last_reading() -> Optional[Dict]:
    """Last complete reading: {"time": iso string, "drives": [...]} or None"""
    return _load_state().get("last_reading")


def low_space_limit(total: int) -> float:
    """
    Free bytes below which a drive counts as low: DISK_ALERT_GB, but never more
    than 10% of the drive, so a small system drive isn't permanently "low".
    """
    return min(DISK_ALERT_GB * GB, total * 0.10)


def get_level(drive: Dict) -> int:
    """Classify a drive as OK, LOW or CRITICAL (under a quarter of the low limit)"""
    limit = low_space_limit(drive["total"])
    if drive["free"] < limit / 4:
        return CRITICAL
    return LOW if drive["free"] < limit else OK


def format_drive(drive: Dict) -> str:
    """Format one drive for MarkdownV2"""
    used_ratio = min(max(1 - drive["free"] / drive["total"], 0), 1)
    filled = round(used_ratio * 10)
    icon = {OK: "🟢", LOW: "🟠", CRITICAL: "🔴"}[get_level(drive)]
    return (
        f"{icon} *{escape_md(', '.join(drive['paths']))}*\n"
        f"{'█' * filled}{'░' * (10 - filled)} {used_ratio * 100:.0f}% used\n"
        f"{escape_md(format_size(drive['free']))} free of {escape_md(format_size(drive['total']))}"
    )


async def _send_admin_alert(bot: Bot, message: str) -> bool:
    """
    DM every admin. Telegram blocks DMs to anyone who hasn't started a private
    chat with the bot, so admins who can't be reached are tagged in the group.
    """
    unreachable = []
    for user_id in OFF_USER_IDS:
        try:
            await bot.send_message(chat_id=user_id, text=message, parse_mode=ParseMode.MARKDOWN_V2)
        except Exception as e:
            logger.warning("⚠️ Couldn't DM admin %s about disk space: %s", user_id, e)
            unreachable.append(user_id)

    if OFF_USER_IDS and not unreachable:
        return True
    mentions = " ".join(f"[admin](tg://user?id={uid})" for uid in unreachable)
    sent_to_group = await send_to_bot_topic(
        bot, f"{mentions} {message}".strip(), parse_mode=ParseMode.MARKDOWN_V2, silent=False
    )
    return sent_to_group or len(unreachable) < len(OFF_USER_IDS)


async def check_disk_space(bot: Bot):
    """
    Scheduled check. Alerts once when a drive gets low and once more when it
    becomes critical, then re-arms after the drive recovers.
    """
    if DISK_ALERT_GB <= 0:
        return

    drives, _ = await fetch_disk_space()
    if not drives:
        return  # Server is probably off - nothing to check

    state = _load_state()
    # Keyed by path; a drive keeps its level under every path it's known by
    alerted = state.get("alerted", {})
    to_alert = []
    for drive in drives:
        level = get_level(drive)
        previous = max((alerted.get(p, OK) for p in drive["paths"]), default=OK)
        if level > previous:
            to_alert.append((drive, level))
        elif previous and drive["free"] >= low_space_limit(drive["total"]) * 1.1:
            # 10% margin stops repeat alerts while hovering around the limit
            for path in drive["paths"]:
                alerted.pop(path, None)
            logger.info("✅ Disk space recovered on %s", ", ".join(drive["paths"]))

    if to_alert:
        critical = any(level == CRITICAL for _, level in to_alert)
        title = "🚨 *Disk space critical*" if critical else "⚠️ *Disk space getting low*"
        body = "\n\n".join(format_drive(drive) for drive, _ in to_alert)
        message = f"{title}\n\n{body}\n\nDownloads will start failing if a drive fills up\\."
        if await _send_admin_alert(bot, message):
            for drive, level in to_alert:
                for path in drive["paths"]:
                    alerted[path] = level
            logger.info("📬 Sent low disk space alert for %d drive(s)", len(to_alert))
        else:
            logger.error("❌ Low disk space alert couldn't be delivered, will retry next check")

    state["alerted"] = alerted
    _save_state(state)
