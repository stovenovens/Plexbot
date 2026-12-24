"""
Request system commands
Handles movie and TV series requests via TMDB search with Sonarr/Radarr integration
Similar to Searcharr but simplified for group chat use without authentication
"""

import asyncio
import math
import re
import logging
from datetime import datetime
from telegram.ext import CallbackContext
from telegram.constants import ParseMode
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from httpx import AsyncClient, TimeoutException
from rapidfuzz import fuzz
from rapidfuzz.distance import Levenshtein as _Lev
from spellchecker import SpellChecker

_spell = SpellChecker()

from config import (
    TMDB_BEARER_TOKEN, SONARR_URL, SONARR_API_KEY, RADARR_URL, RADARR_API_KEY,
    MELBOURNE_TZ, GROUP_CHAT_ID, BOT_TOPIC_ID, SILENT_NOTIFICATIONS,
    TAUTILLI_URL, TAUTILLI_API_KEY, PLEX_SERVER_IP
)
from utils.helpers import send_command_response, escape_md

logger = logging.getLogger(__name__)

# Network keyword → typical origin countries for result re-ranking.
# Sorted longest-first so "bbc one" is matched before "bbc".
NETWORK_QUALIFIERS = {
    "bbc one":       ["GB"],
    "bbc two":       ["GB"],
    "bbc three":     ["GB"],
    "bbc four":      ["GB"],
    "bbc america":   ["GB", "US"],
    "bbc":           ["GB"],
    "itv1":          ["GB"],
    "itv2":          ["GB"],
    "itv":           ["GB"],
    "channel 4":     ["GB"],
    "channel4":      ["GB"],
    "channel 5":     ["GB"],
    "channel5":      ["GB"],
    "sky atlantic":  ["GB"],
    "sky":           ["GB"],
    "prime video":   [],
    "apple tv+":     [],
    "apple tv":      [],
    "disney+":       [],
    "disney":        [],
    "paramount+":    ["US"],
    "paramount":     ["US"],
    "hbo max":       ["US"],
    "hbo":           ["US"],
    "netflix":       [],
    "amazon":        [],
    "hulu":          ["US"],
    "peacock":       ["US"],
    "showtime":      ["US"],
    "fx":            ["US"],
    "amc":           ["US"],
    "abc":           ["US"],
    "nbc":           ["US"],
    "cbs":           ["US"],
    "fox":           ["US"],
    "pbs":           ["US"],
    "max":           ["US"],
    "abc australia": ["AU"],
    "network ten":   ["AU"],
    "stan":          ["AU"],
}

# Country/origin keyword → ISO 3166-1 alpha-2 code
COUNTRY_QUALIFIERS = {
    "british":    "GB",
    "uk":         "GB",
    "australian": "AU",
    "aussie":     "AU",
    "canadian":   "CA",
    "irish":      "IE",
    "korean":     "KR",
    "k-drama":    "KR",
    "kdrama":     "KR",
    "japanese":   "JP",
    "anime":      "JP",
    "french":     "FR",
    "german":     "DE",
    "spanish":    "ES",
    "swedish":    "SE",
    "norwegian":  "NO",
    "danish":     "DK",
    "dutch":      "NL",
    "italian":    "IT",
}

# Articles to try stripping in fallback searches
_ARTICLES = re.compile(r"^(the|a|an)\s+", re.IGNORECASE)


def spell_correct_query(query: str) -> str | None:
    """
    Attempt to spell-correct a query word by word.
    Only accepts corrections within Levenshtein edit distance 1 (single-char fix).
    This catches missing/extra letters ("stanger"→"stranger", "interstellr"→"interstellar")
    while rejecting severely garbled words that would produce wrong results.
    Returns the corrected string if anything changed, else None.
    """
    words = query.split()
    corrected = []
    changed = False
    for word in words:
        if len(word) <= 3 or word.isdigit():
            corrected.append(word)
            continue
        suggestion = _spell.correction(word.lower())
        if suggestion and suggestion != word.lower():
            # Only accept if it's a single-character fix
            if _Lev.distance(word.lower(), suggestion) == 1:
                corrected.append(suggestion)
                changed = True
            else:
                corrected.append(word)
        else:
            corrected.append(word)
    return " ".join(corrected) if changed else None


# Longer queries skip join_adjacent_words, since every variant is another TMDB request
_MAX_JOIN_WORDS = 8


def join_adjacent_words(query: str) -> list[str]:
    """
    Variants of the query with one pair of neighbouring words joined, for titles
    typed with an extra space ("edward scissor hands" → "edward scissorhands").
    """
    words = query.split()
    if len(words) > _MAX_JOIN_WORDS:
        return []
    return [
        " ".join(words[:i] + [words[i] + words[i + 1]] + words[i + 2:])
        for i in range(len(words) - 1)
    ]


def parse_query_qualifiers(query: str) -> dict:
    """
    Strip network/country/year hints from a search query.

    Returns:
        title_query         – the query with only the year removed
        clean_query         – title_query with network/country hints removed too
        preferred_countries – ISO codes inferred from network/country hints
        year                – 4-digit year if found, else None
    """
    clean = query.lower().strip()
    preferred_countries: set[str] = set()
    year = None

    # Extract year first so it doesn't interfere with other patterns
    m = re.search(r"\b(19|20)\d{2}\b", clean)
    if m:
        year = int(m.group())
        clean = (clean[:m.start()] + clean[m.end():]).strip()
    title_query = " ".join(clean.split()) or query

    # Network qualifiers – longest match first
    for keyword in sorted(NETWORK_QUALIFIERS, key=len, reverse=True):
        if re.search(r"\b" + re.escape(keyword) + r"\b", clean):
            preferred_countries.update(NETWORK_QUALIFIERS[keyword])
            clean = re.sub(r"\b" + re.escape(keyword) + r"\b", "", clean).strip()
            break  # one network qualifier per query

    # Country qualifiers – longest match first
    for keyword, code in sorted(COUNTRY_QUALIFIERS.items(), key=lambda x: len(x[0]), reverse=True):
        if re.search(r"\b" + re.escape(keyword) + r"\b", clean):
            preferred_countries.add(code)
            clean = re.sub(r"\b" + re.escape(keyword) + r"\b", "", clean).strip()
            break

    clean = " ".join(clean.split())
    if clean in ("", "the", "a", "an"):
        # Nothing searchable left, so the "hint" was the title itself ("The Fox")
        clean = title_query
        preferred_countries.clear()
    return {
        "title_query": title_query,
        "clean_query": clean,
        "preferred_countries": list(preferred_countries),
        "year": year,
    }


