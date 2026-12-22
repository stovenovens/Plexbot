# Plex Telegram Bot

A Claude Vibe Coded comprehensive Telegram bot for managing and monitoring a Plex media server with integrated request system.


## Features

- 🎥 **Now Playing** - View current streams on Plex
- 📊 **Statistics** - Weekly viewing stats and leaderboards  
- 📅 **Upcoming Releases** - TV episodes and movies from Sonarr/Radarr
- 🔥 **Trending Content** - Hot movies and shows from TMDB
- 🔌 **Server Control** - Wake-on-LAN and remote shutdown with smart status detection
- ⏰ **Scheduled Wake** - Automatic server wake at configured times (timezone-aware)
- 🎬 **Request System** - Search and request movies/TV shows directly to Radarr/Sonarr
- 📺 **Season Selection** - Choose between all seasons, latest season, or season 1 when requesting TV shows
- ➕ **More Episodes** - Add more seasons/episodes to shows already in Sonarr
- 🔍 **Duplicate Detection** - Checks Plex library and Sonarr/Radarr before adding content
- 🌐 **Remote Access Check** - Verify if Plex is accessible to outside users
- 📢 **Recently Added Notifications** - Automatic notifications when new content is added to Plex
- 👋 **Auto Welcome** - Sends setup instructions to new group members automatically
- 🧹 **Auto Cleanup** - Removes stale request tracking entries when media is deleted from Radarr/Sonarr
- ⏳ **Smart Upcoming Detection** - Correctly identifies unaired seasons and shows the right message instead of falsely reporting downloads
- 🚨 **Download Failure Alerts** - Automatically notifies the requester if no releases are found after 4 hours, or if a download fails in Radarr/Sonarr

## Commands

**Note:** If `BOT_TOPIC_ID` is configured, all commands must be sent in that topic. Commands sent in other topics will be silently ignored. If not configured, the bot responds in any chat/topic.

### Request Commands
- `/movie <title>` - Search for movies to request
- `/series <title>` or `/tv <title>` - Search for TV series to request
- `/moreeps <title>` - Add more episodes/seasons to shows already in Sonarr
- `/myrequests` or `/requests` - View your request history and status

### Media Commands
- `/nowplaying` or `/np` - Show current streams
- `/stats` - Weekly viewing statistics
- `/upcoming` or `/up` - Show upcoming releases
- `/hot` - Show trending content

### Server Commands
- `/on` - Wake server with Wake-on-LAN (checks if already online first)
- `/off` - Shutdown server (authorized users)
- `/status` - Check server status
- `/remotecheck` - Check if Plex is accessible to outside users
- `/disk` - Show free space per drive (shows the last reading if the server is off)
- `/updates` - Show the last daily updates on each machine, and the last backup, with buttons to update now (authorized users)

### Admin Commands
- `/debug` - Show bot configuration
- `/logs` - View recent logs (authorized users)
- `/testrequest` - Test the TMDB, Radarr and Sonarr connections
- `/testwake` - Test Wake-on-LAN
- `/info` - Show help and available commands
- `/welcome` - Show the welcome/getting started message
- `/listrequests` - List all tracked requests
- `/clearrequest <id>` - Remove a specific tracked request
- `/clearrequests` - Clear all completed/notified requests

## Request System

The bot includes a Searcharr-like request system that allows anyone in the group chat to search for and request movies/TV shows without authentication. Features include:

- **TMDB Integration** - High-quality search results with posters, ratings, and descriptions
- **Interactive Navigation** - Browse through search results with Previous/Next buttons
- **Smart Detection** - Checks Plex library, Sonarr, and Radarr before adding to prevent duplicates
- **Season Selection** - Choose to download all seasons, latest season, or start from season 1
- **More Episodes** - Go back to existing shows and add more seasons or missing episodes
- **Flexible Configuration** - Supports multiple root folders and quality profiles
- **One-Click Adding** - Add content directly to Radarr/Sonarr with minimal clicks
- **External Links** - Quick access to TMDB and IMDb pages
- **Request Tracking** - Automatic notifications when your requested content is available
- **Status Monitoring** - Check status of all your requests with `/myrequests`

### When the Server Is Off
- Searches still work, with two choices on each result:
  - **⚡ Wake server now** - Wakes the server and tags you when the result is ready to add
  - **🕓 Add it later** - Saves the request and adds it within a few minutes of the server next coming on
- Saved requests use the folder and quality most of your library uses, and appear in `/myrequests`

### Request Workflow

