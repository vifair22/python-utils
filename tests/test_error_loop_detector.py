"""Tests for ErrorLoopDetector."""

import time
import pytest

from python_utils.error_loop_detector import (
    ErrorLoopDetector,
    _normalize_message,
    _error_identity,
)


class TestNormalizeMessage:
    def test_strips_hex_hashes(self):
        msg = "Failed for torrent AABBCCDD11223344"
        assert "<hex>" in _normalize_message(msg)

    def test_strips_timestamps(self):
        msg = "Error at 2026-04-14 18:03:05.698"
        assert "<timestamp>" in _normalize_message(msg)

    def test_strips_uuids(self):
        msg = "Task 550e8400-e29b-41d4-a716-446655440000 failed"
        assert "<uuid>" in _normalize_message(msg)

    def test_strips_memory_addresses(self):
        msg = "Object at 0x7fcd4bb5f890 error"
        assert "<addr>" in _normalize_message(msg)

    def test_preserves_plain_text(self):
        msg = "name 'remove_tracker' is not defined"
        assert _normalize_message(msg) == msg

    def test_mixed_normalization(self):
        msg = "Error for DEADBEEF at 2026-01-01 12:00:00"
        result = _normalize_message(msg)
        assert "DEADBEEF" not in result
        assert "2026-01-01" not in result


class TestErrorIdentity:
    def test_includes_type_name(self):
        identity = _error_identity(NameError("foo"))
        assert identity.startswith("NameError: ")

    def test_same_error_same_identity(self):
        e1 = NameError("name 'x' is not defined")
        e2 = NameError("name 'x' is not defined")
        assert _error_identity(e1) == _error_identity(e2)

    def test_different_type_different_identity(self):
        e1 = NameError("foo")
        e2 = ValueError("foo")
        assert _error_identity(e1) != _error_identity(e2)

    def test_variable_hex_normalized(self):
        e1 = RuntimeError("Hash AABB1122 failed")
        e2 = RuntimeError("Hash CCDD3344 failed")
        assert _error_identity(e1) == _error_identity(e2)


class TestReportBelowThreshold:
    def test_logs_each_error(self):
        logged = []
        detector = ErrorLoopDetector(threshold=5)

        # Patch log to capture calls — report() calls log() internally
        import python_utils.error_loop_detector as mod
        original_log = mod.log
        mod.log = lambda msg, level="info": logged.append((msg, level))

        try:
            for _ in range(4):
                detector.report(NameError("test"))
            assert len(logged) == 4
            assert all(level == "error" for _, level in logged)
        finally:
            mod.log = original_log


class TestReportAtThreshold:
    def test_fires_callback_at_threshold(self):
        callback_calls = []
        detector = ErrorLoopDetector(
            threshold=3,
            cooldown=0,
            on_loop_detected=lambda msg, count: callback_calls.append((msg, count)),
        )

        # Suppress log calls
        import python_utils.error_loop_detector as mod
        original_log = mod.log
        mod.log = lambda msg, level="info": None

        try:
            for _ in range(3):
                detector.report(NameError("test"))

            assert len(callback_calls) == 1
            assert callback_calls[0][1] == 3
            assert "NameError" in callback_calls[0][0]
        finally:
            mod.log = original_log


class TestCooldown:
    def test_suppresses_during_cooldown(self):
        logged = []
        detector = ErrorLoopDetector(
            threshold=2,
            cooldown=60,
            on_loop_detected=lambda msg, count: None,
        )

        import python_utils.error_loop_detector as mod
        original_log = mod.log
        mod.log = lambda msg, level="info": logged.append(msg)

        try:
            # Hit threshold
            detector.report(NameError("test"))
            detector.report(NameError("test"))

            # These should be suppressed
            detector.report(NameError("test"))
            detector.report(NameError("test"))
            detector.report(NameError("test"))

            # 1 normal log + 1 threshold log = 2 total
            assert len(logged) == 2
        finally:
            mod.log = original_log


class TestSuccess:
    def test_resets_state(self):
        logged = []
        callback_calls = []
        detector = ErrorLoopDetector(
            threshold=3,
            cooldown=60,
            on_loop_detected=lambda msg, count: callback_calls.append(count),
        )

        import python_utils.error_loop_detector as mod
        original_log = mod.log
        mod.log = lambda msg, level="info": logged.append(msg)

        try:
            # Build up count
            detector.report(NameError("test"))
            detector.report(NameError("test"))

            # Success resets
            detector.success()

            # Start fresh — should log normally again
            detector.report(NameError("test"))
            detector.report(NameError("test"))
            detector.report(NameError("test"))

            # Callback fires on the second sequence
            assert len(callback_calls) == 1
        finally:
            mod.log = original_log


class TestDifferentErrorResetsCount:
    def test_new_error_resets(self):
        callback_calls = []
        detector = ErrorLoopDetector(
            threshold=3,
            cooldown=0,
            on_loop_detected=lambda msg, count: callback_calls.append(count),
        )

        import python_utils.error_loop_detector as mod
        original_log = mod.log
        mod.log = lambda msg, level="info": None

        try:
            detector.report(NameError("error A"))
            detector.report(NameError("error A"))
            # Switch error — resets count
            detector.report(ValueError("error B"))
            detector.report(ValueError("error B"))
            # Neither hit threshold of 3
            assert len(callback_calls) == 0
        finally:
            mod.log = original_log
