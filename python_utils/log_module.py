"""
log_module.py

Dual-target logging: colored console output and asynchronous SQLite persistence.
Includes a live-streaming broadcaster, automatic 14-day log cleanup, and
calling-function detection.

Usage:
    from python_utils.log_module import log, log_to_db, shutdown_logger

    log("Server started")
    log("Connection failed", level="error")
    log_to_db("Background sync done")
"""

import inspect
import queue
import threading
import atexit
import time
import uuid
from datetime import datetime, timedelta
from typing import Literal

from colorama import Fore, Style

# ---------------------------------------------------------------------------
# Log levels
# ---------------------------------------------------------------------------

LOG_LEVELS = {
    "debug": 10,
    "info": 20,
    "warning": 30,
    "error": 40,
}

# Default until config_module updates it
_current_log_level = "debug"


def get_log_level(level: str) -> int:
    """Return the numeric value for a log level; unknown levels fall back to 0."""
    return LOG_LEVELS.get(level, 0)


def get_log_level_string() -> str:
    """Return the currently configured log level name."""
    return _current_log_level


def set_log_level(level: str) -> None:
    """Update the current log level dynamically (case-insensitive)."""
    global _current_log_level
    _current_log_level = level.lower()


# ---------------------------------------------------------------------------
# Live-log broadcaster
# ---------------------------------------------------------------------------

class LogStreamBroadcaster:
    """Minimal fan-out for live log streaming over WebSocket or similar."""

    def __init__(self, max_queue_size: int = 200):
        self.max_queue_size = max_queue_size
        self.subscribers: dict[str, queue.Queue] = {}
        self.lock = threading.Lock()

    def subscribe(self) -> tuple[str, queue.Queue]:
        """Register a subscriber and return (sub_id, queue)."""
        sub_id = str(uuid.uuid4())
        q: queue.Queue = queue.Queue(maxsize=self.max_queue_size)
        with self.lock:
            self.subscribers[sub_id] = q
        return sub_id, q

    def unsubscribe(self, sub_id: str) -> None:
        """Remove a subscriber; safe to call multiple times."""
        with self.lock:
            self.subscribers.pop(sub_id, None)

    def publish(self, record: dict) -> None:
        """Best-effort fan-out; drop silently on overflow / no subscribers."""
        with self.lock:
            subs_snapshot = list(self.subscribers.items())

        if not subs_snapshot:
            return

        for sub_id, q in subs_snapshot:
            try:
                q.put_nowait(record)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(record)
                except (queue.Empty, queue.Full):
                    self.unsubscribe(sub_id)


# Module-level broadcaster
log_stream = LogStreamBroadcaster()


# ---------------------------------------------------------------------------
# LogManager
# ---------------------------------------------------------------------------

