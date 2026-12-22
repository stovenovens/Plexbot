"""
Daily update and backup reports
Reads what scripts/auto-update did on this machine and on the Plex server, and the
server's backup summary, and tells admins. Also asks for an update when an admin
presses "Update now".
"""

import asyncio
import json
import logging
import os
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional

import paramiko
from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode

from config import PLEX_SERVER_IP, PLEX_SSH_USER, PLEX_SSH_PASSWORD, MELBOURNE_TZ, BACKUP_STATUS_FILE
from utils.helpers import escape_md, send_admin_alert

logger = logging.getLogger(__name__)

# Where auto-update leaves its report. docker-compose.yml shares this folder with the bot.
REPORT_FILE = "/var/lib/auto-update/report.json"
# An empty file in here asks for an update, and the result says how that went
REQUEST_DIR = "/var/lib/auto-update/requests"
RESULT_FILE = "/var/lib/auto-update/request.json"
MAX_REPORT_BYTES = 64 * 1024

# Last report from each machine (shown while it's off) and what admins were already told
STATE_FILE = Path(__file__).parent.parent / "data" / "update_reports.json"

CHECK_INTERVAL_MINUTES = 10

# While a requested update runs, how often to look for its result and when to give up
REQUEST_POLL_SECONDS = 20
REQUEST_TIMEOUT = timedelta(hours=2)
_watcher: Optional[asyncio.Task] = None

# A machine that hasn't reported for this long is flagged in /updates
STALE_DAYS = 3

# The server's backup: its last summary, when the server was last reachable, and what admins were told
BACKUP_STATE_FILE = Path(__file__).parent.parent / "data" / "backup_status.json"

# Daily backups older than this, while the server is on, mean the backup has stopped running
BACKUP_STALE = timedelta(hours=48)

# Cut off longer lists, to keep two machines' reports within Telegram's 4096 character limit
MAX_LIST_LENGTH = 500


def _load(path: Path) -> Dict:
    try:
        if path.exists():
            state = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(state, dict):
                return state
    except Exception as e:
        logger.error("❌ Failed to load %s: %s", path.name, e)
    return {}


def _save(path: Path, state: Dict):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_file = path.with_suffix(".json.tmp")
        tmp_file.write_text(json.dumps(state, indent=2), encoding="utf-8")
        os.replace(tmp_file, path)
    except Exception as e:
        logger.error("❌ Failed to save %s: %s", path.name, e)


def load_state() -> Dict:
    """
    {host: {"report": {...}, "seen": report time, "problems": problems last told,
            "machine": "local" or "server", "can_update": whether it takes requests,
            "request": {"id", "asked", "messages": [[chat ID, message ID]] showing it} while
            waiting for one, "result": the last answer}}
    """
    return _load(STATE_FILE)


def _save_state(state: Dict):
    _save(STATE_FILE, state)


def load_backup_state() -> Dict:
    """{"status": {...}, "checked": last time the server was read, "seen", "problems", "stale_told"}"""
    return _load(BACKUP_STATE_FILE)


def _update_backup_state(**fields):
    # Re-read first: /updates and the scheduled check both save this
    state = load_backup_state()
    state.update(fields)
    _save(BACKUP_STATE_FILE, state)


def parse_report(raw: bytes) -> Dict:
    """Check a report has the expected shape, so formatting it can't fail later"""
    data = json.loads(raw)
    datetime.fromisoformat(data["time"])
    return {
        "host": str(data["host"]),
        "time": data["time"],
        "packages": int(data["packages"]),
        "updated": [str(x) for x in data["updated"]],
        "skipped": [str(x) for x in data["skipped"]],
        "problems": [str(x) for x in data["problems"]],
        "reboot_needed": bool(data["reboot_needed"]),
    }


def parse_backup_status(raw: bytes) -> Dict:
    data = json.loads(raw)
    datetime.fromisoformat(data["time"])
    return {
        "time": data["time"],
        "size": str(data["size"]),
        "problems": [str(x) for x in data["problems"]],
    }


