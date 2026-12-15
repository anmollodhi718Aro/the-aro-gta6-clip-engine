import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.app import single_clip  # noqa: E402


CSV = (
    "source_id,start_seconds,end_seconds,duration_seconds,renderable\n"
    "src-1,1.0,4.0,3.0,true\n"
    "src-2,0.0,2.0,2.0,false\n"
)


class SingleClipTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.csv = self.root / "candidates.csv"
        self.csv.write_text(CSV, encoding="utf-8")
        self.source = self.root / "source.mp4"
        self.source.write_bytes(b"fake-source-bytes")
        self.output = self.root / "clip.mp4"
        self.report = self.root / "report.json"

    def tearDown(self):
        self.tmp.cleanup()

    def run_clip(self, **kwargs):
        return single_clip.run_single_clip(
            self.csv, 1, self.source, self.output, self.report, **kwargs
        )

    def read_report(self):
        return json.loads(self.report.read_text(encoding="utf-8"))

    def test_dry_run_is_default_and_renders_nothing(self):
        with mock.patch.object(single_clip, "render_clip") as render:
            result = self.run_clip()
        render.assert_not_called()
        self.assertEqual(result["status"], "DRY_RUN")
        self.assertFalse(result["rendered"])
        self.assertFalse(result["upload_approved"])
        self.assertFalse(self.output.exists())
        self.assertEqual(self.read_report()["status"], "DRY_RUN")

    def test_execute_without_rights_fails_and_reports_failed(self):
        with mock.patch.object(single_clip, "render_clip") as render:
            with self.assertRaises(PermissionError):
                self.run_clip(execute=True)
        render.assert_not_called()
        report = self.read_report()
        self.assertEqual(report["status"], "FAILED")
        self.assertEqual(report["error_type"], "PermissionError")

    def test_execute_renders_selected_bounds_and_hashes_output(self):
        def fake_render(source, output, start, end, **kwargs):
            self.assertEqual((start, end), (1.0, 4.0))
            self.assertTrue(kwargs["rights_confirmed"])
            Path(output).write_bytes(b"rendered-clip")
            return Path(output)

        with mock.patch.object(single_clip, "render_clip", side_effect=fake_render):
            result = self.run_clip(execute=True, rights_confirmed=True)
        self.assertEqual(result["status"], "COMPLETED")
        self.assertEqual(
            result["source_sha256"], hashlib.sha256(b"fake-source-bytes").hexdigest()
        )
        self.assertEqual(
            result["output_sha256"], hashlib.sha256(b"rendered-clip").hexdigest()
        )
        self.assertTrue(result["manual_review_required"])
        self.assertEqual(self.read_report()["status"], "COMPLETED")

    def test_render_failure_finishes_failed_report_and_reraises(self):
        with mock.patch.object(
            single_clip, "render_clip", side_effect=RuntimeError("ffmpeg boom")
        ):
            with self.assertRaises(RuntimeError):
                self.run_clip(execute=True, rights_confirmed=True)
        report = self.read_report()
        self.assertEqual(report["status"], "FAILED")
        self.assertIn("ffmpeg boom", report["error"])

    def test_non_renderable_row_rejected_before_report(self):
        with self.assertRaises(ValueError):
            single_clip.run_single_clip(
                self.csv, 2, self.source, self.output, self.report
            )
        self.assertFalse(self.report.exists())

    def test_existing_output_rejected(self):
        self.output.write_bytes(b"old")
        with self.assertRaises(FileExistsError):
            self.run_clip()

    def test_report_must_not_alias_source(self):
        with self.assertRaises(ValueError):
            single_clip.run_single_clip(
                self.csv, 1, self.source, self.output, self.source
            )

    def test_non_boolean_flags_rejected(self):
        with self.assertRaises(TypeError):
            self.run_clip(execute="yes")


if __name__ == "__main__":
    unittest.main()
