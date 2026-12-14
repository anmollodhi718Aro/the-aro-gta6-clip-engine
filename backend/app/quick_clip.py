"""One-command local clip export for an operator-reviewed gameplay recording.

Ported from PR #10 and hardened against the current main renderer: bounds are
validated (finite, ordered, within the clip limit) before FFmpeg is invoked,
and the output must be a new ``.mp4`` path different from the source.

This is the fastest path to a first clip when no chat-event plan is available.
It only trims a local file at manually chosen timestamps. No upload or
publishing occurs, and the report never approves distribution.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

from .clipping import MAX_CLIP_SECONDS, render_clip
from .console_encoding import configure_console_encoding


def main(argv: list[str] | None = None) -> int:
    configure_console_encoding()
    parser = argparse.ArgumentParser(
        description="Trim one manually selected section from a local recording using FFmpeg."
    )
    parser.add_argument("media", type=Path, help="path to your local gameplay recording")
    parser.add_argument("--start", required=True, type=float, help="clip start in seconds")
    parser.add_argument("--end", required=True, type=float, help="clip end in seconds")
    parser.add_argument("--output", required=True, type=Path, help="new .mp4 output path")
    parser.add_argument(
        "--confirm-rights",
        action="store_true",
        help="confirm you own or are authorized to edit this exact local recording",
    )
    parser.add_argument("--ffmpeg", default="ffmpeg", help="FFmpeg executable (default: ffmpeg)")
    parser.add_argument("--ffprobe", default="ffprobe", help="FFprobe executable (default: ffprobe)")
    parser.add_argument(
        "--vertical",
        action="store_true",
        help="render a 1080x1920 vertical canvas instead of the source frame",
    )
    args = parser.parse_args(argv)

    try:
        if not args.confirm_rights:
            raise PermissionError(
                "add --confirm-rights only after confirming you own or are authorized to edit this recording"
            )
        if not math.isfinite(args.start) or not math.isfinite(args.end):
            raise ValueError("clip start and end must be finite numbers")
        if args.start < 0 or args.end <= args.start:
            raise ValueError("clip bounds must satisfy 0 <= start < end")
        if args.end - args.start > MAX_CLIP_SECONDS:
            raise ValueError(
                f"clip duration must not exceed {MAX_CLIP_SECONDS:g} seconds"
            )
        if args.output.suffix.casefold() != ".mp4":
            raise ValueError("output path must end in .mp4")
        if not args.ffmpeg.strip() or not args.ffprobe.strip():
            raise ValueError("ffmpeg and ffprobe must be non-empty executable names or paths")
        if args.media.expanduser().resolve() == args.output.expanduser().resolve():
            raise ValueError("output path must be different from the source recording")
        output = render_clip(
            args.media,
            args.output,
            args.start,
            args.end,
            rights_confirmed=True,
            ffmpeg_binary=args.ffmpeg,
            ffprobe_binary=args.ffprobe,
            vertical=args.vertical,
        )
        report = {
            "status": "rendered",
            "input": str(args.media.expanduser().resolve()),
            "output": str(output),
            "start_seconds": args.start,
            "end_seconds": args.end,
            "duration_seconds": round(args.end - args.start, 3),
            "vertical": bool(args.vertical),
            "manual_review_required": True,
            "upload_approved": False,
        }
        print(json.dumps(report, indent=2))
        return 0
    except (OSError, ValueError, PermissionError, RuntimeError) as exc:
        print(f"Quick clip stopped: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
