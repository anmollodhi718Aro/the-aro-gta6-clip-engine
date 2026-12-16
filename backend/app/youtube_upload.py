"""Explicitly approved YouTube Data API upload for local authorized videos.

Two separate invocations: --approve-clip authenticates the channel owner
(verified Google OIDC subject + channels.list(mine=True) channel, both matched
against ARO_YOUTUBE_OWNER_GOOGLE_SUBJECT / ARO_YOUTUBE_CHANNEL_ID env config),
requires a typed PRIVATE confirmation, and records a durable
per-clip approval bound to the exact video bytes; it never uploads. --upload
re-verifies identity, approval and live SQLite publish grants twice, the
second time immediately before videos.insert. Boolean CLI acknowledgements
(--owner-approved/--confirm-rights) are never identity authentication.
Google OAuth dependencies are optional and imported only when needed.
Ported from draft PR #83 (ARO-CHAT-0038) onto main hardening (batch 50);
private-only staging gate from draft PR #280 (batch 51) — unlisted/public
visibility is a separate owner action, never an upload mode here. Batch 52
(draft PRs #285/#289/#88/#89/#90/#92): operator/PRIVATE gates run before
optional Google imports, and the exact bytes read once into memory are the
bytes hashed against the approval and handed to the upload stream, so a
later mutation of the source path cannot swap what YouTube receives.
Batch 53 (draft PRs #93/#108): the in-memory payload is bounded by a
256 MiB default ceiling (--max-upload-bytes), enforced by stat preflight
and again incrementally while reading, so source growth cannot bypass it.
Batch 54 (draft PR #295): isolated destination profiles map one profile
name to one Google subject + exact channel ID, with a profile-only token
path and profile-named approval directory, so two channels never share
OAuth tokens or per-clip approval records. The legacy single-channel
environment configuration remains available when no profile is selected.
Batch 56 (draft PR #299): upload success requires the API response itself
to confirm PRIVATE visibility; profile config must live in a .secrets
directory, OAuth tokens persist atomically, and rights-report asset
collections are validated before any publish-grant check.
Batch 57 (draft PRs #300/#305): a symlinked .secrets directory or token
directory cannot redirect profile tokens outside the secrets area, the
profile config is read through the same checked descriptor it was
validated on, and token paths are canonical (Windows 8.3-alias safe).
Batch 62 (draft PR #378): on Windows, POSIX mode bits do not restrict a
DACL, so the OAuth token directory and file get a protected DACL limited
to the current user and LocalSystem, read back and verified fail-closed
before a token is read or persisted. Draft PR #385's bounded disk
snapshot is superseded by the batch 52/53 bounded exact-bytes payload.
Batch 63 (draft PRs #342/#353/#354): the rights report, OAuth token and
OAuth client configuration are read through a checked no-follow descriptor
with a size ceiling and before/after identity+signature verification, so a
symlink swap, FIFO, oversized file or mid-read mutation fails closed instead
of substituting the record the gates were validated on.
"""
from __future__ import annotations

import argparse
import io
import json
import mimetypes
import os
import re
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any
from .approval import ApprovalStatus, UploadApproval, require_upload_approval
from .console_encoding import configure_console_encoding
from .models import PermissionRecord, parse_datetime


UPLOAD_SCOPE = "https://www.googleapis.com/auth/youtube.upload"
CHANNEL_READ_SCOPE = "https://www.googleapis.com/auth/youtube.readonly"
OAUTH_SCOPES = ["openid", CHANNEL_READ_SCOPE, UPLOAD_SCOPE]
DEFAULT_CATEGORY_ID = "20"  # Gaming
DEFAULT_MAX_UPLOAD_BYTES = 256 * 1024 * 1024
UPLOAD_READ_CHUNK_BYTES = 1024 * 1024
MAX_RIGHTS_REPORT_BYTES = 4 * 1024 * 1024
MAX_OAUTH_JSON_BYTES = 1024 * 1024


