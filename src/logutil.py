"""Per-day gather logging: daily files, rotation, on/off (stdlib only).

Everything takes explicit paths/dates so callers (and tests) never need the
network or the real repo dir. Log lines are append-only, UTC-stamped at
second resolution, one per line:

    2026-12-29T18:04:11Z INFO gather <message>

Logging is strictly best-effort: a write failure must never break a gather
run, so log_line swallows OSError/ValueError and warns on stderr at most
once per process.
"""
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent  # repo root (this file lives in src/)
LOG_DIR = REPO_DIR / "logs"
DEFAULT_RETENTION_DAYS = 7

# The only names rotation may touch: exactly YYYY-MM-DD.log
LOG_FILE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.log$")

# At most one stderr warning per process, no matter how many writes fail.
_warned = False


def _local_date(day_date):
    """Wall-clock DATE of day_date in LOCAL time, accepting a date or a
    (naive or aware) datetime. Matches how bot.py names its reports:
    datetime.now().strftime("%Y-%m-%d")."""
    if isinstance(day_date, datetime):
        if day_date.tzinfo is not None:
            day_date = day_date.astimezone()
        return day_date.date()
    return day_date


def log_enabled(app_config):
    """True unless config.yaml explicitly turns logging off. Missing key,
    non-dict config, or an unreadable value all default to True."""
    if not isinstance(app_config, dict) or "logging" not in app_config:
        return True
    value = app_config["logging"]
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() not in ("false", "no", "off", "0")
    return True


def retention_days(app_config, default=DEFAULT_RETENTION_DAYS):
    """int days from log_retention_days; falls back to `default` on
    missing/garbage and clamps negatives to 0."""
    value = app_config.get("log_retention_days") if isinstance(app_config, dict) else None
    try:
        days = int(value)
    except (TypeError, ValueError):
        return default
    return max(0, days)


def daily_log_path(log_dir, day_date):
    """logs/YYYY-MM-DD.log for the LOCAL date of day_date. Two runs the same
    day append to the same file."""
    return Path(log_dir) / "{}.log".format(_local_date(day_date).strftime("%Y-%m-%d"))


def log_line(log_dir, level, message, now_dt=None):
    """Append one newline-terminated `<utc-ts>Z <LEVEL> gather <message>` line,
    creating logs/ lazily. Never raises: OSError/ValueError are swallowed
    with at most one stderr warning."""
    global _warned
    try:
        now = now_dt or datetime.now(timezone.utc)
        stamp = now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        path = daily_log_path(log_dir, now)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write("{} {} gather {}\n".format(stamp, level, message))
    except (OSError, ValueError) as exc:
        if not _warned:
            _warned = True
            print("warning: could not write gather log line: {}".format(
                type(exc).__name__), file=sys.stderr)


def rotate_logs(log_dir, retention_days, today=None):
    """Delete per-day log files older than `today - retention_days`.

    Only entries whose name is exactly YYYY-MM-DD.log are considered; every
    other name (notes.txt, subdirs, symlinks) is ignored without crashing.
    Returns the list of removed paths. retention_days == 0 keeps only today.
    """
    removed = []
    log_dir = Path(log_dir)
    if not log_dir.is_dir():
        return removed
    today = _local_date(today or datetime.now())
    # Compare calendar dates, not wall-clock times: retention 0 must keep
    # today's file, and a file dated exactly today-retention survives.
    cutoff = today - timedelta(days=retention_days)
    for entry in sorted(log_dir.iterdir()):
        match = LOG_FILE_RE.match(entry.name)
        if not match:
            continue
        try:
            file_date = datetime.strptime(match.group(1), "%Y-%m-%d").date()
        except ValueError:
            continue  # e.g. 2026-13-99.log: not a real date, leave it alone
        if not file_date < cutoff:
            continue
        if entry.is_symlink() or not entry.is_file():
            continue  # never chase links or delete directories
        try:
            entry.unlink()
            removed.append(entry)
        except OSError:
            continue
    return removed


class GatherLogger:
    """Binds a log dir + enabled flag. .info/.error append lines; .close() is
    a no-op. When disabled it is a pure no-op and must NOT create the logs/
    directory."""

    def __init__(self, log_dir, enabled=True, now_fn=None):
        self._log_dir = Path(log_dir)
        self._enabled = bool(enabled)
        # Injectable clock (callable -> datetime) for deterministic tests.
        self._now_fn = now_fn

    def _now(self):
        return self._now_fn() if self._now_fn is not None else None

    def info(self, message):
        if self._enabled:
            log_line(self._log_dir, "INFO", message, self._now())

    def error(self, message):
        if self._enabled:
            log_line(self._log_dir, "ERROR", message, self._now())

    def close(self):
        pass
