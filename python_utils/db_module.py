"""
db_module.py

A thread-safe SQLite database manager that serializes all operations on a
dedicated worker thread.  Mirrors the Rust implementation's API while
preserving the Python version's active-task tracking and graceful shutdown.

Usage:
    from python_utils.db_module import execute, execute_non_query, shutdown

    rows = execute("SELECT * FROM my_table WHERE id = ?", (42,))
    affected = execute_non_query("INSERT INTO t (c) VALUES (?)", ("v",))
    shutdown()
"""

import sqlite3
import sys
import threading
import queue
import atexit
import time
from datetime import datetime
from pathlib import Path


# ---------------------------------------------------------------------------
# Task wrapper
# ---------------------------------------------------------------------------

class _Task:
    __slots__ = ("func", "args", "kwargs", "result_queue")

    def __init__(self, func, args, kwargs, result_queue):
        self.func = func
        self.args = args
        self.kwargs = kwargs
        self.result_queue = result_queue


# ---------------------------------------------------------------------------
# DbManager
# ---------------------------------------------------------------------------

class DbManager:
    """Runs a dedicated thread to process all database tasks."""

    def __init__(self, db_path: str, timeout: float = 30.0, shutdown_delay: float = 2.0):
        self.db_path = db_path
        self.timeout = timeout
        self.shutdown_delay = shutdown_delay
        self.task_queue: queue.Queue = queue.Queue()
        self.stop_event = threading.Event()
        self.connection: sqlite3.Connection | None = None
        self.active_tasks = 0
        self.task_lock = threading.Lock()
        self.shutdown_called = False
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        """Worker thread: open DB, process tasks, clean up."""
        try:
            self.connection = sqlite3.connect(self.db_path, timeout=self.timeout)
            self.connection.execute("PRAGMA journal_mode=WAL;")
        except sqlite3.Error as e:
            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
            print(f"{ts} - DB Manager failed to connect to SQLite database: {e}")
            sys.exit(1)

        while not self.stop_event.is_set() or not self.task_queue.empty():
            try:
                task = self.task_queue.get(timeout=0.1)
            except queue.Empty:
                continue

            # Sentinel for shutdown
            if task is None:
                self.task_queue.task_done()
                break

            with self.task_lock:
                self.active_tasks += 1

            try:
                result = task.func(self.connection, *task.args, **task.kwargs)
                task.result_queue.put((True, result))
            except Exception as e:
                task.result_queue.put((False, e))
            finally:
                with self.task_lock:
                    self.active_tasks -= 1
                self.task_queue.task_done()

        try:
            self.connection.close()
        except Exception as e:
            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
            print(f"{ts} - DB Manager failed to close connection properly: {e}")

    def submit_task(self, func, *args, **kwargs):
        """Package a task, enqueue it, and block until the result arrives."""
        if self.shutdown_called:
            raise RuntimeError("Database manager is shutting down")

        result_queue: queue.Queue = queue.Queue()
        task = _Task(func, args, kwargs, result_queue)
        self.task_queue.put(task)
        success, result = result_queue.get()
        if success:
            return result
        raise result

    def shutdown(self):
        """Shutdown with delay to allow other services to finish."""
        if self.shutdown_called:
            return

        self.shutdown_called = True

        # Wait for other services to finish their DB operations
        time.sleep(self.shutdown_delay)

        # Wait for any remaining active tasks
        while True:
            with self.task_lock:
                if self.active_tasks == 0:
                    break
            time.sleep(0.1)

        # Wait for queue to drain
        while not self.task_queue.empty():
            time.sleep(0.1)

        self.stop_event.set()
        self.task_queue.put(None)

        self.thread.join(timeout=10.0)

        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        if self.thread.is_alive():
            print(f"{ts} - Warning: DB thread didn't shut down cleanly within timeout")
        else:
            print(f"{ts} - DB Manager: Shutdown complete")


# ---------------------------------------------------------------------------
# Module-level singleton
# ---------------------------------------------------------------------------

_db_manager: DbManager | None = None


def initialize() -> None:
    """
    Create the DbManager singleton.  Reads db_name from the config and
    places the database file next to the consuming application's entry point.

    Must be called after config_module.Config has been initialized.
    """
    global _db_manager
    if _db_manager is not None:
        return

    from python_utils.config_module import Config

    cfg = Config.get()
    db_name = cfg.get_str("main", "database", "db_name")

    # Place the DB next to the running script (matches Rust: next to the exe)
    main_mod = sys.modules.get("__main__")
    if main_mod and hasattr(main_mod, "__file__") and main_mod.__file__:
        db_dir = Path(main_mod.__file__).resolve().parent
    else:
        db_dir = Path.cwd()

    db_path = db_dir / db_name
    _db_manager = DbManager(str(db_path))


def _get_manager() -> DbManager:
    if _db_manager is None:
        raise RuntimeError(
            "db_module not initialized — call AppGuard.init() or "
            "db_module.initialize() first"
        )
    return _db_manager


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def execute(query: str, params: tuple = ()) -> list:
    """
    Execute a SELECT query.  Returns the fetched rows.

    Args:
        query:  SQL query string.
        params: Parameters to bind.

    Returns:
        List of rows (tuples).
    """
    def _execute(conn, query, params):
        cursor = conn.execute(query, params)
        result = cursor.fetchall()
        cursor.close()
        return result

    return _get_manager().submit_task(_execute, query, params)


def execute_non_query(query: str, params: tuple = ()) -> int:
    """
    Execute an INSERT / UPDATE / DELETE query.  Commits and returns the
    number of affected rows.

    Args:
        query:  SQL query string.
        params: Parameters to bind.

    Returns:
        Number of rows affected.
    """
    def _execute_non_query(conn, query, params):
        cursor = conn.execute(query, params)
        conn.commit()
        rowcount = cursor.rowcount
        cursor.close()
        return rowcount

    return _get_manager().submit_task(_execute_non_query, query, params)


def shutdown() -> None:
    """Shut down the DB manager thread cleanly."""
    if _db_manager is not None:
        _db_manager.shutdown()


# Safety net
atexit.register(shutdown)