def _validate_max_upload_bytes(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError("max_upload_bytes must be a positive integer")
    return value


def _read_stream_with_limit(source: Any, max_upload_bytes: int) -> bytes:
    """Read a stream fully, rejecting the chunk that would exceed the limit.

    The cumulative total is checked before each chunk is retained, so a
    source that grows after the stat preflight still cannot push memory
    past the configured ceiling.
    """
    limit = _validate_max_upload_bytes(max_upload_bytes)
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = source.read(UPLOAD_READ_CHUNK_BYTES)
        if not chunk:
            return b"".join(chunks)
        if total + len(chunk) > limit:
            raise ValueError(
                f"video exceeds the configured upload limit of {limit} bytes"
            )
        chunks.append(chunk)
        total += len(chunk)


def _read_stable_regular_file(
    path: str | Path, *, max_bytes: int, label: str
) -> bytes:
    """Read a small local JSON record fail-closed.

    The path is lstat-checked, opened with O_NOFOLLOW/O_NONBLOCK where the
    platform provides them, and read only through that descriptor. The
    descriptor identity must match the lstat identity, the payload is
    bounded incrementally (growth after the stat cannot bypass the ceiling),
    and the file signature plus the path identity are re-verified after the
    read so a mid-read mutation or replacement is rejected. A missing file
    keeps raising FileNotFoundError for existing callers.
    """
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes <= 0:
        raise ValueError("max_bytes must be a positive integer")
    target = Path(path).expanduser()
    info = target.lstat()  # FileNotFoundError propagates deliberately.
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise PermissionError(f"{label} must be a regular local file, not a symlink")
    if info.st_size > max_bytes:
        raise PermissionError(f"{label} exceeds the {max_bytes}-byte limit")
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        descriptor = os.open(target, flags)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise PermissionError(f"{label} is missing or unreadable") from exc
    try:
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode):
            raise PermissionError(f"{label} must be a regular local file, not a symlink")
        if (info.st_dev, info.st_ino) != (opened.st_dev, opened.st_ino):
            raise PermissionError(f"{label} changed while opening")
        signature = (
            opened.st_dev, opened.st_ino, opened.st_size,
            opened.st_mtime_ns, opened.st_ctime_ns,
        )
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(descriptor, min(UPLOAD_READ_CHUNK_BYTES, max_bytes + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise PermissionError(f"{label} exceeds the {max_bytes}-byte limit")
            chunks.append(chunk)
        after = os.fstat(descriptor)
        after_signature = (
            after.st_dev, after.st_ino, after.st_size,
            after.st_mtime_ns, after.st_ctime_ns,
        )
        if after_signature != signature or total != opened.st_size:
            raise PermissionError(f"{label} changed while reading")
    except PermissionError:
        raise
    except OSError as exc:
        raise PermissionError(f"{label} is missing or unreadable") from exc
    finally:
        os.close(descriptor)
    try:
        current = target.lstat()
    except OSError as exc:
        raise PermissionError(f"{label} changed while reading") from exc
    if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino) or stat.S_ISLNK(current.st_mode):
        raise PermissionError(f"{label} changed while reading")
    return b"".join(chunks)


_PROFILE_NAME_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_CHANNEL_ID_RE = re.compile(r"UC[A-Za-z0-9_-]{8,}")


def load_destination_profile(config_path: str | Path, profile_name: str) -> dict[str, Any]:
    """Load one non-secret destination identity; OAuth tokens stay separate.

    The config maps profile names to an expected Google OIDC subject and an
    exact YouTube channel ID only. It must never contain tokens or client
    secrets, and it is read fail-closed: a symlinked/non-regular config,
    malformed entries, duplicate channel IDs, or case-colliding profile
    names (a Windows path-collision risk) all reject before any OAuth work.
    """
    if not isinstance(profile_name, str) or not _PROFILE_NAME_RE.fullmatch(profile_name):
        raise ValueError(
            "destination profile name must use 1-64 letters, numbers, "
            "underscores or hyphens"
        )
    try:
        path = Path(config_path).expanduser()
    except (RuntimeError, ValueError) as exc:
        raise PermissionError(
            "destination profile configuration is missing or unreadable"
        ) from exc
    if path.parent.is_symlink():
        raise PermissionError(
            "destination profile configuration directory must not be a symlink"
        )
    try:
        info = path.lstat()
    except OSError as exc:
        raise PermissionError(
            "destination profile configuration is missing or unreadable"
        ) from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise PermissionError(
            "destination profile configuration must be a regular local file"
        )
    # Tokens are derived from the config directory, so the config must live
    # in a .secrets directory; otherwise OAuth tokens could be written
    # outside the ignored secrets area.
    try:
        resolved_parent = path.resolve(strict=True).parent
    except OSError as exc:
        raise PermissionError(
            "destination profile configuration is missing or unreadable"
        ) from exc
    if resolved_parent.name != ".secrets":
        raise PermissionError(
            "destination profile configuration must live in a .secrets directory"
        )
    try:
        # Read through the checked descriptor so a path replacement between
        # lstat and read cannot substitute another file (or block on a FIFO).
        flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
        )
        descriptor = os.open(path, flags)
        try:
            opened = os.fstat(descriptor)
            if not stat.S_ISREG(opened.st_mode):
                raise PermissionError(
                    "destination profile configuration must be a regular local file"
                )
            if (info.st_dev, info.st_ino) != (opened.st_dev, opened.st_ino):
                raise PermissionError(
                    "destination profile configuration changed while opening"
                )
            with os.fdopen(descriptor, "r", encoding="utf-8") as stream:
                descriptor = -1
                payload = json.load(stream)
        finally:
            if descriptor >= 0:
                os.close(descriptor)
    except PermissionError:
        raise
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PermissionError(
            "destination profile configuration is missing or unreadable"
        ) from exc
    profiles = payload.get("profiles") if isinstance(payload, dict) else None
    if not isinstance(profiles, dict) or not profiles:
        raise PermissionError(
            "destination configuration must contain a non-empty profiles object"
        )
    seen_channels: set[str] = set()
    seen_profile_names: set[str] = set()
    for name, item in profiles.items():
        if not isinstance(name, str) or not _PROFILE_NAME_RE.fullmatch(name) or not isinstance(item, dict):
            raise PermissionError("destination profile entries must be named JSON objects")
        normalized_name = name.casefold()
        if normalized_name in seen_profile_names:
            raise PermissionError(
                "destination profile names must be unique without regard to case"
            )
        seen_profile_names.add(normalized_name)
        channel_id = item.get("channel_id")
        subject = item.get("google_subject")
        if not isinstance(channel_id, str) or not _CHANNEL_ID_RE.fullmatch(channel_id):
            raise PermissionError(
                f"destination profile {name!r} has an invalid YouTube channel ID"
            )
        if not isinstance(subject, str) or not subject.strip() or any(
            char.isspace() for char in subject.strip()
        ):
            raise PermissionError(
                f"destination profile {name!r} is missing its Google subject"
            )
        if channel_id in seen_channels:
            raise PermissionError(
                "each destination profile must map to a unique YouTube channel ID"
            )
        seen_channels.add(channel_id)
    selected = profiles.get(profile_name)
    if not isinstance(selected, dict):
        raise PermissionError(f"unknown destination profile: {profile_name}")
    token_dir = resolved_parent / "tokens"
    if token_dir.is_symlink():
        raise PermissionError("OAuth token directory must not be a symbolic link")
    if token_dir.exists():
        try:
            resolved_token_dir = token_dir.resolve(strict=True)
        except OSError as exc:
            raise PermissionError("OAuth token directory is missing or unreadable") from exc
        if resolved_token_dir != token_dir:
            raise PermissionError(
                "OAuth token directory must remain inside the .secrets directory"
            )
    return {
        "profile": profile_name,
        "google_subject": selected["google_subject"].strip(),
        "channel_id": selected["channel_id"],
        "token_path": token_dir / f"{profile_name}.json",
    }


