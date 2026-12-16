"""Fail-closed, OAuth-bound per-clip YouTube upload approval.

Approval records bind the verified Google OIDC subject, destination channel,
clip/source IDs, requested privacy level and exact local video bytes. This
module never uploads. Ported from draft PR #83 (ARO-CHAT-0038) with the
recursive ``_verify_google_id_token`` helper repaired into the single real
Google token-verification boundary, plus symlink and boolean-schema guards
matching the hardening already on main. Batch 52 (draft PR #92): approval
can be checked against the SHA-256 of the exact immutable bytes that will
be uploaded, not only against a mutable filesystem path.
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .rights_registry import SourceRightsRegistry

# Owner rule (draft PR #280): this uploader stages PRIVATE only. Making a
# video unlisted/public is a separate owner action after inspecting the
# private upload, never a mode of this approval/upload path.
PRIVACY_LEVELS = frozenset({"private"})
MAX_OWNER_APPROVAL_RECORD_BYTES = 1024 * 1024


@dataclass(frozen=True)
class AuthenticatedChannelOwner:
    google_subject: str
    channel_id: str


def sha256_file(path: str | Path) -> str:
    """Hash one regular local file; symlinks are never accepted."""
    target = Path(path).expanduser()
    info = target.lstat()
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise ValueError("video input must be a regular local file, not a symlink")
    digest = hashlib.sha256()
    with target.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_bytes(content: bytes) -> str:
    """Hash an immutable in-memory upload payload; bytearray is rejected."""
    if not isinstance(content, bytes):
        raise TypeError("content must be immutable bytes")
    return hashlib.sha256(content).hexdigest()


def _verify_google_id_token(credentials: Any, oauth_client_id: str) -> dict[str, Any]:
    """Verify the OAuth session's Google ID token signature and audience.

    This is the single Google OIDC token-verification boundary. It returns
    the verified claims; the caller validates issuer, authorized party and
    the configured subject before resolving the YouTube channel.
    """
    token = getattr(credentials, "id_token", None)
    if not isinstance(token, str) or not token:
        raise PermissionError("OAuth session has no OpenID Connect identity token")
    try:
        from google.auth.transport.requests import Request
        from google.oauth2 import id_token

        claims = id_token.verify_oauth2_token(token, Request(), audience=oauth_client_id)
    except Exception as exc:
        raise PermissionError("Google identity token could not be verified") from exc
    if not isinstance(claims, dict):
        raise PermissionError("verified Google identity token claims are invalid")
    return claims


def verify_authenticated_channel_owner(
    credentials: Any,
    youtube: Any,
    *,
    oauth_client_id: str,
    expected_google_subject: str,
    expected_channel_id: str,
) -> AuthenticatedChannelOwner:
    """Verify the Google OIDC principal and its OAuth-backed YouTube channel."""
    required = (oauth_client_id, expected_google_subject, expected_channel_id)
    if not all(isinstance(value, str) and value.strip() for value in required):
        raise PermissionError(
            "configured Google owner subject, OAuth client ID and YouTube channel ID are required"
        )
    oauth_client_id = oauth_client_id.strip()
    expected_google_subject = expected_google_subject.strip()
    expected_channel_id = expected_channel_id.strip()
    claims = _verify_google_id_token(credentials, oauth_client_id)
    subject = claims.get("sub")
    issuer = claims.get("iss")
    authorized_party = claims.get("azp")
    if (
        not isinstance(subject, str)
        or not subject
        or issuer not in ("accounts.google.com", "https://accounts.google.com")
        or (authorized_party is not None and authorized_party != oauth_client_id)
    ):
        raise PermissionError(
            "verified Google identity token is missing a valid subject, issuer or authorized party"
        )
    if subject != expected_google_subject:
        raise PermissionError("authenticated Google account is not the configured channel owner")
    try:
        response = youtube.channels().list(part="id", mine=True).execute()
        items = response.get("items", []) if isinstance(response, dict) else []
        channel_ids = [
            item.get("id") for item in items
            if isinstance(item, dict) and isinstance(item.get("id"), str)
        ]
    except Exception as exc:
        raise PermissionError("could not verify the OAuth account's YouTube channel") from exc
    if expected_channel_id not in channel_ids:
        raise PermissionError("OAuth account does not resolve to the configured destination channel")
    return AuthenticatedChannelOwner(subject, expected_channel_id)


def _parse_aware(value: Any, field: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise PermissionError(f"{field} is required")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise PermissionError(f"{field} must be an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise PermissionError(f"{field} must include a timezone")
    return parsed


def write_owner_approval_record(
    path: str | Path,
    *,
    clip_id: str,
    source_id: str,
    video_path: str | Path | None = None,
    video_sha256: str | None = None,
    owner: AuthenticatedChannelOwner,
    privacy: str,
    confirmed: bool,
    at: datetime | None = None,
    expires_at: datetime | None = None,
) -> dict[str, Any]:
    """Persist a one-time owner decision; never overwrite an existing record."""
    if confirmed is not True:
        raise PermissionError("explicit channel-owner confirmation is required")
    if privacy not in PRIVACY_LEVELS:
        raise PermissionError(
            "this uploader only permits PRIVATE staging; "
            "public visibility is a separate owner action"
        )
    if not isinstance(owner, AuthenticatedChannelOwner) or not all(
        isinstance(value, str) and value.strip()
        for value in (clip_id, source_id, owner.google_subject, owner.channel_id)
    ):
        raise ValueError("clip, source and authenticated owner identities are required")
    reviewed_at = at or datetime.now(timezone.utc)
    expiry = expires_at or (reviewed_at + timedelta(hours=24))
    if reviewed_at.tzinfo is None or reviewed_at.utcoffset() is None:
        raise ValueError("approval timestamp must be timezone-aware")
    if expiry.tzinfo is None or expiry.utcoffset() is None or expiry <= reviewed_at:
        raise ValueError("approval expiry must be timezone-aware and later than review time")
    record = {
        "schema_version": 1,
        "decision": "approved",
        "clip_id": clip_id.strip(),
        "source_id": source_id.strip(),
        "privacy": privacy,
        "source_sha256": sha256_file(video_path),
        "reviewer_google_subject": owner.google_subject,
        "reviewer_channel_id": owner.channel_id,
        "destination_channel_id": owner.channel_id,
        "reviewed_at": reviewed_at.astimezone(timezone.utc).isoformat(),
        "expires_at": expiry.astimezone(timezone.utc).isoformat(),
    }
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(record, stream, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        # A hard link atomically publishes the complete record and refuses
        # to replace an existing approval at this path.
        os.link(temp_name, target)
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)
    return record


def require_current_owner_approval(
    approval_path: str | Path,
    *,
    clip_id: str,
    source_id: str,
    video_path: str | Path | None = None,
    video_sha256: str | None = None,
    owner: AuthenticatedChannelOwner,
    privacy: str,
    rights_registry: SourceRightsRegistry,
    at: datetime | None = None,
) -> None:
    """Fail closed on stale, mismatched, revoked or non-publishable evidence."""
    if privacy not in PRIVACY_LEVELS:
        raise PermissionError(
            "this uploader only permits PRIVATE staging; "
            "public visibility is a separate owner action"
        )
    if not isinstance(owner, AuthenticatedChannelOwner) or not all(
        isinstance(value, str) and value.strip()
        for value in (clip_id, source_id, owner.google_subject, owner.channel_id)
    ):
        raise PermissionError("clip, source and authenticated owner identities are required")
    record_path = Path(approval_path).expanduser()
    try:
        info = record_path.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise PermissionError("owner approval record must be a regular local file")
        # Open without following a raced symlink and without blocking on a
        # raced FIFO/device, then prove the opened file is the checked one.
        flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
        )
        descriptor = os.open(record_path, flags)
        try:
            opened = os.fstat(descriptor)
            if not stat.S_ISREG(opened.st_mode):
                raise PermissionError(
                    "owner approval record must be a regular local file"
                )
            if (info.st_dev, info.st_ino) != (opened.st_dev, opened.st_ino):
                raise PermissionError("owner approval record changed while opening")
            signature = (opened.st_dev, opened.st_ino, opened.st_size,
                         getattr(opened, "st_mtime_ns", int(opened.st_mtime * 1_000_000_000)),
                         getattr(opened, "st_ctime_ns", int(opened.st_ctime * 1_000_000_000)))
            if opened.st_size > MAX_OWNER_APPROVAL_RECORD_BYTES:
                raise PermissionError("owner approval record exceeds maximum size")
            with os.fdopen(descriptor, "rb") as stream:
                descriptor = -1
                approval_bytes = stream.read(MAX_OWNER_APPROVAL_RECORD_BYTES + 1)
                after = os.fstat(stream.fileno())
            after_signature = (after.st_dev, after.st_ino, after.st_size,
                               getattr(after, "st_mtime_ns", int(after.st_mtime * 1_000_000_000)),
                               getattr(after, "st_ctime_ns", int(after.st_ctime * 1_000_000_000)))
            if signature != after_signature:
                raise PermissionError("owner approval record changed while reading")
            if len(approval_bytes) > MAX_OWNER_APPROVAL_RECORD_BYTES:
                raise PermissionError("owner approval record exceeds maximum size")
            record = json.loads(approval_bytes.decode("utf-8"))
        finally:
            if descriptor >= 0:
                os.close(descriptor)
    except PermissionError:
        raise
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PermissionError("durable owner approval record is missing or unreadable") from exc
    schema_version = record.get("schema_version") if isinstance(record, dict) else None
    if not isinstance(record, dict) or isinstance(schema_version, bool) or schema_version != 1:
        raise PermissionError("owner approval record has an unsupported schema")
    if (video_path is None) == (video_sha256 is None):
        raise PermissionError("provide exactly one exact-video path or SHA-256")
    if video_sha256 is None:
        video_sha256 = sha256_file(video_path)
    elif (
        not isinstance(video_sha256, str)
        or len(video_sha256) != 64
        or any(character not in "0123456789abcdef" for character in video_sha256.lower())
    ):
        raise PermissionError("exact video SHA-256 is invalid")
    else:
        video_sha256 = video_sha256.lower()
    expected = {
        "decision": "approved",
        "clip_id": clip_id,
        "source_id": source_id,
        "privacy": privacy,
        "source_sha256": video_sha256,
        "reviewer_google_subject": owner.google_subject,
        "reviewer_channel_id": owner.channel_id,
        "destination_channel_id": owner.channel_id,
    }
    if any(record.get(key) != value for key, value in expected.items()):
        raise PermissionError(
            "owner approval does not match the authenticated account, channel, clip, source or exact video"
        )
    now = at or datetime.now(timezone.utc)
    reviewed_at = _parse_aware(record.get("reviewed_at"), "reviewed_at")
    expires_at = _parse_aware(record.get("expires_at"), "expires_at")
    if reviewed_at > now or expires_at <= now or expires_at <= reviewed_at:
        raise PermissionError("owner approval is expired or has an invalid review time")
    if not isinstance(rights_registry, SourceRightsRegistry):
        raise PermissionError("current source publish permission registry is required")
    rights_registry.authorize(source_id, "publish", "youtube", at=now)