def has_title_match(results: list, query: str) -> bool:
    """True if any result's title contains every word of the query"""
    def words(text):
        return set(re.findall(r"\w+", (text or "").lower().replace("'", "").replace("’", "")))

    wanted = words(query)
    return bool(wanted) and any(
        wanted <= words(r.get(key))
        for r in results
        for key in ("title", "name", "original_title", "original_name")
    )


def normalise_title(text: str | None) -> str:
    """Lower-case title without punctuation or a leading article: "The Lion King" → "lion king" """
    text = re.sub(r"['’]", "", (text or "").lower())
    text = " ".join(re.sub(r"[^\w]+", " ", text).split())
    return _ARTICLES.sub("", text)


def rank_results(results: list, original_query: str, preferred_countries: list, year: int | None,
                 raw_query: str = "") -> list:
    """
    Score and re-rank TMDB results using:
      - rapidfuzz title similarity (handles typos & word-order differences)
      - origin_country match bonus
      - release year proximity bonus
      - popularity, so the well-known one of several similar titles comes first
      - raw_query as typed, so a title that contains a year ("Blade Runner 2049") wins

    TMDB's own ranking is preserved for equal scores (stable sort).
    """
    wanted = normalise_title(original_query)
    raw_lower = raw_query.lower().strip()

    def score(show):
        title = (show.get("name") or show.get("title") or "").lower()
        original_title = (show.get("original_name") or show.get("original_title") or "").lower()

        if year is not None and raw_lower in (title, original_title):
            return 1000  # The "year" was part of the title

        # Best of regular title vs original title
        titles = (normalise_title(title), normalise_title(original_title))
        similarity = max(fuzz.token_sort_ratio(wanted, t) for t in titles)

        # Larger than the popularity bonus, so "Toy Story 2" never loses to a more popular "Toy Story 3"
        exact_bonus = 10 if wanted in titles else 0
        popularity_bonus = min(8, 2 * math.log2(1 + (show.get("popularity") or 0)))

        country_bonus = 0
        if preferred_countries:
            origin = show.get("origin_country", [])
            if any(c in origin for c in preferred_countries):
                country_bonus = 20

        year_bonus = 0
        if year is not None:
            air_date = show.get("first_air_date") or show.get("release_date") or ""
            if len(air_date) >= 4:
                try:
                    diff = abs(int(air_date[:4]) - year)
                    if diff == 0:
                        year_bonus = 10
                    elif diff <= 2:
                        year_bonus = 4
                except ValueError:
                    pass

        return similarity + exact_bonus + popularity_bonus + country_bonus + year_bonus

    return sorted(results, key=score, reverse=True)


# "tmdb://603" from current Plex agents, "com.plexapp.agents.themoviedb://603?lang=en" from old ones
_PLEX_ID = re.compile(r"(tmdb|themoviedb|tvdb|thetvdb)://(\d+)")


def plex_external_ids(item: dict) -> dict[str, set[int]]:
    """TMDB and TVDB IDs of a Plex item as returned by Tautulli, e.g. {"tmdb": {603}, "tvdb": set()}"""
    ids = {"tmdb": set(), "tvdb": set()}
    for guid in [item.get("guid"), *(item.get("guids") or [])]:
        m = _PLEX_ID.search(str(guid or ""))
        if m:
            ids["tvdb" if "tvdb" in m.group(1) else "tmdb"].add(int(m.group(2)))
    return ids


def find_plex_match(items: list, title: str, year: int | None, media_type: str,
                    tmdb_id: int | None = None, tvdb_id: int | None = None) -> dict | None:
    """
    Find the movie or show among Plex search results, or None.

    Matches on TMDB/TVDB ID. Title and year are only used for items that have no
    ID to compare, so a similarly named title with a different ID never matches.
    """
    wanted = {"tmdb": tmdb_id, "tvdb": tvdb_id}
    without_ids = []

    # Only match at the correct level - never let an episode/season result satisfy
    # a show-level check, otherwise short titles like "Reunion" match episode
    # titles like "Season 3 Reunion Special"
    for item in items:
        if (item.get("media_type") or "").lower() != media_type:
            continue
        ids = plex_external_ids(item)
        comparable = [source for source, value in wanted.items() if value and ids[source]]
        logger.info("🔍 Plex check: Comparing - '%s' (%s, tmdb=%s, tvdb=%s) vs Plex '%s' (%s, tmdb=%s, tvdb=%s)",
                    title, year, tmdb_id, tvdb_id, item.get("title"), item.get("year"),
                    sorted(ids["tmdb"]), sorted(ids["tvdb"]))
        if any(int(wanted[source]) in ids[source] for source in comparable):
            logger.info("✅ Found '%s' (%s) in Plex library by ID", item.get("title"), item.get("year"))
            return item
        if not comparable:
            without_ids.append(item)

    # Fuzzy similarity rather than substring containment, which is too loose.
    # Strip leading articles before comparing so "The Reunion" == "Reunion".
    search_title = title.lower().strip()
    norm_search = _ARTICLES.sub("", search_title).strip()
    for item in without_ids:
        item_title = (item.get("title") or "").lower().strip()
        if fuzz.token_sort_ratio(norm_search, _ARTICLES.sub("", item_title).strip()) < 85:
            continue
        if year and item.get("year"):
            try:
                # Allow 1 year difference
                matched = abs(int(item["year"]) - int(year)) <= 1
            except (ValueError, TypeError):
                matched = False
        else:
            # With only one year known, the title has to be exact
            matched = not year or item_title == search_title
        if matched:
            logger.info("✅ Found '%s' (%s) in Plex library by title", item.get("title"), item.get("year"))
            return item
    return None


def radarr_status(radarr_movie: dict) -> str:
    """Where a movie already in Radarr is up to: "downloaded", "waiting" or "unmonitored" """
    if radarr_movie.get("hasFile") or radarr_movie.get("downloaded"):
        return "downloaded"
    return "waiting" if radarr_movie.get("monitored") else "unmonitored"


def build_search_note(raw_query: str, used_query: str, preferred_countries: list) -> str | None:
    """
    Build a small italic footnote showing what the bot actually searched.
    Returns None when the search was used as-is with no filters applied.
    """
    COUNTRY_LABELS = {
        "GB": "UK", "US": "US", "AU": "AU", "KR": "Korean",
        "JP": "Japanese", "FR": "French", "DE": "German",
        "ES": "Spanish", "SE": "Swedish", "NO": "Norwegian",
        "DK": "Danish", "NL": "Dutch", "IT": "Italian",
        "CA": "Canadian", "IE": "Irish",
    }
    parts = []

    if used_query.lower().strip() != raw_query.lower().strip():
        parts.append(f'Searched: "{escape_md(used_query)}"')

    if preferred_countries:
        country_str = "/".join(COUNTRY_LABELS.get(c, c) for c in preferred_countries)
        parts.append(f"{escape_md(country_str)} results prioritised")

    if not parts:
        return None
    return "_🔎 " + " \\· ".join(parts) + "_"