def resolve_destination_identity(
    *, config_path: Path | None, profile_name: str | None,
    token_override: Path | None,
) -> tuple[str, str, Path]:
    """Resolve expected subject/channel/token for approve and upload.

    Profile mode is all-or-nothing and rejects --token overrides, so one
    channel's OAuth token can never be reused for another destination.
    Without a profile, the legacy environment configuration is used.
    """
    if bool(config_path) != bool(profile_name):
        raise PermissionError(
            "--destination-config and --destination-profile must be supplied together"
        )
    if config_path and profile_name:
        if token_override is not None:
            raise PermissionError(
                "--token cannot override a destination profile's isolated token path"
            )
        profile = load_destination_profile(config_path, profile_name)
        return profile["google_subject"], profile["channel_id"], profile["token_path"]
    subject = os.environ.get("ARO_YOUTUBE_OWNER_GOOGLE_SUBJECT", "").strip()
    channel = os.environ.get("ARO_YOUTUBE_CHANNEL_ID", "").strip()
    if not subject or not channel:
        raise PermissionError(
            "configure --destination-config/--destination-profile or the "
            "legacy owner/channel environment variables"
        )
    return subject, channel, (token_override or Path("token.json")).expanduser()


def validate_destination_approval_path(
    approval_record_path: Path | None, profile_name: str | None,
) -> None:
    """Keep profile-mode approval records in a profile-specific directory."""
    if profile_name is None:
        return
    if approval_record_path is None:
        raise PermissionError(
            "destination profiles require a profile-specific --approval-record path"
        )
    approval_parent = approval_record_path.expanduser().parent
    if approval_parent.is_symlink():
        raise PermissionError("approval record directory must not be a symbolic link")
    try:
        resolved_parent = approval_parent.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise PermissionError(
            "approval record must be stored in a directory named for "
            f"destination profile {profile_name!r}"
        ) from exc
    if resolved_parent.name != profile_name:
        raise PermissionError(
            "approval record must be stored in a directory named for "
            f"destination profile {profile_name!r}"
        )


def load_rights_report(path: str | Path) -> dict[str, Any]:
    payload = json.loads(
        _read_stable_regular_file(
            path, max_bytes=MAX_RIGHTS_REPORT_BYTES, label="rights report"
        ).decode("utf-8")
    )
    if not isinstance(payload, dict):
        raise ValueError("rights report must be a JSON object")
    if payload.get("status") != "ready_for_human_review":
        raise PermissionError("rights preflight is not ready for human review")
    if payload.get("platform") != "youtube":
        raise PermissionError("rights preflight must target the youtube platform")
    if payload.get("errors"):
        raise PermissionError("rights preflight contains blocking errors")
    assets = payload.get("assets")
    if not isinstance(assets, list) or not assets:
        raise PermissionError("rights preflight must contain at least one declared visual asset")
    allowed_asset_statuses = {
        "declared_original_requires_human_confirmation",
        "scope_match_metadata_only",
    }
    for index, asset in enumerate(assets, start=1):
        if not isinstance(asset, dict) or asset.get("status") not in allowed_asset_statuses:
            raise PermissionError(f"rights preflight asset {index} is not cleared for human review")
    review = payload.get("review")
    required_reviews = (
        "permission_evidence_human_verification_required",
        "all_embedded_music_and_third_party_rights_review_required",
        "original_asset_declarations_human_confirmation_required",
        "human_edit_and_platform_policy_review_required",
    )
    if not isinstance(review, dict) or review.get("approved_for_upload") is not False:
        raise PermissionError("rights report must remain an unapproved human-review record")
    if not all(review.get(key) is True for key in required_reviews):
        raise PermissionError("rights report is missing mandatory human-review gates")
    return payload


def build_upload_body(
    *,
    title: str,
    description: str,
    tags: list[str],
    privacy: str,
    made_for_kids: bool,
) -> dict[str, Any]:
    clean_title = title.strip()
    if not clean_title or len(clean_title) > 100:
        raise ValueError("title must contain 1 to 100 characters")
    if len(description) > 5000:
        raise ValueError("description must be 5000 characters or fewer")
    if privacy != "private":
        raise ValueError(
            "this uploader only permits PRIVATE staging; "
            "public visibility is a separate owner action"
        )
    clean_tags = [str(tag).strip() for tag in tags if str(tag).strip()]
    if any(len(tag) > 100 for tag in clean_tags):
        raise ValueError("each tag must be 100 characters or fewer")
    if sum(len(tag) for tag in clean_tags) > 500:
        raise ValueError("combined tag text must be 500 characters or fewer")
    return {
        "snippet": {
            "title": clean_title,
            "description": description.strip(),
            "tags": clean_tags,
            "categoryId": DEFAULT_CATEGORY_ID,
        },
        "status": {
            "privacyStatus": privacy,
            "selfDeclaredMadeForKids": bool(made_for_kids),
        },
    }