def parse_result(raw: bytes) -> Dict:
    data = json.loads(raw)
    return {"ids": [str(x) for x in data["ids"]], "result": str(data["result"])}


def _read_local() -> Dict:
    """This machine's files. None for a missing one."""
    files = {}
    # The result comes first: once it's there, the report it belongs to is too
    for key, path in (("result", RESULT_FILE), ("update", REPORT_FILE)):
        try:
            with open(path, "rb") as f:
                files[key] = f.read(MAX_REPORT_BYTES)
        except FileNotFoundError:
            files[key] = None
    # False without the folder's own line in docker-compose.yml, as the rest is read-only
    files["can_update"] = os.access(REQUEST_DIR, os.W_OK)
    return files


@contextmanager
def _server_sftp():
    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        ssh.connect(PLEX_SERVER_IP, username=PLEX_SSH_USER, password=PLEX_SSH_PASSWORD, timeout=10)
        with ssh.open_sftp() as sftp:
            sftp.get_channel().settimeout(10)
            yield sftp
    finally:
        ssh.close()


def _read_server() -> Dict:
    """The server's files, in one login. None for a missing one."""
    files = {}
    with _server_sftp() as sftp:
        for key, path in (("result", RESULT_FILE), ("update", REPORT_FILE), ("backup", BACKUP_STATUS_FILE)):
            try:
                with sftp.open(path, "rb") as f:
                    files[key] = f.read(MAX_REPORT_BYTES)
            except FileNotFoundError:
                files[key] = None
        try:
            sftp.stat(REQUEST_DIR)
            files["can_update"] = True
        except FileNotFoundError:
            files["can_update"] = False
    return files


def _ask_local(request_id: str):
    Path(REQUEST_DIR, request_id).touch()


def _ask_server(request_id: str):
    with _server_sftp() as sftp:
        sftp.open(f"{REQUEST_DIR}/{request_id}", "w").close()


async def _read(name: str, read):
    """Run a blocking read, or None if the machine can't be reached"""
    try:
        return await asyncio.to_thread(read)
    except (OSError, paramiko.SSHException) as e:
        # Usually just means the server is off
        logger.info("💤 Couldn't read reports from %s: %s", name, e or type(e).__name__)
        return None


def _parsed(name: str, raw: Optional[bytes], parse):
    if raw is None:
        return None
    try:
        return parse(raw)
    except Exception as e:
        logger.warning("⚠️ Bad %s: %r", name, e)
        return None


async def refresh_reports(machines=("local", "server")) -> Dict:
    """
    Read the machines' update reports and the server's backup summary, keeping the
    last of each while the server is off. Returns the update reports.
    """
    local = server = None
    if "local" in machines:
        local = await _read("this machine", _read_local)
    if "server" in machines and PLEX_SERVER_IP and PLEX_SSH_USER:
        server = await _read("the Plex server", _read_server)

    state = load_state()
    for machine, name, files in (("local", "this machine", local), ("server", "the Plex server", server)):
        if machine not in machines:
            continue
        for entry in state.values():
            if entry.get("machine") == machine:
                entry["can_update"] = False  # until it answers below
        report = _parsed(f"update report on {name}", (files or {}).get("update"), parse_report)
        if report:
            state.setdefault(report["host"], {}).update(
                report=report, machine=machine, can_update=files["can_update"],
                result=_parsed(f"update result on {name}", files["result"], parse_result),
            )
    if state:
        _save_state(state)

    if server is not None:
        fields = {"checked": datetime.now(MELBOURNE_TZ).isoformat()}
        backup = _parsed("backup summary on the Plex server", server.get("backup"), parse_backup_status)
        if backup:
            fields["status"] = backup
        _update_backup_state(**fields)
    return state


def _join(items: List[str], separator: str) -> str:
    text = separator.join(items)
    return escape_md(text if len(text) <= MAX_LIST_LENGTH else text[:MAX_LIST_LENGTH] + "…")