def escape_search_message(query: str) -> str:
    """Create a properly escaped search message"""
    return f"🔍 Searching for: *{escape_md(query)}*"


def describe_tmdb_error(error: Exception) -> str:
    """Never empty, unlike str() of a timeout, so callers can check for an error by truthiness"""
    if isinstance(error, TimeoutException):
        return "TMDB took too long to respond. Please try again."
    return str(error) or type(error).__name__


class RequestManager:
    """Manages request sessions and TMDB/Sonarr/Radarr interactions"""
    
    def __init__(self):
        self.active_searches = {}  # Store search results by message_id

    async def purge_stale_searches(self, bot=None, ttl_minutes: int = 30) -> int:
        """
        Remove search sessions older than ttl_minutes and any orphaned add_* entries
        whose parent session no longer exists. Returns the number of entries removed.

        Two types of entries live in active_searches:
          - Main sessions:  "tv_{uid}_{ts}" / "movie_{uid}_{ts}"  — have a created_at field
          - Add sessions:   "add_tv_{search_id}" / "add_movie_{search_id}"  — derived from a main session
        """
        from datetime import timedelta
        cutoff = datetime.now() - timedelta(minutes=ttl_minutes)
        removed = 0

        # 1. Expire main sessions that are older than the TTL
        expired = [
            key for key, data in list(self.active_searches.items())
            if isinstance(data, dict)
            and not key.startswith(("add_tv_", "add_movie_"))
            and data.get("created_at", datetime.min) < cutoff
        ]
        for key in expired:
            data = self.active_searches[key]
            # Remove inline keyboard from the Telegram message so buttons stop working
            if bot:
                chat_id = data.get("chat_id")
                message_id = data.get("message_id")
                if chat_id and message_id:
                    try:
                        await bot.edit_message_reply_markup(
                            chat_id=chat_id,
                            message_id=message_id,
                            reply_markup=None
                        )
                    except Exception:
                        pass  # Message may already be deleted or edited
            del self.active_searches[key]
            removed += 1

        # 2. Remove orphaned add_* entries whose parent search_id is gone
        orphaned = [
            key for key in list(self.active_searches.keys())
            if key.startswith(("add_tv_", "add_movie_"))
            and key.removeprefix("add_tv_").removeprefix("add_movie_") not in self.active_searches
        ]
        for key in orphaned:
            del self.active_searches[key]
            removed += 1

        if removed:
            logger.info("🧹 Purged %d stale search session(s) (%d expired, %d orphaned)",
                        removed, len(expired), len(orphaned))
        return removed

    async def search_tmdb_movie(self, query: str, page: int = 1, year: int | None = None):
        """Search for movies using TMDB API"""
        if not TMDB_BEARER_TOKEN:
            return None, "TMDB API not configured"
        
        try:
            headers = {"Authorization": f"Bearer {TMDB_BEARER_TOKEN}", "accept": "application/json"}
            async with AsyncClient() as client:
                params = {"query": query, "page": page, "language": "en-US"}
                if year:
                    params["year"] = year
                resp = await client.get(
                    "https://api.themoviedb.org/3/search/movie", 
                    headers=headers, 
                    params=params
                )
                
                if resp.status_code == 200:
                    data = resp.json()
                    return data.get("results", []), None
                else:
                    return None, f"TMDB API error: {resp.status_code}"
                    
        except Exception as e:
            error = describe_tmdb_error(e)
            logger.error("❌ TMDB movie search failed: %s", error)
            return None, error
    
    async def search_tmdb_tv(self, query: str, page: int = 1, year: int | None = None):
        """Search for TV series using TMDB API"""
        if not TMDB_BEARER_TOKEN:
            return None, "TMDB API not configured"
        
        try:
            headers = {"Authorization": f"Bearer {TMDB_BEARER_TOKEN}", "accept": "application/json"}
            async with AsyncClient() as client:
                params = {"query": query, "page": page, "language": "en-US"}
                if year:
                    params["first_air_date_year"] = year
                resp = await client.get(
                    "https://api.themoviedb.org/3/search/tv", 
                    headers=headers, 
                    params=params
                )
                
                if resp.status_code == 200:
                    data = resp.json()
                    return data.get("results", []), None
                else:
                    return None, f"TMDB API error: {resp.status_code}"
                    
        except Exception as e:
            error = describe_tmdb_error(e)
            logger.error("❌ TMDB TV search failed: %s", error)
            return None, error

    async def smart_search_tv(self, raw_query: str) -> tuple[list, str | None, str, list]:
        """Smart search for TV series, see _smart_search"""
        return await self._smart_search(raw_query, self.search_tmdb_tv, "📺 TV")

    async def smart_search_movie(self, raw_query: str) -> tuple[list, str | None, str, list]:
        """Smart search for movies, see _smart_search"""
        results, error, used_query, _ = await self._smart_search(raw_query, self.search_tmdb_movie, "🎬 Movie")
        # TMDB movie results don't include a country, so country hints can't affect the order
        return results, error, used_query, []

    async def _search_with_year(self, search, query: str, year: int | None) -> tuple[list | None, str | None]:
        """
        Search with and without the year filter, and merge the results.

        The filter finds titles that would be past the first page ("Halloween 2018").
        The plain search is still needed for years that are part of the title
        ("Blade Runner 2049") or slightly off.
        """
        if not year or str(year) in query:
            return await search(query)

        responses = await asyncio.gather(search(query, year=year), search(query))
        merged = {}
        for results, error in responses:
            if error:
                return None, error
            for result in results:
                merged.setdefault(result.get("id"), result)
        return list(merged.values()), None

    async def _smart_search(self, raw_query: str, search, label: str) -> tuple[list, str | None, str, list]:
        """
        Search with qualifier stripping, fallback chain, and re-ranking.

        Words like "fox", "max" or "italian" can be a network/country hint or part
        of the title ("The Fox", "Mad Max", "The Italian Job"). The full title is
        tried first, and they only count as hints if no title contains them.

        Returns (results, error, effective_query_used, preferred_countries)
        The last two are shown to the user so they know what was actually searched.
        """
        parsed = parse_query_qualifiers(raw_query)
        title = parsed["title_query"]
        clean = parsed["clean_query"]
        year = parsed["year"]

        if clean != title:
            results, error = await self._search_with_year(search, title, year)
            if error:
                return [], error, title, []
            if has_title_match(results, title):
                logger.info("%s search succeeded with full title '%s' (raw: '%s')", label, title, raw_query)
                return rank_results(results, title, [], year, raw_query), None, title, []
            logger.info("%s search found no title matching '%s', treating extra words as hints", label, title)

        # Build the fallback chain (deduplicated, preserving order)
        candidates: list[str] = []
        joined = join_adjacent_words(clean)
        for q in [clean, raw_query, _ARTICLES.sub("", clean).strip(), spell_correct_query(clean), *joined]:
            q = (q or "").strip()
            if q and q not in candidates:
                candidates.append(q)

        for attempt in candidates:
            results, error = await self._search_with_year(search, attempt, year)
            if error:
                return [], error, attempt, []
            if results:
                logger.info("%s search succeeded with query '%s' (raw: '%s')", label, attempt, raw_query)
                countries = parsed["preferred_countries"]
                # Rank joined words against the joined spelling, as that's what the title uses
                rank_query = attempt if attempt in joined else clean
                return rank_results(results, rank_query, countries, year, raw_query), None, attempt, countries
            logger.info("%s search returned no results for '%s', trying next fallback", label, attempt)

        return [], None, raw_query, []

    async def get_radarr_root_folders(self):
        """Get available root folders from Radarr"""
        if not (RADARR_URL and RADARR_API_KEY):
            return None, "Radarr not configured"

        try:
            base_url = RADARR_URL.rstrip('/')
            headers = {"X-Api-Key": RADARR_API_KEY}

            async with AsyncClient(timeout=15.0) as client:
                # Try v3 first, then v2, then v1
                for api_version in ["v3", "v2", "v1"]:
                    url = f"{base_url}/api/{api_version}/rootfolder"
                    try:
                        resp = await client.get(url, headers=headers)
                        if resp.status_code == 200:
                            folders = resp.json()
                            logger.info("✅ Radarr root folders fetched using API %s", api_version)
                            return folders, None
                        elif resp.status_code == 404:
                            continue
                        else:
                            # The server answered, so it isn't offline - report what it said
                            logger.error("❌ Radarr root folders API %s returned %d: %s", api_version, resp.status_code, resp.text[:300])
                            return None, f"Radarr returned an error (HTTP {resp.status_code}). Check the API key and that Radarr is healthy."
                    except Exception:
                        continue

                return None, "Couldn't reach Radarr. The server may be offline - use /on to wake it, then try again."

        except Exception as e:
            logger.error("❌ Radarr root folders fetch failed: %s", e)
            return None, str(e)
    
    async def get_radarr_quality_profiles(self):
        """Get available quality profiles from Radarr"""
        if not (RADARR_URL and RADARR_API_KEY):
            return None, "Radarr not configured"

        try:
            base_url = RADARR_URL.rstrip('/')
            headers = {"X-Api-Key": RADARR_API_KEY}

            async with AsyncClient(timeout=15.0) as client:
                # Try v3 first, then v2, then v1
                for api_version in ["v3", "v2", "v1"]:
                    url = f"{base_url}/api/{api_version}/qualityprofile"
                    try:
                        resp = await client.get(url, headers=headers)
                        if resp.status_code == 200:
                            profiles = resp.json()
                            logger.info("✅ Radarr quality profiles fetched using API %s", api_version)
                            return profiles, None
                        elif resp.status_code == 404:
                            continue
                        else:
                            # The server answered, so it isn't offline - report what it said
                            logger.error("❌ Radarr quality profiles API %s returned %d: %s", api_version, resp.status_code, resp.text[:300])
                            return None, f"Radarr returned an error (HTTP {resp.status_code}). Check the API key and that Radarr is healthy."
                    except Exception:
                        continue

                return None, "Couldn't reach Radarr. The server may be offline - use /on to wake it, then try again."

        except Exception as e:
            logger.error("❌ Radarr quality profiles fetch failed: %s", e)
            return None, str(e)
    
    async def get_sonarr_root_folders(self):
        """Get available root folders from Sonarr"""
        if not (SONARR_URL and SONARR_API_KEY):
            return None, "Sonarr not configured"

        try:
            base_url = SONARR_URL.rstrip('/')
            headers = {"X-Api-Key": SONARR_API_KEY}

            async with AsyncClient(timeout=15.0) as client:
                # Try v3 first, then v2, then v1
                for api_version in ["v3", "v2", "v1"]:
                    url = f"{base_url}/api/{api_version}/rootfolder"
                    try:
                        resp = await client.get(url, headers=headers)
                        if resp.status_code == 200:
                            folders = resp.json()
                            logger.info("✅ Sonarr root folders fetched using API %s", api_version)
                            return folders, None
                        elif resp.status_code == 404:
                            continue
                        else:
                            # The server answered, so it isn't offline - report what it said
                            logger.error("❌ Sonarr root folders API %s returned %d: %s", api_version, resp.status_code, resp.text[:300])
                            return None, f"Sonarr returned an error (HTTP {resp.status_code}). Check the API key and that Sonarr is healthy."
                    except Exception:
                        continue

                return None, "Couldn't reach Sonarr. The server may be offline - use /on to wake it, then try again."

        except Exception as e:
            logger.error("❌ Sonarr root folders fetch failed: %s", e)
            return None, str(e)
    
    async def get_sonarr_quality_profiles(self):
        """Get available quality profiles from Sonarr"""
        if not (SONARR_URL and SONARR_API_KEY):
            return None, "Sonarr not configured"

        try:
            base_url = SONARR_URL.rstrip('/')
            headers = {"X-Api-Key": SONARR_API_KEY}

            async with AsyncClient(timeout=15.0) as client:
                # Try v3 first, then v2, then v1
                for api_version in ["v3", "v2", "v1"]:
                    url = f"{base_url}/api/{api_version}/qualityprofile"
                    try:
                        resp = await client.get(url, headers=headers)
                        if resp.status_code == 200:
                            profiles = resp.json()
                            logger.info("✅ Sonarr quality profiles fetched using API %s", api_version)
                            return profiles, None
                        elif resp.status_code == 404:
                            continue
                        else:
                            # The server answered, so it isn't offline - report what it said
                            logger.error("❌ Sonarr quality profiles API %s returned %d: %s", api_version, resp.status_code, resp.text[:300])
                            return None, f"Sonarr returned an error (HTTP {resp.status_code}). Check the API key and that Sonarr is healthy."
                    except Exception:
                        continue

                return None, "Couldn't reach Sonarr. The server may be offline - use /on to wake it, then try again."

        except Exception as e:
            logger.error("❌ Sonarr quality profiles fetch failed: %s", e)
            return None, str(e)
    
    async def check_movie_exists_in_radarr(self, tmdb_id: int):
        """Check if movie already exists in Radarr"""
        if not (RADARR_URL and RADARR_API_KEY):
            return False, None
        
        try:
            base_url = RADARR_URL.rstrip('/')
            headers = {"X-Api-Key": RADARR_API_KEY}
            
            async with AsyncClient(timeout=15.0) as client:
                # Try v3 first, then v2, then v1
                for api_version in ["v3", "v2", "v1"]:
                    url = f"{base_url}/api/{api_version}/movie"
                    try:
                        # Filter server-side by ID instead of downloading the whole library.
                        # Older versions ignore the filter; the loop below still matches by ID.
                        resp = await client.get(url, headers=headers, params={"tmdbId": tmdb_id})
                        if resp.status_code == 200:
                            movies = resp.json()
                            if isinstance(movies, dict):
                                movies = [movies]
                            for movie in movies:
                                if movie.get("tmdbId") == tmdb_id:
                                    return True, movie
                            return False, None
                        elif resp.status_code == 404:
                            continue
                    except Exception:
                        continue
                
                return False, None
                
        except Exception as e:
            logger.error("❌ Radarr movie check failed: %s", e)
            return False, None
    
    async def check_series_exists_in_sonarr(self, tvdb_id: int):
        """Check if TV series already exists in Sonarr"""
        if not (SONARR_URL and SONARR_API_KEY):
            return False, None
        
        try:
            base_url = SONARR_URL.rstrip('/')
            headers = {"X-Api-Key": SONARR_API_KEY}
            
            async with AsyncClient(timeout=15.0) as client:
                # Try v3 first, then v2, then v1
                for api_version in ["v3", "v2", "v1"]:
                    url = f"{base_url}/api/{api_version}/series"
                    try:
                        # Filter server-side by ID instead of downloading the whole library.
                        # Older versions ignore the filter; the loop below still matches by ID.
                        resp = await client.get(url, headers=headers, params={"tvdbId": tvdb_id})
                        if resp.status_code == 200:
                            series_list = resp.json()
                            if isinstance(series_list, dict):
                                series_list = [series_list]
                            for series in series_list:
                                if series.get("tvdbId") == tvdb_id:
                                    return True, series
                            return False, None
                        elif resp.status_code == 404:
                            continue
                    except Exception:
                        continue
                
                return False, None
                
        except Exception as e:
            logger.error("❌ Sonarr series check failed: %s", e)
            return False, None

    def get_sonarr_season_coverage(self, series_data: dict) -> tuple[bool, list[int]]:
        """
        Inspect a Sonarr series object and determine whether season coverage is complete.

        A season is considered "tracked" if it is monitored OR already has downloaded episodes.
        Season 0 (Specials) is always ignored.

        Returns:
            is_partial  – True if one or more regular seasons are untracked
            tracked     – list of tracked season numbers (for display)
        """
        seasons = series_data.get("seasons", [])
        regular = [s for s in seasons if s.get("seasonNumber", 0) > 0]

        if not regular:
            return False, []

        tracked = []
        untracked = []
        for s in regular:
            stats = s.get("statistics", {})
            monitored = s.get("monitored", False)
            has_files = (stats.get("episodeFileCount") or 0) > 0
            if monitored or has_files:
                tracked.append(s["seasonNumber"])
            else:
                untracked.append(s["seasonNumber"])

        is_partial = len(untracked) > 0 and len(tracked) > 0
        return is_partial, sorted(tracked)

    async def get_tvdb_id_from_tmdb(self, tmdb_id: int):
        """Get TVDB ID for a TV show from TMDB external_ids endpoint"""
        if not TMDB_BEARER_TOKEN:
            return None

        try:
            headers = {"Authorization": f"Bearer {TMDB_BEARER_TOKEN}", "accept": "application/json"}
            async with AsyncClient() as client:
                resp = await client.get(
                    f"https://api.themoviedb.org/3/tv/{tmdb_id}/external_ids",
                    headers=headers
                )
                if resp.status_code == 200:
                    data = resp.json()
                    tvdb_id = data.get("tvdb_id")
                    if tvdb_id:
                        logger.debug("Got TVDB ID %s for TMDB ID %s", tvdb_id, tmdb_id)
                        return tvdb_id
                return None
        except Exception as e:
            logger.debug("Failed to get TVDB ID from TMDB: %s", e)
            return None

    async def check_exists_in_plex(self, title: str, year: int = None, media_type: str = "movie",
                                   tmdb_id: int = None, tvdb_id: int = None):
        """
        Check if content already exists in Plex library via Tautulli API

        Args:
            title: The title to search for
            year: Optional release year for more accurate matching
            media_type: "movie" or "show"
            tmdb_id, tvdb_id: IDs to match on, see find_plex_match

        Returns:
            (exists: bool, match_info: dict or None)
        """
        if not (TAUTILLI_URL and TAUTILLI_API_KEY):
            return False, None

        try:
            base_url = TAUTILLI_URL.rstrip('/')

            async with AsyncClient(timeout=10.0) as client:
                # Use Tautulli's search API to find content in library
                search_url = f"{base_url}/api/v2"
                params = {
                    "apikey": TAUTILLI_API_KEY,
                    "cmd": "search",
                    "query": title,
                    "limit": 20
                }

                resp = await client.get(search_url, params=params)

                if resp.status_code != 200:
                    logger.warning("🔍 Plex check: Tautulli returned %d — treating as unavailable", resp.status_code)
                    return None, None

                result = resp.json()

                if result.get("response", {}).get("result") != "success":
                    logger.warning("🔍 Plex check: Tautulli API error — treating as unavailable")
                    return None, None

                # Get search results - handle various response structures
                data = result.get("response", {}).get("data", {})

                logger.info("🔍 Plex check: Searching for '%s' (%s) - response data type: %s, keys: %s",
                           title, media_type, type(data).__name__,
                           list(data.keys()) if isinstance(data, dict) else "N/A")

                # Handle Tautulli search response format
                # results_list is a dict keyed by media type: {"movie": [...], "show": [...], "episode": [...]}
                search_results = []
                if isinstance(data, dict):
                    results_list = data.get("results_list", {})

                    if isinstance(results_list, dict):
                        # Tautulli format: {"movie": [...], "show": [...], "episode": [...], ...}
                        # Flatten all media type lists into one list, tagging each item with its type
                        for result_type, items in results_list.items():
                            if isinstance(items, list):
                                for item in items:
                                    if isinstance(item, dict):
                                        # Ensure media_type is set from the key if not present
                                        if "media_type" not in item:
                                            item["media_type"] = result_type
                                        search_results.append(item)
                    elif isinstance(results_list, list):
                        # Fallback: results_list is a flat list
                        search_results = [r for r in results_list if isinstance(r, dict)]

                elif isinstance(data, list):
                    search_results = [r for r in data if isinstance(r, dict)]

                logger.info("🔍 Plex check: Found %d search results for '%s'", len(search_results), title)

                if not search_results:
                    return False, None

                match = find_plex_match(search_results, title, year, media_type, tmdb_id, tvdb_id)
                if match:
                    return True, match

                logger.info("🔍 Plex check: No match found for '%s' in %d results", title, len(search_results))
                return False, None

        except Exception as e:
            logger.warning("❌ Plex library check failed (server likely offline): %s", e)
            return None, None

    def get_poster_url(self, poster_path: str):
        """Get full TMDB poster URL"""
        if not poster_path:
            return None
        return f"https://image.tmdb.org/t/p/w500{poster_path}"
    
    def format_movie_result(self, movie: dict, index: int, total: int, search_note: str | None = None):
        """Format a movie search result for display"""
        try:
            title = movie.get("title", "Unknown Title")
            year = ""
            if movie.get("release_date"):
                try:
                    year = f" ({movie['release_date'][:4]})"
                except:
                    pass

            overview = movie.get("overview", "No overview available")
            if len(overview) > 300:
                overview = overview[:297] + "..."

            rating = movie.get("vote_average", 0)
            vote_count = movie.get("vote_count", 0)

            # Format rating with escaped decimal point
            rating_text = f"{rating:.1f}".replace(".", "\\.")

            msg = f"🎬 *Movie Result {index + 1}/{total}*\n\n"
            msg += f"*{escape_md(title)}{escape_md(year)}*\n\n"
            msg += f"⭐ {rating_text}/10 \\({vote_count:,} votes\\)\n\n"
            msg += f"{escape_md(overview)}"

            if search_note:
                msg += f"\n\n{search_note}"

            return msg

        except Exception as e:
            logger.error("❌ Error formatting movie result: %s", e)
            return f"❌ Error formatting movie result"

    def format_tv_result(self, show: dict, index: int, total: int, search_note: str | None = None):
        """Format a TV show search result for display"""
        try:
            name = show.get("name", "Unknown Title")
            year = ""
            if show.get("first_air_date"):
                try:
                    year = f" ({show['first_air_date'][:4]})"
                except:
                    pass

            overview = show.get("overview", "No overview available")
            if len(overview) > 300:
                overview = overview[:297] + "..."

            rating = show.get("vote_average", 0)
            vote_count = show.get("vote_count", 0)

            # Format rating with escaped decimal point
            rating_text = f"{rating:.1f}".replace(".", "\\.")

            msg = f"📺 *TV Series Result {index + 1}/{total}*\n\n"
            msg += f"*{escape_md(name)}{escape_md(year)}*\n\n"
            msg += f"⭐ {rating_text}/10 \\({vote_count:,} votes\\)\n\n"
            msg += f"{escape_md(overview)}"

            if search_note:
                msg += f"\n\n{search_note}"

            return msg
            
        except Exception as e:
            logger.error("❌ Error formatting TV result: %s", e)
            return f"❌ Error formatting TV result"
    
    def create_movie_keyboard(self, movie: dict, index: int, total: int, search_id: str,
                               in_radarr: str | None = None, already_on_plex: bool = False):
        """Create inline keyboard for movie result

        Args:
            movie: Movie data dict
            index: Current result index
            total: Total results
            search_id: Search session ID
            in_radarr: radarr_status() of the movie, or None if it isn't in Radarr
            already_on_plex: True if movie exists in Plex library
        """
        keyboard = []

        # Navigation buttons (if multiple results)
        nav_row = []
        if index > 0:
            nav_row.append(InlineKeyboardButton("◀️ Previous", callback_data=f"movie_nav_{search_id}_{index-1}"))
        if index < total - 1:
            nav_row.append(InlineKeyboardButton("Next ▶️", callback_data=f"movie_nav_{search_id}_{index+1}"))
        if nav_row:
            keyboard.append(nav_row)

        # External links
        external_row = []
        tmdb_id = movie.get("id")
        if tmdb_id:
            external_row.append(InlineKeyboardButton("🔗 TMDB", url=f"https://www.themoviedb.org/movie/{tmdb_id}"))
        imdb_id = movie.get("imdb_id")
        if imdb_id:
            external_row.append(InlineKeyboardButton("🎭 IMDb", url=f"https://www.imdb.com/title/{imdb_id}"))
        if external_row:
            keyboard.append(external_row)

        # Add/Already Added button - Plex check takes priority
        action_row = []
        if already_on_plex:
            action_row.append(InlineKeyboardButton("✅ Already on Plex!", callback_data="already_on_plex"))
        elif in_radarr == "downloaded":
            action_row.append(InlineKeyboardButton("✅ Downloaded", callback_data="radarr_downloaded"))
        elif in_radarr == "waiting":
            action_row.append(InlineKeyboardButton("⏳ Waiting for download", callback_data="radarr_waiting"))
        elif in_radarr == "unmonitored":
            action_row.append(InlineKeyboardButton(
                "⚠️ Not monitored - tap to get it", callback_data=f"monitor_movie_{search_id}_{index}"
            ))
        else:
            if RADARR_URL and RADARR_API_KEY:
                action_row.append(InlineKeyboardButton("➕ Add Movie", callback_data=f"add_movie_{search_id}_{index}"))
            else:
                action_row.append(InlineKeyboardButton("❌ Radarr Not Configured", callback_data="not_configured"))

        action_row.append(InlineKeyboardButton("❌ Cancel", callback_data=f"cancel_search_{search_id}"))
        keyboard.append(action_row)

        return InlineKeyboardMarkup(keyboard)
    
    def create_tv_keyboard(self, show: dict, index: int, total: int, search_id: str,
                            already_in_sonarr: bool = False, already_on_plex: bool = False,
                            sonarr_partial_seasons: list[int] | None = None):
        """Create inline keyboard for TV show result

        Args:
            show: TV show data dict
            index: Current result index
            total: Total results
            search_id: Search session ID
            already_in_sonarr: True if show is fully tracked in Sonarr
            already_on_plex: True if show exists in Plex library
            sonarr_partial_seasons: List of tracked season numbers when coverage is partial
        """
        keyboard = []

        # Navigation buttons (if multiple results)
        nav_row = []
        if index > 0:
            nav_row.append(InlineKeyboardButton("◀️ Previous", callback_data=f"tv_nav_{search_id}_{index-1}"))
        if index < total - 1:
            nav_row.append(InlineKeyboardButton("Next ▶️", callback_data=f"tv_nav_{search_id}_{index+1}"))
        if nav_row:
            keyboard.append(nav_row)

        # External links
        external_row = []
        tmdb_id = show.get("id")
        if tmdb_id:
            external_row.append(InlineKeyboardButton("🔗 TMDB", url=f"https://www.themoviedb.org/tv/{tmdb_id}"))
        if external_row:
            keyboard.append(external_row)

        # Add/status button — Sonarr state takes priority; Plex only shown when not in Sonarr
        action_row = []
        if already_on_plex:
            action_row.append(InlineKeyboardButton("✅ Already on Plex!", callback_data="already_on_plex"))
        elif already_in_sonarr:
            action_row.append(InlineKeyboardButton("✅ Already in Sonarr!", callback_data="already_added"))
        elif sonarr_partial_seasons:
            season_str = ", ".join(f"S{s}" for s in sonarr_partial_seasons)
            action_row.append(InlineKeyboardButton(
                f"⚠️ Partial in Sonarr ({season_str})",
                callback_data=f"sonarr_partial_{search_id}_{index}"
            ))
        else:
            if SONARR_URL and SONARR_API_KEY:
                action_row.append(InlineKeyboardButton("➕ Add Series", callback_data=f"add_tv_{search_id}_{index}"))
            else:
                action_row.append(InlineKeyboardButton("❌ Sonarr Not Configured", callback_data="not_configured"))

        action_row.append(InlineKeyboardButton("❌ Cancel", callback_data=f"cancel_search_{search_id}"))
        keyboard.append(action_row)

        return InlineKeyboardMarkup(keyboard)

    def create_offline_keyboard(self, search_id: str, index: int, total: int):
        """Buttons for a result shown while the server is off"""
        media_type = self.active_searches[search_id]["type"]
        keyboard = []
        nav_row = []
        if index > 0:
            nav_row.append(InlineKeyboardButton("◀️ Previous", callback_data=f"{media_type}_nav_{search_id}_{index-1}"))
        if index < total - 1:
            nav_row.append(InlineKeyboardButton("Next ▶️", callback_data=f"{media_type}_nav_{search_id}_{index+1}"))
        if nav_row:
            keyboard.append(nav_row)
        keyboard.append([InlineKeyboardButton("⚡ Wake server now", callback_data=f"wake_server_{search_id}_{index}")])
        keyboard.append([InlineKeyboardButton("🕓 Add it later", callback_data=f"later_add_{search_id}_{index}")])
        keyboard.append([InlineKeyboardButton("❌ Cancel", callback_data=f"cancel_search_{search_id}")])
        return InlineKeyboardMarkup(keyboard)

    async def services_reachable(self, media_type: str) -> bool:
        """
        Quick check that Tautulli and Radarr/Sonarr answer at all. Done first because
        the full library checks take up to a minute to give up on a sleeping server.
        """
        urls = [TAUTILLI_URL]
        if media_type == "movie" and RADARR_URL and RADARR_API_KEY:
            urls.append(f"{RADARR_URL.rstrip('/')}/ping")
        elif media_type == "tv" and SONARR_URL and SONARR_API_KEY:
            urls.append(f"{SONARR_URL.rstrip('/')}/ping")

        async def responds(client, url):
            try:
                await client.get(url)
                return True
            except Exception:
                return False

        async with AsyncClient(timeout=4.0) as client:
            return all(await asyncio.gather(*(responds(client, url) for url in urls)))

    async def server_ready(self, media_type: str) -> bool:
        """
        True once everything a request needs is up, including Plex itself: while
        Plex is still starting, library checks wrongly report "not on Plex".
        """
        from utils.server_status import check_server_status

        if not await self.services_reachable(media_type):
            return False
        if not PLEX_SERVER_IP:
            return True
        is_online, _ = await check_server_status()
        return is_online

    def build_offline_card(self, search_id: str, index: int):
        """Result card for when the server is off: (text, keyboard, poster_url)"""
        search = self.active_searches[search_id]
        results = search["results"]
        format_result = self.format_movie_result if search["type"] == "movie" else self.format_tv_result
        text = format_result(results[index], index, len(results), search_note=search.get("search_note"))
        text += "\n\n💤 *The server is asleep\\.* Wake it now, or save this and it'll be added when the server is next on\\."
        return text, self.create_offline_keyboard(search_id, index, len(results)), self.get_poster_url(results[index].get("poster_path"))

    async def build_result_card(self, search_id: str, index: int):
        """
        Check Plex and Radarr/Sonarr for one search result and build its card.
        Returns (text, keyboard, poster_url).
        """
        search = self.active_searches[search_id]
        media_type, results = search["type"], search["results"]
        item, total, note = results[index], len(results), search.get("search_note")
        tmdb_id = item.get("id")
        year = None
        try:
            year = int((item.get("release_date") or item.get("first_air_date") or "")[:4])
        except ValueError:
            pass

        if not await self.services_reachable(media_type):
            return self.build_offline_card(search_id, index)

        if media_type == "movie":
            # Plex first (most authoritative - content is actually available), then Radarr
            on_plex, _ = await self.check_exists_in_plex(item.get("title", ""), year, "movie", tmdb_id=tmdb_id)
            if on_plex is None:
                return self.build_offline_card(search_id, index)
            in_radarr = None
            if tmdb_id and not on_plex:
                exists, radarr_movie = await self.check_movie_exists_in_radarr(tmdb_id)
                if exists:
                    in_radarr = radarr_status(radarr_movie)
            text = self.format_movie_result(item, index, total, search_note=note)
            keyboard = self.create_movie_keyboard(
                item, index, total, search_id, in_radarr=in_radarr, already_on_plex=on_plex
            )
        else:
            # Sonarr first (requires TVDB ID lookup from TMDB)
            in_sonarr, partial_seasons = False, []
            tvdb_id = await self.get_tvdb_id_from_tmdb(tmdb_id) if tmdb_id else None
            if tvdb_id:
                exists, series_data = await self.check_series_exists_in_sonarr(tvdb_id)
                if exists and series_data:
                    is_partial, tracked = self.get_sonarr_season_coverage(series_data)
                    if is_partial:
                        partial_seasons = tracked
                    else:
                        in_sonarr = True
            # Only check Plex if not in Sonarr at all
            # (user cleans up Sonarr after download but keeps content on Plex)
            on_plex = False
            if not in_sonarr and not partial_seasons:
                on_plex, _ = await self.check_exists_in_plex(item.get("name", ""), year, "show", tmdb_id=tmdb_id, tvdb_id=tvdb_id)
                if on_plex is None:
                    return self.build_offline_card(search_id, index)
            text = self.format_tv_result(item, index, total, search_note=note)
            keyboard = self.create_tv_keyboard(
                item, index, total, search_id, already_in_sonarr=in_sonarr,
                already_on_plex=on_plex, sonarr_partial_seasons=partial_seasons
            )

        return text, keyboard, self.get_poster_url(item.get("poster_path"))

