"""
python_utils — Shared utility library for Python applications.

Provides database, logging, configuration, and push notification subsystems
with ordered initialization and graceful shutdown via AppGuard.

Usage:
    from python_utils import AppGuard
    from python_utils import log, log_to_db, set_log_level
    from python_utils import execute, execute_non_query
    from python_utils import Config, set_app_required_keys
    from python_utils import push, PushBuilder

    # In your main():
    guard = AppGuard.init()
    # ... application code ...
    guard.shutdown()

    # Or as a context manager:
    with AppGuard.init() as guard:
        ...
"""

import signal
import sys

# -- config_module --
from python_utils.config_module import Config, set_app_required_keys

# -- db_module --
from python_utils.db_module import (
    execute,
    execute_non_query,
    shutdown as shutdown_db,
    initialize as _init_db,
)

# -- log_module --
from python_utils.log_module import (
    log,
    log_to_db,
    set_log_level,
    get_log_level_string,
    clean_logs,
    shutdown_logger,
    log_stream,
    initialize as _init_log,
)

# -- push_module --
from python_utils.push_module import (
    push,
    PushBuilder,
    shutdown_push_worker,
    initialize as _init_push,
)


# ---------------------------------------------------------------------------
# AppGuard — ordered init / shutdown + signal handling
# ---------------------------------------------------------------------------

class AppGuard:
    """
    Orchestrates subsystem startup and graceful shutdown.

    Init order:  Config -> DB -> Logging -> Push
    Shutdown order:  Logger -> Push worker -> DB

    Mirrors the Rust AppGuard struct.
    """

    _instance: "AppGuard | None" = None

    def __init__(self):
        self._shutdown_called = False

    @classmethod
    def init(cls) -> "AppGuard":
        """
        Bring up all subsystems in order and install signal handlers.

        Returns the AppGuard instance (also usable as a context manager).
        """
        if cls._instance is not None:
            return cls._instance

        guard = cls()
        cls._instance = guard

        # 1. Config (triggers set_log_level)
        Config.get()

        # 2. Database
        _init_db()

        # 3. Logging (depends on DB)
        _init_log()

        # 4. Push notifications (depends on DB + Config)
        _init_push()

        # Install signal handlers for clean shutdown
        guard._install_signal_handlers()

        return guard

    def _install_signal_handlers(self) -> None:
        """Register SIGINT/SIGTERM handlers for graceful shutdown."""

        def _handler(signum, frame):
            sig_name = signal.Signals(signum).name
            print(f"\nReceived {sig_name}, shutting down…", file=sys.stderr)
            self.shutdown()
            sys.exit(0)

        signal.signal(signal.SIGINT, _handler)
        signal.signal(signal.SIGTERM, _handler)

    def shutdown(self) -> None:
        """Tear down subsystems in reverse order."""
        if self._shutdown_called:
            return
        self._shutdown_called = True

        shutdown_logger()
        shutdown_push_worker()
        shutdown_db()

    # Context-manager support
    def __enter__(self) -> "AppGuard":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.shutdown()

    def __del__(self):
        self.shutdown()