def _details(report: Dict) -> List[str]:
    """MarkdownV2 lines for what a run changed and what went wrong"""
    lines = []
    if report["updated"]:
        lines.append(f"🐳 Containers: {_join(report['updated'], ', ')}")
    if report["packages"]:
        lines.append(f"📦 System packages: {report['packages']}")
    if report["problems"]:
        lines.append(f"⚠️ {_join(report['problems'], '; ')}")
    if report["reboot_needed"]:
        lines.append("♻️ Needs a restart to finish")
    return lines


def format_report(report: Dict, now: datetime) -> str:
    """One machine's section of /updates, in MarkdownV2"""
    when = datetime.fromisoformat(report["time"]).astimezone(MELBOURNE_TZ)
    days = (now - when).days
    icon = "❌" if report["problems"] else "⏳" if days >= STALE_DAYS else "✅"
    lines = [f"{icon} *{escape_md(report['host'])}*", f"Last ran {escape_md(when.strftime('%a %d %b, %H:%M'))}"]
    if days >= STALE_DAYS:
        lines[-1] += f", {days} days ago"
    if not (report["updated"] or report["packages"] or report["problems"]):
        lines.append("Everything was already up to date")
    lines += _details(report)
    if report["skipped"]:
        lines.append(f"⏭️ Not covered: {_join(report['skipped'], '; ')}")
    return "\n".join(lines)


def _when(iso: str) -> str:
    return escape_md(datetime.fromisoformat(iso).astimezone(MELBOURNE_TZ).strftime("%a %d %b, %H:%M"))


def format_backup(status: Dict, now: datetime) -> str:
    """The backup section of /updates, in MarkdownV2"""
    age = now - datetime.fromisoformat(status["time"])
    stale = age >= BACKUP_STALE
    icon = "❌" if status["problems"] else "⏳" if stale else "✅"
    lines = [f"{icon} *Backups*", f"Last ran {_when(status['time'])}"]
    if stale:
        lines[-1] += f", {age.days} days ago"
    lines.append(f"💾 {escape_md(status['size'])} kept")
    if status["problems"]:
        lines.append(f"⚠️ {_join(status['problems'], '; ')}")
    return "\n".join(lines)


def format_updates(state: Dict) -> str:
    """The whole /updates message, in MarkdownV2"""
    now = datetime.now(MELBOURNE_TZ)
    sections = [format_report(entry["report"], now) for _, entry in sorted(state.items())]
    backup = load_backup_state().get("status")
    if backup:
        sections.append(format_backup(backup, now))
    if not sections:
        return "🔄 No update reports yet\\. They need the latest `scripts/auto-update` on each machine\\."
    return "🔄 *Daily Updates*\n\n" + "\n\n".join(sections)


async def check_backup_status(bot: Bot):
    """
    Tells admins about a backup problem once when it starts and once when it's fixed,
    and once if the backup stops running while the server is on.
    Uses what refresh_reports() last read.
    """
    state = load_backup_state()
    status = state.get("status")
    if not status:
        return

    if state.get("seen") != status["time"]:
        told = state.get("problems", [])
        new_problem = bool(status["problems"]) and status["problems"] != told
        fixed = bool(told) and not status["problems"]
        if new_problem or fixed:
            if new_problem:
                lines = ["❌ *Backup problem on the server*", f"⚠️ {_join(status['problems'], '; ')}",
                         "It runs again at its usual time tomorrow\\."]
            else:
                lines = ["✅ *Backups working again*", f"💾 {escape_md(status['size'])} kept"]
            if not await send_admin_alert(bot, "\n".join(lines), silent=not new_problem):
                logger.error("❌ Backup message couldn't be delivered, will retry next check")
                return
        _update_backup_state(seen=status["time"], problems=status["problems"])

    # Only while the server can be read: a server that's off isn't missing backups
    now = datetime.now(MELBOURNE_TZ)
    checked = state.get("checked")
    server_on = checked and now - datetime.fromisoformat(checked) < timedelta(minutes=CHECK_INTERVAL_MINUTES * 2)
    if (server_on and now - datetime.fromisoformat(status["time"]) >= BACKUP_STALE
            and state.get("stale_told") != status["time"]):
        message = (f"⏳ *No backup since {_when(status['time'])}*\n"
                   "The server is on, but its daily backup hasn't run\\. "
                   "Check it's still listed in `crontab -l` on the server\\.")
        if await send_admin_alert(bot, message):
            _update_backup_state(stale_told=status["time"])
        else:
            logger.error("❌ Backup message couldn't be delivered, will retry next check")


