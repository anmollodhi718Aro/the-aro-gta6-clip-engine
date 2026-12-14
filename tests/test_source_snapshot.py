"""Tests for the verified source snapshot (PR #386 stable-snapshot port)."""

import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from backend.app.source_snapshot import (
    SnapshotError,
    create_verified_snapshot,
    verify_snapshot,
)


class SourceSnapshotTests(unittest.TestCase):
    def test_snapshot_copies_bytes_and_records_sha256(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "source.mov"
            payload = b"synthetic media" * 1000
            source.write_bytes(payload)
            snapshot = create_verified_snapshot(source, Path(folder))
            self.assertNotEqual(snapshot.path, source)
            self.assertEqual(snapshot.path.read_bytes(), payload)
            self.assertEqual(snapshot.sha256, hashlib.sha256(payload).hexdigest())
            self.assertEqual(snapshot.size_bytes, len(payload))
            verify_snapshot(snapshot)  # must not raise

    def test_snapshot_survives_source_replacement(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "source.mov"
            source.write_bytes(b"original media")
            snapshot = create_verified_snapshot(source, Path(folder))
            source.write_bytes(b"swapped media, different bytes")
            self.assertEqual(snapshot.path.read_bytes(), b"original media")
            verify_snapshot(snapshot)

    def test_verify_rejects_mutated_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "source.mov"
            source.write_bytes(b"original media")
            snapshot = create_verified_snapshot(source, Path(folder))
            snapshot.path.write_bytes(b"tampered media!")
            with self.assertRaises(SnapshotError):
                verify_snapshot(snapshot)

    def test_rejects_symlink_and_missing_source(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "target.mov"
            target.write_bytes(b"synthetic")
            link = Path(folder) / "link.mov"
            try:
                link.symlink_to(target)
            except (OSError, NotImplementedError):
                self.skipTest("symlinks unavailable")
            with self.assertRaisesRegex(ValueError, "symbolic link"):
                create_verified_snapshot(link, Path(folder))
            with self.assertRaises(FileNotFoundError):
                create_verified_snapshot(Path(folder) / "nope.mov", Path(folder))
            self.assertFalse(list(Path(folder).glob(".aro-source-snapshot-*")))

    def test_source_changing_during_copy_fails_closed_and_cleans_up(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "source.mov"
            source.write_bytes(b"original media")
            real_lstat = Path.lstat
            calls = {"count": 0}

            def mutating_lstat(self):
                calls["count"] += 1
                if self == source and calls["count"] == 2:
                    source.write_bytes(b"changed while copying, longer")
                return real_lstat(self)

            with patch.object(Path, "lstat", mutating_lstat):
                with self.assertRaises(SnapshotError):
                    create_verified_snapshot(source, Path(folder))
            self.assertFalse(list(Path(folder).glob(".aro-source-snapshot-*")))


if __name__ == "__main__":
    unittest.main()