def validate_upload(
    video_path: str | Path,
    rights_report_path: str | Path,
    *,
    title: str,
    description: str = "",
    tags: list[str] | None = None,
    privacy: str = "private",
    made_for_kids: bool,
    owner_approved: bool = False,
    rights_confirmed: bool = False,
    upload_requested: bool = False,
    max_upload_bytes: int = DEFAULT_MAX_UPLOAD_BYTES,
) -> tuple[Path, dict[str, Any]]:
    """Validate local media, metadata, rights preflight and explicit approvals."""
    video_path_text = str(video_path)
    if "://" in video_path_text:
        raise FileNotFoundError(f"local video file does not exist: {video_path_text}") from None
    video = Path(video_path).expanduser()
    try:
        video_info = video.lstat()
    except FileNotFoundError:
        raise FileNotFoundError(f"local video file does not exist: {video}") from None
    if stat.S_ISLNK(video_info.st_mode):
        raise ValueError("symbolic links are not accepted as upload inputs")
    if not stat.S_ISREG(video_info.st_mode):
        raise ValueError("upload input must be a regular local file")
    if video_info.st_size <= 0:
        raise ValueError("video file is empty")
    limit = _validate_max_upload_bytes(max_upload_bytes)
    if video_info.st_size > limit:
        raise ValueError(
            f"video exceeds the configured upload limit of {limit} bytes"
        )
    mime_type, _ = mimetypes.guess_type(video.name)
    if not mime_type or not mime_type.startswith("video/"):
        raise ValueError("video path must have a recognized video file extension")
    load_rights_report(rights_report_path)
    body = build_upload_body(
        title=title, description=description, tags=tags or [],
        privacy=privacy, made_for_kids=made_for_kids,
    )
    if upload_requested and not owner_approved:
        raise PermissionError("actual upload requires --owner-approved")
    if upload_requested and not rights_confirmed:
        raise PermissionError("actual upload requires --confirm-rights")
    return video, body


def _load_json_record(path: str | Path, label: str) -> dict[str, Any]:
    try:
        raw = _read_stable_regular_file(
            path, max_bytes=MAX_OAUTH_JSON_BYTES, label=label
        )
    except PermissionError as exc:
        raise ValueError(str(exc)) from exc
    payload = json.loads(raw.decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"{label} must be a JSON object")
    return payload


def load_upload_approval(path: str | Path) -> UploadApproval:
    """Load one durable per-clip approval decision from a local JSON record."""
    payload = _load_json_record(path, "approval record")
    try:
        status = ApprovalStatus(payload["status"])
        reviewed_at = payload.get("reviewed_at")
        return UploadApproval(
            clip_id=payload["clip_id"],
            source_id=payload["source_id"],
            status=status,
            reviewed_by=payload.get("reviewed_by"),
            reviewed_at=parse_datetime(reviewed_at) if reviewed_at is not None else None,
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"invalid approval record: {exc}") from exc


def load_publish_permission(path: str | Path) -> PermissionRecord:
    """Load one publish permission record from a local JSON file."""
    payload = _load_json_record(path, "publish permission record")
    try:
        return PermissionRecord.from_dict(payload)
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"invalid publish permission record: {exc}") from exc


def authenticated_channel_id(youtube: Any) -> str:
    """Return the single channel ID bound to the OAuth session, fail closed."""
    try:
        response = youtube.channels().list(part="id", mine=True).execute()
    except Exception as exc:
        raise PermissionError("could not verify the OAuth account's YouTube channel") from exc
    items = response.get("items") if isinstance(response, dict) else None
    if not isinstance(items, list) or len(items) != 1:
        raise PermissionError("OAuth account must resolve to exactly one YouTube channel")
    channel_id = items[0].get("id") if isinstance(items[0], dict) else None
    if not isinstance(channel_id, str) or not channel_id.strip():
        raise PermissionError("authenticated YouTube channel ID is missing")
    return channel_id.strip()


def require_authenticated_upload(
    youtube: Any,
    *,
    approval_path: str | Path,
    permission_path: str | Path,
) -> str:
    """Gate an upload on approval by the authenticated channel + publish grant."""
    channel_id = authenticated_channel_id(youtube)
    approval = load_upload_approval(approval_path)
    permission = load_publish_permission(permission_path)
    require_upload_approval(approval, permission, owner_identity=channel_id)
    return channel_id


