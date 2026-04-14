"""
Error loop detector for long-running daemon main loops.

Tracks consecutive identical errors and fires a callback when the same
error repeats beyond a configurable threshold. Suppresses log spam
during a cooldown period after notification.

Usage:
    from python_utils.error_loop_detector import ErrorLoopDetector

    detector = ErrorLoopDetector(
        threshold=5,
        cooldown=300,
        on_loop_detected=lambda msg, count: notify(msg, count),
    )

    while True:
        try:
            do_work()
            detector.success()
        except Exception as e:
            detector.report(e)
"""

import re
import time
from typing import Callable, Optional

from python_utils.log_module import log


# Patterns to strip from error messages so that variable parts
# (hashes, timestamps, UUIDs, memory addresses) don't prevent matching.
_NORMALIZERS = [
    # Order matters: more specific patterns first to avoid partial replacement
    (re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"), "<uuid>"),
    (re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?"), "<timestamp>"),
    (re.compile(r"0x[0-9a-fA-F]+"), "<addr>"),              # memory addresses
    (re.compile(r"\b[0-9a-fA-F]{8,}\b"), "<hex>"),          # hex hashes (last — most greedy)
]


def _normalize_message(msg: str) -> str:
    """Strip variable parts from an error message for stable comparison."""
    for pattern, replacement in _NORMALIZERS:
        msg = pattern.sub(replacement, msg)
    return msg


def _error_identity(exc: Exception) -> str:
    """Build a stable identity string from an exception."""
    return f"{type(exc).__name__}: {_normalize_message(str(exc))}"


class ErrorLoopDetector:
    """
    Detects repeating errors and fires a callback when the same error
    exceeds a threshold of consecutive occurrences.

    Args:
        threshold:  Consecutive identical errors before triggering.
        cooldown:   Seconds to suppress after triggering (0 = no cooldown).
        on_loop_detected: Callback(message, count) fired at threshold.
                          Defaults to logging at error level.
    """

    def __init__(
        self,
        threshold: int = 5,
        cooldown: int = 300,
        on_loop_detected: Optional[Callable[[str, int], None]] = None,
    ):
        self._threshold = threshold
        self._cooldown = cooldown
        self._on_loop_detected = on_loop_detected or self._default_callback
        self._last_identity: str = ""
        self._last_message: str = ""
        self._count: int = 0
        self._suppressed_until: float = 0

    @staticmethod
    def _default_callback(message: str, count: int) -> None:
        log(f"Repeating error detected ({count}x): {message}", level="error")

    def report(self, exc: Exception) -> None:
        """
        Report an exception from the main loop.

        Below threshold: logs the error normally.
        At threshold: logs, fires the callback, starts cooldown.
        During cooldown: suppresses (silent).
        """
        now = time.time()
        identity = _error_identity(exc)
        raw_message = f"{type(exc).__name__}: {exc}"

        if identity == self._last_identity:
            self._count += 1
        else:
            self._last_identity = identity
            self._last_message = raw_message
            self._count = 1
            self._suppressed_until = 0

        # In cooldown — suppress
        if now < self._suppressed_until:
            return

        if self._count < self._threshold:
            log(f"main loop: unhandled {raw_message}", level="error")
        elif self._count == self._threshold:
            log(f"main loop: repeating error ({self._count}x): {raw_message}", level="error")
            self._on_loop_detected(raw_message, self._count)
            self._suppressed_until = now + self._cooldown

    def success(self) -> None:
        """Reset the detector after a successful loop iteration."""
        self._last_identity = ""
        self._last_message = ""
        self._count = 0
        self._suppressed_until = 0