async def check_update_reports(bot: Bot):
    """
    Scheduled check. Tells admins about each run that changed something, and about
    a problem once when it starts and once when it's fixed, not at every hourly retry.
    """
    for host, entry in (await refresh_reports()).items():
        report = entry["report"]
        # watch_requests() reports on an update an admin asked for
        if entry.get("seen") == report["time"] or entry.get("request"):
            continue

        told = entry.get("problems", [])
        new_problem = bool(report["problems"]) and report["problems"] != told
        fixed = bool(told) and not report["problems"]
        if new_problem or fixed or report["updated"] or report["packages"]:
            name = escape_md(host)
            if report["problems"]:
                title = f"❌ *Update problem on {name}*"
            elif fixed:
                title = f"✅ *Updates working again on {name}*"
            else:
                title = f"🔄 *Updated {name}*"
            lines = [title] + _details(report)
            if report["problems"]:
                lines.append("It will try again within the hour\\.")
            if not await send_admin_alert(bot, "\n".join(lines), silent=not new_problem):
                logger.error("❌ Update message couldn't be delivered, will retry next check")
                continue

        # Re-read: /updates may have saved a newer report while the message was sending
        state = load_state()
        state.setdefault(host, {"report": report}).update(seen=report["time"], problems=report["problems"])
        _save_state(state)

    await check_backup_status(bot)


# --- Update now ---

def _ready_machines(state: Dict) -> List[str]:
    """Machines that can take a request and aren't already updating"""
    return [e["machine"] for _, e in sorted(state.items()) if e.get("can_update") and not e.get("request")]


def update_keyboard(state: Dict) -> Optional[InlineKeyboardMarkup]:
    """A button for each machine that can be asked to update right now, and one for all of them"""
    rows = []
    if len(_ready_machines(state)) > 1:
        rows.append([InlineKeyboardButton("🔄 Update all", callback_data="updatenow_all")])
    for host, entry in sorted(state.items()):
        if entry.get("request"):
            rows.append([InlineKeyboardButton(f"⏳ Updating {host}…", callback_data=f"updatenow_{entry['machine']}")])
        elif entry.get("can_update"):
            rows.append([InlineKeyboardButton(f"🔄 Update {host} now", callback_data=f"updatenow_{entry['machine']}")])
    return InlineKeyboardMarkup(rows) if rows else None


async def request_updates(bot: Bot, choice: str, message=None) -> str:
    """
    Ask one machine, or "all" that are ready, to update. message is the one holding the
    buttons, refreshed when they finish. Returns what to tell the person who pressed.
    """
    machines = _ready_machines(load_state()) if choice == "all" else [choice]
    if not machines:
        return "⏳ There's nothing left to start. Send /updates to see how they're going."
    answers = await asyncio.gather(*(_request_update(bot, m, message) for m in machines))
    return "\n".join(answers)[:200]  # the most Telegram shows in a pop-up


async def _request_update(bot: Bot, machine: str, message) -> str:
    state = load_state()
    host = next((h for h, e in state.items() if e.get("machine") == machine), None)
    if not host:
        return "❌ I don't know that machine any more. Send /updates again."
    if state[host].get("request"):
        return f"⏳ {host} is already updating. I'll message you when it's done."

    # Saved first, so a second press or a restart of the bot can't lose track of it
    request_id = uuid.uuid4().hex
    state[host]["request"] = {"id": request_id, "asked": datetime.now(MELBOURNE_TZ).isoformat(), "messages": []}
    _show_progress_in(state[host]["request"], message)
    _save_state(state)
    try:
        await asyncio.to_thread(_ask_local if machine == "local" else _ask_server, request_id)
    except Exception as e:
        logger.error("❌ Couldn't ask %s to update: %s", host, e or type(e).__name__)
        state = load_state()
        state[host].pop("request", None)
        _save_state(state)
        if isinstance(e, PermissionError):
            return f"❌ I'm not allowed to ask {host} to update. Install auto-update there again."
        return f"❌ Couldn't reach {host}. It may be off."
    logger.info("🔄 Asked %s to update", host)
    start_watching(bot)
    return f"🔄 Updating {host}. I'll message you when it's done."