def _secure_windows_token_path(
    path: Path, *, is_directory: bool, platform_name: str | None = None
) -> None:
    """Set and verify a Windows DACL limited to the current user and LocalSystem.

    No-op off Windows (POSIX callers enforce owner-only mode bits). The path
    travels through the environment, never string interpolation, so spaces
    or quotes in a profile path cannot inject PowerShell. Any failure to
    set or read back the exact two-principal DACL is fail-closed.
    """
    if (platform_name or os.name) != "nt":
        return
    target = Path(path).resolve(strict=True)
    metadata = target.lstat()
    if is_directory and not stat.S_ISDIR(metadata.st_mode):
        raise PermissionError("Windows OAuth token directory is not a directory")
    if not is_directory and not stat.S_ISREG(metadata.st_mode):
        raise PermissionError("Windows OAuth token path is not a regular file")
    script = r"""
$ErrorActionPreference = 'Stop'
$path = $env:ARO_TOKEN_ACL_PATH
$ownerSid = [Security.Principal.WindowsIdentity]::GetCurrent().User
$systemSid = New-Object Security.Principal.SecurityIdentifier('S-1-5-18')
$acl = Get-Acl -LiteralPath $path
$acl.SetAccessRuleProtection($true, $false)
$acl.SetOwner($ownerSid)
foreach ($existingRule in @($acl.Access)) { [void]$acl.RemoveAccessRuleSpecific($existingRule) }
$inheritance = [Security.AccessControl.InheritanceFlags]::None
if ($env:ARO_TOKEN_ACL_DIRECTORY -eq '1') {
    $inheritance = [Security.AccessControl.InheritanceFlags]::ContainerInherit -bor [Security.AccessControl.InheritanceFlags]::ObjectInherit
}
$propagation = [Security.AccessControl.PropagationFlags]::None
$allow = [Security.AccessControl.AccessControlType]::Allow
$full = [Security.AccessControl.FileSystemRights]::FullControl
$acl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule($ownerSid, $full, $inheritance, $propagation, $allow)))
$acl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule($systemSid, $full, $inheritance, $propagation, $allow)))
Set-Acl -LiteralPath $path -AclObject $acl
$verified = Get-Acl -LiteralPath $path
if (-not $verified.AreAccessRulesProtected) { throw 'ACL inheritance is still enabled' }
if ($verified.GetOwner([Security.Principal.SecurityIdentifier]).Value -ne $ownerSid.Value) { throw 'Unexpected token path owner' }
$rules = @($verified.Access)
if ($rules.Count -ne 2) { throw 'Unexpected token path ACL entry count' }
$seen = @{}
foreach ($rule in $rules) {
    $sid = $rule.IdentityReference.Translate([Security.Principal.SecurityIdentifier]).Value
    if ($rule.IsInherited -or $rule.AccessControlType -ne $allow -or $rule.FileSystemRights -ne $full) { throw 'Unexpected token path ACL rule' }
    if ($sid -ne $ownerSid.Value -and $sid -ne $systemSid.Value) { throw 'Unexpected token path ACL principal' }
    $seen[$sid] = $true
}
if (-not $seen.ContainsKey($ownerSid.Value) -or -not $seen.ContainsKey($systemSid.Value)) { throw 'Required token path ACL principals are missing' }
Write-Output 'ARO_TOKEN_ACL_VERIFIED'
"""
    env = os.environ.copy()
    env["ARO_TOKEN_ACL_PATH"] = str(target)
    env["ARO_TOKEN_ACL_DIRECTORY"] = "1" if is_directory else "0"
    try:
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
            check=False, capture_output=True, text=True, timeout=20, env=env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise PermissionError("Windows OAuth token ACL could not be verified") from exc
    if result.returncode != 0:
        # Surface only a bounded, credential-redacted diagnostic. PowerShell
        # stderr is untrusted and may contain paths or credential-like values.
        stderr_excerpt = result.stderr or ""
        stderr_excerpt = re.sub(
            r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+",
            "Bearer [REDACTED]",
            stderr_excerpt,
        )
        stderr_excerpt = re.sub(
            r"(?i)\b(authorization|bearer|password|passwd|pwd|token|secret|"
            r"client_secret|private[_-]?key|secret[_-]?key|api[_-]?secret|api[_-]?key|"
            r"access[_-]?(?:key|token)|refresh[_-]?token|id[_-]?token|oauth[_-]?token)\b"
            r"(\s*[:=]\s*)('[^']*'|\"[^\"]*\"|[^\s,;]+)",
            r"\1\2[REDACTED]",
            stderr_excerpt,
        )
        stderr_excerpt = re.sub(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
            "[REDACTED PRIVATE KEY]",
            stderr_excerpt,
            flags=re.DOTALL,
        )
        stderr_excerpt = re.sub(
            r"\b[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b",
            "[REDACTED JWT]",
            stderr_excerpt,
        )
        stderr_excerpt = re.sub(
            r"\b(?:gh[pousr]_[A-Za-z0-9]{16,}|sk-[A-Za-z0-9_-]{16,}|"
            r"AIza[0-9A-Za-z_-]{20,}|AKIA[0-9A-Z]{16})\b",
            "[REDACTED]",
            stderr_excerpt,
        )
        stderr_excerpt = re.sub(
            r"(?i)([A-Z]:\\Users\\)[^\\\r\n]+",
            r"\1[REDACTED]",
            stderr_excerpt,
        )
        stderr_excerpt = " ".join(stderr_excerpt.split())[:500] or "(empty)"
        raise PermissionError(
            f"Windows OAuth token ACL PowerShell failed (exit code {result.returncode}; "
            f"stderr excerpt: {stderr_excerpt})"
        )
    if result.stdout.strip() != "ARO_TOKEN_ACL_VERIFIED":
        marker_state = (
            "marker_present_but_unexpected"
            if "ARO_TOKEN_ACL_VERIFIED" in (result.stdout or "")
            else "marker_missing"
        )
        raise PermissionError(
            "Windows OAuth token ACL read-back verification failed "
            f"(stdout marker state: {marker_state})"
        )

def _persist_oauth_token(token_path: Path, token_json: str) -> None:
    """Atomically persist an OAuth token with owner-only permissions."""
    target = Path(token_path).expanduser()
    if target.is_symlink():
        raise PermissionError("OAuth token path must not be a symbolic link")
    target.parent.mkdir(parents=True, exist_ok=True)
    parent = target.parent.resolve(strict=True)
    if target.parent.is_symlink():
        raise PermissionError("OAuth token directory must not be a symbolic link")
    target = parent / target.name
    if target.is_symlink():
        raise PermissionError("OAuth token path must not be a symbolic link")
    _secure_windows_token_path(parent, is_directory=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.chmod(temp_name, 0o600)
            stream.write(token_json)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, target)
        _secure_windows_token_path(target, is_directory=False)
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def _authorize_google(client_secrets: Path, token_path: Path, *, persist_token: bool = True):
    try:
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from google_auth_oauthlib.flow import InstalledAppFlow
    except ImportError as exc:
        raise RuntimeError(
            'Google upload dependencies are missing. Install with: pip install -e ".[youtube-upload]"'
        ) from exc

    token_path = Path(token_path).expanduser()
    if token_path.is_symlink():
        raise PermissionError("OAuth token path must not be a symbolic link")
    credentials = None
    if token_path.is_file():
        _secure_windows_token_path(token_path.parent, is_directory=True)
        _secure_windows_token_path(token_path, is_directory=False)
        token_payload = _read_stable_regular_file(
            token_path, max_bytes=MAX_OAUTH_JSON_BYTES, label="OAuth token file"
        )
        try:
            credentials = Credentials.from_authorized_user_info(
                json.loads(token_payload.decode("utf-8")), OAUTH_SCOPES
            )
        except (UnicodeDecodeError, ValueError):
            credentials = None

    if credentials and credentials.expired and credentials.refresh_token:
        credentials.refresh(Request())

    if credentials and hasattr(credentials, "has_scopes") and not credentials.has_scopes(OAUTH_SCOPES):
        credentials = None
    if not credentials or not credentials.valid or not getattr(credentials, "id_token", None):
        if not client_secrets.is_file():
            raise FileNotFoundError(
                f"OAuth client file not found: {client_secrets}. Create a Desktop OAuth client in Google Cloud and store it locally."
            )
        client_config = json.loads(
            _read_stable_regular_file(
                client_secrets,
                max_bytes=MAX_OAUTH_JSON_BYTES,
                label="OAuth client configuration",
            ).decode("utf-8")
        )
        flow = InstalledAppFlow.from_client_config(client_config, OAUTH_SCOPES)
        credentials = flow.run_local_server(
            host="127.0.0.1", port=0, open_browser=True,
            authorization_prompt_message="Authorize THE ARO Studio in your browser: {url}",
        )
        if persist_token:
            _persist_oauth_token(token_path, credentials.to_json())
    return credentials


