"""Tests for one-selected-video read-only preflight."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from backend.app.media_single_preflight import inspect_one_video, main

GOOD_PROBE = json.dumps({
    "format": {"duration": "42.5", "format_name": "mov,mp4,m4a"},
    "streams": [
        {"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080},
        {"codec_type": "audio", "codec_name": "aac"},
    ],
})


class MediaSinglePreflightTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.video = self.root / "selected.mp4"
        self.video.write_bytes(b"synthetic-video")

    def tearDown(self):
        self.temp.cleanup()

    @patch("backend.app.media_single_preflight.subprocess.run")
    def test_rejects_invalid_video_path_types_before_invoking_process(self, run):
        for video_path in (None, 7, [], {}):
            with self.subTest(video_path=video_path):
                report = inspect_one_video(video_path)
                self.assertEqual(report["status"], "FAIL")
                self.assertIn("video_path must be a non-empty string or pathlib.Path", report["error"])
        for video_path in ("", "   "):
            with self.subTest(video_path=video_path):
                report = inspect_one_video(video_path)
                self.assertEqual(report["status"], "FAIL")
                self.assertIn("video_path must be a non-empty string or pathlib.Path", report["error"])
        run.assert_not_called()

    @patch("backend.app.media_single_preflight.subprocess.run")
    def test_invalid_path_object_with_broken_string_conversion_returns_fail(self, run):
        class BrokenPath:
            def __str__(self):
                raise RuntimeError("untrusted string conversion")

        report = inspect_one_video(BrokenPath())
        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(report["selected_file"], "<invalid>")
        self.assertIn("video_path must be a non-empty", report["error"])
        run.assert_not_called()

    @patch("backend.app.media_single_preflight.subprocess.run")
    def test_path_subclass_with_broken_string_conversion_is_handled_safely(self, run):
        base_path_type = type(self.video)

        class BrokenPath(base_path_type):
            def __str__(self):
                raise RuntimeError("untrusted Path string conversion")

        run.return_value = SimpleNamespace(stdout=GOOD_PROBE)
        report = inspect_one_video(BrokenPath(self.video))
        self.assertEqual(report["status"], "PASS")
        self.assertEqual(report["selected_file"], str(self.video))
        run.assert_called_once()

    @patch("backend.app.media_single_preflight.subprocess.run")
    def test_rejects_invalid_ffprobe_executable_before_invoking_process(self, run):
        for executable in ("", "   ", None, 7, Path("ffprobe")):
            with self.subTest(executable=executable):
                report = inspect_one_video(self.video, ffprobe_binary=executable)
                self.assertEqual(report["status"], "FAIL")
                self.assertIn("ffprobe_binary must be a non-empty executable name or path", report["error"])
        run.assert_not_called()

    @patch("backend.app.media_single_preflight.subprocess.run")
    def test_passes_one_selected_file_and_reports_duration(self, run):
        run.return_value = SimpleNamespace(stdout=GOOD_PROBE)
        report = inspect_one_video(self.video)
        self.assertEqual(report["status"], "PASS")
        self.assertEqual(report["duration_seconds"], 42.5)
        self.assertEqual(report["video_streams"][0]["codec"], "h264")
        self.assertFalse(report["processing_started"])
        self.assertFalse(report["upload_performed"])
        self.assertFalse(report["publishing_enabled"])
        run.assert_called_once()

    @patch("backend.app.media_single_preflight.subprocess.run")
    def test_rejects_audio_only_file(self, run):
        run.return_value = SimpleNamespace(stdout=json.dumps({
            "format": {"duration": "10", "format_name": "mp4"},
            "streams": [{"codec_type": "audio", "codec_name": "aac"}],
        }))
        report = inspect_one_video(self.video)
        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(report["error"], "selected file has no video stream")

    @patch("backend.app.media_single_preflight.subprocess.run")
    def test_rejects_non_finite_or_zero_duration(self, run):
        for duration in ("NaN", "0", "-1", "Infinity"):
            run.return_value = SimpleNamespace(stdout=json.dumps({
                "format": {"duration": duration, "format_name": "mp4"},
                "streams": [{"codec_type": "video", "codec_name": "h264"}],
            }))
            self.assertEqual(inspect_one_video(self.video)["status"], "FAIL")

    @patch("backend.app.media_single_preflight.subprocess.run")
    def test_rejects_malformed_stream_metadata_without_crashing(self, run):
        run.return_value = SimpleNamespace(stdout=json.dumps({
            "format": {"duration": "10", "format_name": "mp4"},
            "streams": ["not-a-stream-object"],
        }))
        report = inspect_one_video(self.video)
        self.assertEqual(report["status"], "FAIL")
        self.assertIn("stream metadata", report["error"])

    @patch("backend.app.media_single_preflight.subprocess.run")
    def test_rejects_file_changed_during_probe(self, run):
        def mutate_file(*args, **kwargs):
            self.video.write_bytes(b"changed-after-preflight-start")
            return SimpleNamespace(stdout=GOOD_PROBE)
        run.side_effect = mutate_file
        report = inspect_one_video(self.video)
        self.assertEqual(report["status"], "FAIL")
        self.assertIn("changed while", report["error"])

    def test_rejects_symbolic_link_when_supported(self):
        link = self.root / "linked.mp4"
        try:
            link.symlink_to(self.video)
        except (OSError, NotImplementedError):
            self.skipTest("symbolic links are unavailable in this environment")
        report = inspect_one_video(link)
        self.assertEqual(report["status"], "FAIL")
        self.assertIn("symbolic links", report["error"])

    @patch("backend.app.media_single_preflight.subprocess.run")
    def test_rejects_boolean_null_and_overflowing_duration(self, run):
        for raw in ("true", "null", "1" + "0" * 400):
            run.return_value = SimpleNamespace(stdout=(
                '{"format": {"duration": ' + raw + ', "format_name": "mov"},'
                ' "streams": [{"codec_type": "video", "codec_name": "h264"}]}'
            ))
            report = inspect_one_video(self.video)
            self.assertEqual(report["status"], "FAIL", raw[:20])
            self.assertIn("invalid metadata", report["error"])

    @patch("backend.app.media_single_preflight.subprocess.run")
    def test_rejects_path_replaced_while_probe_runs(self, run):
        replacement = self.root / "replacement.mp4"
        replacement.write_bytes(b"different-video")
        def replace_then_return(*args, **kwargs):
            self.video.unlink()
            replacement.rename(self.video)
            return SimpleNamespace(stdout=GOOD_PROBE)
        run.side_effect = replace_then_return
        report = inspect_one_video(self.video)
        self.assertEqual(report["status"], "FAIL")
        self.assertIn("changed while", report["error"])

    def test_rejects_missing_empty_and_unsupported_files(self):
        self.assertEqual(inspect_one_video(self.root / "missing.mp4")["status"], "FAIL")
        empty = self.root / "empty.mp4"
        empty.touch()
        self.assertIn("empty", inspect_one_video(empty)["error"])
        unsupported = self.root / "notes.txt"
        unsupported.write_text("not video", encoding="utf-8")
        self.assertIn("supported video extension", inspect_one_video(unsupported)["error"])

    @patch("backend.app.media_single_preflight.subprocess.run")
    def test_probe_failure_is_a_single_file_failure(self, run):
        run.side_effect = RuntimeError("probe failed")
        report = inspect_one_video(self.video)
        self.assertEqual(report["status"], "FAIL")
        self.assertIn("probe failed", report["error"])

    @patch("backend.app.media_single_preflight.subprocess.run")
    def test_cli_writes_exclusive_report_without_upload(self, run):
        run.return_value = SimpleNamespace(stdout=GOOD_PROBE)
        output = self.root / "report.json"
        with patch("sys.argv", ["media_single_preflight", str(self.video), "--output", str(output)]):
            self.assertEqual(main(), 0)
        report = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(report["status"], "PASS")
        self.assertFalse(report["upload_performed"])
        with patch("sys.argv", ["media_single_preflight", str(self.video), "--output", str(output)]):
            self.assertEqual(main(), 2)

    @patch("backend.app.media_single_preflight.subprocess.run")
    def test_reports_audio_stream_metadata(self, run):
        run.return_value = SimpleNamespace(stdout=json.dumps({
            "format": {"duration": "10", "format_name": "mp4"},
            "streams": [
                {"codec_type": "video", "codec_name": "h264", "width": 1280, "height": 720},
                {"codec_type": "audio", "codec_name": "aac", "channels": 2, "sample_rate": "48000"},
            ],
        }))
        report = inspect_one_video(self.video)
        self.assertEqual(report["status"], "PASS")
        self.assertEqual(
            report["audio_streams"],
            [{"codec": "aac", "channels": 2, "sample_rate": "48000"}],
        )

    @patch("backend.app.media_single_preflight.subprocess.run")
    def test_reports_empty_audio_stream_list_without_failing_video_preflight(self, run):
        run.return_value = SimpleNamespace(stdout=json.dumps({
            "format": {"duration": "10", "format_name": "mp4"},
            "streams": [
                {"codec_type": "video", "codec_name": "h264", "width": 1280, "height": 720},
            ],
        }))
        report = inspect_one_video(self.video)
        self.assertEqual(report["status"], "PASS")
        self.assertEqual(report["audio_streams"], [])


if __name__ == "__main__":
    unittest.main()
