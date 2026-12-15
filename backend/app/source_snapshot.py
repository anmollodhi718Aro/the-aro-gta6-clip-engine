"""Verified, stable snapshots of a local source media file.

Ported in spirit from PR #386 (single_clip_render): FFprobe and FFmpeg must
consume the *same* bytes that were rights-checked. Reading the original path
twice leaves a race — the file can be swapped between probe and render, and
an identity check afterwards can only waste the render or, if the original
is restored in time, miss the swap entirely. A snapshot closes that race:
the source is copied once, hashed while copying, fsynced, and read back and
re-hashed before anyone trusts it; every later consumer reads the snapshot,
and its SHA-256 is re-verified before rendering and before publishing.
"""

from __future__ import annotations

import hashlib
import os
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path

_CHUNK_BYTES = 1024 * 1024


class SnapshotError(RuntimeError):
    """Raised when a stable, verified snapshot cannot be produced or trusted."""


@dataclass(frozen=True)
class SourceSnapshot:
    path: Path
    sha256: str
    size_bytes: int


def _identity(info: os.stat_result) -> tuple[int, int, int, int, int, int]:
    return (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
        info.st_mode,
    )


def _hash_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(_CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
            total += len(chunk)
    return digest.hexdigest(), total


def _fsync_directory(directory: Path) -> None:
    if os.name != "posix":
        return
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def create_verified_snapshot(source: Path, directory: Path) -> SourceSnapshot:
    """Copy ``source`` into ``directory`` and verify the copy byte-for-byte.

    Fails closed (and removes the partial copy) if the source is a symlink,
    is not a regular file, changes while being copied, or the copy does not
    read back with the same size and SHA-256 that were written.
    """
    # Ported from PR #424: reject a NUL in the source path explicitly before
    # lstat/open can leak a raw embedded-NUL ValueError.
    if "\x00" in str(source):
        raise ValueError("selected source path must not contain NUL characters")
    try:
        before = source.lstat()
    except OSError as exc:
        raise FileNotFoundError(f"input media file does not exist: {source}") from exc
    if stat.S_ISLNK(before.st_mode):
        raise ValueError("input media must not be a symbolic link")
    if not stat.S_ISREG(before.st_mode):
        raise ValueError("input media must be a regular file")

    directory.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=".aro-source-snapshot-", suffix=source.suffix, dir=directory
    )
    snapshot_path = Path(temporary_name)
    try:
        digest = hashlib.sha256()
        copied = 0
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        source_descriptor = os.open(source, flags)
        try:
            opened = os.fstat(source_descriptor)
            if not stat.S_ISREG(opened.st_mode) or _identity(opened) != _identity(before):
                raise SnapshotError("input media changed before snapshot; nothing rendered")
            with os.fdopen(source_descriptor, "rb") as reader, os.fdopen(
                descriptor, "wb"
            ) as writer:
                descriptor = -1  # owned by writer now
                while True:
                    chunk = reader.read(_CHUNK_BYTES)
                    if not chunk:
                        break
                    digest.update(chunk)
                    writer.write(chunk)
                    copied += len(chunk)
                writer.flush()
                os.fsync(writer.fileno())
        finally:
            if descriptor >= 0:
                os.close(descriptor)
        _fsync_directory(directory)

        try:
            after = source.lstat()
        except OSError as exc:
            raise SnapshotError("input media changed during snapshot; nothing rendered") from exc
        if _identity(after) != _identity(before) or copied != before.st_size:
            raise SnapshotError("input media changed during snapshot; nothing rendered")

        read_back_sha256, read_back_size = _hash_file(snapshot_path)
        if read_back_size != copied or read_back_sha256 != digest.hexdigest():
            raise SnapshotError("source snapshot failed read-back verification; nothing rendered")
        return SourceSnapshot(
            path=snapshot_path, sha256=digest.hexdigest(), size_bytes=copied
        )
    except BaseException:
        snapshot_path.unlink(missing_ok=True)
        raise


def verify_snapshot(snapshot: SourceSnapshot) -> None:
    """Re-hash the snapshot; raise SnapshotError if its bytes changed."""
    try:
        info = snapshot.path.lstat()
    except OSError as exc:
        raise SnapshotError("source snapshot is missing; clip not published") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise SnapshotError("source snapshot changed during rendering; clip not published")
    sha256, size = _hash_file(snapshot.path)
    if size != snapshot.size_bytes or sha256 != snapshot.sha256:
        raise SnapshotError("source snapshot changed during rendering; clip not published")
