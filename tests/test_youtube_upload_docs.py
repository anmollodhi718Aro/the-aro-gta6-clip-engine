"""Documentation regression tests for the PRIVATE-only YouTube uploader.

The uploader code rejects unlisted/public uploads and requires an
OAuth-bound per-clip approval, destination profiles under ``.secrets/``,
and a bounded in-memory payload. These tests keep README.md and
docs/YOUTUBE_UPLOAD.md describing that same boundary, so stale guidance
(for example "choose unlisted/public" or a single-scope OAuth setup)
cannot silently return.
"""
from __future__ import annotations

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
README = (ROOT / "README.md").read_text(encoding="utf-8")
UPLOAD_DOC = (ROOT / "docs" / "YOUTUBE_UPLOAD.md").read_text(encoding="utf-8")


class YouTubeUploadDocsTests(unittest.TestCase):
    def test_upload_doc_states_private_only_boundary(self) -> None:
        self.assertIn("PRIVATE only", UPLOAD_DOC)
        self.assertIn("--privacy private", UPLOAD_DOC)
        self.assertIn("APPROVE PRIVATE <clip_id>", UPLOAD_DOC)
        self.assertIn('status.privacyStatus == "private"', UPLOAD_DOC)

    def test_upload_doc_lists_all_oauth_scopes(self) -> None:
        self.assertIn("openid", UPLOAD_DOC)
        self.assertIn(
            "https://www.googleapis.com/auth/youtube.readonly", UPLOAD_DOC
        )
        self.assertIn(
            "https://www.googleapis.com/auth/youtube.upload", UPLOAD_DOC
        )

    def test_upload_doc_covers_profiles_approval_and_limits(self) -> None:
        self.assertIn(".secrets/youtube_destination_profiles.json", UPLOAD_DOC)
        self.assertIn(".secrets/tokens/<profile>.json", UPLOAD_DOC)
        self.assertIn("--approve-clip", UPLOAD_DOC)
        self.assertIn("--max-upload-bytes", UPLOAD_DOC)
        self.assertIn("256 MiB", UPLOAD_DOC)
        self.assertIn("channels.list(mine=true)", UPLOAD_DOC)

    def test_no_stale_unlisted_or_public_upload_guidance(self) -> None:
        for text in (README, UPLOAD_DOC):
            self.assertNotIn("Choose unlisted/public", text)
            self.assertNotIn("APPROVE UNLISTED", text)
            self.assertNotIn("PUBLISH PUBLIC", text)
            self.assertNotIn("private/unlisted", text)
        self.assertNotIn("requests only the `youtube.upload`", UPLOAD_DOC)

    def test_readme_summarises_private_only_uploader(self) -> None:
        self.assertIn("private-only owner approval", README)
        self.assertIn("docs/YOUTUBE_UPLOAD.md", README)
        self.assertIn("APPROVE PRIVATE <clip_id>", README)


if __name__ == "__main__":
    unittest.main()
