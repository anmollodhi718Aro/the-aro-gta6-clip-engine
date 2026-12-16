"""Mocked security tests for OAuth-bound, durable YouTube owner approvals."""
import json
import os
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from backend.app.rights_registry import SourceRightsRegistry
from backend.app.youtube_owner_approval import (
    MAX_OWNER_APPROVAL_RECORD_BYTES,
    AuthenticatedChannelOwner,
    require_current_owner_approval,
    sha256_bytes,
    sha256_file,
    verify_authenticated_channel_owner,
    write_owner_approval_record,
)

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc)
OWNER = AuthenticatedChannelOwner("google-subject-123", "youtube-channel-456")


class OwnerApprovalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.video = self.root / "clip.mp4"
        self.video.write_bytes(b"test video bytes")
        self.record = self.root / "approval.json"
        self.registry = SourceRightsRegistry(self.root / "rights.sqlite3")
        self.registry.register({
            "source_id": "source-1",
            "source_url": "https://example.invalid/owner-provided-source",
            "grantor": "creator-owner",
            "evidence_ref": "local-evidence:permission-001",
            "allowed_uses": ["edit", "publish"],
            "platforms": ["youtube"],
            "valid_from": (NOW - timedelta(days=1)).isoformat(),
            "expires_at": (NOW + timedelta(days=2)).isoformat(),
        })
        write_owner_approval_record(
            self.record, clip_id="clip-1", source_id="source-1",
            video_path=self.video, owner=OWNER, privacy="private", confirmed=True,
            at=NOW, expires_at=NOW + timedelta(hours=12),
        )

    def tearDown(self):
        self.temp.cleanup()

    def gate(self, **overrides):
        args = {
            "approval_path": self.record,
            "clip_id": "clip-1",
            "source_id": "source-1",
            "video_path": self.video,
            "owner": OWNER,
            "privacy": "private",
            "rights_registry": self.registry,
            "at": NOW + timedelta(minutes=1),
        }
        args.update(overrides)
        require_current_owner_approval(**args)

    def test_approval_accepts_exact_bytes_sha256(self):
        digest = sha256_bytes(self.video.read_bytes())
        self.assertEqual(digest, sha256_file(self.video))
        self.gate(video_path=None, video_sha256=digest)
        self.gate(video_path=None, video_sha256=digest.upper())

    def test_approval_rejects_wrong_or_malformed_bytes_sha256(self):
        for bad in (sha256_bytes(b"other bytes"), "zz" * 32, "abc", 123, True):
            with self.subTest(bad=bad):
                with self.assertRaises(PermissionError):
                    self.gate(video_path=None, video_sha256=bad)

    def test_approval_requires_exactly_one_video_identity(self):
        with self.assertRaisesRegex(PermissionError, "exactly one"):
            self.gate(video_sha256=sha256_file(self.video))
        with self.assertRaisesRegex(PermissionError, "exactly one"):
            self.gate(video_path=None)

    def test_sha256_bytes_rejects_mutable_or_text_payloads(self):
        for bad in (bytearray(b"x"), "x", None):
            with self.subTest(bad=type(bad).__name__):
                with self.assertRaises(TypeError):
                    sha256_bytes(bad)

    def _mock_google_modules(self, claims):
        google = types.ModuleType("google")
        auth = types.ModuleType("google.auth")
        transport = types.ModuleType("google.auth.transport")
        requests = types.ModuleType("google.auth.transport.requests")
        oauth2 = types.ModuleType("google.oauth2")
        id_token = types.ModuleType("google.oauth2.id_token")
        requests.Request = Mock(return_value=object())
        id_token.verify_oauth2_token = Mock(return_value=claims)
        google.auth = auth
        auth.transport = transport
        transport.requests = requests
        google.oauth2 = oauth2
        oauth2.id_token = id_token
        return {
            "google": google,
            "google.auth": auth,
            "google.auth.transport": transport,
            "google.auth.transport.requests": requests,
            "google.oauth2": oauth2,
            "google.oauth2.id_token": id_token,
        }, id_token

    def test_oauth_subject_and_youtube_channel_are_both_verified(self):
        modules, id_token = self._mock_google_modules({
            "sub": OWNER.google_subject,
            "iss": "https://accounts.google.com",
            "azp": "client-id",
        })
        youtube = Mock()
        youtube.channels.return_value.list.return_value.execute.return_value = {
            "items": [{"id": OWNER.channel_id}]
        }
        credentials = SimpleNamespace(id_token="signed-id-token")
        with patch.dict(sys.modules, modules):
            actual = verify_authenticated_channel_owner(
                credentials, youtube, oauth_client_id="client-id",
                expected_google_subject=OWNER.google_subject,
                expected_channel_id=OWNER.channel_id,
            )
        self.assertEqual(actual, OWNER)
        id_token.verify_oauth2_token.assert_called_once()
        youtube.channels.return_value.list.assert_called_once_with(part="id", mine=True)

    def test_different_google_account_is_rejected_even_for_same_channel(self):
        modules, _ = self._mock_google_modules({
            "sub": "different-google-account",
            "iss": "accounts.google.com",
            "azp": "client-id",
        })
        youtube = Mock()
        credentials = SimpleNamespace(id_token="signed-id-token")
        with patch.dict(sys.modules, modules):
            with self.assertRaisesRegex(PermissionError, "not the configured channel owner"):
                verify_authenticated_channel_owner(
                    credentials, youtube, oauth_client_id="client-id",
                    expected_google_subject=OWNER.google_subject,
                    expected_channel_id=OWNER.channel_id,
                )
        youtube.channels.assert_not_called()

    def test_missing_oidc_identity_token_fails_closed(self):
        with self.assertRaisesRegex(PermissionError, "no OpenID Connect"):
            verify_authenticated_channel_owner(
                SimpleNamespace(id_token=None), Mock(), oauth_client_id="client-id",
                expected_google_subject=OWNER.google_subject,
                expected_channel_id=OWNER.channel_id,
            )

    def test_invalid_issuer_or_authorized_party_fails_closed(self):
        for claims in (
            {"sub": OWNER.google_subject, "iss": "untrusted.example"},
            {"sub": OWNER.google_subject, "iss": "accounts.google.com", "azp": "other-client"},
        ):
            modules, _ = self._mock_google_modules(claims)
            with patch.dict(sys.modules, modules):
                with self.assertRaisesRegex(PermissionError, "valid subject, issuer or authorized party"):
                    verify_authenticated_channel_owner(
                        SimpleNamespace(id_token="signed-id-token"), Mock(),
                        oauth_client_id="client-id",
                        expected_google_subject=OWNER.google_subject,
                        expected_channel_id=OWNER.channel_id,
                    )

    def test_missing_or_mismatched_channel_fails_closed(self):
        with self.assertRaisesRegex(PermissionError, "configured Google owner subject"):
            verify_authenticated_channel_owner(
                SimpleNamespace(id_token="token"), Mock(), oauth_client_id="",
                expected_google_subject=OWNER.google_subject,
                expected_channel_id=OWNER.channel_id,
            )
        modules, _ = self._mock_google_modules({
            "sub": OWNER.google_subject, "iss": "accounts.google.com",
        })
        youtube = Mock()
        youtube.channels.return_value.list.return_value.execute.return_value = {
            "items": [{"id": "another-channel"}]
        }
        with patch.dict(sys.modules, modules):
            with self.assertRaisesRegex(PermissionError, "does not resolve"):
                verify_authenticated_channel_owner(
                    SimpleNamespace(id_token="signed-id-token"), youtube,
                    oauth_client_id="client-id",
                    expected_google_subject=OWNER.google_subject,
                    expected_channel_id=OWNER.channel_id,
                )

    def test_channel_lookup_error_fails_closed(self):
        modules, _ = self._mock_google_modules({
            "sub": OWNER.google_subject, "iss": "accounts.google.com",
        })
        youtube = Mock()
        youtube.channels.return_value.list.return_value.execute.side_effect = RuntimeError("offline")
        with patch.dict(sys.modules, modules):
            with self.assertRaisesRegex(PermissionError, "could not verify"):
                verify_authenticated_channel_owner(
                    SimpleNamespace(id_token="signed-id-token"), youtube,
                    oauth_client_id="client-id",
                    expected_google_subject=OWNER.google_subject,
                    expected_channel_id=OWNER.channel_id,
                )

    def test_pending_or_rejected_decision_cannot_pass_upload_gate(self):
        original = json.loads(self.record.read_text(encoding="utf-8"))
        for decision in ("pending", "rejected", "needs_review"):
            altered = dict(original, decision=decision)
            self.record.write_text(json.dumps(altered), encoding="utf-8")
            with self.assertRaisesRegex(PermissionError, "does not match"):
                self.gate()
        self.record.write_text(json.dumps(original), encoding="utf-8")

    def test_missing_source_rights_cannot_pass_upload_gate(self):
        empty_registry = SourceRightsRegistry(self.root / "empty-rights.sqlite3")
        with self.assertRaisesRegex(PermissionError, "no recorded rights"):
            self.gate(rights_registry=empty_registry)

    def test_matching_owner_clip_source_hash_and_publish_permission_pass(self):
        self.gate()

    def test_cannot_create_record_without_explicit_confirmation(self):
        with self.assertRaisesRegex(PermissionError, "explicit channel-owner confirmation"):
            write_owner_approval_record(
                self.record, clip_id="clip-1", source_id="source-1",
                video_path=self.video, owner=OWNER, privacy="private",
                confirmed=False, at=NOW,
            )

    def test_existing_approval_record_cannot_be_overwritten(self):
        with self.assertRaises(FileExistsError):
            write_owner_approval_record(
                self.record, clip_id="clip-2", source_id="source-1",
                video_path=self.video, owner=OWNER, privacy="private", confirmed=True, at=NOW,
            )

    def test_approval_is_bound_to_exact_video_hash(self):
        self.video.write_bytes(b"substituted video")
        with self.assertRaisesRegex(PermissionError, "does not match"):
            self.gate()

    def test_different_google_account_is_rejected_even_when_channel_matches(self):
        with self.assertRaisesRegex(PermissionError, "does not match"):
            self.gate(owner=AuthenticatedChannelOwner("other-subject", OWNER.channel_id))

    def test_different_destination_channel_is_rejected(self):
        with self.assertRaisesRegex(PermissionError, "does not match"):
            self.gate(owner=AuthenticatedChannelOwner(OWNER.google_subject, "another-channel"))

    def test_different_google_subject_on_same_channel_is_rejected(self):
        with self.assertRaisesRegex(PermissionError, "does not match"):
            self.gate(owner=AuthenticatedChannelOwner("different-google-subject", OWNER.channel_id))

    def test_privacy_mismatch_is_rejected(self):
        with self.assertRaisesRegex(PermissionError, "only permits PRIVATE"):
            self.gate(privacy="public")

    def test_only_private_approval_can_be_recorded(self):
        for privacy in ("unlisted", "public"):
            with self.subTest(privacy=privacy):
                with self.assertRaisesRegex(PermissionError, "only permits PRIVATE"):
                    write_owner_approval_record(
                        self.root / f"{privacy}.json",
                        clip_id="clip-1", source_id="source-1",
                        video_path=self.video, owner=OWNER,
                        privacy=privacy, confirmed=True, at=NOW,
                    )
                self.assertFalse((self.root / f"{privacy}.json").exists())

    def test_clip_and_source_mismatch_are_rejected(self):
        with self.assertRaisesRegex(PermissionError, "does not match"):
            self.gate(clip_id="other-clip")
        with self.assertRaisesRegex(PermissionError, "does not match"):
            self.gate(source_id="other-source")

    def test_expired_approval_is_rejected(self):
        with self.assertRaisesRegex(PermissionError, "expired"):
            self.gate(at=NOW + timedelta(days=1))

    def test_future_review_timestamp_is_rejected(self):
        with self.assertRaisesRegex(PermissionError, "invalid review time"):
            self.gate(at=NOW - timedelta(minutes=1))

    def test_missing_or_malformed_record_fails_closed(self):
        with self.assertRaisesRegex(PermissionError, "missing or unreadable"):
            self.gate(approval_path=self.root / "missing.json")
        self.record.write_text("[]", encoding="utf-8")
        with self.assertRaisesRegex(PermissionError, "unsupported schema"):
            self.gate()

    def test_invalid_utf8_approval_record_fails_closed(self):
        self.record.write_bytes(b"\xff\xfe\x80")
        with self.assertRaisesRegex(PermissionError, "missing or unreadable"):
            self.gate()

    def test_oversized_approval_record_fails_closed(self):
        self.record.write_bytes(b" " * (MAX_OWNER_APPROVAL_RECORD_BYTES + 1))
        with self.assertRaisesRegex(PermissionError, "exceeds maximum size"):
            self.gate()

    def test_expired_rights_fail_closed(self):
        expired_registry = SourceRightsRegistry(self.root / "expired.sqlite3")
        expired_registry.register({
            "source_id": "source-1",
            "source_url": "https://example.invalid/owner-provided-source",
            "grantor": "creator-owner",
            "evidence_ref": "local-evidence:permission-002",
            "allowed_uses": ["publish"],
            "platforms": ["youtube"],
            "valid_from": (NOW - timedelta(days=2)).isoformat(),
            "expires_at": (NOW - timedelta(seconds=1)).isoformat(),
        })
        with self.assertRaises(PermissionError):
            self.gate(rights_registry=expired_registry)

    def test_revoked_rights_fail_closed(self):
        self.registry.revoke("source-1", actor="owner", at=NOW)
        with self.assertRaises(PermissionError):
            self.gate()

    def test_wrong_scope_or_platform_fails_closed(self):
        for uses, platforms in ((["edit"], ["youtube"]), (["publish"], ["tiktok"])):
            registry = SourceRightsRegistry(
                self.root / f"rights-{uses[0]}-{platforms[0]}.sqlite3"
            )
            registry.register({
                "source_id": "source-1",
                "source_url": "https://example.invalid/owner-provided-source",
                "grantor": "creator-owner",
                "evidence_ref": "local-evidence:permission-003",
                "allowed_uses": uses,
                "platforms": platforms,
                "valid_from": (NOW - timedelta(days=1)).isoformat(),
            })
            with self.assertRaises(PermissionError):
                self.gate(rights_registry=registry)

    def test_record_contains_durable_identity_and_timezone_fields(self):
        data = json.loads(self.record.read_text(encoding="utf-8"))
        self.assertEqual(data["reviewer_google_subject"], OWNER.google_subject)
        self.assertEqual(data["reviewer_channel_id"], OWNER.channel_id)
        self.assertEqual(data["privacy"], "private")
        self.assertEqual(data["destination_channel_id"], OWNER.channel_id)
        self.assertEqual(data["source_sha256"], sha256_file(self.video))
        self.assertEqual(data["decision"], "approved")
        self.assertTrue(data["reviewed_at"].endswith("+00:00"))
        self.assertTrue(data["expires_at"].endswith("+00:00"))

    def test_symlinked_video_and_record_are_rejected(self):
        link = self.root / "linked.mp4"
        try:
            link.symlink_to(self.video)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable")
        with self.assertRaises(ValueError):
            sha256_file(link)
        record_link = self.root / "linked-approval.json"
        record_link.symlink_to(self.record)
        with self.assertRaisesRegex(PermissionError, "regular local file"):
            self.gate(approval_path=record_link)

    def test_approval_path_replacement_between_stat_and_open_is_rejected(self):
        replacement = self.root / "replacement-approval.json"
        replacement.write_text(self.record.read_text(encoding="utf-8"), encoding="utf-8")
        real_open = os.open

        def replace_then_open(path, flags, *args, **kwargs):
            if Path(path) == self.record:
                os.replace(replacement, self.record)
            return real_open(path, flags, *args, **kwargs)

        with patch(
            "backend.app.youtube_owner_approval.os.open",
            side_effect=replace_then_open,
        ):
            with self.assertRaisesRegex(PermissionError, "changed while opening"):
                self.gate()

    def test_directory_approval_path_is_rejected(self):
        directory_path = self.root / "approval-directory"
        directory_path.mkdir()
        with self.assertRaisesRegex(PermissionError, "regular local file"):
            self.gate(approval_path=directory_path)

    def test_fifo_approval_path_is_rejected_without_blocking(self):
        if not hasattr(os, "mkfifo"):
            self.skipTest("FIFO creation is unavailable on this platform")
        fifo_path = self.root / "approval.fifo"
        os.mkfifo(fifo_path)
        with self.assertRaisesRegex(PermissionError, "regular local file"):
            self.gate(approval_path=fifo_path)

    def test_fifo_replacement_between_stat_and_open_is_rejected(self):
        if not hasattr(os, "mkfifo"):
            self.skipTest("FIFO creation is unavailable on this platform")
        real_open = os.open

        def replace_with_fifo_then_open(path, flags, *args, **kwargs):
            if Path(path) == self.record:
                self.record.unlink()
                os.mkfifo(self.record)
            return real_open(path, flags, *args, **kwargs)

        with patch(
            "backend.app.youtube_owner_approval.os.open",
            side_effect=replace_with_fifo_then_open,
        ):
            with self.assertRaisesRegex(PermissionError, "regular local file"):
                self.gate()

    def test_boolean_schema_version_is_rejected(self):
        data = json.loads(self.record.read_text(encoding="utf-8"))
        data["schema_version"] = True
        self.record.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(PermissionError, "unsupported schema"):
            self.gate()

    def test_token_helper_is_real_verification_boundary(self):
        # Regression: the draft helper called itself recursively. It must
        # reach Google's verifier exactly once with the session token.
        modules, id_token = self._mock_google_modules({
            "sub": OWNER.google_subject,
            "iss": "accounts.google.com",
        })
        youtube = Mock()
        youtube.channels.return_value.list.return_value.execute.return_value = {
            "items": [{"id": OWNER.channel_id}]
        }
        credentials = SimpleNamespace(id_token="session-token")
        with patch.dict(sys.modules, modules):
            actual = verify_authenticated_channel_owner(
                credentials, youtube, oauth_client_id="client-id",
                expected_google_subject=OWNER.google_subject,
                expected_channel_id=OWNER.channel_id,
            )
        self.assertEqual(actual, OWNER)
        args, kwargs = id_token.verify_oauth2_token.call_args
        self.assertEqual(args[0], "session-token")
        self.assertEqual(kwargs.get("audience"), "client-id")



if __name__ == "__main__":
    unittest.main()
