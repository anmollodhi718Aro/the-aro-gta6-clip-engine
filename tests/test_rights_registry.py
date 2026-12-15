"""Tests for source-specific rights registration and export authorization."""
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from backend.app.rights_registry import SourceRightsRegistry


class SourceRightsRegistryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.registry = SourceRightsRegistry(Path(self.temp.name) / "rights.sqlite3")
        self.now = datetime(2026, 11, 19, 8, tzinfo=timezone.utc)
        self.record = {
            "source_id": "creator-video-1",
            "source_url": "https://example.com/video",
            "grantor": "creator",
            "evidence_ref": "permission-email-2026-11-19",
            "allowed_uses": ["analyze", "edit", "publish"],
            "platforms": ["youtube"],
            "attribution": "Credit Creator",
            "disclosure": "Authorized collaboration",
            "valid_from": self.now - timedelta(hours=1),
            "expires_at": self.now + timedelta(hours=1),
        }

    def tearDown(self):
        self.temp.cleanup()

    def test_authorizes_only_recorded_scope_and_platform(self):
        self.registry.register(self.record)
        result = self.registry.authorize("creator-video-1", "publish", "youtube", at=self.now)
        self.assertEqual(result["attribution"], "Credit Creator")
        with self.assertRaises(PermissionError):
            self.registry.authorize("creator-video-1", "publish", "tiktok", at=self.now)
        with self.assertRaises(PermissionError):
            self.registry.authorize("creator-video-1", "edit", "instagram", at=self.now)

    def test_unknown_expired_and_future_rights_fail_closed(self):
        with self.assertRaises(PermissionError):
            self.registry.authorize("unknown", "edit", "youtube", at=self.now)
        self.registry.register(self.record)
        with self.assertRaises(PermissionError):
            self.registry.authorize("creator-video-1", "publish", "youtube",
                                    at=self.now + timedelta(hours=2))

    def test_revocation_blocks_and_is_audited(self):
        self.registry.register(self.record)
        self.assertTrue(self.registry.revoke("creator-video-1", actor="owner", at=self.now))
        self.assertFalse(self.registry.revoke("creator-video-1", actor="owner", at=self.now))
        with self.assertRaises(PermissionError):
            self.registry.authorize("creator-video-1", "publish", "youtube",
                                    at=self.now + timedelta(minutes=1))
        self.assertEqual([e["action"] for e in self.registry.audit_events("creator-video-1")],
                         ["registered", "revoked"])

    def test_rejects_missing_evidence_and_unknown_scope(self):
        invalid = dict(self.record, evidence_ref="")
        with self.assertRaises(ValueError):
            self.registry.register(invalid)
        invalid = dict(self.record, allowed_uses=["download_anything"])
        with self.assertRaises(ValueError):
            self.registry.register(invalid)

    def test_registration_is_append_only_and_never_clears_revocation(self):
        # Draft PR #299: re-registering must not overwrite a grant or
        # resurrect a revoked one; a renewed grant needs a new source_id.
        self.registry.register(self.record)
        with self.assertRaisesRegex(PermissionError, "append-only"):
            self.registry.register(dict(self.record, grantor="someone-else"))
        self.assertTrue(self.registry.revoke("creator-video-1", actor="owner", at=self.now))
        with self.assertRaisesRegex(PermissionError, "append-only"):
            self.registry.register(self.record)
        with self.assertRaisesRegex(PermissionError, "revoked"):
            self.registry.authorize(
                "creator-video-1", "publish", "youtube",
                at=self.now + timedelta(minutes=1),
            )
        events = self.registry.audit_events("creator-video-1")
        self.assertEqual([e["action"] for e in events], ["registered", "revoked"])
        self.assertIn("permission-email-2026-11-19", str(events[0]))

    def test_accepts_unambiguous_source_urls(self):
        # Draft PRs #373/#375/#376: DNS/IDNA names, canonical IP literals,
        # a terminal-dot FQDN, and an explicit valid port stay accepted.
        accepted = [
            "https://example.com/video",
            "http://sub.example.co.uk:8080/video?x=1",
            "https://example.com./video",
            "https://münchen.example/video",
            "https://127.0.0.1/video",
            "https://[2001:db8::1]/video",
            "HTTPS://example.com/video",
        ]
        for index, url in enumerate(accepted):
            with self.subTest(url=url):
                record = dict(self.record, source_id=f"ok-{index}", source_url=url)
                self.registry.register(record)
                result = self.registry.authorize(
                    f"ok-{index}", "publish", "youtube", at=self.now)
                self.assertEqual(result["source_url"], url)

    def test_rejects_ambiguous_or_malformed_source_urls(self):
        # A plain scheme-prefix check used to accept every one of these:
        # embedded credentials, malformed DNS labels, scoped IPv6, and
        # shorthand/octal/hex numeric hosts URL parsers read differently.
        rejected = [
            "https://user:pass@example.com/video",
            "https://@example.com/video",
            "https://exam ple.com/video",
            "https://example.com\\@evil.example/video",
            "https://-example.com/video",
            "https://example-.com/video",
            "https://exam_ple.com/video",
            "https://example..com/video",
            "https://.example.com/video",
            "https://[fe80::1%25eth0]/video",
            "https://[fe80::1%eth0]/video",
            "https://127.1/video",
            "https://0x7f000001/video",
            "https://0177.0.0.1/video",
            "https://256.0.0.1/video",
            "https://example.123/video",
            "https://example.com:99999/video",
            "https://example.com:abc/video",
            "javascript:alert(1)",
            "https:///video",
            "example.com/video",
        ]
        for index, url in enumerate(rejected):
            with self.subTest(url=url):
                record = dict(self.record, source_id=f"bad-{index}", source_url=url)
                with self.assertRaisesRegex(ValueError, "source_url"):
                    self.registry.register(record)

    def test_rejects_naive_timestamps(self):
        invalid = dict(self.record, valid_from="2026-11-19T08:00:00")
        with self.assertRaises(ValueError):
            self.registry.register(invalid)


if __name__ == "__main__":
    unittest.main()