class LogManager:
    """Coordinates console logging, database persistence, cleanup, and shutdown."""

    def __init__(self, shutdown_delay: float = 1.0):
        self.shutdown_delay = shutdown_delay
        self.log_queue: queue.Queue = queue.Queue()
        self.stop_log_worker = threading.Event()
        self.stop_cleanup_worker = threading.Event()
        self.active_log_tasks = 0
        self.active_cleanup_tasks = 0
        self.task_lock = threading.Lock()
        self.shutdown_called = False
        self._initialized = False

        # Worker threads — started lazily by initialize()
        self.log_worker_thread: threading.Thread | None = None
        self.log_cleanup_thread: threading.Thread | None = None

    # ------------------------------------------------------------------
    # Initialization (called by AppGuard or manually)
    # ------------------------------------------------------------------

    def initialize(self) -> None:
        """Create the logs table and start worker threads."""
        if self._initialized:
            return
        self._initialized = True

        self._init_db()

        self.log_worker_thread = threading.Thread(
            target=self._db_log_worker, daemon=True
        )
        self.log_cleanup_thread = threading.Thread(
            target=self._schedule_log_cleanup, daemon=True
        )
        self.log_worker_thread.start()
        self.log_cleanup_thread.start()

    def _init_db(self) -> None:
        """Ensure the SQLite logs table exists."""
        from python_utils.db_module import execute_non_query

        try:
            execute_non_query(
                """
                CREATE TABLE IF NOT EXISTS logs (
                    timestamp TEXT NOT NULL,
                    level TEXT NOT NULL,
                    calling_function TEXT NOT NULL,
                    message TEXT NOT NULL
                )
                """
            )
        except Exception as e:
            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
            print(f"{ts} - Failed to initialize the logs table: {e}")

    # ------------------------------------------------------------------
    # DB log worker
    # ------------------------------------------------------------------

    def _db_log_worker(self) -> None:
        """Background worker that drains the queue and writes log records to SQLite."""
        from python_utils.db_module import execute_non_query

        while not self.stop_log_worker.is_set() or not self.log_queue.empty():
            try:
                item = self.log_queue.get(timeout=0.1)
            except queue.Empty:
                continue

            if item is None:
                self.log_queue.task_done()
                break

            with self.task_lock:
                self.active_log_tasks += 1

            timestamp, level, calling_function, message = item
            try:
                execute_non_query(
                    """
                    INSERT INTO logs (timestamp, level, calling_function, message)
                    VALUES (?, ?, ?, ?)
                    """,
                    (timestamp, level, calling_function, message),
                )
                log_stream.publish({
                    "timestamp": timestamp,
                    "level": level,
                    "calling_function": calling_function,
                    "message": message,
                })
            except Exception as e:
                ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
                print(f"{ts} - Failed to log to database: {e}")
            finally:
                with self.task_lock:
                    self.active_log_tasks -= 1
                self.log_queue.task_done()

        if _current_log_level == "debug":
            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
            print(f"{ts} - Log worker shutting down.")

    # ------------------------------------------------------------------
    # Cleanup scheduler
    # ------------------------------------------------------------------

    def _schedule_log_cleanup(self) -> None:
        """Run an immediate cleanup, then schedule daily cleanups at midnight."""
        self._clean_logs()

        while not self.stop_cleanup_worker.is_set():
            now = datetime.now()
            tomorrow = now.date() + timedelta(days=1)
            midnight = datetime.combine(tomorrow, datetime.min.time())
            seconds_until_midnight = (midnight - now).total_seconds()

            if self.stop_cleanup_worker.wait(timeout=seconds_until_midnight):
                break

            if not self.stop_cleanup_worker.is_set():
                self._clean_logs()

    def _clean_logs(self) -> None:
        """Remove log rows older than 14 days and compact the database."""
        from python_utils.db_module import execute_non_query

        with self.task_lock:
            self.active_cleanup_tasks += 1

        try:
            today_midnight = datetime.now().replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            cutoff = today_midnight - timedelta(days=14)
            cutoff_str = cutoff.strftime("%Y-%m-%d %H:%M:%S.%f")

            rows_deleted = execute_non_query(
                "DELETE FROM logs WHERE timestamp < ?", (cutoff_str,)
            )
            self.log(f"{rows_deleted} log entries older than 14 days were deleted.")

            self.log("Running VACUUM to compact the database...")
            execute_non_query("VACUUM;")
            self.log("Database compacted successfully.")
        except Exception as e:
            self.log(f"Error during log cleanup: {e}", level="error")
        finally:
            with self.task_lock:
                self.active_cleanup_tasks -= 1

    # ------------------------------------------------------------------
    # Logging API (internal)
    # ------------------------------------------------------------------

    def log_to_db(
        self, timestamp: str, level: str, calling_function: str, message: str
    ) -> None:
        """Enqueue a log record for async DB storage, or print during shutdown."""
        if self.shutdown_called:
            print(f"[SHUTDOWN LOG] {timestamp} [{calling_function}] {message}")
            return

        try:
            self.log_queue.put((timestamp, level, calling_function, message))
        except Exception as e:
            print(f"{timestamp} - Failed to enqueue log to database: {e}")

    def log(
        self,
        message: str,
        level: Literal["info", "error", "warning", "debug"] = "info",
    ) -> None:
        """Print a timestamped, colored log message and enqueue for DB persistence."""
        if get_log_level(level.lower()) < get_log_level(_current_log_level):
            return

        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        stack = inspect.stack()
        calling_function = stack[2].function

        colors = {
            "error": Fore.RED,
            "warning": Fore.YELLOW,
            "debug": Fore.CYAN,
        }
        color = colors.get(level.lower(), "")

        print(
            f"{Style.BRIGHT}{Fore.BLUE}{timestamp}{Style.RESET_ALL} "
            f"{Style.BRIGHT}[{calling_function}]{Style.RESET_ALL} "
            f"{color}{message}{Style.RESET_ALL}"
        )

        self.log_to_db(timestamp, level, calling_function, message)

    # ------------------------------------------------------------------
    # Shutdown
    # ------------------------------------------------------------------

    def shutdown(self, timeout: float = 10.0) -> None:
        """Gracefully stop workers after pending tasks have been processed."""
        if self.shutdown_called:
            return

        self.shutdown_called = True

        # Wait for other services to finish
        time.sleep(self.shutdown_delay)

        # Stop cleanup scheduler first
        self.stop_cleanup_worker.set()

        # Wait for active cleanup tasks
        while True:
            with self.task_lock:
                if self.active_cleanup_tasks == 0:
                    break
            time.sleep(0.1)

        # Wait for active log tasks
        while True:
            with self.task_lock:
                if self.active_log_tasks == 0:
                    break
            time.sleep(0.1)

        # Drain queue
        while not self.log_queue.empty():
            time.sleep(0.1)

        # Signal shutdown
        self.stop_log_worker.set()
        self.log_queue.put(None)

        if self.log_worker_thread and self.log_worker_thread.is_alive():
            self.log_worker_thread.join(timeout=timeout)
            if self.log_worker_thread.is_alive():
                ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
                print(
                    f"{ts} - Warning: Log worker didn't shut down cleanly "
                    f"within timeout"
                )

        if self.log_cleanup_thread and self.log_cleanup_thread.is_alive():
            self.log_cleanup_thread.join(timeout=timeout)
            if self.log_cleanup_thread.is_alive():
                ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
                print(
                    f"{ts} - Warning: Log cleanup thread didn't shut down "
                    f"cleanly within timeout"
                )

        if _current_log_level == "debug":
            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
            print(f"{ts} - Logger shutdown complete.")


