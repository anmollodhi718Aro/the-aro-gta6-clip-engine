"""Tests for gated YouTube upload without making network requests."""
import json
import os
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from backend.app.rights_registry import SourceRightsRegistry
from backend.app.youtube_owner_approval import (
    AuthenticatedChannelOwner, write_owner_approval_record,
)
from backend.app.youtube_upload import (
    DEFAULT_MAX_UPLOAD_BYTES, _read_stream_with_limit,
    authenticated_channel_id, build_upload_body, load_publish_permission,
    _oauth_client_id, _read_stable_regular_file,
    load_destination_profile, load_rights_report, load_upload_approval,
    _persist_oauth_token, require_authenticated_upload,
    require_report_publish_permissions, resolve_destination_identity, upload_video,
    validate_destination_approval_path, validate_upload,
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

        self.client_secrets = self.root / "client.json"
        self.client_secrets.write_text(
            json.dumps({"installed": {"client_id": "client-id"}}), encoding="utf-8"
        )
        self.owner = AuthenticatedChannelOwner("google-subject-123", "youtube-channel-456")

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
            upload_requested=True, privacy="private",
        )
        self.assertEqual(video, self.video)
        self.assertEqual(body["status"]["privacyStatus"], "private")
        self.assertTrue(body["status"]["selfDeclaredMadeForKids"])

    def test_blocked_or_missing_rights_report_fails_closed(self):
        blocked = self.root / "blocked.json"
        blocked.write_text(json.dumps({"status": "blocked", "errors": ["no permission"], "assets": []}), encoding="utf-8")
        with self.assertRaisesRegex(PermissionError, "not ready"):
            load_rights_report(blocked)
        with self.assertRaises(FileNotFoundError):
            load_rights_report(self.root / "missing.json")


    def test_rights_report_symlink_and_oversize_fail_closed(self):
        link = self.root / "linked-report.json"
        try:
            link.symlink_to(self.report)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable")
        with self.assertRaisesRegex(PermissionError, "regular local file"):
            load_rights_report(link)
        big = self.root / "big.json"
        big.write_bytes(b"{" + b" " * (4 * 1024 * 1024) + b"}")
        with self.assertRaisesRegex(PermissionError, "exceeds"):
            load_rights_report(big)

    def test_stable_read_rejects_mid_read_mutation_and_fifo(self):
        target = self.root / "record.json"
        target.write_text('{"a": 1}', encoding="utf-8")
        real_read = os.read
        mutated = []
        def mutating_read(fd, count):
            chunk = real_read(fd, count)
            if chunk and not mutated:
                mutated.append(True)
                target.write_text('{"a": 222222}', encoding="utf-8")
            return chunk
        with patch("backend.app.youtube_upload.os.read", side_effect=mutating_read):
            with self.assertRaisesRegex(PermissionError, "changed while reading"):
                _read_stable_regular_file(target, max_bytes=1024, label="record")
        if hasattr(os, "mkfifo"):
            fifo = self.root / "record.fifo"
            os.mkfifo(fifo)
            with self.assertRaisesRegex(PermissionError, "regular local file"):
                _read_stable_regular_file(fifo, max_bytes=1024, label="record")

    def test_oauth_client_id_rejects_symlinked_config(self):
        config = self.root / "client.json"
        config.write_text(json.dumps({"installed": {"client_id": "abc"}}), encoding="utf-8")
        self.assertEqual(_oauth_client_id(config), "abc")
        link = self.root / "client-link.json"
        try:
            link.symlink_to(config)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable")
        with self.assertRaisesRegex(PermissionError, "unreadable"):
            _oauth_client_id(link)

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
        for privacy in ("everyone", "unlisted", "public"):
            with self.subTest(privacy=privacy):
                with self.assertRaisesRegex(ValueError, "only permits PRIVATE"):
                    build_upload_body(title="Short", description="", tags=[], privacy=privacy, made_for_kids=False)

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

    def _write_upload_rights(self, db_path):
        now = datetime.now(timezone.utc)
        registry = SourceRightsRegistry(db_path)
        registry.register({
            "source_id": "source-1",
            "source_url": "https://example.invalid/owner-provided-source",
            "grantor": "creator-owner",
            "evidence_ref": "local-evidence:permission-001",
            "allowed_uses": ["edit", "publish"],
            "platforms": ["youtube"],
            "valid_from": (now - timedelta(hours=1)).isoformat(),
            "expires_at": (now + timedelta(days=1)).isoformat(),
        })
        report = json.loads(self.report.read_text(encoding="utf-8"))
        report.update({"clip_id": "clip-1", "source_id": "source-1"})
        self.report.write_text(json.dumps(report), encoding="utf-8")
        owner = self.owner
        approval_path = self.root / "approval.json"
        write_owner_approval_record(
            approval_path, clip_id="clip-1", source_id="source-1",
            video_path=self.video, owner=owner, privacy="private", confirmed=True,
        )
        return registry, owner, approval_path

    def _mock_google_modules(self, youtube):
        package = types.ModuleType("googleapiclient")
        discovery = types.ModuleType("googleapiclient.discovery")
        http = types.ModuleType("googleapiclient.http")
        discovery.build = Mock(return_value=youtube)
        http.MediaIoBaseUpload = Mock(side_effect=lambda stream, **kwargs: types.SimpleNamespace(stream=stream))
        package.discovery = discovery
        package.http = http
        return {
            "googleapiclient": package,
            "googleapiclient.discovery": discovery,
            "googleapiclient.http": http,
        }

    def test_upload_rechecks_oauth_owner_and_live_rights_before_api_insert(self):
        db_path = self.root / "source_rights.sqlite3"
        self._write_upload_rights(db_path)
        youtube = Mock()
        youtube.channels.return_value.list.return_value.execute.return_value = {
            "items": [{"id": "youtube-channel-456"}]
        }
        youtube.videos.return_value.insert.return_value.execute.return_value = {
            "id": "video-123", "status": {"privacyStatus": "private"}
        }
        with patch.dict(sys.modules, self._mock_google_modules(youtube)):
            with patch.dict(os.environ, {"ARO_YOUTUBE_OWNER_GOOGLE_SUBJECT": "google-subject-123", "ARO_YOUTUBE_CHANNEL_ID": "youtube-channel-456"}):
                with patch("backend.app.youtube_upload._authorize_google", return_value=object()), patch("backend.app.youtube_owner_approval.verify_authenticated_channel_owner", return_value=self.owner) as verify_owner:
                    result = upload_video(
                        self.video, {"snippet": {"title": "Test"}, "status": {"privacyStatus": "private"}},
                        client_secrets=self.client_secrets, token_path=self.root / "token.json",
                        rights_report_path=self.report, approval_record_path=self.root / "approval.json",
                        rights_db_path=db_path, clip_id="clip-1", source_id="source-1",
                        owner_approved=True, rights_confirmed=True, max_upload_bytes=DEFAULT_MAX_UPLOAD_BYTES,
                    )
        self.assertEqual(result["video_id"], "video-123")
        self.assertEqual(verify_owner.call_count, 2)
        youtube.videos.return_value.insert.assert_called_once()

    def test_upload_response_must_confirm_private_visibility(self):
        # Draft PR #299: an id alone is not success; missing/unexpected
        # visibility in the insert response fails closed as UNVERIFIED.
        for response in (
            {"id": "video-123"},
            {"id": "video-123", "status": {"privacyStatus": "unlisted"}},
            {"id": "video-123", "status": "private"},
            {"status": {"privacyStatus": "private"}},
        ):
            with self.subTest(response=response):
                db_path = self.root / "source_rights.sqlite3"
                if not db_path.exists():
                    self._write_upload_rights(db_path)
                youtube = Mock()
                youtube.channels.return_value.list.return_value.execute.return_value = {
                    "items": [{"id": "youtube-channel-456"}]
                }
                youtube.videos.return_value.insert.return_value.execute.return_value = response
                with patch.dict(sys.modules, self._mock_google_modules(youtube)):
                    with patch.dict(os.environ, {"ARO_YOUTUBE_OWNER_GOOGLE_SUBJECT": "google-subject-123", "ARO_YOUTUBE_CHANNEL_ID": "youtube-channel-456"}):
                        with patch("backend.app.youtube_upload._authorize_google", return_value=object()), patch("backend.app.youtube_owner_approval.verify_authenticated_channel_owner", return_value=self.owner):
                            with self.assertRaises(RuntimeError):
                                upload_video(
                                    self.video, {"snippet": {"title": "Test"}, "status": {"privacyStatus": "private"}},
                                    client_secrets=self.client_secrets, token_path=self.root / "token.json",
                                    rights_report_path=self.report, approval_record_path=self.root / "approval.json",
                                    rights_db_path=db_path, clip_id="clip-1", source_id="source-1",
                                    owner_approved=True, rights_confirmed=True, max_upload_bytes=DEFAULT_MAX_UPLOAD_BYTES,
                                )

    def test_report_assets_validated_before_grant_checks(self):
        registry = Mock()
        for report in (
            {"source_id": "source-1", "assets": "not-a-list"},
            {"source_id": "source-1", "assets": ["not-an-object"]},
            {"source_id": "source-1", "assets": [
                {"status": "scope_match_metadata_only", "source_id": 123}]},
            {"source_id": "source-1", "assets": [
                {"status": "scope_match_metadata_only", "source_id": "  "}]},
        ):
            with self.subTest(report=report):
                with self.assertRaises(PermissionError):
                    require_report_publish_permissions(report, registry, "source-1")
        registry.authorize.assert_not_called()

    def test_oauth_token_persistence_is_atomic_and_rejects_symlinks(self):
        token = self.root / "tokens" / "profile.json"
        _persist_oauth_token(token, '{"token": "synthetic"}')
        self.assertEqual(token.read_text(encoding="utf-8"), '{"token": "synthetic"}')
        self.assertEqual(list(token.parent.glob(".*.tmp*")), [])
        self.assertEqual([p.name for p in token.parent.iterdir()], ["profile.json"])
        link = self.root / "linked-token.json"
        try:
            link.symlink_to(token)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable")
        with self.assertRaisesRegex(PermissionError, "symbolic link"):
            _persist_oauth_token(link, '{"token": "other"}')
        self.assertEqual(token.read_text(encoding="utf-8"), '{"token": "synthetic"}')

    def test_revoked_permission_blocks_before_any_upload_api_request(self):
        db_path = self.root / "source_rights.sqlite3"
        registry, _, _ = self._write_upload_rights(db_path)
        registry.revoke("source-1", actor="test-owner")
        youtube = Mock()
        youtube.channels.return_value.list.return_value.execute.return_value = {
            "items": [{"id": "youtube-channel-456"}]
        }
        with patch.dict(sys.modules, self._mock_google_modules(youtube)):
            with patch.dict(os.environ, {"ARO_YOUTUBE_OWNER_GOOGLE_SUBJECT": "google-subject-123", "ARO_YOUTUBE_CHANNEL_ID": "youtube-channel-456"}):
                with patch("backend.app.youtube_upload._authorize_google", return_value=object()), patch("backend.app.youtube_owner_approval.verify_authenticated_channel_owner", return_value=self.owner):
                    with self.assertRaises(PermissionError):
                        upload_video(
                            self.video, {"snippet": {"title": "Test"}, "status": {"privacyStatus": "private"}},
                            client_secrets=self.client_secrets, token_path=self.root / "token.json",
                            rights_report_path=self.report, approval_record_path=self.root / "approval.json",
                            rights_db_path=db_path, clip_id="clip-1", source_id="source-1",
                            owner_approved=True, rights_confirmed=True, max_upload_bytes=DEFAULT_MAX_UPLOAD_BYTES,
                        )
        youtube.videos.return_value.insert.assert_not_called()

    def test_wrong_channel_blocks_before_any_upload_api_request(self):
        db_path = self.root / "source_rights.sqlite3"
        self._write_upload_rights(db_path)
        youtube = Mock()
        youtube.channels.return_value.list.return_value.execute.return_value = {
            "items": [{"id": "another-channel"}]
        }
        with patch.dict(sys.modules, self._mock_google_modules(youtube)):
            with patch.dict(os.environ, {"ARO_YOUTUBE_OWNER_GOOGLE_SUBJECT": "google-subject-123", "ARO_YOUTUBE_CHANNEL_ID": "youtube-channel-456"}):
                with patch("backend.app.youtube_upload._authorize_google", return_value=object()), patch("backend.app.youtube_owner_approval.verify_authenticated_channel_owner", side_effect=PermissionError("OAuth account does not resolve to the configured destination channel")):
                    with self.assertRaisesRegex(PermissionError, "does not resolve"):
                        upload_video(
                            self.video, {"snippet": {"title": "Test"}, "status": {"privacyStatus": "private"}},
                            client_secrets=self.client_secrets, token_path=self.root / "token.json",
                            rights_report_path=self.report, approval_record_path=self.root / "approval.json",
                            rights_db_path=db_path, clip_id="clip-1", source_id="source-1",
                            owner_approved=True, rights_confirmed=True, max_upload_bytes=DEFAULT_MAX_UPLOAD_BYTES,
                        )
        youtube.videos.return_value.insert.assert_not_called()

    def test_cli_requires_typed_per_clip_confirmation_to_record_approval(self):
        db_path = self.root / "source_rights.sqlite3"
        self._write_upload_rights(db_path)
        youtube = Mock()
        youtube.channels.return_value.list.return_value.execute.return_value = {
            "items": [{"id": "youtube-channel-456"}]
        }
        args = [
            "youtube_upload.py", str(self.video), "--rights-report", str(self.report),
            "--title", "THE ARO test", "--not-made-for-kids", "--approve-clip", "--client-secrets", str(self.client_secrets),
            "--clip-id", "clip-1", "--source-id", "source-1",
            "--approval-record", str(self.root / "new-approval.json"),
            "--rights-db", str(db_path),
        ]
        with patch.object(sys, "argv", args):
            with patch.dict(sys.modules, self._mock_google_modules(youtube)):
                with patch.dict(os.environ, {"ARO_YOUTUBE_OWNER_GOOGLE_SUBJECT": "google-subject-123", "ARO_YOUTUBE_CHANNEL_ID": "youtube-channel-456"}):
                    with patch("backend.app.youtube_upload._authorize_google", return_value=object()), patch("backend.app.youtube_owner_approval.verify_authenticated_channel_owner", return_value=self.owner):
                        with patch("builtins.input", return_value="NO"):
                            from backend.app.youtube_upload import main
                            self.assertEqual(main(), 2)
        self.assertFalse((self.root / "new-approval.json").exists())
        youtube.videos.return_value.insert.assert_not_called()

    def test_cli_records_approval_only_after_exact_typed_confirmation(self):
        db_path = self.root / "source_rights.sqlite3"
        self._write_upload_rights(db_path)
        youtube = Mock()
        youtube.channels.return_value.list.return_value.execute.return_value = {
            "items": [{"id": "youtube-channel-456"}]
        }
        approval_path = self.root / "new-approval.json"
        args = [
            "youtube_upload.py", str(self.video), "--rights-report", str(self.report),
            "--title", "THE ARO test", "--not-made-for-kids", "--approve-clip", "--client-secrets", str(self.client_secrets),
            "--clip-id", "clip-1", "--source-id", "source-1",
            "--approval-record", str(approval_path), "--rights-db", str(db_path),
        ]
        with patch.object(sys, "argv", args):
            with patch.dict(sys.modules, self._mock_google_modules(youtube)):
                with patch.dict(os.environ, {"ARO_YOUTUBE_OWNER_GOOGLE_SUBJECT": "google-subject-123", "ARO_YOUTUBE_CHANNEL_ID": "youtube-channel-456"}):
                    with patch("backend.app.youtube_upload._authorize_google", return_value=object()), patch("backend.app.youtube_owner_approval.verify_authenticated_channel_owner", return_value=self.owner):
                        with patch("builtins.input", return_value="APPROVE PRIVATE clip-1"):
                            from backend.app.youtube_upload import main
                            self.assertEqual(main(), 0)
        approval = json.loads(approval_path.read_text(encoding="utf-8"))
        self.assertEqual(approval["clip_id"], "clip-1")
        self.assertEqual(approval["source_id"], "source-1")
        self.assertEqual(approval["reviewer_channel_id"], "youtube-channel-456")
        self.assertEqual(approval["reviewer_google_subject"], "google-subject-123")
        self.assertEqual(approval["privacy"], "private")
        youtube.videos.return_value.insert.assert_not_called()

    def test_upload_rejects_different_google_account_even_for_same_channel(self):
        db_path = self.root / "source_rights.sqlite3"
        self._write_upload_rights(db_path)
        youtube = Mock()
        google = types.ModuleType("google")
        auth = types.ModuleType("google.auth")
        transport = types.ModuleType("google.auth.transport")
        requests = types.ModuleType("google.auth.transport.requests")
        oauth2 = types.ModuleType("google.oauth2")
        id_token = types.ModuleType("google.oauth2.id_token")
        requests.Request = Mock(return_value=object())
        id_token.verify_oauth2_token = Mock(return_value={
            "sub": "different-google-subject",
            "iss": "https://accounts.google.com",
            "azp": "client-id",
        })
        google.auth = auth
        auth.transport = transport
        transport.requests = requests
        google.oauth2 = oauth2
        oauth2.id_token = id_token
        modules = self._mock_google_modules(youtube)
        modules.update({
            "google": google,
            "google.auth": auth,
            "google.auth.transport": transport,
            "google.auth.transport.requests": requests,
            "google.oauth2": oauth2,
            "google.oauth2.id_token": id_token,
        })
        with patch.dict(sys.modules, modules):
            with patch.dict(os.environ, {
                "ARO_YOUTUBE_CHANNEL_ID": "youtube-channel-456",
                "ARO_YOUTUBE_OWNER_GOOGLE_SUBJECT": "google-subject-456",
            }):
                with patch(
                    "backend.app.youtube_upload._authorize_google",
                    return_value=Mock(id_token="mock-token"),
                ):
                    with self.assertRaisesRegex(
                        PermissionError, "not the configured channel owner"
                    ):
                        upload_video(
                            self.video,
                            {"snippet": {"title": "Test"}, "status": {"privacyStatus": "private"}},
                            client_secrets=self.client_secrets,
                            token_path=self.root / "token.json",
                            rights_report_path=self.report,
                            approval_record_path=self.root / "approval.json",
                            rights_db_path=db_path,
                            clip_id="clip-1",
                            source_id="source-1",
                            owner_approved=True,
                            rights_confirmed=True, max_upload_bytes=DEFAULT_MAX_UPLOAD_BYTES,
                        )
        id_token.verify_oauth2_token.assert_called_once_with(
            "mock-token", unittest.mock.ANY, audience="client-id"
        )
        youtube.channels.assert_not_called()
        youtube.videos.return_value.insert.assert_not_called()

    def test_upload_rejects_private_approval_for_public_visibility(self):
        db_path = self.root / "source_rights.sqlite3"
        self._write_upload_rights(db_path)
        youtube = Mock()
        with patch.dict(sys.modules, self._mock_google_modules(youtube)):
            with patch.dict(os.environ, {"ARO_YOUTUBE_OWNER_GOOGLE_SUBJECT": "google-subject-123", "ARO_YOUTUBE_CHANNEL_ID": "youtube-channel-456"}):
                with patch("backend.app.youtube_upload._authorize_google", return_value=object()), patch("backend.app.youtube_owner_approval.verify_authenticated_channel_owner", return_value=self.owner):
                    with self.assertRaisesRegex(PermissionError, "only permits PRIVATE"):
                        upload_video(
                            self.video, {"snippet": {"title": "Test"}, "status": {"privacyStatus": "public"}},
                            client_secrets=self.client_secrets, token_path=self.root / "token.json",
                            rights_report_path=self.report, approval_record_path=self.root / "approval.json",
                            rights_db_path=db_path, clip_id="clip-1", source_id="source-1",
                            owner_approved=True, rights_confirmed=True, max_upload_bytes=DEFAULT_MAX_UPLOAD_BYTES,
                        )
        youtube.videos.return_value.insert.assert_not_called()

    def test_upload_rejects_clip_or_source_identifier_mismatch(self):
        db_path = self.root / "source_rights.sqlite3"
        self._write_upload_rights(db_path)
        youtube = Mock()
        youtube.channels.return_value.list.return_value.execute.return_value = {
            "items": [{"id": "youtube-channel-456"}]
        }
        with patch.dict(sys.modules, self._mock_google_modules(youtube)):
            with patch.dict(os.environ, {"ARO_YOUTUBE_OWNER_GOOGLE_SUBJECT": "google-subject-123", "ARO_YOUTUBE_CHANNEL_ID": "youtube-channel-456"}):
                with patch("backend.app.youtube_upload._authorize_google", return_value=object()), patch("backend.app.youtube_owner_approval.verify_authenticated_channel_owner", return_value=self.owner):
                    with self.assertRaisesRegex(PermissionError, "do not match"):
                        upload_video(
                            self.video, {"snippet": {"title": "Test"}, "status": {"privacyStatus": "private"}},
                            client_secrets=self.client_secrets, token_path=self.root / "token.json",
                            rights_report_path=self.report, approval_record_path=self.root / "approval.json",
                            rights_db_path=db_path, clip_id="other-clip", source_id="source-1",
                            owner_approved=True, rights_confirmed=True, max_upload_bytes=DEFAULT_MAX_UPLOAD_BYTES,
                        )
        youtube.videos.return_value.insert.assert_not_called()

    def test_cli_passes_exact_clip_and_source_to_upload_boundary(self):
        db_path = self.root / "source_rights.sqlite3"
        self._write_upload_rights(db_path)
        approval_path = self.root / "approval.json"
        args = [
            "youtube_upload.py", str(self.video), "--rights-report", str(self.report),
            "--title", "THE ARO test", "--not-made-for-kids", "--upload",
            "--owner-approved", "--confirm-rights", "--clip-id", "clip-1",
            "--source-id", "source-1", "--approval-record", str(approval_path),
            "--rights-db", str(db_path), "--max-upload-bytes",
            str(DEFAULT_MAX_UPLOAD_BYTES),
        ]
        with patch.object(sys, "argv", args), patch.dict(os.environ, {"ARO_YOUTUBE_OWNER_GOOGLE_SUBJECT": "google-subject-123", "ARO_YOUTUBE_CHANNEL_ID": "youtube-channel-456"}):
            with patch("backend.app.youtube_upload.upload_video", return_value={"video_id": "mock-id", "url": "https://youtube.invalid/mock-id"}) as upload:
                from backend.app.youtube_upload import main
                self.assertEqual(main(), 0)
        self.assertEqual(upload.call_args.kwargs["clip_id"], "clip-1")
        self.assertEqual(upload.call_args.kwargs["source_id"], "source-1")
        self.assertTrue(upload.call_args.kwargs["owner_approved"])
        self.assertTrue(upload.call_args.kwargs["rights_confirmed"])
        self.assertEqual(
            upload.call_args.kwargs["max_upload_bytes"], DEFAULT_MAX_UPLOAD_BYTES
        )
        self.assertEqual(upload.call_args.kwargs["expected_google_subject"], "google-subject-123")
        self.assertEqual(upload.call_args.kwargs["expected_channel_id"], "youtube-channel-456")



    def test_upload_video_requires_explicit_device_limit_before_oauth(self):
        with patch("backend.app.youtube_upload._authorize_google") as authorize:
            with self.assertRaisesRegex(PermissionError, "explicit device-selected"):
                upload_video(
                    self.video,
                    {"snippet": {"title": "Test"}, "status": {"privacyStatus": "private"}},
                    client_secrets=self.client_secrets,
                    token_path=self.root / "token.json",
                    rights_report_path=self.report,
                    approval_record_path=self.root / "approval.json",
                    rights_db_path=self.root / "source_rights.sqlite3",
                    clip_id="clip-1",
                    source_id="source-1",
                    owner_approved=True,
                    rights_confirmed=True,
                )
        authorize.assert_not_called()
        self.assertFalse((self.root / "token.json").exists())

    def test_cli_upload_without_explicit_limit_stops_before_upload(self):
        db_path = self.root / "source_rights.sqlite3"
        self._write_upload_rights(db_path)
        args = [
            "youtube_upload.py", str(self.video), "--rights-report", str(self.report),
            "--title", "THE ARO test", "--not-made-for-kids", "--upload",
            "--owner-approved", "--confirm-rights", "--clip-id", "clip-1",
            "--source-id", "source-1",
            "--approval-record", str(self.root / "approval.json"),
            "--rights-db", str(db_path),
        ]
        with patch.object(sys, "argv", args):
            with patch("backend.app.youtube_upload.upload_video") as upload:
                from backend.app.youtube_upload import main
                self.assertEqual(main(), 2)
        upload.assert_not_called()

    def test_upload_fails_closed_without_owner_env_config(self):
        db_path = self.root / "source_rights.sqlite3"
        self._write_upload_rights(db_path)
        youtube = Mock()
        env = {k: v for k, v in os.environ.items()
               if k not in ("ARO_YOUTUBE_OWNER_GOOGLE_SUBJECT", "ARO_YOUTUBE_CHANNEL_ID")}
        with patch.dict(sys.modules, self._mock_google_modules(youtube)):
            with patch.dict(os.environ, env, clear=True):
                with self.assertRaisesRegex(PermissionError, "destination profile or owner/channel"):
                    upload_video(
                        self.video, {"snippet": {"title": "Test"}, "status": {"privacyStatus": "private"}},
                        client_secrets=self.client_secrets, token_path=self.root / "token.json",
                        rights_report_path=self.report, approval_record_path=self.root / "approval.json",
                        rights_db_path=db_path, clip_id="clip-1", source_id="source-1",
                        owner_approved=True, rights_confirmed=True, max_upload_bytes=DEFAULT_MAX_UPLOAD_BYTES,
                    )
        youtube.videos.return_value.insert.assert_not_called()

    def test_cli_approve_and_upload_must_be_separate_invocations(self):
        args = [
            "youtube_upload.py", str(self.video), "--rights-report", str(self.report),
            "--title", "THE ARO test", "--not-made-for-kids",
            "--approve-clip", "--upload", "--owner-approved", "--confirm-rights",
        ]
        with patch.object(sys, "argv", args):
            from backend.app.youtube_upload import main
            self.assertEqual(main(), 2)


    def test_upload_gates_reject_before_google_import(self):
        # Optional googleapiclient absent/broken must not mask the gates.
        broken = {"googleapiclient": None, "googleapiclient.discovery": None,
                  "googleapiclient.http": None}
        cases = [
            ({"privacyStatus": "unlisted"}, True, True, "only permits PRIVATE"),
            ({"privacyStatus": "private"}, False, True, "owner-approved"),
            ({"privacyStatus": "private"}, True, False, "owner-approved"),
        ]
        for status, owner_ok, rights_ok, message in cases:
            with self.subTest(status=status, owner_ok=owner_ok, rights_ok=rights_ok):
                with patch.dict(sys.modules, broken):
                    with patch("backend.app.youtube_upload._authorize_google") as authorize:
                        with self.assertRaisesRegex(PermissionError, message):
                            upload_video(
                                self.video,
                                {"snippet": {"title": "Test"}, "status": status},
                                client_secrets=self.client_secrets,
                                token_path=self.root / "token.json",
                                rights_report_path=self.report,
                                approval_record_path=self.root / "approval.json",
                                rights_db_path=self.root / "source_rights.sqlite3",
                                clip_id="clip-1", source_id="source-1",
                                owner_approved=owner_ok, rights_confirmed=rights_ok,
                            )
                authorize.assert_not_called()

    def test_source_mutation_after_final_checks_cannot_change_uploaded_bytes(self):
        db_path = self.root / "source_rights.sqlite3"
        self._write_upload_rights(db_path)
        approved_bytes = self.video.read_bytes()
        captured = {}
        youtube = Mock()
        youtube.channels.return_value.list.return_value.execute.return_value = {
            "items": [{"id": "youtube-channel-456"}]
        }
        def mutate_then_insert(**kwargs):
            # insert() runs after the final approval/hash and rights checks;
            # a same-user mutation of the source path must not reach YouTube.
            self.video.write_bytes(b"tampered after final approval checks")
            captured["media"] = kwargs["media_body"]
            return youtube.videos.return_value.insert.return_value
        youtube.videos.return_value.insert.side_effect = mutate_then_insert
        def execute_upload(num_retries):
            captured["media"].stream.seek(0)
            captured["uploaded_bytes"] = captured["media"].stream.read()
            return {"id": "immutable-video", "status": {"privacyStatus": "private"}}
        youtube.videos.return_value.insert.return_value.execute.side_effect = execute_upload
        with patch.dict(sys.modules, self._mock_google_modules(youtube)):
            with patch.dict(os.environ, {"ARO_YOUTUBE_OWNER_GOOGLE_SUBJECT": "google-subject-123", "ARO_YOUTUBE_CHANNEL_ID": "youtube-channel-456"}):
                with patch("backend.app.youtube_upload._authorize_google", return_value=object()), patch("backend.app.youtube_owner_approval.verify_authenticated_channel_owner", return_value=self.owner):
                    result = upload_video(
                        self.video, {"snippet": {"title": "Test"}, "status": {"privacyStatus": "private"}},
                        client_secrets=self.client_secrets, token_path=self.root / "token.json",
                        rights_report_path=self.report, approval_record_path=self.root / "approval.json",
                        rights_db_path=db_path, clip_id="clip-1", source_id="source-1",
                        owner_approved=True, rights_confirmed=True, max_upload_bytes=DEFAULT_MAX_UPLOAD_BYTES,
                    )
        self.assertEqual(result["video_id"], "immutable-video")
        self.assertEqual(captured["uploaded_bytes"], approved_bytes)
        self.assertNotEqual(self.video.read_bytes(), approved_bytes)

    def test_validate_upload_enforces_max_upload_bytes(self):
        size = self.video.stat().st_size
        video, _body = validate_upload(
            self.video, self.report, title="Approved title",
            made_for_kids=False, max_upload_bytes=size,
        )
        self.assertEqual(video, self.video)
        with self.assertRaisesRegex(ValueError, "exceeds the configured upload limit"):
            validate_upload(
                self.video, self.report, title="Approved title",
                made_for_kids=False, max_upload_bytes=size - 1,
            )
        for bad in (0, -1, True, "1024", 1.5):
            with self.subTest(max_upload_bytes=bad):
                with self.assertRaisesRegex(ValueError, "positive integer"):
                    validate_upload(
                        self.video, self.report, title="Approved title",
                        made_for_kids=False, max_upload_bytes=bad,
                    )
        self.assertEqual(DEFAULT_MAX_UPLOAD_BYTES, 256 * 1024 * 1024)

    def test_read_stream_limit_is_cumulative_across_chunks(self):
        # Draft PR #108 regression: 4-byte chunk fits a 4-byte ceiling, the
        # next 1-byte chunk must be rejected before it is retained.
        class Reader:
            def __init__(self):
                self.chunks = [b"1234", b"5"]
                self.reads = 0
            def read(self, _size):
                self.reads += 1
                return self.chunks.pop(0) if self.chunks else b""
        reader = Reader()
        with self.assertRaisesRegex(ValueError, "exceeds the configured upload limit of 4 bytes"):
            _read_stream_with_limit(reader, 4)
        self.assertEqual(reader.reads, 2)
        import io as _io
        self.assertEqual(_read_stream_with_limit(_io.BytesIO(b"1234"), 4), b"1234")

    def test_upload_video_rejects_oversize_before_oauth_or_api(self):
        with patch("backend.app.youtube_upload._authorize_google") as authorize:
            with self.assertRaisesRegex(ValueError, "exceeds the configured upload limit"):
                upload_video(
                    self.video,
                    {"snippet": {"title": "Test"}, "status": {"privacyStatus": "private"}},
                    client_secrets=self.client_secrets,
                    token_path=self.root / "token.json",
                    rights_report_path=self.report,
                    approval_record_path=self.root / "approval.json",
                    rights_db_path=self.root / "source_rights.sqlite3",
                    clip_id="clip-1", source_id="source-1",
                    owner_approved=True, rights_confirmed=True,
                    max_upload_bytes=4,
                )
        authorize.assert_not_called()

    def test_upload_rejects_non_private_before_oauth_or_api(self):
        for privacy in ("unlisted", "public", None):
            with self.subTest(privacy=privacy):
                with patch("backend.app.youtube_upload._authorize_google") as authorize:
                    with self.assertRaisesRegex(PermissionError, "only permits PRIVATE"):
                        upload_video(
                            self.video,
                            {"snippet": {"title": "Test"}, "status": {"privacyStatus": privacy}},
                            client_secrets=self.client_secrets,
                            token_path=self.root / "token.json",
                            rights_report_path=self.report,
                            approval_record_path=self.root / "approval.json",
                            rights_db_path=self.root / "source_rights.sqlite3",
                            clip_id="clip-1", source_id="source-1",
                            owner_approved=True, rights_confirmed=True, max_upload_bytes=DEFAULT_MAX_UPLOAD_BYTES,
                        )
                authorize.assert_not_called()


class YouTubeDestinationProfileTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.secrets = self.root / ".secrets"
        self.secrets.mkdir()
        self.config = self.secrets / "destination_profiles.json"
        self.config.write_text(json.dumps({
            "profiles": {
                "aroanmol7": {
                    "google_subject": "google-subject-one",
                    "channel_id": "UC1234567890abcdef",
                },
                "the_arro07": {
                    "google_subject": "google-subject-two",
                    "channel_id": "UCabcdef1234567890",
                },
            }
        }), encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def test_profiles_resolve_to_distinct_channel_and_token_paths(self):
        first = load_destination_profile(self.config, "aroanmol7")
        second = load_destination_profile(self.config, "the_arro07")
        self.assertEqual(first["channel_id"], "UC1234567890abcdef")
        self.assertEqual(second["channel_id"], "UCabcdef1234567890")
        self.assertNotEqual(first["google_subject"], second["google_subject"])
        self.assertNotEqual(first["token_path"], second["token_path"])
        # Canonical parent: Windows may hand back an 8.3-alias temp path
        # (RUNNER~1) while production returns the resolved path (draft #300).
        canonical = self.config.resolve(strict=True).parent
        self.assertEqual(first["token_path"], canonical / "tokens" / "aroanmol7.json")
        self.assertEqual(second["token_path"], canonical / "tokens" / "the_arro07.json")

    def test_profile_name_cannot_escape_token_directory(self):
        with self.assertRaisesRegex(ValueError, "letters, numbers"):
            load_destination_profile(self.config, "../outside")

    def test_metadata_dry_run_does_not_require_oauth_profile(self):
        args = [
            "youtube_upload.py", str(self.root / "sample.mp4"),
            "--rights-report", str(self.root / "dryrun-report.json"),
            "--title", "THE ARO dry run", "--not-made-for-kids",
        ]
        (self.root / "sample.mp4").write_bytes(b"synthetic")
        (self.root / "dryrun-report.json").write_text(json.dumps({
            "status": "ready_for_human_review", "platform": "youtube",
            "assets": [{"status": "declared_original_requires_human_confirmation"}],
            "errors": [],
            "review": {
                "approved_for_upload": False,
                "permission_evidence_human_verification_required": True,
                "all_embedded_music_and_third_party_rights_review_required": True,
                "original_asset_declarations_human_confirmation_required": True,
                "human_edit_and_platform_policy_review_required": True,
            },
        }), encoding="utf-8")
        with patch.object(sys, "argv", args), patch.dict(os.environ, {}, clear=True):
            from backend.app.youtube_upload import main
            self.assertEqual(main(), 0)

    def test_profile_config_outside_secrets_fails_closed(self):
        outside = self.root / "destination_profiles.json"
        outside.write_text(self.config.read_text(encoding="utf-8"), encoding="utf-8")
        with self.assertRaisesRegex(PermissionError, r"\.secrets directory"):
            load_destination_profile(outside, "aroanmol7")

    def test_unknown_profile_fails_closed(self):
        with self.assertRaisesRegex(PermissionError, "unknown destination profile"):
            load_destination_profile(self.config, "not-a-channel")

    def test_duplicate_channel_mapping_fails_closed(self):
        payload = json.loads(self.config.read_text(encoding="utf-8"))
        payload["profiles"]["the_arro07"]["channel_id"] = payload["profiles"]["aroanmol7"]["channel_id"]
        self.config.write_text(json.dumps(payload), encoding="utf-8")
        with self.assertRaisesRegex(PermissionError, "unique YouTube channel ID"):
            load_destination_profile(self.config, "aroanmol7")

    def test_case_colliding_profile_names_fail_closed(self):
        payload = json.loads(self.config.read_text(encoding="utf-8"))
        payload["profiles"]["AROANMOL7"] = {
            "google_subject": "google-subject-three",
            "channel_id": "UCfedcba0987654321",
        }
        self.config.write_text(json.dumps(payload), encoding="utf-8")
        with self.assertRaisesRegex(PermissionError, "unique without regard to case"):
            load_destination_profile(self.config, "aroanmol7")

    def test_profile_requires_config_and_name_together(self):
        with self.assertRaisesRegex(PermissionError, "must be supplied together"):
            resolve_destination_identity(
                config_path=self.config, profile_name=None, token_override=None
            )

    def test_profile_token_path_cannot_be_overridden(self):
        with self.assertRaisesRegex(PermissionError, "cannot override"):
            resolve_destination_identity(
                config_path=self.config, profile_name="aroanmol7",
                token_override=self.root / "shared-token.json",
            )

    def test_profile_resolution_keeps_channels_isolated(self):
        first = resolve_destination_identity(
            config_path=self.config, profile_name="aroanmol7", token_override=None
        )
        second = resolve_destination_identity(
            config_path=self.config, profile_name="the_arro07", token_override=None
        )
        self.assertEqual(first[1], "UC1234567890abcdef")
        self.assertEqual(second[1], "UCabcdef1234567890")
        self.assertNotEqual(first[2], second[2])

    def test_profile_approval_records_must_use_profile_named_directory(self):
        valid_path = self.root / "local_approvals" / "aroanmol7" / "clip-001.json"
        validate_destination_approval_path(valid_path, "aroanmol7")
        with self.assertRaisesRegex(PermissionError, "directory named for destination profile"):
            validate_destination_approval_path(
                self.root / "local_approvals" / "shared" / "clip-001.json", "aroanmol7"
            )

    def test_profile_approval_record_path_is_required(self):
        with self.assertRaisesRegex(PermissionError, "profile-specific --approval-record"):
            validate_destination_approval_path(None, "aroanmol7")
    def test_symlinked_profile_config_fails_closed(self):
        link = self.root / "linked_profiles.json"
        try:
            link.symlink_to(self.config)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable")
        with self.assertRaisesRegex(PermissionError, "regular local file"):
            load_destination_profile(link, "aroanmol7")

    def test_secrets_directory_symlink_cannot_escape(self):
        external_secrets = self.root / "external" / ".secrets"
        external_secrets.mkdir(parents=True)
        (external_secrets / "destination_profiles.json").write_text(
            self.config.read_text(encoding="utf-8"), encoding="utf-8"
        )
        self.config.unlink()
        self.secrets.rmdir()
        try:
            self.secrets.symlink_to(external_secrets, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("directory symlinks unavailable")
        with self.assertRaisesRegex(PermissionError, "must not be a symlink"):
            load_destination_profile(self.config, "aroanmol7")

    def test_token_directory_symlink_cannot_escape(self):
        external_tokens = self.root / "external" / "tokens"
        external_tokens.mkdir(parents=True)
        try:
            (self.secrets / "tokens").symlink_to(
                external_tokens, target_is_directory=True
            )
        except (OSError, NotImplementedError):
            self.skipTest("directory symlinks unavailable")
        with self.assertRaisesRegex(PermissionError, "token directory must not"):
            load_destination_profile(self.config, "aroanmol7")

    def test_profile_config_replacement_between_stat_and_open_is_rejected(self):
        replacement = self.root / "replacement_profiles.json"
        replacement.write_text(self.config.read_text(encoding="utf-8"), encoding="utf-8")
        real_open = __import__("os").open

        def replace_then_open(path, flags, *args, **kwargs):
            if Path(path) == self.config:
                __import__("os").replace(replacement, self.config)
            return real_open(path, flags, *args, **kwargs)

        with patch("backend.app.youtube_upload.os.open", side_effect=replace_then_open):
            with self.assertRaisesRegex(PermissionError, "changed while opening"):
                load_destination_profile(self.config, "aroanmol7")

    def test_partial_expected_identity_fails_before_oauth(self):
        video = self.root / "clip.mp4"
        video.write_bytes(b"synthetic")
        with patch("backend.app.youtube_upload._authorize_google") as authorize:
            with self.assertRaisesRegex(PermissionError, "must be supplied together"):
                upload_video(
                    video,
                    {"snippet": {"title": "Test"},
                     "status": {"privacyStatus": "private"}},
                    client_secrets=self.root / "client.json",
                    token_path=self.root / "tokens" / "aroanmol7.json",
                    rights_report_path=self.root / "report.json",
                    approval_record_path=self.root / "aroanmol7" / "a.json",
                    rights_db_path=self.root / "rights.sqlite3",
                    clip_id="clip-1", source_id="source-1",
                    owner_approved=True, rights_confirmed=True, max_upload_bytes=DEFAULT_MAX_UPLOAD_BYTES,
                    expected_google_subject="google-subject-one",
                )
        authorize.assert_not_called()

    def test_upload_cli_passes_selected_profile_identity_and_token_path(self):
        # Draft PR #296 regression, adapted to current main: the real CLI
        # argument/profile resolution path must hand the selected profile's
        # Google subject, exact channel ID and isolated token path to the
        # upload boundary (mocked; no OAuth or network).
        video = self.root / "profile-clip.mp4"
        video.write_bytes(b"synthetic video bytes")
        report = self.root / "profile-rights.json"
        report.write_text(json.dumps({
            "status": "ready_for_human_review",
            "platform": "youtube",
            "assets": [{"status": "declared_original_requires_human_confirmation"}],
            "errors": [],
            "clip_id": "profile-clip-1",
            "source_id": "profile-source-1",
            "review": {
                "approved_for_upload": False,
                "permission_evidence_human_verification_required": True,
                "all_embedded_music_and_third_party_rights_review_required": True,
                "original_asset_declarations_human_confirmation_required": True,
                "human_edit_and_platform_policy_review_required": True,
            },
        }), encoding="utf-8")
        approval = self.root / "approvals" / "aroanmol7" / "profile-clip-1.json"
        args = [
            "youtube_upload.py", str(video),
            "--rights-report", str(report),
            "--title", "THE ARO profile routing regression",
            "--not-made-for-kids",
            "--destination-config", str(self.config),
            "--destination-profile", "aroanmol7",
            "--upload", "--owner-approved", "--confirm-rights",
            "--clip-id", "profile-clip-1",
            "--source-id", "profile-source-1",
            "--approval-record", str(approval),
            "--rights-db", str(self.root / "rights.sqlite3"),
            "--max-upload-bytes", str(DEFAULT_MAX_UPLOAD_BYTES),
        ]
        with patch.object(sys, "argv", args), patch.dict(os.environ, {}, clear=True):
            with patch("backend.app.youtube_upload.upload_video", return_value={
                "video_id": "mock-profile-video",
                "url": "https://youtube.invalid/mock-profile-video",
            }) as upload:
                from backend.app.youtube_upload import main
                self.assertEqual(main(), 0)
        kwargs = upload.call_args.kwargs
        self.assertEqual(kwargs["expected_google_subject"], "google-subject-one")
        self.assertEqual(kwargs["expected_channel_id"], "UC1234567890abcdef")
        self.assertEqual(
            kwargs["token_path"],
            self.config.resolve(strict=True).parent / "tokens" / "aroanmol7.json",
        )
        self.assertEqual(kwargs["clip_id"], "profile-clip-1")
        self.assertEqual(kwargs["source_id"], "profile-source-1")
        self.assertEqual(kwargs["approval_record_path"], approval)


if __name__ == "__main__":
    unittest.main()
