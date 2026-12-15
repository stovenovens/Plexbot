"""
Logging setup and configuration
Handles log file management and shutdown logging
"""

import logging
import os
import atexit
import signal
from datetime import date, datetime, timedelta
from logging.handlers import BaseRotatingHandler
from pathlib import Path
from zoneinfo import ZoneInfo


def _local_tz():
    """Timezone from the TIMEZONE env var (same as config.py), falling back to Melbourne."""
    try:
        return ZoneInfo(os.getenv("TIMEZONE", "Australia/Melbourne"))
    except Exception:
        return ZoneInfo("Australia/Melbourne")


# Days of old log files to keep alongside today's bot.log
LOG_RETENTION_DAYS = 30


class DailyFileHandler(BaseRotatingHandler):
    """
    Appends to bot.log and, at local midnight, renames it to bot-YYYY-MM-DD.log
    and deletes files past the retention period.

    The standard TimedRotatingFileHandler isn't used because it goes by system
    time, which is UTC in the Docker container, so days would split mid-morning.
    """

    def __init__(self, filename):
        self.path = Path(filename)
        # A file left by an earlier run belongs to the day it was last written
        if self.path.exists():
            self.day = self._local_day(self.path.stat().st_mtime)
        else:
            self.day = datetime.now(_local_tz()).date()
        super().__init__(filename, mode='a', encoding='utf-8')

    @staticmethod
    def _local_day(timestamp) -> date:
        return datetime.fromtimestamp(timestamp, _local_tz()).date()

    def shouldRollover(self, record) -> bool:
        return self._local_day(record.created) > self.day

    def doRollover(self):
        if self.stream:
            self.stream.close()
            self.stream = None
        today = datetime.now(_local_tz()).date()
        try:
            if self.path.exists():
                os.replace(self.path, self.path.with_name(f"{self.path.stem}-{self.day}{self.path.suffix}"))
            self._delete_old(today)
        finally:
            # Keep logging to bot.log even if the rename or cleanup failed
            self.day = today
            self.stream = self._open()

    def _delete_old(self, today: date):
        cutoff = today - timedelta(days=LOG_RETENTION_DAYS)
        prefix = f"{self.path.stem}-"
        for old in self.path.parent.glob(f"{prefix}*{self.path.suffix}"):
            try:
                if date.fromisoformat(old.stem[len(prefix):]) < cutoff:
                    old.unlink()
            except ValueError:
                pass  # Not one of our dated files


def setup_logging():
    """Setup logging to a daily file, kept for LOG_RETENTION_DAYS"""
    
    # Create formatter
    formatter = logging.Formatter(
        '%(asctime)s - %(name)s - %(levelname)s - %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S'
    )
    # Log timestamps in the configured timezone (the Docker container runs in UTC)
    formatter.converter = lambda ts: datetime.fromtimestamp(ts, _local_tz()).timetuple()
    
    # Root logger configuration
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    
    # Remove any existing handlers to avoid duplicates
    for handler in root_logger.handlers[:]:
        root_logger.removeHandler(handler)
    
    # Ensure logs directory exists
    log_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'logs')
    os.makedirs(log_dir, exist_ok=True)
    log_file = os.path.join(log_dir, 'bot.log')

    # Survives restarts, so problems can be traced back over previous sessions
    file_handler = DailyFileHandler(log_file)
    file_handler.setLevel(logging.INFO)
    file_handler.setFormatter(formatter)
    
    # Console handler
    console_handler = logging.StreamHandler()
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(formatter)
    
    # Add handlers to root logger
    root_logger.addHandler(file_handler)
    root_logger.addHandler(console_handler)
    
    # Suppress noisy third-party loggers
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("telegram").setLevel(logging.WARNING)
    logging.getLogger("paramiko").setLevel(logging.WARNING)
    logging.getLogger("apscheduler").setLevel(logging.INFO)  # Keep scheduler logs
    # ...but not two lines for every job run. Missed and failed jobs still show.
    logging.getLogger("apscheduler.executors").setLevel(logging.WARNING)
    
    # Log startup message with session info
    melbourne_time = datetime.now(_local_tz())
    logging.info("=" * 60)
    logging.info("🤖 PLEX BOT SESSION START")
    logging.info("🕐 Session started: %s", melbourne_time.strftime('%Y-%m-%d %H:%M:%S %Z'))
    logging.info("📁 Log file: %s", log_file)
    logging.info("📝 Older logs are kept for %d days as bot-YYYY-MM-DD.log", LOG_RETENTION_DAYS)
    logging.info("=" * 60)
    
    # Setup shutdown logging
    _setup_shutdown_handlers()

def _setup_shutdown_handlers():
    """Setup handlers for clean shutdown logging"""
    
    def log_shutdown():
        melbourne_time = datetime.now(_local_tz())
        logging.info("=" * 60)
        logging.info("🛑 PLEX BOT SESSION END")
        logging.info("🕐 Session ended: %s", melbourne_time.strftime('%Y-%m-%d %H:%M:%S %Z'))
        logging.info("📊 Session duration logged above")
        logging.info("=" * 60)

    # Register shutdown handlers
    atexit.register(log_shutdown)
    signal.signal(signal.SIGTERM, lambda signum, frame: log_shutdown())
    signal.signal(signal.SIGINT, lambda signum, frame: log_shutdown())