# Global request manager instance
request_manager = RequestManager()

async def send_command_response_with_markup(update, context: CallbackContext, message: str, parse_mode=None, reply_markup=None, photo_url=None):
    """Send command response with reply markup and optional photo support. Returns the sent Message."""
    try:
        # Always send to bot topic for cleaner general chat
        if photo_url:
            sent = await context.bot.send_photo(
                chat_id=GROUP_CHAT_ID,
                photo=photo_url,
                caption=message,
                message_thread_id=BOT_TOPIC_ID,
                parse_mode=parse_mode,
                reply_markup=reply_markup,
                disable_notification=SILENT_NOTIFICATIONS
            )
        else:
            sent = await context.bot.send_message(
                chat_id=GROUP_CHAT_ID,
                text=message,
                message_thread_id=BOT_TOPIC_ID,
                parse_mode=parse_mode,
                reply_markup=reply_markup,
                disable_notification=SILENT_NOTIFICATIONS
            )

        # If command was issued outside bot topic, send a redirect message
        if BOT_TOPIC_ID and update.message and update.message.message_thread_id != BOT_TOPIC_ID:
            redirect_msg = f"👀 Response sent to bot topic"
            await update.message.reply_text(redirect_msg, disable_notification=SILENT_NOTIFICATIONS)

        return sent

    except Exception as e:
        logger.error("❌ Failed to send command response: %s", e)
        # Fallback: send to where command was issued
        try:
            if update.message:
                if photo_url:
                    await update.message.reply_photo(photo=photo_url, caption=message, parse_mode=parse_mode, reply_markup=reply_markup, disable_notification=SILENT_NOTIFICATIONS)
                else:
                    await update.message.reply_text(message, parse_mode=parse_mode, reply_markup=reply_markup, disable_notification=SILENT_NOTIFICATIONS)
        except Exception as fallback_error:
            logger.error("❌ Failed to send response even as fallback: %s", fallback_error)
        return None