def _oauth_client_id(client_secrets: Path) -> str:
    """Read only the OAuth client ID needed to validate the OIDC audience."""
    try:
        config = json.loads(
            _read_stable_regular_file(
                client_secrets,
                max_bytes=MAX_OAUTH_JSON_BYTES,
                label="OAuth client configuration",
            ).decode("utf-8")
        )
        client_config = config.get("installed", config.get("web", {}))
    except (OSError, json.JSONDecodeError, AttributeError) as exc:
        raise PermissionError("OAuth client configuration is unreadable") from exc
    client_id = client_config.get("client_id") if isinstance(client_config, dict) else None
    if not isinstance(client_id, str) or not client_id.strip():
        raise PermissionError("OAuth client ID is missing")
    return client_id


def require_report_publish_permissions(
    report: dict[str, Any], rights_registry: Any, source_id: str
) -> None:
    """Recheck the clip source and all source-bound assets against current publish grants."""
    if not isinstance(report, dict) or not isinstance(source_id, str) or not source_id.strip():
        raise PermissionError("a valid rights report and source_id are required")
    if report.get("source_id") != source_id:
        raise PermissionError("requested source_id does not match the rights report")
    assets = report.get("assets", [])
    if not isinstance(assets, list):
        raise PermissionError("rights report assets must be a list")
    source_ids = {source_id}
    for asset in assets:
        if not isinstance(asset, dict):
            raise PermissionError("rights report asset entries must be objects")
        if asset.get("status") == "scope_match_metadata_only":
            asset_source_id = asset.get("source_id")
            if not isinstance(asset_source_id, str) or not asset_source_id.strip():
                raise PermissionError(
                    "source-bound rights report asset is missing a valid source_id"
                )
            source_ids.add(asset_source_id.strip())
    for current_source_id in sorted(source_ids):
        rights_registry.authorize(current_source_id, "publish", "youtube")


def _approval_confirmation_phrase(clip_id: str, privacy: str) -> str:
    if privacy != "private":
        raise PermissionError(
            "this uploader only permits PRIVATE staging; "
            "public visibility is a separate owner action"
        )
    return f"APPROVE PRIVATE {clip_id}"



