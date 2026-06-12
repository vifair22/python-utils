"""
db_module.py

A thread-safe SQLite database manager that serializes all operations on a
dedicated worker thread.  Includes a migration runner with savepoint-per-
migration rollback, SHA256 checksumming, and two-tier support (library
migrations internal to python-utils + app-level migrations).

Usage:
    from python_utils.db_module import execute, execute_non_query, shutdown

    rows = execute("SELECT * FROM my_table WHERE id = ?", (42,))
    affected = execute_non_query("INSERT INTO t (c) VALUES (?)", ("v",))
    shutdown()
"""

import hashlib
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

    def run_migrations(self, migrations_dir: str, prefix: str = "") -> None:
        """
        Apply pending SQL migrations from a directory.

        Each migration file is named NNN_description.sql and applied in lexical
        order.  Already-applied migrations are verified by SHA256 checksum; a
        mismatch aborts startup.

        Execution model:
          1. BEGIN outer transaction
          2. For each unapplied migration:
             a. SAVEPOINT migration_NNN
             b. Execute SQL
             c. Record in system_migrations (filename, checksum)
             d. RELEASE SAVEPOINT
             e. On failure: ROLLBACK TO SAVEPOINT → ROLLBACK outer → abort
          3. COMMIT after all migrations succeed

        Args:
            migrations_dir: Path to the directory containing .sql files.
            prefix: Optional namespace prefix for filenames in the tracking
                    table (e.g. "_lib/" for library-internal migrations).
        """
        def _run(conn: sqlite3.Connection, migrations_dir: str, prefix: str):
            mig_path = Path(migrations_dir)
            if not mig_path.is_dir():
                return

            # Collect and sort migration files
            files = sorted(
                f for f in mig_path.iterdir()
                if f.is_file() and f.suffix == ".sql"
            )
            if not files:
                return

            # Ensure tracking table exists (outside the migration transaction)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS system_migrations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    filename TEXT NOT NULL UNIQUE,
                    checksum TEXT NOT NULL,
                    applied_at TEXT NOT NULL DEFAULT (datetime('now'))
                )
            """)
            conn.commit()

            # Load already-applied migrations
            cursor = conn.execute(
                "SELECT filename, checksum FROM system_migrations ORDER BY filename"
            )
            applied = {row[0]: row[1] for row in cursor.fetchall()}
            cursor.close()

            # Determine if this is a bootstrap scenario: app tables exist but
            # no system_migrations records for this prefix yet
            prefix_applied = {k: v for k, v in applied.items() if k.startswith(prefix)}
            has_existing_tables = False
            if not prefix_applied and prefix == "":
                # Check if any user tables exist (beyond internal/tracking tables)
                cursor = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name NOT IN ('system_migrations', 'sqlite_sequence')"
                )
                has_existing_tables = len(cursor.fetchall()) > 0
                cursor.close()

            # Begin the migration batch
            conn.execute("BEGIN")
            try:
                for f in files:
                    content = f.read_text(encoding="utf-8")
                    checksum = hashlib.sha256(content.encode("utf-8")).hexdigest()
                    tracked_name = f"{prefix}{f.name}"

                    existing_checksum = applied.get(tracked_name)
                    if existing_checksum is not None:
                        if existing_checksum != checksum:
                            raise RuntimeError(
                                f"Migration checksum mismatch for {tracked_name}. "
                                f"Expected {existing_checksum}, got {checksum}."
                            )
                        continue  # Already applied, checksum matches

                    # Bootstrap: if this is the baseline migration (first file)
                    # and tables already exist, record it without executing
                    is_baseline = (f == files[0] and has_existing_tables
                                   and not prefix_applied)
                    savepoint_name = f"migration_{f.stem}"

                    conn.execute(f"SAVEPOINT {savepoint_name}")
                    try:
                        if is_baseline:
                            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
                            print(
                                f"{ts} - Migration: bootstrapping {tracked_name} "
                                f"(tables already exist)"
                            )
                        else:
                            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
                            print(f"{ts} - Migration: applying {tracked_name}")
                            # Execute statements individually to preserve
                            # the active transaction -- executescript() would
                            # implicitly COMMIT and break our savepoints. Strip
                            # full-line comments from each chunk first, so a
                            # statement preceded by a comment line still runs
                            # (otherwise the whole chunk is skipped as a comment).
                            for statement in content.split(";"):
                                stmt = "\n".join(
                                    ln for ln in statement.splitlines()
                                    if not ln.strip().startswith("--")
                                ).strip()
                                if stmt:
                                    conn.execute(stmt)

                        conn.execute(
                            "INSERT INTO system_migrations (filename, checksum) "
                            "VALUES (?, ?)",
                            (tracked_name, checksum),
                        )
                        conn.execute(f"RELEASE SAVEPOINT {savepoint_name}")
                    except Exception as e:
                        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
                        print(
                            f"{ts} - Migration FAILED: {tracked_name}: {e}"
                        )
                        conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint_name}")
                        raise RuntimeError(
                            f"Migration {tracked_name} failed: {e}"
                        ) from e

                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass  # Already rolled back by savepoint handler
                raise

        self.submit_task(_run, migrations_dir, prefix)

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


def run_migrations(migrations_dir: str, prefix: str = "") -> None:
    """
    Apply pending migrations from the given directory.

    Args:
        migrations_dir: Path to the directory containing .sql files.
        prefix: Namespace prefix for tracking (e.g. "_lib/" for internal).
    """
    _get_manager().run_migrations(migrations_dir, prefix)


def shutdown() -> None:
    """Shut down the DB manager thread cleanly."""
    if _db_manager is not None:
        _db_manager.shutdown()


# Safety net
atexit.register(shutdown)