async def movie_command(update, context: CallbackContext):
    """Search for movies to request"""
    if not context.args:
        await send_command_response(update, context, "❌ Please provide a movie title to search for\\.\n\nExample: `/movie Inception`", parse_mode=ParseMode.MARKDOWN_V2)
        return

    query = " ".join(context.args)
    user = update.effective_user

    logger.info("🎬 Movie search requested by %s (%s): '%s'",
                user.username or user.first_name, user.id, query)

    try:
        await send_command_response(update, context, escape_search_message(f"movie: {query}"), parse_mode=ParseMode.MARKDOWN_V2)

        results, error, used_query, countries = await request_manager.smart_search_movie(query)

        if error:
            await send_command_response(update, context, f"❌ Search failed: {escape_md(error)}", parse_mode=ParseMode.MARKDOWN_V2)
            return

        if not results:
            await send_command_response(update, context, f"❌ No movies found for: *{escape_md(query)}*", parse_mode=ParseMode.MARKDOWN_V2)
            return

        if used_query.lower() != query.lower():
            logger.info("🎬 Movie search used fallback query '%s' for raw '%s'", used_query, query)

        # Build search transparency note
        search_note = build_search_note(query, used_query, countries)

        # Store search results
        search_id = f"movie_{user.id}_{int(datetime.now().timestamp())}"
        request_manager.active_searches[search_id] = {
            "type": "movie",
            "query": query,
            "results": results,
            "user_id": user.id,
            "current_index": 0,
            "created_at": datetime.now(),
            "search_note": search_note,
        }

        # Check the first result against Plex and Radarr/Sonarr, then show it
        msg, keyboard, poster_url = await request_manager.build_result_card(search_id, 0)

        sent = await send_command_response_with_markup(update, context, msg, parse_mode=ParseMode.MARKDOWN_V2, reply_markup=keyboard, photo_url=poster_url)
        if sent:
            request_manager.active_searches[search_id]["chat_id"] = sent.chat_id
            request_manager.active_searches[search_id]["message_id"] = sent.message_id

    except Exception as e:
        logger.error("❌ Movie search command failed: %s", e)
        await send_command_response(update, context, f"❌ Search failed: {escape_md(str(e))}", parse_mode=ParseMode.MARKDOWN_V2)