def upload_video(
    video_path: Path,
    body: dict[str, Any],
    *,
    client_secrets: Path,
    token_path: Path,
    rights_report_path: Path,
    approval_record_path: Path,
    rights_db_path: Path,
    clip_id: str,
    source_id: str,
    owner_approved: bool,
    rights_confirmed: bool,
    max_upload_bytes: int | None = None,
    expected_google_subject: str | None = None,
    expected_channel_id: str | None = None,
) -> dict[str, str]:
    # Operator + private-only gates first: reject before optional Google
    # imports, OAuth or any API call, so they fail closed even when the
    # optional YouTube client package is not installed.
    if owner_approved is not True or rights_confirmed is not True:
        raise PermissionError("actual upload requires --owner-approved and --confirm-rights")
    status = body.get("status") if isinstance(body, dict) else None
    privacy = status.get("privacyStatus") if isinstance(status, dict) else None
    if privacy != "private":
        raise PermissionError(
            "this uploader only permits PRIVATE staging; "
            "public visibility is a separate owner action"
        )
    # The exact bytes are held in memory, so an actual upload must carry an
    # explicit device-selected ceiling; there is no silent default here.
    # Dry-run/approval validation keeps the conservative default instead.
    if max_upload_bytes is None:
        raise PermissionError(
            "actual upload requires an explicit device-selected "
            "--max-upload-bytes value"
        )
    # Bound the in-memory payload before any Google import/OAuth/API work:
    # validate the limit and stat-preflight the direct-call input too.
    limit = _validate_max_upload_bytes(max_upload_bytes)
    # A caller-supplied destination identity must be complete and clean
    # before any Google import/OAuth work; partial identity fails closed
    # instead of silently falling back to the legacy environment pair.
    if (expected_google_subject is None) != (expected_channel_id is None):
        raise PermissionError(
            "expected Google subject and channel ID must be supplied together"
        )
    if expected_google_subject is not None and (
        not isinstance(expected_google_subject, str)
        or not expected_google_subject.strip()
        or not isinstance(expected_channel_id, str)
        or not expected_channel_id.strip()
    ):
        raise PermissionError("expected destination identity is incomplete")
    direct_target = Path(video_path).expanduser()
    try:
        direct_info = direct_target.lstat()
    except FileNotFoundError:
        raise FileNotFoundError(
            f"local video file does not exist: {direct_target}"
        ) from None
    if stat.S_ISLNK(direct_info.st_mode) or not stat.S_ISREG(direct_info.st_mode):
        raise PermissionError("video input must be a regular local file, not a symlink")
    if direct_info.st_size > limit:
        raise ValueError(
            f"video exceeds the configured upload limit of {limit} bytes"
        )
    try:
        from googleapiclient.discovery import build
        from googleapiclient.http import MediaIoBaseUpload
    except ImportError as exc:
        raise RuntimeError(
            'Google upload dependencies are missing. Install with: pip install -e ".[youtube-upload]"'
        ) from exc

    from .youtube_owner_approval import (
        verify_authenticated_channel_owner,
        require_current_owner_approval,
        sha256_bytes,
    )
    from .rights_registry import SourceRightsRegistry
    expected_subject = (
        expected_google_subject
        if expected_google_subject is not None
        else os.environ.get("ARO_YOUTUBE_OWNER_GOOGLE_SUBJECT", "")
    ).strip()
    expected_channel = (
        expected_channel_id
        if expected_channel_id is not None
        else os.environ.get("ARO_YOUTUBE_CHANNEL_ID", "")
    ).strip()
    if not expected_subject or not expected_channel:
        raise PermissionError(
            "a verified destination profile or owner/channel configuration is required"
        )
    oauth_client_id = _oauth_client_id(client_secrets)
    credentials = _authorize_google(client_secrets, token_path)
    youtube = build("youtube", "v3", credentials=credentials, cache_discovery=False)
    owner = verify_authenticated_channel_owner(
        credentials, youtube, oauth_client_id=oauth_client_id,
        expected_google_subject=expected_subject, expected_channel_id=expected_channel,
    )
    rights_registry = SourceRightsRegistry(rights_db_path.expanduser())
    mime_type, _ = mimetypes.guess_type(video_path.name)
    current_report = load_rights_report(rights_report_path)
    if not isinstance(clip_id, str) or not clip_id.strip():
        raise PermissionError("requested clip_id is required")
    if not isinstance(source_id, str) or not source_id.strip():
        raise PermissionError("requested source_id is required")
    if current_report.get("clip_id") != clip_id or current_report.get("source_id") != source_id:
        raise PermissionError("requested clip/source IDs do not match the rights report")
    # Read the exact upload payload once. Symlinks/non-regular files are
    # rejected; the immutable bytes hashed against the approval below are
    # the same bytes handed to the upload stream, so mutating the source
    # path after this point cannot change what YouTube receives.
    target = Path(video_path).expanduser()
    info = target.lstat()
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise PermissionError("video input must be a regular local file, not a symlink")
    with target.open("rb") as source:
        upload_bytes = _read_stream_with_limit(source, limit)
    if not upload_bytes:
        raise PermissionError("video input is empty")
    upload_sha256 = sha256_bytes(upload_bytes)
    require_report_publish_permissions(current_report, rights_registry, source_id)
    require_current_owner_approval(
        approval_record_path, clip_id=clip_id, source_id=source_id,
        video_sha256=upload_sha256, owner=owner, privacy=privacy,
        rights_registry=rights_registry,
    )
    # Repeat all identity, approval and current-rights checks immediately
    # before the upload API side effect. Any mismatch fails closed.
    owner = verify_authenticated_channel_owner(
        credentials, youtube, oauth_client_id=oauth_client_id,
        expected_google_subject=expected_subject, expected_channel_id=expected_channel,
    )
    require_current_owner_approval(
        approval_record_path, clip_id=clip_id, source_id=source_id,
        video_sha256=upload_sha256, owner=owner, privacy=privacy,
        rights_registry=rights_registry,
    )
    require_report_publish_permissions(current_report, rights_registry, source_id)
    media = MediaIoBaseUpload(
        io.BytesIO(upload_bytes),
        mimetype=mime_type or "application/octet-stream",
        chunksize=8 * 1024 * 1024,
        resumable=True,
    )
    response = youtube.videos().insert(
        part="snippet,status", body=body, media_body=media,
    ).execute(num_retries=3)
    if not isinstance(response, dict):
        raise RuntimeError("YouTube API response was not a JSON object")
    raw_id = response.get("id")
    video_id = raw_id.strip() if isinstance(raw_id, str) else ""
    if not video_id:
        raise RuntimeError("YouTube API response did not include a video ID")
    # The request asks YouTube to stage privately. Do not report success
    # unless the API response itself confirms that exact visibility; a
    # missing or unexpected status is UNVERIFIED and fails closed.
    returned_status = response.get("status")
    if not isinstance(returned_status, dict) or returned_status.get("privacyStatus") != "private":
        raise RuntimeError(
            "YouTube did not confirm PRIVATE visibility in the upload "
            f"response for video {video_id}; treat the upload as UNVERIFIED "
            "and check the channel before any further action"
        )
    return {"video_id": video_id, "url": f"https://www.youtube.com/watch?v={video_id}"}