1. User searches: `/movie Inception` or `/series Breaking Bad`
2. Bot displays TMDB results with posters and interactive buttons
3. User can browse results using Previous/Next buttons
4. Bot checks if content already exists in Plex or Sonarr/Radarr
5. Click "Add Movie/Series" to add to Radarr/Sonarr
6. **For TV series:** Choose between All Seasons, Latest Season, or Season 1
7. Select root folder and quality profile (if multiple configured)
8. Content is automatically added and searched for
9. Bot tracks download progress and notifies you when available (every 15 minutes)
10. View all your requests with `/myrequests`
11. Want more episodes later? Use `/moreeps <title>` to add more seasons or episodes

## Setup

1. Clone this repository
2. Create virtual environment: `python3 -m venv venv`
3. Install dependencies: `pip install -r requirements.txt`
4. Copy `.env.example` to `.env` and configure your settings
5. Run the bot: `python main.py`

## Docker Deployment

### Quick Start

1. Create a directory and download the compose file:
   ```bash
   mkdir plexbot && cd plexbot
   curl -O https://raw.githubusercontent.com/stovenovens/Plexbot/main/docker-compose.yml
   curl -O https://raw.githubusercontent.com/stovenovens/Plexbot/main/.env.example
   cp .env.example .env
   ```

2. Edit `.env` with your settings:
   ```bash
   nano .env
   ```

3. Start the bot:
   ```bash
   docker compose up -d
   ```

The image is automatically built for both `amd64` and `arm64` (Raspberry Pi), so it works on any platform.

### Managing the Bot

```bash
# View logs
docker compose logs -f

# Stop the bot
docker compose down

# Restart after config changes
docker compose restart

# Update to latest version
docker compose pull && docker compose up -d
```

Today's log is `logs/bot.log`. Previous days are kept for 30 days as `logs/bot-YYYY-MM-DD.log`.

### Automatic Daily Updates (Optional)

`scripts/auto-update` keeps a machine's apt packages and Docker Compose containers up to date. Install it on both the Plex server and the Raspberry Pi. From this repository, with your own user and address:

```bash
scp -r scripts/auto-update user@192.168.1.10:
ssh -t user@192.168.1.10 sudo bash auto-update/install.sh
```

It runs once a day: soon after 4 AM on a machine that is always on, or about 5 minutes after start-up on one that was off. It waits while anyone is streaming if you give it your Tautulli details, and retries hourly if something fails. Each machine checks at its own minute past the hour, and retries a refused image download after a short wait, because ghcr.io turns some away at the top of the hour.

```bash
sudo auto-update --check      # What is covered, and what is skipped and why
sudo auto-update --now        # Update now
journalctl -u auto-update     # What happened
sudo systemctl disable --now auto-update.timer auto-update.path   # Turn it off
```

Settings are in `/etc/auto-update.conf`. Containers pinned to a version (such as `postgres:15.3`) stay on it, and containers not started by Docker Compose on that machine are skipped.

Plexbot messages admins when a machine updates or has a problem, and `/updates` shows the latest from each. It reads the server's report using the SSH settings that `/off` uses, and the report of the machine it runs on through the `/var/lib/auto-update` line in `docker-compose.yml`. To get a newer version of the script, copy and install it again; your settings are kept.

**Update now buttons:** `/updates` shows a button for each machine that is on and set up for it (and **Update all** when there are two), and messages admins when that update finishes, even if nothing was new. To set it up:
1. Install the latest `scripts/auto-update` on each machine, answering `y` to turn on daily updates. On the Plex server, do it while logged in as the user in `PLEX_SSH_USER`.
2. On the machine that runs Plexbot, add the `/var/lib/auto-update/requests` line from `docker-compose.yml` to your own copy, then run `docker compose up -d`.

The bot can only ask for an update. It leaves an empty file in `/var/lib/auto-update/requests`, and the machine runs the update itself.

### Data Persistence

Request tracking data is stored in the `data/` directory, which is mounted as a volume. Your data persists across container restarts and updates.

### Wake-on-LAN Note

The Docker setup uses `network_mode: host` so that Wake-on-LAN broadcast packets can reach your local network. This means the container shares your host's network stack. If you run the bot on a machine that is not on the same LAN as your Plex server, WOL will not work regardless of Docker configuration.

## Configuration

### Required
- `BOT_TOKEN` - Your Telegram bot token
- `GROUP_CHAT_ID` - Your Telegram group chat ID
- `TAUTILLI_URL` and `TAUTILLI_API_KEY` - For Plex monitoring
- `TMDB_API_READ_TOKEN` - For movie/TV search and trending content

