"""Tests for source-specific rights registration and export authorization."""
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier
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

    def test_rejects_scalar_or_malformed_scope_collections(self):
        # Draft PRs #356/#361: a bare string used to iterate per character
        # (platforms="youtube" registered single-letter platforms) and
        # non-string items were silently coerced with str().
        for invalid in ("publish", ["publish", 7], [" "], [], [None]):
            with self.subTest(allowed_uses=invalid):
                with self.assertRaises(ValueError):
                    self.registry.register(dict(self.record, allowed_uses=invalid))
        for invalid in ("youtube", ["youtube", None], [" "], [], [7]):
            with self.subTest(platforms=invalid):
                with self.assertRaises(ValueError):
                    self.registry.register(dict(self.record, platforms=invalid))

    def test_rejects_non_mapping_record_and_non_text_fields(self):
        # Draft PRs #365/#367/#369/#371: coerced metadata (7, None, [])
        # must fail with ValueError, never AttributeError or "None" text.
        for invalid in (None, [], "record", 7):
            with self.subTest(record=invalid):
                with self.assertRaises(ValueError):
                    self.registry.register(invalid)
        for field in ("source_id", "source_url", "grantor", "evidence_ref"):
            for invalid in (7, None, [], "", "   "):
                with self.subTest(field=field, value=invalid):
                    with self.assertRaises(ValueError):
                        self.registry.register(dict(self.record, **{field: invalid}))
        for field in ("attribution", "disclosure"):
            for invalid in (None, 7, []):
                with self.subTest(field=field, value=invalid):
                    with self.assertRaises(ValueError):
                        self.registry.register(dict(self.record, **{field: invalid}))
        with self.assertRaisesRegex(ValueError, "actor"):
            self.registry.register(self.record, actor=None)

    def test_rejects_invalid_timestamps_everywhere(self):
        # Draft PRs #367/#371: explicit falsey timestamps are invalid, not
        # "absent"/"now".
        for field in ("valid_from", "expires_at"):
            for invalid in (7, [], "", False, 0, object()):
                with self.subTest(field=field, value=repr(invalid)):
                    with self.assertRaises(ValueError):
                        self.registry.register(dict(self.record, **{field: invalid}))
        self.registry.register(self.record)
        for invalid in (0, False, "", []):
            with self.subTest(at=repr(invalid)):
                with self.assertRaises(ValueError):
                    self.registry.authorize(
                        "creator-video-1", "publish", "youtube", at=invalid)
                with self.assertRaises(ValueError):
                    self.registry.revoke("creator-video-1", actor="owner", at=invalid)

    def test_public_methods_reject_non_text_arguments(self):
        # Draft PRs #365/#369.
        self.registry.register(self.record)
        for args in ((None, "publish", "youtube"), ("creator-video-1", None, "youtube"),
                     ("creator-video-1", "publish", None), (7, "publish", "youtube"),
                     ("creator-video-1", "publish", "  ")):
            with self.subTest(args=args):
                with self.assertRaises(ValueError):
                    self.registry.authorize(*args, at=self.now)
        for kwargs in ({"actor": None}, {"actor": "  "}, {"actor": 7}):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    self.registry.revoke("creator-video-1", **kwargs)
        with self.assertRaises(ValueError):
            self.registry.revoke(None, actor="owner")
        with self.assertRaises(ValueError):
            self.registry.audit_events(None)

    def test_rejects_empty_port_source_url(self):
        # Draft PR #371; the rest of its URL checks are already stricter
        # on main (batch 59).
        for url in ("https://example.com:/video", "https://[::1]:/video"):
            with self.subTest(url=url):
                with self.assertRaisesRegex(ValueError, "source_url"):
                    self.registry.register(dict(self.record, source_url=url))

    def test_non_duplicate_integrity_error_is_not_misreported(self):
        # Draft PRs #356/#358; closing() so Windows can remove the temp
        # DB in tearDown (draft PR #362).
        with closing(sqlite3.connect(self.registry.database_path)) as db:
            db.execute("""
                CREATE TRIGGER reject_source_registration
                BEFORE INSERT ON source_rights
                BEGIN SELECT RAISE(ABORT, 'trigger rejection'); END
            """)
            db.commit()
        with self.assertRaises(sqlite3.IntegrityError):
            self.registry.register(self.record)
        self.assertEqual(self.registry.audit_events("creator-video-1"), [])

    def test_concurrent_duplicate_registration_creates_one_grant(self):
        # Draft PR #357.
        barrier = Barrier(2)

        def attempt(actor):
            barrier.wait(timeout=10)
            try:
                self.registry.register(self.record, actor=actor)
                return "registered"
            except PermissionError:
                return "duplicate"

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, ["owner-a", "owner-b"]))
        self.assertEqual(sorted(results), ["duplicate", "registered"])
        self.assertEqual(
            [e["action"] for e in self.registry.audit_events("creator-video-1")],
            ["registered"])

    def test_concurrent_revoke_records_exactly_one_revocation(self):
        # Draft PR #359.
        self.registry.register(self.record)
        barrier = Barrier(2)

        def attempt(actor):
            barrier.wait(timeout=10)
            return self.registry.revoke(
                "creator-video-1", actor=actor, at=self.now)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, ["owner-a", "owner-b"]))
        self.assertEqual(sorted(results), [False, True])
        self.assertEqual(
            [e["action"] for e in self.registry.audit_events("creator-video-1")],
            ["registered", "revoked"])

    def test_revocation_and_audit_are_atomic(self):
        # Draft PRs #360/#366: if the audit insert fails, the revocation
        # itself must roll back.
        self.registry.register(self.record)
        with closing(sqlite3.connect(self.registry.database_path)) as db:
            db.execute("""
                CREATE TRIGGER reject_revocation_audit
                BEFORE INSERT ON source_rights_audit
                WHEN NEW.action = 'revoked'
                BEGIN SELECT RAISE(ABORT, 'audit rejection'); END
            """)
            db.commit()
        with self.assertRaises(sqlite3.IntegrityError):
            self.registry.revoke("creator-video-1", actor="owner", at=self.now)
        result = self.registry.authorize(
            "creator-video-1", "publish", "youtube", at=self.now)
        self.assertEqual(result["source_id"], "creator-video-1")
        self.assertEqual(
            [e["action"] for e in self.registry.audit_events("creator-video-1")],
            ["registered"])


if __name__ == "__main__":
    unittest.main()
