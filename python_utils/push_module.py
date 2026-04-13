"""
push_module.py

Pushover push-notification service with background worker, retry logic,
exponential backoff, message splitting, and database persistence.

Provides both a convenience function and a builder pattern:

    from python_utils.push_module import push, PushBuilder

    # Simple
    push("Title", "Body text")

    # Builder
    PushBuilder("Title", "Body text").ttl(3600).send()
"""

import threading
import time
import atexit

import requests

from python_utils.log_module import log
from python_utils.db_module import execute, execute_non_query

MAX_CHARS = 1024
MAX_RETRIES = 3
BASE_DELAY = 1  # seconds


# ---------------------------------------------------------------------------
# Message storage
# ---------------------------------------------------------------------------

def _store_push_message(
    timestamp: int, token: str, user: str, ttl: int,
    message: str, title: str,
) -> None:
    """Insert a push message into the database for the worker to pick up."""
    try:
        execute_non_query(
            """
            INSERT INTO push (timestamp, token, user, ttl, message, title, failed)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (str(timestamp), token, user, str(ttl), message, title, "0"),
        )
    except Exception as e:
        log(f"Failed to store push message: {e}", level="error")


# ---------------------------------------------------------------------------
# Message splitting (newline-aware, from the Python version)
# ---------------------------------------------------------------------------

def _split_message(message: str) -> list[str]:
    """
    Split a message into chunks of at most MAX_CHARS characters.
    Prefers splitting on the last newline before the limit.
    """
    if len(message) <= MAX_CHARS:
        return [message]

    chunks: list[str] = []
    remaining = message

    while len(remaining) > MAX_CHARS:
        candidate = remaining[:MAX_CHARS]
        last_newline = candidate.rfind("\n")

        if last_newline != -1:
            split_point = last_newline + 1
            chunks.append(remaining[:split_point])
            remaining = remaining[split_point:]
        else:
            chunks.append(remaining[:MAX_CHARS])
            remaining = remaining[MAX_CHARS:]

    if remaining:
        chunks.append(remaining)

    return chunks


def _make_part_title(title: str, part: int, total: int) -> str:
    """Build a numbered title suffix, truncating if needed."""
    max_title_chars = 250  # Pushover's title limit
    suffix = f" (Message {part + 1}/{total})"

    if len(title) + len(suffix) > max_title_chars:
        max_title_length = max_title_chars - len(suffix)
        return f"{title[:max_title_length]}{suffix}"

    return f"{title}{suffix}"


# ---------------------------------------------------------------------------
# Sending with retry
# ---------------------------------------------------------------------------

def _send_push_with_retry(push_data: dict) -> tuple[bool, bool]:
    """
    Attempt to send a notification via the Pushover API with retries and
    exponential backoff.

    Returns:
        (sent, permanent_failure)
        - sent=True on success
        - permanent_failure=True when the API rejected the message (mark as failed)
        - Both False on connectivity issues (retry later)
    """
    last_exception = None
    attempt = 0
    delay = BASE_DELAY

    while attempt < MAX_RETRIES:
        try:
            response = requests.post(
                "https://api.pushover.net/1/messages.json",
                data={
                    "token": push_data["token"],
                    "user": push_data["user"],
                    "ttl": push_data["ttl"],
                    "message": push_data["message"],
                    "title": push_data["title"],
                    "timestamp": push_data["timestamp"],
                },
                headers={"Content-type": "application/x-www-form-urlencoded"},
            )
            response.raise_for_status()
            return (True, False)
        except requests.exceptions.RequestException as e:
            last_exception = e
            if isinstance(
                e, (requests.exceptions.ConnectionError, requests.exceptions.Timeout)
            ):
                log(
                    f"Connectivity issue on attempt {attempt + 1} for push "
                    f"'{push_data['title']}': {e}",
                    level="error",
                )
            else:
                log(
                    f"API error on attempt {attempt + 1} for push "
                    f"'{push_data['title']}': {e}",
                    level="error",
                )
            attempt += 1
            time.sleep(delay)
            delay *= 2

    if isinstance(
        last_exception,
        (requests.exceptions.ConnectionError, requests.exceptions.Timeout),
    ):
        return (False, False)

    return (False, True)


# ---------------------------------------------------------------------------
# Background worker
# ---------------------------------------------------------------------------

_stop_event = threading.Event()
_worker_thread: threading.Thread | None = None


def _push_worker() -> None:
    """
    Continuously poll the database for unsent push messages, send them via
    the Pushover API, and mark them as sent or failed.
    """
    sleep_interval = 0.1
    max_sleep = 5

    while not _stop_event.is_set():
        try:
            rows = execute(
                "SELECT rowid, timestamp, token, user, ttl, message, title, failed "
                "FROM push WHERE failed = '0' ORDER BY timestamp"
            )
            if rows:
                sleep_interval = 0.1
                for row in rows:
                    rowid, timestamp, token, user, ttl, message, title, failed = row
                    push_data = {
                        "token": token,
                        "user": user,
                        "ttl": ttl,
                        "message": message,
                        "title": title,
                        "timestamp": timestamp,
                    }
                    sent, permanent_failure = _send_push_with_retry(push_data)
                    if sent:
                        execute_non_query(
                            "DELETE FROM push WHERE rowid = ?", (rowid,)
                        )
                        log(f"Successfully sent push '{title}'.", level="debug")
                    elif permanent_failure:
                        execute_non_query(
                            "UPDATE push SET failed = '1' WHERE rowid = ?",
                            (rowid,),
                        )
                        log(
                            f"Failed to send push '{title}' after retries. "
                            f"Marked as failed.",
                            level="error",
                        )
                    else:
                        log(
                            f"Push '{title}' not sent due to connectivity "
                            f"issues. Will retry later.",
                            level="warning",
                        )
            else:
                sleep_interval = min(sleep_interval * 2, max_sleep)
        except Exception as e:
            log(f"Error in push worker: {e}", level="error")

        if _stop_event.is_set():
            break
        time.sleep(sleep_interval)

    log("Push worker shutting down.", level="debug")


# ---------------------------------------------------------------------------
# Init / shutdown
# ---------------------------------------------------------------------------

def _init_db() -> None:
    """Create the push table if it doesn't exist."""
    try:
        execute_non_query(
            """
            CREATE TABLE IF NOT EXISTS push (
                timestamp TEXT NOT NULL,
                token TEXT NOT NULL,
                user TEXT NOT NULL,
                ttl TEXT NOT NULL,
                message TEXT NOT NULL,
                title TEXT NOT NULL,
                failed TEXT NOT NULL
            )
            """
        )
    except Exception as e:
        log(f"Failed to initialize the push table: {e}", level="error")


def initialize() -> None:
    """Set up the database table and start the background push worker."""
    global _worker_thread
    _init_db()
    _worker_thread = threading.Thread(target=_push_worker, daemon=True)
    _worker_thread.start()
    log("Push worker initialized.", level="debug")


def shutdown_push_worker(timeout: float = 5.0) -> None:
    """Signal the push worker to stop and wait for it to finish."""
    _stop_event.set()
    if _worker_thread is not None:
        _worker_thread.join(timeout)
        if _worker_thread.is_alive():
            log("Push worker did not shutdown in time.", level="warning")
        else:
            log("Push worker shutdown complete.", level="debug")


# Safety net
atexit.register(shutdown_push_worker)


# ---------------------------------------------------------------------------
# Public API — convenience function
# ---------------------------------------------------------------------------

def push(
    title: str,
    message: str,
    timestamp: int | None = None,
    user_token: str | None = None,
    ttl: int = 86400,
) -> None:
    """
    Send a push notification.  Messages longer than 1024 characters are
    split on newline boundaries where possible.

    Args:
        title:      Notification title.
        message:    Notification body.
        timestamp:  Unix epoch (defaults to now).
        user_token: Override the default Pushover user key.
        ttl:        Time-to-live in seconds (default 86400 = 24h).
    """
    from python_utils.config_module import Config

    cfg = Config.get()
    po = cfg.get_subsection("Pushover", "notifications")
    token = po["token"]
    user_id = user_token or po["user"]
    ts = timestamp or int(time.time())

    chunks = _split_message(message)

    if len(chunks) == 1:
        _store_push_message(ts, token, user_id, ttl, message, title)
    else:
        total = len(chunks)
        for part, chunk in enumerate(chunks):
            part_title = _make_part_title(title, part, total)
            _store_push_message(ts + part, token, user_id, ttl, chunk, part_title)


# ---------------------------------------------------------------------------
# Public API — builder pattern (mirrors Rust PushBuilder)
# ---------------------------------------------------------------------------

class PushBuilder:
    """
    Builder for sending a push notification with optional overrides.

    Only title and message are required; token, user, ttl, and timestamp
    default to config values / current time.

    Usage:
        PushBuilder("Alert", "Disk full").ttl(3600).send()
    """

    def __init__(self, title: str, message: str):
        from python_utils.config_module import Config

        cfg = Config.get()
        po = cfg.get_subsection("Pushover", "notifications")

        self._title = title
        self._message = message
        self._timestamp: int = int(time.time())
        self._token: str = po["token"]
        self._user: str = po["user"]
        self._ttl: int = 86400

    def ttl(self, ttl: int) -> "PushBuilder":
        """Override TTL (seconds)."""
        self._ttl = ttl
        return self

    def timestamp(self, ts: int) -> "PushBuilder":
        """Override timestamp (Unix epoch)."""
        self._timestamp = ts
        return self

    def token(self, tok: str) -> "PushBuilder":
        """Override Pushover token."""
        self._token = tok
        return self

    def user(self, usr: str) -> "PushBuilder":
        """Override Pushover user."""
        self._user = usr
        return self

    def send(self) -> None:
        """Finalize and enqueue the push (with splitting)."""
        chunks = _split_message(self._message)
        total = len(chunks)

        for part, chunk in enumerate(chunks):
            if total > 1:
                part_title = _make_part_title(self._title, part, total)
            else:
                part_title = self._title

            _store_push_message(
                self._timestamp + part,
                self._token,
                self._user,
                self._ttl,
                chunk,
                part_title,
            )
