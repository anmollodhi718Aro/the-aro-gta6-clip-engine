"""Safety and behavior tests for local FFmpeg clipping."""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from backend.app.clipping import ClipRenderError, probe_source_duration, render_clip


class ClipRenderTests(unittest.TestCase):
    def setUp(self) -> None:
        # Existing render tests use synthetic sources; source-duration probing
        # is covered separately below with its own mocks.
        probe = patch("backend.app.clipping.probe_source_duration", return_value=3600.0)
        probe.start()
        self.addCleanup(probe.stop)

    def test_requires_explicit_rights_confirmation(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "source.mov"
            source.write_bytes(b"synthetic")
            with self.assertRaises(PermissionError):
                render_clip(source, Path(folder) / "clip.mp4", 0, 2, rights_confirmed=False)

    def test_rejects_invalid_input_and_output_path_arguments(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "source.mov"
            source.write_bytes(b"synthetic")
            with patch("backend.app.clipping.subprocess.run") as run:
                for invalid in (None, 7, [], {}, "", "   "):
                    with self.subTest(argument="input_path", value=repr(invalid)):
                        with self.assertRaisesRegex(
                            ValueError, "input_path must be a non-empty"
                        ):
                            render_clip(
                                invalid, root / "clip.mp4", 0, 2,
                                rights_confirmed=True,
                            )
                    with self.subTest(argument="output_path", value=repr(invalid)):
                        with self.assertRaisesRegex(
                            ValueError, "output_path must be a non-empty"
                        ):
                            render_clip(
                                source, invalid, 0, 2, rights_confirmed=True
                            )
                run.assert_not_called()

    def test_rejects_invalid_binary_arguments_before_any_process(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "source.mov"
            source.write_bytes(b"synthetic")
            with patch("backend.app.clipping.subprocess.run") as run:
                for invalid in ("", "   ", None, 7, Path("ffmpeg")):
                    with self.subTest(ffmpeg_binary=repr(invalid)):
                        with self.assertRaisesRegex(
                            ValueError, "ffmpeg_binary must be a non-empty"
                        ):
                            render_clip(
                                source, root / "clip.mp4", 0, 2,
                                rights_confirmed=True, ffmpeg_binary=invalid,
                            )
                    with self.subTest(ffprobe_binary=repr(invalid)):
                        with self.assertRaisesRegex(
                            ValueError, "ffprobe_binary must be a non-empty"
                        ):
                            render_clip(
                                source, root / "clip.mp4", 0, 2,
                                rights_confirmed=True, ffprobe_binary=invalid,
                            )
                run.assert_not_called()
            self.assertFalse((root / "clip.mp4").exists())

    def test_rejects_dangling_symlink_output_without_creating_target(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "source.mov"
            source.write_bytes(b"synthetic")
            outside = root / "outside"
            outside.mkdir()
            target = outside / "redirected.mp4"
            output = root / "clip.mp4"
            try:
                output.symlink_to(target)
            except (OSError, NotImplementedError):
                self.skipTest("symlinks unavailable")
            with patch("backend.app.clipping.subprocess.run") as run:
                with self.assertRaisesRegex(FileExistsError, "symbolic link"):
                    render_clip(source, output, 0, 2, rights_confirmed=True)
            self.assertTrue(output.is_symlink())
            self.assertFalse(target.exists())
            run.assert_not_called()

    def test_rejects_output_symlink_created_during_parent_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "source.mov"
            source.write_bytes(b"synthetic")
            output = root / "clip.mp4"
            outside = root / "outside"
            outside.mkdir()
            target = outside / "redirected.mp4"
            original_resolve = Path.resolve

            def create_symlink_during_parent_resolution(path, *args, **kwargs):
                if path == root and not output.is_symlink():
                    try:
                        output.symlink_to(target)
                    except (OSError, NotImplementedError):
                        self.skipTest("symlink creation is unavailable")
                return original_resolve(path, *args, **kwargs)

            with patch.object(
                Path, "resolve", new=create_symlink_during_parent_resolution
            ), patch("backend.app.clipping.subprocess.run") as run:
                with self.assertRaisesRegex(FileExistsError, "symbolic link"):
                    render_clip(source, output, 0, 2, rights_confirmed=True)
            self.assertTrue(output.is_symlink())
            self.assertFalse(target.exists())
            run.assert_not_called()

    def test_rejects_invalid_duration(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "source.mov"
            source.write_bytes(b"synthetic")
            with self.assertRaises(ValueError):
                render_clip(source, Path(folder) / "clip.mp4", 3, 2, rights_confirmed=True)

    def test_rejects_non_finite_bounds(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "source.mov"
            source.write_bytes(b"synthetic")
            with self.assertRaises(ValueError):
                render_clip(source, Path(folder) / "clip.mp4", float("nan"), 2, rights_confirmed=True)

    def test_rejects_long_clip(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "source.mov"
            source.write_bytes(b"synthetic")
            with self.assertRaises(ValueError):
                render_clip(source, Path(folder) / "clip.mp4", 0, 181, rights_confirmed=True)

    def test_refuses_to_overwrite_existing_output(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "source.mov"
            output = Path(folder) / "clip.mp4"
            source.write_bytes(b"synthetic")
            output.write_bytes(b"keep")
            with self.assertRaises(FileExistsError):
                render_clip(source, output, 0, 2, rights_confirmed=True)

    def test_uses_argument_list_without_shell_and_creates_output(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "source.mov"
            output = Path(folder) / "clip.mp4"
            source.write_bytes(b"synthetic")

            def fake_ffmpeg(command, **kwargs):
                temporary_output = Path(command[-1])
                self.assertNotEqual(temporary_output, output)
                temporary_output.write_bytes(b"synthetic mp4")
                return None

            with patch("backend.app.clipping.subprocess.run", side_effect=fake_ffmpeg) as run, patch("backend.app.clipping.verify_rendered_media"):
                result = render_clip(source, output, 1, 4, rights_confirmed=True)
            self.assertEqual(result, output.resolve())
            self.assertEqual(output.read_bytes(), b"synthetic mp4")
            args, kwargs = run.call_args
            self.assertIsInstance(args[0], list)
            self.assertTrue(kwargs["check"])
            self.assertEqual(args[0][args[0].index("-t") + 1], "3.000")
            self.assertNotIn("shell", kwargs)
            self.assertFalse(list(Path(folder).glob(".clip-*.mp4")))

    def test_concurrent_output_collision_preserves_existing_file(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "source.mov"
            output = Path(folder) / "clip.mp4"
            source.write_bytes(b"synthetic")

            def fake_ffmpeg(command, **kwargs):
                Path(command[-1]).write_bytes(b"first render")
                output.write_bytes(b"second render owns destination")

            with patch("backend.app.clipping.subprocess.run", side_effect=fake_ffmpeg), patch("backend.app.clipping.verify_rendered_media"):
                with self.assertRaisesRegex(FileExistsError, "created by another render"):
                    render_clip(source, output, 0, 2, rights_confirmed=True)
            self.assertEqual(output.read_bytes(), b"second render owns destination")
            self.assertFalse(list(Path(folder).glob(".clip-*.mp4")))

    def test_ffmpeg_failure_does_not_delete_concurrent_output(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "source.mov"
            output = Path(folder) / "clip.mp4"
            source.write_bytes(b"synthetic")

            def fake_ffmpeg(command, **kwargs):
                output.write_bytes(b"another render output")
                raise subprocess.CalledProcessError(1, command, stderr="synthetic failure")

            with patch("backend.app.clipping.subprocess.run", side_effect=fake_ffmpeg):
                with self.assertRaisesRegex(ClipRenderError, "synthetic failure"):
                    render_clip(source, output, 0, 2, rights_confirmed=True)
            self.assertEqual(output.read_bytes(), b"another render output")
            self.assertFalse(list(Path(folder).glob(".clip-*.mp4")))

    def test_vertical_mode_uses_full_frame_9_by_16_layout(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "source.mov"
            output = Path(folder) / "vertical.mp4"
            source.write_bytes(b"synthetic")

            def fake_ffmpeg(command, **kwargs):
                Path(command[-1]).write_bytes(b"vertical mp4")

            with patch("backend.app.clipping.subprocess.run", side_effect=fake_ffmpeg) as run, patch("backend.app.clipping.verify_rendered_media") as verify:
                result = render_clip(source, output, 1, 20, rights_confirmed=True, vertical=True)
            verify.assert_called_once()
            self.assertEqual(verify.call_args.kwargs["expected_duration_seconds"], 19)
            self.assertTrue(verify.call_args.kwargs["vertical"])

            self.assertEqual(result, output.resolve())
            command = run.call_args.args[0]
            self.assertEqual(command[command.index("-map") + 1], "[v]")
            self.assertIn("-filter_complex", command)
            graph = command[command.index("-filter_complex") + 1]
            self.assertIn("scale=1080:1920", graph)
            self.assertIn("boxblur=20:10", graph)
            self.assertIn("overlay=", graph)
            self.assertIn("yuv420p", command)


    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg and ffprobe are required for media integration tests")
    def test_renders_a_generated_synthetic_video(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "synthetic.mp4"
            output = Path(folder) / "clip.mp4"
            subprocess.run(
                [shutil.which("ffmpeg"), "-nostdin", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=black:s=160x120:d=3", "-pix_fmt", "yuv420p", str(source)],
                check=True, capture_output=True, timeout=60,
            )
            result = render_clip(source, output, 0.5, 2.0, rights_confirmed=True)
            self.assertTrue(result.is_file())
            self.assertGreater(result.stat().st_size, 0)


    def test_custom_ffprobe_binary_is_used_for_post_render_validation(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "source.mov"
            output = Path(folder) / "clip.mp4"
            source.write_bytes(b"synthetic")
            custom_ffprobe = "/opt/Media Tools/ffprobe"

            def fake_ffmpeg(command, **kwargs):
                Path(command[-1]).write_bytes(b"synthetic mp4")

            with patch("backend.app.clipping.subprocess.run", side_effect=fake_ffmpeg), patch(
                "backend.app.clipping.verify_rendered_media"
            ) as verify:
                render_clip(
                    source, output, 0, 2, rights_confirmed=True,
                    ffprobe_binary=custom_ffprobe,
                )
            self.assertEqual(verify.call_args.kwargs["ffprobe_binary"], custom_ffprobe)

    def test_invalid_rendered_media_is_never_published(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "source.mov"
            output = Path(folder) / "clip.mp4"
            source.write_bytes(b"synthetic")

            def fake_ffmpeg(command, **kwargs):
                Path(command[-1]).write_bytes(b"not a valid mp4")

            with patch("backend.app.clipping.subprocess.run", side_effect=fake_ffmpeg), patch(
                "backend.app.clipping.verify_rendered_media", side_effect=ValueError("no video stream")
            ):
                with self.assertRaisesRegex(ClipRenderError, "failed media validation"):
                    render_clip(source, output, 0, 2, rights_confirmed=True)

            self.assertFalse(output.exists())
            self.assertFalse(list(Path(folder).glob(".clip-*.mp4")))

    def test_reports_missing_ffmpeg(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "source.mov"
            source.write_bytes(b"synthetic")
            with patch("backend.app.clipping.subprocess.run", side_effect=FileNotFoundError):
                with self.assertRaises(ClipRenderError):
                    render_clip(source, Path(folder) / "clip.mp4", 0, 2, rights_confirmed=True)

    def test_rejects_clip_end_beyond_source_duration(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "source.mov"
            source.write_bytes(b"synthetic")
            with patch("backend.app.clipping.probe_source_duration", return_value=5.0):
                with self.assertRaisesRegex(ValueError, "exceeds source media duration"):
                    render_clip(source, Path(folder) / "clip.mp4", 3, 6, rights_confirmed=True)

    def test_probe_source_duration_parses_and_rejects_bad_media(self) -> None:
        ok = subprocess.CompletedProcess([], 0, stdout="12.5\n", stderr="")
        with patch("backend.app.clipping.subprocess.run", return_value=ok):
            self.assertEqual(probe_source_duration("source.mov"), 12.5)
        bad = subprocess.CompletedProcess([], 0, stdout="N/A\n", stderr="")
        with patch("backend.app.clipping.subprocess.run", return_value=bad):
            with self.assertRaises(ClipRenderError):
                probe_source_duration("source.mov")
        with patch("backend.app.clipping.subprocess.run", side_effect=FileNotFoundError):
            with self.assertRaisesRegex(ClipRenderError, "ffprobe executable not found"):
                probe_source_duration("source.mov")

    def test_probe_source_duration_reports_timeout(self) -> None:
        with patch(
            "backend.app.clipping.subprocess.run",
            side_effect=subprocess.TimeoutExpired("ffprobe", 30),
        ):
            with self.assertRaisesRegex(ClipRenderError, "ffprobe timed out"):
                probe_source_duration("source.mov")

    def test_probe_source_duration_rejects_bad_duration_output(self) -> None:
        for output in ("", "not-a-number", "nan", "inf", "-inf", "0", "-1"):
            bad = subprocess.CompletedProcess([], 0, stdout=output, stderr="")
            with self.subTest(output=output), patch(
                "backend.app.clipping.subprocess.run", return_value=bad
            ):
                with self.assertRaises(ClipRenderError):
                    probe_source_duration("source.mov")

    def test_probe_source_duration_reports_invalid_media_detail(self) -> None:
        error = subprocess.CalledProcessError(1, ["ffprobe"], stderr="invalid data\n")
        with patch("backend.app.clipping.subprocess.run", side_effect=error):
            with self.assertRaisesRegex(ClipRenderError, "invalid data"):
                probe_source_duration("source.mov")

    def test_rejects_symlink_source(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "target.mov"
            target.write_bytes(b"synthetic")
            link = Path(folder) / "link.mov"
            try:
                link.symlink_to(target)
            except (OSError, NotImplementedError):
                self.skipTest("symlinks unavailable")
            with self.assertRaisesRegex(ValueError, "symbolic link"):
                render_clip(link, Path(folder) / "clip.mp4", 0, 2, rights_confirmed=True)

    def test_source_mutated_during_probe_is_rejected_before_ffmpeg(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "source.mov"
            source.write_bytes(b"synthetic")

            def mutating_probe(path, binary="ffprobe"):
                Path(path).write_bytes(b"different longer media")
                return 3600.0

            with patch("backend.app.clipping.probe_source_duration", side_effect=mutating_probe), patch(
                "backend.app.clipping.subprocess.run"
            ) as run:
                with self.assertRaisesRegex(ClipRenderError, "changed during rendering"):
                    render_clip(source, Path(folder) / "clip.mp4", 0, 2, rights_confirmed=True)
            run.assert_not_called()
            self.assertFalse((Path(folder) / "clip.mp4").exists())

    def test_probe_and_ffmpeg_consume_same_verified_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "source.mov"
            output = Path(folder) / "clip.mp4"
            source.write_bytes(b"synthetic media bytes")
            seen = {}

            def recording_probe(path, binary="ffprobe"):
                seen["probe"] = Path(path)
                seen["probe_bytes"] = Path(path).read_bytes()
                return 3600.0

            def fake_ffmpeg(command, **kwargs):
                seen["ffmpeg_input"] = Path(command[command.index("-i") + 1])
                Path(command[-1]).write_bytes(b"synthetic mp4")

            with patch("backend.app.clipping.probe_source_duration", side_effect=recording_probe), patch(
                "backend.app.clipping.subprocess.run", side_effect=fake_ffmpeg
            ), patch("backend.app.clipping.verify_rendered_media"):
                render_clip(source, output, 0, 2, rights_confirmed=True)
            self.assertEqual(seen["probe"], seen["ffmpeg_input"])
            self.assertNotEqual(seen["probe"], source)
            self.assertEqual(seen["probe_bytes"], b"synthetic media bytes")
            self.assertFalse(seen["probe"].exists())  # snapshot cleaned up
            self.assertFalse(list(Path(folder).glob(".aro-source-snapshot-*")))

    def test_source_mutated_during_ffmpeg_is_never_published(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "source.mov"
            output = Path(folder) / "clip.mp4"
            source.write_bytes(b"synthetic")

            def fake_ffmpeg(command, **kwargs):
                Path(command[-1]).write_bytes(b"synthetic mp4")
                source.write_bytes(b"swapped media contents")

            with patch("backend.app.clipping.subprocess.run", side_effect=fake_ffmpeg), patch(
                "backend.app.clipping.verify_rendered_media"
            ):
                with self.assertRaisesRegex(ClipRenderError, "changed during rendering"):
                    render_clip(source, output, 0, 2, rights_confirmed=True)
            self.assertFalse(output.exists())
            self.assertFalse(list(Path(folder).glob(".clip-*.mp4")))

    def test_rejects_nul_in_executable_arguments_before_invoking_process(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "source.mov"
            source.write_bytes(b"synthetic")
            with patch("backend.app.clipping.subprocess.run") as run:
                with self.assertRaisesRegex(
                    ValueError, "ffmpeg_binary must not contain NUL"
                ):
                    render_clip(
                        source, Path(folder) / "clip.mp4", 0, 2,
                        rights_confirmed=True,
                        ffmpeg_binary="ffmpeg\x00malicious",
                    )
                with self.assertRaisesRegex(
                    ValueError, "ffprobe_binary must not contain NUL"
                ):
                    render_clip(
                        source, Path(folder) / "clip.mp4", 0, 2,
                        rights_confirmed=True,
                        ffprobe_binary="ffprobe\x00malicious",
                    )
                run.assert_not_called()


if __name__ == "__main__":
    unittest.main()


class RequireAudioTypeTests(unittest.TestCase):
    def test_non_bool_require_audio_rejected_before_render(self):
        from backend.app.clipping import render_clip
        with self.assertRaises(TypeError):
            render_clip("in.mp4", "out.mp4", 0, 1, rights_confirmed=True, require_audio=1)
