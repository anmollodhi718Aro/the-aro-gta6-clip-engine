"""One-time local OAuth setup for a PRIVATE YouTube destination profile.

Run from the repository root. OAuth tokens and destination identity stay under
.gitignored .secrets/ and are never printed or committed.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any


def _ensure_private_directory(path: Path, label: str) -> None:
    """Create or tighten a local secret directory without following its final symlink."""
    if path.is_symlink():
        raise PermissionError(f"{label} must not be a symlink")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    metadata = path.lstat()
    if not stat.S_ISDIR(metadata.st_mode):
        raise PermissionError(f"{label} must be a directory")
    if os.name == "posix":
        if metadata.st_uid != os.getuid():
            raise PermissionError(f"{label} must be owned by the current user")
        os.chmod(path, 0o700)
        if stat.S_IMODE(path.lstat().st_mode) != 0o700:
            raise PermissionError(f"{label} permissions could not be restricted to owner-only")
    elif os.name == "nt":
        # POSIX mode bits do not restrict a Windows DACL; apply the same
        # verified current-user + LocalSystem DACL as OAuth token storage.
        from backend.app.youtube_upload import _secure_windows_token_path

        _secure_windows_token_path(path, is_directory=True)
    if path.resolve(strict=True) != path:
        raise PermissionError(f"{label} must remain at its expected local path")


def _atomic_private_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent.is_symlink():
        raise PermissionError("secrets directory must not be a symlink")
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            # fchmod is unavailable on some Windows Python builds. On POSIX,
            # set owner-only permissions on the open descriptor; on Windows,
            # the verified DACL below is the confidentiality boundary.
            if hasattr(os, "fchmod"):
                os.fchmod(stream.fileno(), 0o600)
            else:
                os.chmod(temporary, 0o600)
            json.dump(payload, stream, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        # Refuse to replace an existing destination map. It may contain another
        # channel profile that must be preserved and reviewed explicitly.
        if path.exists():
            raise FileExistsError(f"{path} already exists; add the profile manually after review")
        os.link(temporary, path)
        os.chmod(path, 0o600)
        if os.name == "nt":
            from backend.app.youtube_upload import _secure_windows_token_path

            _secure_windows_token_path(path, is_directory=False)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def setup_destination(
    *, repository_root: Path, client_secrets: Path, profile_name: str,
    selected_channel_id: str | None = None,
) -> dict[str, str]:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", profile_name):
        raise ValueError("profile name must use 1-64 letters, numbers, underscores or hyphens")
    root = repository_root.resolve(strict=True)
    secrets_dir = root / ".secrets"
    _ensure_private_directory(secrets_dir, ".secrets")
    config_path = secrets_dir / "destination_profiles.json"
    if config_path.is_symlink():
        raise PermissionError("destination profile configuration must not be a symlink")
    if config_path.exists():
        config = json.loads(config_path.read_text(encoding="utf-8"))
        if not isinstance(config, dict) or not isinstance(config.get("profiles"), dict):
            raise ValueError("existing destination profile configuration is malformed")
    else:
        config = {"profiles": {}}
    profiles = config["profiles"]
    if any(name.casefold() == profile_name.casefold() for name in profiles):
        raise ValueError("a destination profile with this name already exists")

    from backend.app.youtube_upload import (
        OAUTH_SCOPES, _authorize_google, _oauth_client_id, _persist_oauth_token,
    )
    from backend.app.youtube_owner_approval import _verify_google_id_token

    token_dir = secrets_dir / "tokens"
    _ensure_private_directory(token_dir, "OAuth token directory")
    token_path = token_dir / f"{profile_name}.json"
    if token_path.is_symlink():
        raise PermissionError("OAuth token path must not be a symbolic link")
    if token_path.exists() and not token_path.is_file():
        raise PermissionError("existing OAuth token path must be a regular file")
    # Validate the OAuth client configuration before opening a browser or
    # creating a refreshable local credential.
    client_id = _oauth_client_id(client_secrets.expanduser())
    # Defer token persistence until identity, scopes and channel ownership have
    # all been verified. A failed setup must not leave a newly authorized token
    # behind under a profile name that was never safely bound to its channel.
    credentials = _authorize_google(
        client_secrets.expanduser(), token_path, persist_token=False
    )
    claims = _verify_google_id_token(credentials, client_id)
    subject = claims.get("sub")
    issuer = claims.get("iss")
    authorized_party = claims.get("azp")
    if (
        not isinstance(subject, str) or not subject.strip()
        or issuer not in ("accounts.google.com", "https://accounts.google.com")
        or (authorized_party is not None and authorized_party != client_id)
    ):
        raise PermissionError("verified Google identity is missing a valid subject, issuer or authorized party")
    if not callable(getattr(credentials, "has_scopes", None)) or not credentials.has_scopes(OAUTH_SCOPES):
        raise PermissionError("OAuth session is missing required YouTube upload and identity scopes")

    from googleapiclient.discovery import build
    youtube = build("youtube", "v3", credentials=credentials, cache_discovery=False)
    response = youtube.channels().list(part="id", mine=True).execute()
    items = response.get("items", []) if isinstance(response, dict) else []
    channel_ids = sorted({
        item["id"] for item in items
        if isinstance(item, dict) and isinstance(item.get("id"), str)
        and item["id"].startswith("UC")
    })
    if not channel_ids:
        raise PermissionError("the authenticated Google account has no accessible YouTube channel")
    if selected_channel_id is None:
        if len(channel_ids) != 1:
            raise PermissionError(
                "multiple channels are available; rerun with --channel-id set to one listed channel"
            )
        selected_channel_id = channel_ids[0]
    if selected_channel_id not in channel_ids:
        raise PermissionError("--channel-id is not returned by the authenticated YouTube account")

    if any(
        isinstance(item, dict) and item.get("channel_id") == selected_channel_id
        for item in profiles.values()
    ):
        raise ValueError("this YouTube channel is already assigned to another destination profile")
    # Persist both fresh and refreshed credentials only after every identity
    # and destination check succeeds. The token is local-only and never enters
    # the destination profile JSON or Git history.
    _persist_oauth_token(token_path, credentials.to_json())
    profiles[profile_name] = {
        "google_subject": subject,
        "channel_id": selected_channel_id,
    }
    _atomic_private_json(config_path, config)
    return {
        "profile": profile_name,
        "channel_id": selected_channel_id,
        "config_path": str(config_path),
        "token_path": str(token_path),
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Authorize one YouTube channel and create a local PRIVATE-upload destination profile."
    )
    parser.add_argument("--client-secrets", type=Path, required=True)
    parser.add_argument("--profile", required=True)
    parser.add_argument("--channel-id", help="Required only when the Google account exposes multiple channels.")
    parser.add_argument("--repository-root", type=Path, default=Path.cwd())
    args = parser.parse_args()
    try:
        result = setup_destination(
            repository_root=args.repository_root,
            client_secrets=args.client_secrets,
            profile_name=args.profile,
            selected_channel_id=args.channel_id,
        )
        print(json.dumps({"status": "destination_profile_created", **result}, indent=2))
        print("OAuth token and destination map remain local under .secrets/. Do not commit them.")
        return 0
    except (OSError, ValueError, PermissionError, RuntimeError, json.JSONDecodeError) as exc:
        print(f"YouTube destination setup stopped: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
