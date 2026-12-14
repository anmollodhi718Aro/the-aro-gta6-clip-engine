"""Tests for backend.app.terminal_report (PR #386 terminal-report port)."""

from __future__ import annotations

import json
import math
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.app.terminal_report import (  # noqa: E402
    TerminalReportError,
    reserve_terminal_report,
    strict_json_text,
)

RUNNING = {"status": "RUNNING", "run_id": "abc123", "upload_performed": False}


class StrictJsonTextTests(unittest.TestCase):
    def test_round_trips_and_ends_with_newline(self) -> None:
        text = strict_json_text({"status": "RENDERED", "seconds": 6.0})
        self.assertTrue(text.endswith("\n"))
        self.assertEqual(json.loads(text), {"status": "RENDERED", "seconds": 6.0})

    def test_rejects_non_finite_anywhere(self) -> None:
        for bad in (math.nan, math.inf, -math.inf):
            with self.assertRaises(ValueError):
                strict_json_text({"nested": [{"value": bad}]})

    def test_rejects_non_mapping_and_unserializable(self) -> None:
        with self.assertRaises(TypeError):
            strict_json_text([("status", "RUNNING")])  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            strict_json_text({"value": object()})


class ReserveAndFinishTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.report_path = self.dir / "run.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_reserve_persists_running_then_finish_replaces_it(self) -> None:
        with reserve_terminal_report(self.report_path, RUNNING) as reservation:
            self.assertEqual(json.loads(self.report_path.read_text()), RUNNING)
            written = reservation.finish({**RUNNING, "status": "RENDERED"})
        self.assertEqual(written, self.report_path)
        self.assertEqual(json.loads(self.report_path.read_text())["status"], "RENDERED")
        self.assertFalse(
            (self.dir / "run.json.terminal-fallback.json").exists()
        )

    def test_existing_report_is_never_overwritten(self) -> None:
        self.report_path.write_text('{"status": "OLD"}\n')
        with self.assertRaises(FileExistsError):
            reserve_terminal_report(self.report_path, RUNNING)
        self.assertEqual(json.loads(self.report_path.read_text()), {"status": "OLD"})

    def test_report_path_must_not_alias_protected_paths(self) -> None:
        source = self.dir / "source.mp4"
        source.write_bytes(b"media")
        with self.assertRaises(TerminalReportError):
            reserve_terminal_report(source, RUNNING, protected_paths=(source,))
        self.assertEqual(source.read_bytes(), b"media")

    def test_non_finite_initial_report_creates_no_file(self) -> None:
        with self.assertRaises(ValueError):
            reserve_terminal_report(self.report_path, {"seconds": math.inf})
        self.assertFalse(self.report_path.exists())

    def test_finish_twice_is_rejected(self) -> None:
        with reserve_terminal_report(self.report_path, RUNNING) as reservation:
            reservation.finish({**RUNNING, "status": "FAIL"})
            with self.assertRaises(TerminalReportError):
                reservation.finish({**RUNNING, "status": "FAIL"})

    def test_non_finite_terminal_preserves_running_and_writes_fallback(self) -> None:
        with reserve_terminal_report(self.report_path, RUNNING) as reservation:
            with self.assertRaises(TerminalReportError) as ctx:
                reservation.finish({"status": "RENDERED", "seconds": math.nan})
        fallback = ctx.exception.fallback_path
        self.assertIsNotNone(fallback)
        # Primary stays the trustworthy RUNNING record.
        self.assertEqual(json.loads(self.report_path.read_text()), RUNNING)
        failure = json.loads(fallback.read_text())
        self.assertEqual(failure["status"], "FAIL")
        self.assertTrue(failure["terminal_report_serialization_failed"])
        self.assertEqual(failure["render_result_status"], "RENDERED")
        self.assertTrue(failure["output_inspection_required"])

    def test_replaced_report_path_goes_to_exclusive_fallback(self) -> None:
        reservation = reserve_terminal_report(self.report_path, RUNNING)
        try:
            # Another actor replaces the pathname mid-run.
            self.report_path.unlink()
            self.report_path.write_text('{"status": "OTHER"}\n')
            with self.assertRaises(TerminalReportError) as ctx:
                reservation.finish({**RUNNING, "status": "RENDERED"})
        finally:
            reservation.close()
        fallback = ctx.exception.fallback_path
        self.assertIsNotNone(fallback)
        self.assertEqual(json.loads(fallback.read_text())["status"], "RENDERED")
        # The other actor's file was not overwritten.
        self.assertEqual(json.loads(self.report_path.read_text()), {"status": "OTHER"})

    def test_existing_fallback_is_never_overwritten(self) -> None:
        fallback = self.dir / "run.json.terminal-fallback.json"
        fallback.write_text('{"status": "OLD-FALLBACK"}\n')
        reservation = reserve_terminal_report(self.report_path, RUNNING)
        try:
            self.report_path.unlink()
            self.report_path.write_text('{"status": "OTHER"}\n')
            with self.assertRaises(TerminalReportError):
                reservation.finish({**RUNNING, "status": "RENDERED"})
        finally:
            reservation.close()
        self.assertEqual(
            json.loads(fallback.read_text()), {"status": "OLD-FALLBACK"}
        )

    def test_fallback_must_not_alias_protected_path(self) -> None:
        protected = self.dir / "run.json.terminal-fallback.json"
        reservation = reserve_terminal_report(
            self.report_path, RUNNING, protected_paths=(protected,)
        )
        try:
            self.report_path.unlink()
            self.report_path.write_text('{"status": "OTHER"}\n')
            with self.assertRaises(TerminalReportError):
                reservation.finish({**RUNNING, "status": "RENDERED"})
        finally:
            reservation.close()
        self.assertFalse(protected.exists())


if __name__ == "__main__":
    unittest.main()
