"""Source-audio preflight: dry-run must reject silent source before render."""
import csv, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
from backend.app.batch_render import run_batch
from backend.app.media_probe import MediaInfo

class SourceAudioPreflightTests(unittest.TestCase):
    def _fixture(self, folder):
        media=Path(folder)/"s.mp4"; media.write_bytes(b"x")
        csvp=Path(folder)/"c.csv"
        with csvp.open("w",newline="") as h:
            w=csv.DictWriter(h,fieldnames=["start_seconds","end_seconds","renderable"]); w.writeheader()
            w.writerow({"start_seconds":"0","end_seconds":"2","renderable":"true"})
        return csvp,media
    def test_dry_run_silent_source_rejected(self):
        with tempfile.TemporaryDirectory() as f:
            csvp,media=self._fixture(f)
            with patch("backend.app.batch_render.probe_media", side_effect=ValueError("local media file does not contain an audio stream")) as probe, patch("backend.app.batch_render.render_clip") as render:
                with self.assertRaisesRegex(ValueError,"audio stream"):
                    run_batch(csvp,media,Path(f)/"out",{1},require_audio=True)
            probe.assert_called_once(); render.assert_not_called()
    def test_dry_run_with_audio_plans(self):
        with tempfile.TemporaryDirectory() as f:
            csvp,media=self._fixture(f)
            info=MediaInfo(media.resolve(),10.0,"mp4",True)
            with patch("backend.app.batch_render.probe_media", return_value=info):
                report=run_batch(csvp,media,Path(f)/"out",{1},require_audio=True)
            self.assertEqual(report[0]["status"],"planned")
if __name__=="__main__": unittest.main()