def main() -> int:
    configure_console_encoding()
    parser = argparse.ArgumentParser(
        description="Dry-run or explicitly approved upload of one local video through YouTube Data API v3."
    )
    parser.add_argument("video", type=Path, help="Local video file. Remote URLs are not supported.")
    parser.add_argument("--rights-report", type=Path, required=True,
                        help="Human-review-ready rights preflight JSON report")
    parser.add_argument("--title", required=True)
    parser.add_argument("--description", default="")
    parser.add_argument("--tags", default="", help="Comma-separated tags")
    parser.add_argument("--privacy", choices=("private",), default="private",
                        help="PRIVATE staging only; public visibility is a separate owner action.")
    made_for_kids = parser.add_mutually_exclusive_group(required=True)
    made_for_kids.add_argument("--made-for-kids", dest="made_for_kids", action="store_true")
    made_for_kids.add_argument("--not-made-for-kids", dest="made_for_kids", action="store_false")
    parser.add_argument("--client-secrets", type=Path, default=Path("client_secret.json"))
    parser.add_argument("--destination-config", type=Path,
                        help="Local JSON destination map; keep it under .secrets and never commit it")
    parser.add_argument("--destination-profile",
                        help="Exact profile name from --destination-config")
    parser.add_argument("--token", type=Path, default=None,
                        help="Legacy single-channel token path; unavailable with destination profiles")
    parser.add_argument("--upload", action="store_true", help="Perform an API upload; default is dry-run only.")
    parser.add_argument("--owner-approved", action="store_true", help="Additional operator acknowledgement; not identity authentication and not a substitute for the OAuth-bound per-clip approval record.")
    parser.add_argument("--confirm-rights", action="store_true", help="Confirm that the exact local video and all included assets are cleared for this upload.")
    parser.add_argument("--approval-record", type=Path,
                        help="OAuth-bound per-clip approval JSON; required for approval and upload.")
    parser.add_argument("--clip-id", help="Stable clip ID to bind to the approval.")
    parser.add_argument("--source-id", help="Source ID in the source-rights registry.")
    parser.add_argument("--rights-db", type=Path, default=Path("aro_studio_data/source_rights.sqlite3"),
                        help="SQLite source-rights registry.")
    parser.add_argument("--max-upload-bytes", type=int, default=None,
                        help="Required for --upload: choose a positive byte limit appropriate for this device's memory. Dry-run and approval-only commands use the conservative default.")
    parser.add_argument("--approve-clip", action="store_true",
                        help="Authenticate the channel owner and record explicit approval; does not upload.")
    args = parser.parse_args()

    try:
        if args.upload and args.max_upload_bytes is None:
            raise PermissionError(
                "--upload requires an explicit device-selected "
                "--max-upload-bytes value"
            )
        effective_max_upload_bytes = (
            args.max_upload_bytes
            if args.max_upload_bytes is not None
            else DEFAULT_MAX_UPLOAD_BYTES
        )
        tags = [tag.strip() for tag in args.tags.split(",") if tag.strip()]
        if args.approve_clip and args.upload:
            raise PermissionError("--approve-clip and --upload must be separate invocations")
        expected_subject = expected_channel = None
        token_path = args.token or Path("token.json")
        if args.approve_clip or args.upload:
            expected_subject, expected_channel, token_path = resolve_destination_identity(
                config_path=args.destination_config,
                profile_name=args.destination_profile,
                token_override=args.token,
            )
            validate_destination_approval_path(
                args.approval_record, args.destination_profile
            )
        video, body = validate_upload(
            args.video, args.rights_report, title=args.title,
            description=args.description, tags=tags, privacy=args.privacy,
            made_for_kids=args.made_for_kids,
            owner_approved=args.owner_approved,
            rights_confirmed=args.confirm_rights,
            upload_requested=args.upload,
            max_upload_bytes=effective_max_upload_bytes,
        )
        if args.approve_clip:
            if not args.clip_id or not args.source_id or args.approval_record is None:
                raise PermissionError("--approve-clip requires --clip-id, --source-id and --approval-record")
            approval_report = load_rights_report(args.rights_report)
            if approval_report.get("clip_id") != args.clip_id or approval_report.get("source_id") != args.source_id:
                raise PermissionError("approval clip/source IDs must match the rights report exactly")
            from googleapiclient.discovery import build
            from .rights_registry import SourceRightsRegistry
            from .youtube_owner_approval import (
                verify_authenticated_channel_owner, write_owner_approval_record,
            )
            credentials = _authorize_google(
                args.client_secrets.expanduser(), token_path
            )
            youtube = build("youtube", "v3", credentials=credentials, cache_discovery=False)
            oauth_client_id = _oauth_client_id(args.client_secrets.expanduser())
            owner = verify_authenticated_channel_owner(
                credentials, youtube, oauth_client_id=oauth_client_id,
                expected_google_subject=expected_subject, expected_channel_id=expected_channel,
            )
            approval_rights_registry = SourceRightsRegistry(args.rights_db.expanduser())
            require_report_publish_permissions(
                approval_report, approval_rights_registry, args.source_id
            )
            expected_confirmation = _approval_confirmation_phrase(args.clip_id, args.privacy)
            print(
                "Authenticated channel: " + owner.channel_id + "\n"
                "This records approval for this exact clip and source only. "
                "It does not upload or publish.\n"
                f"Type {expected_confirmation!r} to continue:",
                file=sys.stderr,
            )
            confirmation = input("> ").strip()
            if confirmation != expected_confirmation:
                raise PermissionError("channel-owner approval confirmation did not match")
            record = write_owner_approval_record(
                args.approval_record.expanduser(), clip_id=args.clip_id,
                source_id=args.source_id, video_path=video, owner=owner,
                privacy=args.privacy, confirmed=True,
            )
            print(json.dumps({
                "status": "owner_approval_recorded",
                "upload_performed": False,
                "approval": record,
            }, ensure_ascii=False, indent=2))
            return 0
        if not args.upload:
            print(json.dumps({
                "status": "dry_run_validated",
                "video_file": video.name,
                "metadata": body,
                "upload_performed": False,
                "next_step": "Review metadata and rights, obtain an OAuth-bound approval record, then rerun with --upload --owner-approved --confirm-rights --approval-record if authorized.",
            }, ensure_ascii=False, indent=2))
            return 0
        if args.approval_record is None:
            raise PermissionError("actual upload requires --approval-record")
        if not args.clip_id or not args.source_id:
            raise PermissionError("actual upload requires --clip-id and --source-id")
        upload_report = load_rights_report(args.rights_report)
        if upload_report.get("clip_id") != args.clip_id or upload_report.get("source_id") != args.source_id:
            raise PermissionError("upload clip/source IDs must match the rights report exactly")
        result = upload_video(
            video, body, client_secrets=args.client_secrets.expanduser(),
            token_path=token_path,
            rights_report_path=args.rights_report.expanduser(),
            approval_record_path=args.approval_record.expanduser(),
            rights_db_path=args.rights_db.expanduser(),
            clip_id=args.clip_id,
            source_id=args.source_id,
            owner_approved=args.owner_approved,
            rights_confirmed=args.confirm_rights,
            max_upload_bytes=args.max_upload_bytes,
            expected_google_subject=expected_subject,
            expected_channel_id=expected_channel,
        )
        print(json.dumps({"status": "uploaded", **result}, indent=2))
        return 0
    except (OSError, ValueError, PermissionError, RuntimeError, json.JSONDecodeError) as exc:
        print(f"YouTube upload stopped: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
