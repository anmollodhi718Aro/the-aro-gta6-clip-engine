"""Explicitly approved YouTube Data API upload for local authorized videos.

No upload occurs unless --upload, --owner-approved, --confirm-rights, and an
explicit made-for-kids declaration are supplied, a durable per-clip approval
record names the authenticated channel (channels.list(mine=True)) as reviewer,
and an active publish permission covers the clip source. Boolean CLI
acknowledgements are never treated as identity authentication. Google OAuth
dependencies are optional and are imported only when an upload is requested.
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import os
import stat
import sys
from pathlib import Path
from typing import Any
from .approval import ApprovalStatus, UploadApproval, require_upload_approval
from .console_encoding import configure_console_encoding
from .models import PermissionRecord, parse_datetime


UPLOAD_SCOPE = "https://www.googleapis.com/auth/youtube.upload"
CHANNEL_READ_SCOPE = "https://www.googleapis.com/auth/youtube.readonly"
OAUTH_SCOPES = [UPLOAD_SCOPE, CHANNEL_READ_SCOPE]
DEFAULT_CATEGORY_ID = "20"  # Gaming


def load_rights_report(path: str | Path) -> dict[str, Any]:
    report_path = Path(path).expanduser()
    payload = json.loads(report_path.read_text(encoding="utf-8"))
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
    if privacy not in {"private", "unlisted", "public"}:
        raise ValueError("privacy must be private, unlisted, or public")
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
    record_path = Path(path).expanduser()
    info = record_path.lstat()
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise ValueError(f"{label} must be a regular local file")
    payload = json.loads(record_path.read_text(encoding="utf-8"))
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


def _authorize_google(client_secrets: Path, token_path: Path):
    try:
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from google_auth_oauthlib.flow import InstalledAppFlow
    except ImportError as exc:
        raise RuntimeError(
            'Google upload dependencies are missing. Install with: pip install -e ".[youtube-upload]"'
        ) from exc

    credentials = None
    if token_path.is_file():
        try:
            credentials = Credentials.from_authorized_user_file(str(token_path), OAUTH_SCOPES)
        except (OSError, ValueError):
            credentials = None

    if credentials and credentials.expired and credentials.refresh_token:
        credentials.refresh(Request())

    if credentials and hasattr(credentials, "has_scopes") and not credentials.has_scopes(OAUTH_SCOPES):
        credentials = None
    if not credentials or not credentials.valid:
        if not client_secrets.is_file():
            raise FileNotFoundError(
                f"OAuth client file not found: {client_secrets}. Create a Desktop OAuth client in Google Cloud and store it locally."
            )
        flow = InstalledAppFlow.from_client_secrets_file(str(client_secrets), OAUTH_SCOPES)
        credentials = flow.run_local_server(
            host="127.0.0.1", port=0, open_browser=True,
            authorization_prompt_message="Authorize THE ARO Studio in your browser: {url}",
        )
        token_path.parent.mkdir(parents=True, exist_ok=True)
        token_path.write_text(credentials.to_json(), encoding="utf-8")
        try:
            os.chmod(token_path, 0o600)
        except OSError:
            pass
    return credentials


def upload_video(
    video_path: Path,
    body: dict[str, Any],
    *,
    client_secrets: Path,
    token_path: Path,
    approval_path: Path,
    permission_path: Path,
) -> dict[str, str]:
    try:
        from googleapiclient.discovery import build
        from googleapiclient.http import MediaFileUpload
    except ImportError as exc:
        raise RuntimeError(
            'Google upload dependencies are missing. Install with: pip install -e ".[youtube-upload]"'
        ) from exc

    credentials = _authorize_google(client_secrets, token_path)
    youtube = build("youtube", "v3", credentials=credentials, cache_discovery=False)
    require_authenticated_upload(
        youtube, approval_path=approval_path, permission_path=permission_path
    )
    mime_type, _ = mimetypes.guess_type(video_path.name)
    media = MediaFileUpload(
        str(video_path),
        mimetype=mime_type or "application/octet-stream",
        chunksize=8 * 1024 * 1024,
        resumable=True,
    )
    response = youtube.videos().insert(
        part="snippet,status",
        body=body,
        media_body=media,
    ).execute(num_retries=3)
    video_id = str(response.get("id", "")).strip()
    if not video_id:
        raise RuntimeError("YouTube API response did not include a video ID")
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
    parser.add_argument("--privacy", choices=("private", "unlisted", "public"), default="private")
    made_for_kids = parser.add_mutually_exclusive_group(required=True)
    made_for_kids.add_argument("--made-for-kids", dest="made_for_kids", action="store_true")
    made_for_kids.add_argument("--not-made-for-kids", dest="made_for_kids", action="store_false")
    parser.add_argument("--client-secrets", type=Path, default=Path("client_secret.json"))
    parser.add_argument("--token", type=Path, default=Path("token.json"))
    parser.add_argument("--upload", action="store_true", help="Perform an API upload; default is dry-run only.")
    parser.add_argument("--owner-approved", action="store_true", help="Confirm that the final edit was reviewed and approved by the channel owner.")
    parser.add_argument("--confirm-rights", action="store_true", help="Confirm that the exact local video and all included assets are cleared for this upload.")
    parser.add_argument("--approval-record", type=Path, help="Durable per-clip approval JSON; reviewer must be the authenticated channel ID. Required with --upload.")
    parser.add_argument("--publish-permission", type=Path, help="Publish permission JSON for the clip source. Required with --upload.")
    args = parser.parse_args()

    try:
        tags = [tag.strip() for tag in args.tags.split(",") if tag.strip()]
        video, body = validate_upload(
            args.video, args.rights_report, title=args.title,
            description=args.description, tags=tags, privacy=args.privacy,
            made_for_kids=args.made_for_kids,
            owner_approved=args.owner_approved,
            rights_confirmed=args.confirm_rights,
            upload_requested=args.upload,
        )
        if not args.upload:
            print(json.dumps({
                "status": "dry_run_validated",
                "video_file": video.name,
                "metadata": body,
                "upload_performed": False,
                "next_step": "Review metadata and rights, then rerun with --upload --owner-approved --confirm-rights if authorized.",
            }, ensure_ascii=False, indent=2))
            return 0
        if args.approval_record is None or args.publish_permission is None:
            raise PermissionError(
                "actual upload requires --approval-record and --publish-permission"
            )
        result = upload_video(
            video, body,
            client_secrets=args.client_secrets.expanduser(),
            token_path=args.token.expanduser(),
            approval_path=args.approval_record.expanduser(),
            permission_path=args.publish_permission.expanduser(),
        )
        print(json.dumps({"status": "uploaded", **result}, indent=2))
        return 0
    except (OSError, ValueError, PermissionError, RuntimeError, json.JSONDecodeError) as exc:
        print(f"YouTube upload stopped: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