### Bot Topic (Optional)
- `BOT_TOPIC_ID` - Restrict the bot to a specific Telegram topic. If not set, the bot responds in any chat/topic

### Request System
- `RADARR_URL` and `RADARR_API_KEY` - For movie requests
- `SONARR_URL` and `SONARR_API_KEY` - For TV series requests

### Wake-on-LAN & Server Control
- `PLEX_SERVER_MAC` and `PLEX_BROADCAST_IP` - For Wake-on-LAN
- `PLEX_SERVER_IP`, `PLEX_SSH_USER`, `PLEX_SSH_PASSWORD` - For remote shutdown
- `OFF_USER_IDS` - Comma-separated Telegram user IDs allowed to run `/off` and admin commands

### Remote Access Check
- `PLEX_PUBLIC_IP` - Your static public IP address
- `PLEX_EXTERNAL_PORT` - Plex external port (default: 32400)

### Timezone
- `TIMEZONE` - IANA timezone for schedules and timestamps (default: `Australia/Melbourne`). See [list of timezones](https://en.wikipedia.org/wiki/List_of_tz_database_time_zones)

### Schedule Settings
- `WEEKDAY_WAKE_HOUR`, `WEEKDAY_WAKE_MINUTE` - Auto-wake time on weekdays (default: 17:30)
- `WEEKEND_WAKE_HOUR`, `WEEKEND_WAKE_MINUTE` - Auto-wake time on weekends (default: 18:00)
- `IDLE_SHUTDOWN_MINUTES` - Smart shutdown after this many idle minutes (default: `0`, disabled). Replaces the fixed-time shutdown
- `AUTO_SHUTDOWN_ENABLED` - Enable fixed-time automatic shutdown (default: false)
- `AUTO_SHUTDOWN_HOUR`, `AUTO_SHUTDOWN_MINUTE` - Shutdown time (default: 1:00 AM)
- `AUTO_SHUTDOWN_RECHECK_MINUTES` - Minutes to wait before rechecking for active streams (default: 30)

### Notifications
- `SILENT_NOTIFICATIONS` - Disable notification sounds (default: true)
- `DISK_ALERT_GB` - Alert admins when a drive has less than this many GB free (default: 100, `0` turns alerts off)

See `.env.example` for all available configuration options.

## Automated Features

### Auto-Wake
- **Auto-wake weekdays:** 5:30 PM (configurable)
- **Auto-wake weekends:** 6:00 PM (configurable)
- **Smart server detection** - Skips wake if already online
- **30-minute grace period** - For missed schedules

### Smart Shutdown (Optional)
- **Turns off when idle** - Set `IDLE_SHUTDOWN_MINUTES` to shut down after that long with no streams and no bot commands. Downloads don't keep it on
- **Respects your schedule** - Always stays on from a scheduled wake until the `AUTO_SHUTDOWN_HOUR`/`AUTO_SHUTDOWN_MINUTE` time (default: 1:00 AM)
- **Safe by default** - Stays on if Tautulli can't be read
- **Note** - Other uses of the server, such as backups, aren't detected

### Auto-Shutdown (Optional)
- **Smart shutdown at 1:00 AM** (configurable, disabled by default)
- **Active stream detection** - Checks Tautulli for active viewers
- **Delayed shutdown** - If streams are active, rechecks every 30 minutes
- **Automatic retry** - Continues checking until no active streams
- **Notifications** - Telegram alerts for all shutdown events

### Recently Added Notifications
- **Tautulli Integration** - Monitors Plex for newly added content every 5 minutes
- **Smart Filtering** - Skips content added via user requests (they already get notified)
- **Duplicate Prevention** - Tracks notified items to avoid repeat notifications

### Disk Space Alerts
- **Hourly check** - Reads free space from Radarr/Sonarr while the server is on
- **Low and critical alerts** - One alert below `DISK_ALERT_GB` (or 10% free on smaller drives), and another at a quarter of that
- **Sent to admins by DM** - Each admin in `OFF_USER_IDS` must open a private chat with the bot and press Start once, otherwise they're tagged in the group instead

### Daily Update Messages
- **Sent to admins by DM** - What was updated on each machine, at most once per run
- **Problems** - One alert when updates start failing and one when they work again
- **Needs** `scripts/auto-update` on each machine, see [Automatic Daily Updates](#automatic-daily-updates-optional)

### Backup Messages (Optional)
- **Reads a backup summary** from the Plex server over SSH, if your own backup job writes one to `Backups/backup-status.json` in the SSH user's home folder (change it with `BACKUP_STATUS_FILE`)
- **Problems** - One alert when a backup reports problems and one when it works again
- **Missed backups** - One alert when the server is on but hasn't backed up for 2 days
- **`/updates`** shows when it last ran and its size
- **The summary** is JSON: `{"time": "2026-12-20T19:00:00+11:00", "size": "977M", "problems": []}`, with `time` in ISO format and each problem as a short sentence

### Other
- **Silent notifications** - Configurable notification sounds

## Request System vs Searcharr

This integrated request system provides several advantages over running a separate Searcharr instance:

- **No Authentication Required** - Works for all group members immediately
- **Unified Interface** - All bot functions in one place
- **Group Chat Friendly** - Responses go to dedicated bot topic
- **Simplified Setup** - No separate bot or database required
- **Smart Responses** - Redirects responses to keep main chat clean
- **Same API Integration** - Uses your existing Sonarr/Radarr setup

## Security & Permissions

The request system is designed for trusted group environments:

- **Open Access** - Any group member can request content
- **Admin Controls** - Server shutdown and logs require authorization
- **Safe Defaults** - Requests use configured quality profiles and root folders
- **Clean Separation** - All responses go to the bot topic thread

## Troubleshooting

### Request System Issues

1. **"TMDB API not configured"** - Add your TMDB API key to `.env`
2. **"Radarr/Sonarr not configured"** - Check URL and API key settings
3. **"All API versions failed"** - Verify Radarr/Sonarr are accessible and running
4. **"Could not find TVDB ID"** - Some TV shows may not have TVDB mappings

### General Issues

1. **Bot not responding** - Check bot token and group chat ID
2. **Commands not working** - Ensure bot has necessary permissions in group
3. **Wake-on-LAN not working** - Verify MAC address and broadcast IP
4. **Stats not showing** - Check Tautulli URL and API key

## API Requirements

- **Telegram Bot API** - For bot functionality
- **TMDB API** - For search results and trending content (free)
- **Tautulli API** - For Plex monitoring and statistics
- **Radarr API v1/v2/v3** - For movie management (auto-detected)
- **Sonarr API v1/v2/v3** - For TV series management (auto-detected)

## File Structure

```
Plexbot/
├── main.py                          # Main bot entry point
├── config.py                        # Configuration and environment variables
├── requirements.txt                 # Python dependencies
├── .env                             # Your configuration (create from .env.example)
├── .env.example                     # Configuration template
├── commands/
│   ├── __init__.py
│   ├── admin_commands.py            # Debug, logs, info, welcome commands
│   ├── media_commands.py            # Now playing, stats, trending, upcoming, search
│   ├── server_commands.py           # Wake, shutdown, status commands
│   ├── request_commands.py          # Movie/TV search and request system
│   ├── request_callbacks.py         # Interactive button handlers
│   ├── request_status_commands.py   # /myrequests command
│   └── moreeps_commands.py          # /moreeps - add more episodes to existing shows
├── utils/
│   ├── __init__.py
│   ├── helpers.py                   # Shared utility functions
│   ├── arr_api.py                   # Shared Radarr/Sonarr error messages and tag names
│   ├── logging_setup.py             # Session-based logging
│   ├── server_status.py             # Server monitoring and wake functions
│   ├── request_tracker.py           # Request persistence and status tracking
│   ├── disk_space.py                # Disk space readings and low-space alerts
│   ├── idle_shutdown.py             # Smart shutdown when the server is idle
│   ├── request_queue.py             # Requests saved while the server is off
│   ├── update_reports.py            # Daily update and backup reports, and messages
│   ├── schedule.py                  # Scheduled on/off hours
│   └── recently_added.py            # Plex content notification system
├── scripts/
│   └── auto-update/                 # Daily apt and Docker updates, installed on each machine
└── data/
    ├── requests.json                # Request tracking database
    ├── saved_requests.json          # Requests waiting for the server
    ├── update_reports.json          # Last update report from each machine
    ├── backup_status.json           # Last backup summary from the server
    ├── disk_space.json              # Last disk reading and sent alerts
    └── notified_items.json          # Recently added notification tracking
```

## Contributing

Contributions are welcome! Feel free to:

1. Fork the repository
2. Create a feature branch
3. Submit a pull request

Bug reports and feature requests are also appreciated via [Issues](https://github.com/stovenovens/Plexbot/issues).

## Support

If you find this bot useful, consider supporting development:

[![Buy Me A Coffee](https://img.shields.io/badge/Buy%20Me%20A%20Coffee-donate-yellow?style=flat-square&logo=buy-me-a-coffee)](https://buymeacoffee.com/Stovenovens)

## License

This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details.

## Changelog

### v2.10 - Update Now
- **Update now buttons** - `/updates` can start an update on each machine and messages admins when it finishes
- **Update all** - One button for both machines, and the `/updates` message refreshes itself when an update finishes
- **Failed updates retry** - `auto-update --now` is retried hourly after a problem, even if that day's update was already done

### v2.9.1 - Bug Fixes
- **`/moreeps` errors** - Says the server is offline only when it can't be reached; otherwise shows Sonarr's own error or a timeout message
- **Requester tags** - Requests from people without a Telegram username, or with `_` in it, are now tagged in Radarr/Sonarr
- **`/testrequest`** - Was listed in `/info` but didn't work

### v2.9 - Backup Messages
- **Backup alerts** - Admins are messaged when the server's backup reports problems, or hasn't run for 2 days while the server is on
- **`/updates` shows backups** - When the last backup ran, its size and any problems

### v2.8 - Daily Updates
- **Automatic updates** - `scripts/auto-update` updates apt packages and Docker Compose containers daily, waiting while anyone is streaming
- **`/updates` command** - Shows what was last updated on each machine, and admins are messaged about updates and problems

### v2.7 - Requests While the Server Is Off
- **Wake or save** - Search results now work while the server is off, with buttons to wake the server or save the request for later
- **Fixed folder and quality pickers** - They failed on results with a poster

### v2.6 - Smart Shutdown
- **Smart shutdown** - Optionally turns the server off after a period with no streams or bot use, outside its scheduled hours

### v2.5 - Disk Space
- **`/disk` command** - Shows free space on each drive Radarr/Sonarr can see, including the last reading while the server is off
- **Low disk space alerts** - Admins are alerted when a drive runs low, and again if it becomes critical

### v2.4 - Download Failure Alerts
- **No releases found notification** - If a request has been pending for 4+ hours with no file and nothing in the download queue, the requester is automatically notified so they're not left waiting in silence
- **Download failure notification** - If Radarr/Sonarr detects a download issue (warning or error status in the queue), the requester is alerted within 15 minutes
- **Single notification per request** - Failure alerts fire once and won't repeat, but the requester will still get the normal "available" notification if the download eventually succeeds
- **Fixed false stall alerts for unaired TV seasons** - Stall detection now checks whether any monitored episodes have actually aired before flagging a TV request as stalled, preventing false "no releases found" messages for upcoming seasons

### v2.3 - Smart Season Detection, DB Cleanup & Welcome Messages
- **Fixed false "downloading now" for unaired seasons** - Bot now uses Sonarr's season-level statistics to correctly detect when a monitored season hasn't started airing yet, preventing misleading messages like "Found 200 release(s) - downloading now!" for future seasons
- **Hint for previous seasons** - When a future season is detected, the bot now suggests using `/moreeps` to add previous seasons
- **Auto DB cleanup** - Request tracking entries are automatically removed when media is deleted from Radarr/Sonarr, keeping the database clean without manual intervention
- **Auto welcome message** - New members joining the group automatically receive a welcome message with Plex setup instructions and a link to the client setup guide
- **Admin request management** - Added `/listrequests`, `/clearrequest`, and `/clearrequests` commands for managing the request database

### v2.2 - More Episodes
- Added `/moreeps` command to add more episodes/seasons to shows already in Sonarr
- Interactive season and episode browser with monitoring status indicators
- Monitor all seasons, all episodes in a season, or just missing episodes
- Automatic episode search triggered after monitoring is set

### v2.1 - Smart Detection & Season Selection
- Added season selection for TV requests (All Seasons, Latest Season, Season 1)
- Added Plex library duplicate detection before adding to Sonarr/Radarr
- Added `/remotecheck` command to verify external access for outside users
- Fixed Tautulli search response parsing for library checks
- `/on` command now checks if server is already online before sending WOL
- Fixed timezone handling for scheduled wake/shutdown jobs (explicit timezone on CronTrigger)
- Added recently added content notifications via Tautulli

### v2.0 - Request System Integration
- Added movie and TV series request functionality
- TMDB search integration with interactive navigation
- Automatic Radarr/Sonarr integration
- Support for multiple root folders and quality profiles
- Smart detection of existing content
- Group chat optimized workflow

### v1.0 - Initial Release
- Plex monitoring via Tautulli
- Automated wake-on-LAN scheduling
- Statistics and trending content
- Server control and admin functions
