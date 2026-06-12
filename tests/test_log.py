"""Regression: log() before initialize() must not hang shutdown.

Before the fix, LogManager.shutdown() spun forever on `while not log_queue.empty()`
when no worker thread had been started to drain a record enqueued by an early log().
"""

import threading

from python_utils.log_module import LogManager


def test_shutdown_does_not_hang_when_uninitialized():
    lm = LogManager(shutdown_delay=0.0)
    lm.log("queued before initialize()", level="debug")  # enqueues, no worker running

    done = threading.Event()

    def _shutdown():
        lm.shutdown(timeout=2.0)
        done.set()

    t = threading.Thread(target=_shutdown, daemon=True)
    t.start()
    assert done.wait(timeout=5.0), "shutdown() hung on an undrained queue"


def test_shutdown_idempotent_when_uninitialized():
    lm = LogManager(shutdown_delay=0.0)
    lm.shutdown()
    lm.shutdown()  # second call is a no-op, must not raise