def _show_progress_in(request: Dict, message):
    if message:
        request.setdefault("messages", []).append([message.chat_id, message.message_id])


def track_message(message):
    """Refresh this /updates message too when the updates it shows as running finish"""
    state = load_state()
    running = [e["request"] for e in state.values() if e.get("request")]
    for request in running:
        _show_progress_in(request, message)
    if running:
        _save_state(state)


async def _refresh_messages(bot: Bot, messages: List):
    """Show the latest reports and buttons in /updates messages sent earlier"""
    state = load_state()
    for chat_id, message_id in messages:
        try:
            await bot.edit_message_text(
                format_updates(state), chat_id=chat_id, message_id=message_id,
                parse_mode=ParseMode.MARKDOWN_V2, reply_markup=update_keyboard(state)
            )
        except Exception as e:
            logger.warning("⚠️ Couldn't refresh an /updates message: %s", e)  # e.g. it was deleted


def start_watching(bot: Bot):
    """Watch for requested updates finishing. Also called at startup, as an update can restart the bot."""
    global _watcher
    if (_watcher is None or _watcher.done()) and any(e.get("request") for e in load_state().values()):
        _watcher = asyncio.create_task(watch_requests(bot))


async def watch_requests(bot: Bot):
    while True:
        machines = {e["machine"] for e in load_state().values() if e.get("request")}
        if not machines:
            return
        try:
            await check_requests(bot, machines)
        except Exception as e:
            logger.error("❌ Couldn't check on a requested update: %s", e)
        await asyncio.sleep(REQUEST_POLL_SECONDS)


async def check_requests(bot: Bot, machines):
    """Tell admins about each requested update that has finished, or never answered"""
    for host, entry in (await refresh_reports(machines)).items():
        request = entry.get("request")
        if not request:
            continue
        result = entry.get("result") or {}
        answered = request["id"] in result.get("ids", [])
        expired = datetime.now(MELBOURNE_TZ) - datetime.fromisoformat(request["asked"]) > REQUEST_TIMEOUT
        if not (answered or expired):
            continue

        outcome = result["result"] if answered else "no answer"
        text = _outcome_text(host, outcome, entry["report"])
        if not await send_admin_alert(bot, text) and not expired:
            continue  # try again on the next look

        state = load_state()
        state[host].pop("request", None)
        if outcome in ("done", "problems"):
            # Already told here, so the regular check needn't repeat it
            state[host].update(seen=entry["report"]["time"], problems=entry["report"]["problems"])
        _save_state(state)
        await _refresh_messages(bot, request.get("messages", []))


def _outcome_text(host: str, outcome: str, report: Dict) -> str:
    """How a requested update went, in MarkdownV2"""
    name = escape_md(host)
    if outcome == "done":
        details = _details(report)
        if not (report["updated"] or report["packages"]):
            details.insert(0, "Everything was already up to date")
        return "\n".join([f"✅ *Finished updating {name}*"] + details)
    if outcome == "problems":
        return "\n".join([f"❌ *Update problem on {name}*"] + _details(report)
                         + ["It will try again within the hour\\."])
    if outcome == "streams":
        return f"▶️ *Didn't update {name}*\nSomeone is watching Plex\\. Try again when they've finished\\."
    if outcome == "stopped":
        return f"🔌 *{name} shut down before it finished updating*\nIt will carry on next time it's on\\."
    if outcome == "no answer":
        return (f"❓ *No answer from {name}*\nI asked it to update 2 hours ago\\. If it's on, see what happened "
                "with `journalctl -u auto-update`\\.")
    return f"❌ *The update on {name} stopped unexpectedly*\nSee what happened with `journalctl -u auto-update`\\."