# ---------------------------------------------------------------------------
# Module-level singleton
# ---------------------------------------------------------------------------

_log_manager = LogManager()


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def initialize() -> None:
    """Start the log workers.  Must be called after db_module.initialize()."""
    _log_manager.initialize()
    _log_manager.log("Logger worker initialized", level="debug")


def log_to_db(
    message: str, level: Literal["info", "error", "warning", "debug"] = "info"
) -> None:
    """
    Queue a log record for database storage without printing to stdout.

    Uses the same filtering rules as log(): messages below the configured
    log level are skipped silently.
    """
    if get_log_level(level.lower()) < get_log_level(_current_log_level):
        return

    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    stack = inspect.stack()
    calling_function = stack[1].function

    _log_manager.log_to_db(timestamp, level, calling_function, message)


def log(
    message: str, level: Literal["info", "error", "warning", "debug"] = "info"
) -> None:
    """
    Print a timestamped, colored log message and queue it for DB storage.

    Args:
        message: The log message to display and store.
        level:   Severity — "info" (default), "error" (red), "warning"
                 (yellow), or "debug" (cyan).
    """
    _log_manager.log(message, level)


def clean_logs() -> None:
    """Immediately run the log cleanup routine that prunes entries older than 14 days."""
    _log_manager._clean_logs()


def shutdown_logger(timeout: float = 10.0) -> None:
    """Signal the logger to shut down and wait for workers to finish."""
    _log_manager.shutdown(timeout)


# Safety net
atexit.register(shutdown_logger)