async def series_command(update, context: CallbackContext):
    """Search for TV series to request"""
    if not context.args:
        await send_command_response(update, context, "❌ Please provide a TV series title to search for\\.\n\nExample: `/series Breaking Bad`", parse_mode=ParseMode.MARKDOWN_V2)
        return

    query = " ".join(context.args)
    user = update.effective_user

    logger.info("📺 TV series search requested by %s (%s): '%s'",
                user.username or user.first_name, user.id, query)

    try:
        await send_command_response(update, context, escape_search_message(f"TV series: {query}"), parse_mode=ParseMode.MARKDOWN_V2)

        results, error, used_query, countries = await request_manager.smart_search_tv(query)

        if error:
            await send_command_response(update, context, f"❌ Search failed: {escape_md(error)}", parse_mode=ParseMode.MARKDOWN_V2)
            return

        if not results:
            await send_command_response(update, context, f"❌ No TV series found for: *{escape_md(query)}*", parse_mode=ParseMode.MARKDOWN_V2)
            return

        if used_query.lower() != query.lower():
            logger.info("📺 TV search used fallback query '%s' for raw '%s'", used_query, query)

        # Build search transparency note
        search_note = build_search_note(query, used_query, countries)

        # Store search results
        search_id = f"tv_{user.id}_{int(datetime.now().timestamp())}"
        request_manager.active_searches[search_id] = {
            "type": "tv",
            "query": query,
            "results": results,
            "user_id": user.id,
            "current_index": 0,
            "created_at": datetime.now(),
            "search_note": search_note,
        }

        # Check the first result against Plex and Radarr/Sonarr, then show it
        msg, keyboard, poster_url = await request_manager.build_result_card(search_id, 0)

        sent = await send_command_response_with_markup(update, context, msg, parse_mode=ParseMode.MARKDOWN_V2, reply_markup=keyboard, photo_url=poster_url)
        if sent:
            request_manager.active_searches[search_id]["chat_id"] = sent.chat_id
            request_manager.active_searches[search_id]["message_id"] = sent.message_id

    except Exception as e:
        logger.error("❌ TV series search command failed: %s", e)
        await send_command_response(update, context, f"❌ Search failed: {escape_md(str(e))}", parse_mode=ParseMode.MARKDOWN_V2)

# Alias commands
tv_command = series_command  # /tv is an alias for /series