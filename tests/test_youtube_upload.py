"""Tests for gated YouTube upload without making network requests."""
import json
import tempfile
import unittest
from pathlib import Path

from backend.app.youtube_upload import (
    authenticated_channel_id, build_upload_body, load_publish_permission,
    load_rights_report, load_upload_approval, require_authenticated_upload,
    validate_upload,
)


class YouTubeUploadTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.video = self.root / "short.mp4"
        self.video.write_bytes(b"synthetic video bytes")
        self.report = self.root / "preflight.json"
        self.report.write_text(json.dumps({
            "status": "ready_for_human_review",
            "platform": "youtube",
            "assets": [{"asset_id": "aro-graphic", "status": "declared_original_requires_human_confirmation"}],
            "errors": [],
            "review": {
                "approved_for_upload": False,
                "monetization_guaranteed": False,
                "permission_evidence_human_verification_required": True,
                "all_embedded_music_and_third_party_rights_review_required": True,
                "original_asset_declarations_human_confirmation_required": True,
                "human_edit_and_platform_policy_review_required": True,
            },
        }), encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def test_dry_run_validates_without_owner_or_upload_flags(self):
        video, body = validate_upload(
            self.video, self.report, title="THE ARO GTA 6 Short",
            tags=["GTA6", "THEARO"], made_for_kids=False,
        )
        self.assertEqual(video, self.video)
        self.assertEqual(body["status"]["privacyStatus"], "private")
        self.assertFalse(body["status"]["selfDeclaredMadeForKids"])

    def test_actual_upload_requires_both_explicit_approvals(self):
        with self.assertRaisesRegex(PermissionError, "owner-approved"):
            validate_upload(
                self.video, self.report, title="Approved title",
                made_for_kids=False, rights_confirmed=True, upload_requested=True,
            )
        with self.assertRaisesRegex(PermissionError, "confirm-rights"):
            validate_upload(
                self.video, self.report, title="Approved title",
                made_for_kids=False, owner_approved=True, upload_requested=True,
            )

    def test_actual_upload_validation_passes_with_both_approvals(self):
        video, body = validate_upload(
            self.video, self.report, title="Approved title",
            made_for_kids=True, owner_approved=True, rights_confirmed=True,
            upload_requested=True, privacy="unlisted",
        )
        self.assertEqual(video, self.video)
        self.assertEqual(body["status"]["privacyStatus"], "unlisted")
        self.assertTrue(body["status"]["selfDeclaredMadeForKids"])

    def test_blocked_or_missing_rights_report_fails_closed(self):
        blocked = self.root / "blocked.json"
        blocked.write_text(json.dumps({"status": "blocked", "errors": ["no permission"], "assets": []}), encoding="utf-8")
        with self.assertRaisesRegex(PermissionError, "not ready"):
            load_rights_report(blocked)
        with self.assertRaises(FileNotFoundError):
            load_rights_report(self.root / "missing.json")

    def test_rights_report_must_target_youtube_and_have_assets(self):
        report = json.loads(self.report.read_text(encoding="utf-8"))
        report["platform"] = "tiktok"
        self.report.write_text(json.dumps(report), encoding="utf-8")
        with self.assertRaisesRegex(PermissionError, "target the youtube"):
            load_rights_report(self.report)
        report["platform"] = "youtube"
        report["assets"] = []
        self.report.write_text(json.dumps(report), encoding="utf-8")
        with self.assertRaisesRegex(PermissionError, "at least one declared"):
            load_rights_report(self.report)

    def test_rights_report_requires_all_human_review_gates(self):
        report = json.loads(self.report.read_text(encoding="utf-8"))
        report["review"]["all_embedded_music_and_third_party_rights_review_required"] = False
        self.report.write_text(json.dumps(report), encoding="utf-8")
        with self.assertRaisesRegex(PermissionError, "mandatory human-review gates"):
            load_rights_report(self.report)

    def test_rejects_remote_or_missing_video_paths(self):
        with self.assertRaises(FileNotFoundError):
            validate_upload("https://example.com/short.mp4", self.report, title="Short", made_for_kids=False)

    def test_rejects_invalid_title_and_privacy(self):
        with self.assertRaisesRegex(ValueError, "title"):
            build_upload_body(title=" ", description="", tags=[], privacy="private", made_for_kids=False)
        with self.assertRaisesRegex(ValueError, "100 characters"):
            build_upload_body(title="x" * 101, description="", tags=[], privacy="private", made_for_kids=False)
        with self.assertRaisesRegex(ValueError, "privacy"):
            build_upload_body(title="Short", description="", tags=[], privacy="everyone", made_for_kids=False)

    def test_rejects_overlong_tags(self):
        with self.assertRaisesRegex(ValueError, "100 characters"):
            build_upload_body(title="Short", description="", tags=["x" * 101], privacy="private", made_for_kids=False)

    def test_rejects_empty_video(self):
        empty = self.root / "empty.mp4"
        empty.touch()
        with self.assertRaisesRegex(ValueError, "empty"):
            validate_upload(empty, self.report, title="Short", made_for_kids=False)

    def test_rejects_symlink_upload_input(self):
        alias = self.root / "linked.mp4"
        try:
            alias.symlink_to(self.video)
        except (OSError, NotImplementedError):
            self.skipTest("symlink creation is unavailable on this runner")
        with self.assertRaisesRegex(ValueError, "symbolic links"):
            validate_upload(alias, self.report, title="Short", made_for_kids=False)



    def _write_gate_records(self, reviewer="UC-aro", scopes=("publish",)):
        approval = self.root / "approval.json"
        approval.write_text(json.dumps({
            "clip_id": "clip-1", "source_id": "src-1", "status": "approved",
            "reviewed_by": reviewer, "reviewed_at": "2026-12-15T00:00:00+00:00",
        }), encoding="utf-8")
        permission = self.root / "permission.json"
        permission.write_text(json.dumps({
            "source_id": "src-1", "granted_by": "owner",
            "scopes": list(scopes), "granted_at": "2026-12-01T00:00:00+00:00",
        }), encoding="utf-8")
        return approval, permission

    def _fake_youtube(self, items):
        class _List:
            def execute(self_inner):
                return {"items": items}
        class _Channels:
            def list(self_inner, part, mine):
                assert part == "id" and mine is True
                return _List()
        class _YouTube:
            def channels(self_inner):
                return _Channels()
        return _YouTube()

    def test_authenticated_gate_accepts_matching_channel_reviewer(self):
        approval, permission = self._write_gate_records()
        channel = require_authenticated_upload(
            self._fake_youtube([{"id": "UC-aro"}]),
            approval_path=approval, permission_path=permission,
        )
        self.assertEqual(channel, "UC-aro")

    def test_authenticated_gate_rejects_other_reviewer(self):
        approval, permission = self._write_gate_records(reviewer="someone-else")
        with self.assertRaises(PermissionError):
            require_authenticated_upload(
                self._fake_youtube([{"id": "UC-aro"}]),
                approval_path=approval, permission_path=permission,
            )

    def test_authenticated_gate_rejects_missing_publish_scope(self):
        approval, permission = self._write_gate_records(scopes=("process",))
        with self.assertRaises(PermissionError):
            require_authenticated_upload(
                self._fake_youtube([{"id": "UC-aro"}]),
                approval_path=approval, permission_path=permission,
            )

    def test_authenticated_channel_id_fails_closed(self):
        for items in ([], [{"id": "UC-a"}, {"id": "UC-b"}], [{"id": ""}], [{}]):
            with self.assertRaises(PermissionError):
                authenticated_channel_id(self._fake_youtube(items))

    def test_gate_record_loaders_reject_bad_records(self):
        bad = self.root / "bad.json"
        bad.write_text(json.dumps(["not", "an", "object"]), encoding="utf-8")
        with self.assertRaises(ValueError):
            load_upload_approval(bad)
        with self.assertRaises(ValueError):
            load_publish_permission(bad)
        approval, permission = self._write_gate_records()
        self.assertEqual(load_upload_approval(approval).reviewed_by, "UC-aro")
        self.assertEqual(load_publish_permission(permission).source_id, "src-1")


if __name__ == "__main__":
    unittest.main()
