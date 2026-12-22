"""
Shared helpers for talking to Radarr and Sonarr
Error messages and requester tag names
"""

import re
import unicodedata

OFFLINE_ERROR = "Couldn't reach the server. It may be offline - use /on to wake it, then try again."


def arr_error_message(resp) -> str:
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


def requester_tag_label(username, user_id=None):
    """
    Tag label showing who made a request, e.g. plexbot-john-smith.

    Radarr/Sonarr only accept a-z, 0-9 and dashes. Falls back to the Telegram
    user ID when the name has none of those (e.g. only emoji).
    """
    # Split accented letters into letter + accent, so "zoë" becomes "zoe"
    name = unicodedata.normalize("NFKD", (username or "").lower())
    name = "".join(c for c in name if not unicodedata.combining(c))
    name = re.sub(r"[\s_-]+", "-", name)
    name = re.sub(r"[^a-z0-9-]", "", name)
    name = re.sub(r"-+", "-", name).strip("-")
    name = name or (str(user_id) if user_id else "")
    return f"plexbot-{name}" if name else None
