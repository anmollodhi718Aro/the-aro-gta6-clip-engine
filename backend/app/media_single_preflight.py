"""Read-only FFprobe preflight for exactly one owner-selected video file.

This module never enumerates directories, renders media, authenticates, uploads,
publishes, deletes, or modifies the selected video.
"""
from __future__ import annotations

import argparse
import json
import math
import mimetypes
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v", ".mkv", ".webm", ".avi", ".mpeg", ".mpg"}
PROBE_TIMEOUT_SECONDS = 30


def _file_identity(file_stat: os.stat_result) -> tuple[int, int, int, int, int, int]:
    """Fields used to detect replacement or mutation during the metadata probe."""
    return (
        file_stat.st_dev,
        file_stat.st_ino,
        file_stat.st_size,
        file_stat.st_mtime_ns,
        file_stat.st_ctime_ns,
        stat.S_IFMT(file_stat.st_mode),
    )


def inspect_one_video(video_path: str | Path, *, ffprobe_binary: str = "ffprobe") -> dict[str, Any]:
    """Return one PASS/FAIL report for the exact file selected by the owner."""
    # Do not call arbitrary __str__ methods before entering the guarded
    # validation path. Invalid caller objects must still produce a FAIL report.
    selected_label = video_path if isinstance(video_path, str) else (
        "<path>" if isinstance(video_path, Path) else "<invalid>"
    )
    result: dict[str, Any] = {
        "selected_file": selected_label,
        "status": "FAIL",
        "size_bytes": None,
        "duration_seconds": None,
        "format_name": None,
        "video_streams": [],
        "audio_streams": [],
        "error": None,
        "processing_started": False,
        "upload_performed": False,
        "publishing_enabled": False,
        "manual_review_required": True,
    }
    try:
        if not isinstance(video_path, (str, Path)):
            raise ValueError("video_path must be a non-empty string or pathlib.Path")
        if isinstance(video_path, str) and not video_path.strip():
            raise ValueError("video_path must be a non-empty string or pathlib.Path")
        path = Path(video_path).expanduser()
        result["selected_file"] = str(path)
        if not isinstance(ffprobe_binary, str) or not ffprobe_binary.strip():
            raise ValueError("ffprobe_binary must be a non-empty executable name or path")
        if path.suffix.lower() not in VIDEO_EXTENSIONS:
            raise ValueError("selected file does not have a supported video extension")
        before = path.lstat()
        if stat.S_ISLNK(before.st_mode):
            raise ValueError("symbolic links are not accepted as media inputs")
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("selected path is not a regular file")
        if before.st_size <= 0:
            raise ValueError("selected video file is empty")
        result["size_bytes"] = before.st_size

        command = [
            ffprobe_binary, "-v", "error", "-show_entries",
            "format=duration,format_name:stream=codec_type,codec_name,width,height,channels,sample_rate",
            "-of", "json", str(path),
        ]
        try:
            probe = subprocess.run(
                command, check=True, capture_output=True, text=True,
                timeout=PROBE_TIMEOUT_SECONDS,
            )
        except FileNotFoundError as exc:
            raise RuntimeError(f"ffprobe executable not found: {ffprobe_binary}") from exc
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("ffprobe timed out while inspecting the selected video") from exc
        except subprocess.CalledProcessError as exc:
            raise RuntimeError((exc.stderr or "ffprobe rejected the selected video").strip()) from exc

        try:
            payload = json.loads(probe.stdout)
            media_format = payload["format"] if isinstance(payload, dict) else None
            raw_duration = media_format["duration"] if isinstance(media_format, dict) else None
            # bool is an int subclass (float(True) == 1.0); a JSON boolean or
            # null is not a media duration. OverflowError covers huge ints.
            if isinstance(raw_duration, bool) or raw_duration is None:
                raise ValueError("ffprobe duration must be a number or numeric string")
            duration = float(raw_duration)
        except (json.JSONDecodeError, KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ValueError("ffprobe returned incomplete or invalid metadata") from exc
        if not isinstance(payload, dict):
            raise ValueError("ffprobe metadata root must be an object")
        if not isinstance(media_format, dict):
            raise ValueError("ffprobe format metadata must be an object")
        streams = payload.get("streams", [])
        if not isinstance(streams, list) or any(not isinstance(stream, dict) for stream in streams):
            raise ValueError("ffprobe stream metadata must be a list of objects")

        if not math.isfinite(duration) or duration <= 0:
            raise ValueError("duration must be finite and greater than zero")
        video_streams = [stream for stream in streams if stream.get("codec_type") == "video"]
        if not video_streams:
            raise ValueError("selected file has no video stream")

        # lstat rejects a path swapped to a symlink; identity also detects a
        # replacement or ordinary in-place mutation while FFprobe was running.
        after = path.lstat()
        if stat.S_ISLNK(after.st_mode) or _file_identity(before) != _file_identity(after):
            raise RuntimeError("selected file changed while it was being inspected")

        mime_type, _ = mimetypes.guess_type(path.name)
        result.update({
            "status": "PASS",
            "duration_seconds": duration,
            "format_name": str(media_format.get("format_name", "unknown")),
            "mime_type": mime_type or "unknown",
            "video_streams": [
                {
                    "codec": str(stream.get("codec_name", "unknown")),
                    "width": stream.get("width"),
                    "height": stream.get("height"),
                }
                for stream in video_streams
            ],
            # Ported from PR #425: report audio stream metadata too (empty
            # list when the selected video has no audio; that alone does
            # not fail preflight).
            "audio_streams": [
                {
                    "codec": stream.get("codec_name"),
                    "channels": stream.get("channels"),
                    "sample_rate": stream.get("sample_rate"),
                }
                for stream in streams if stream.get("codec_type") == "audio"
            ],
        })
    except (OSError, ValueError, RuntimeError) as exc:
        result["error"] = str(exc)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Inspect exactly one selected local video with FFprobe; no processing or upload."
    )
    parser.add_argument("video", type=Path, help="One selected local video file.")
    parser.add_argument("--output", type=Path, default=Path("single_video_preflight.json"))
    parser.add_argument("--ffprobe", default="ffprobe")
    args = parser.parse_args()

    report = inspect_one_video(args.video, ffprobe_binary=args.ffprobe)
    try:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("x", encoding="utf-8") as handle:
            json.dump(report, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
    except OSError as exc:
        print(f"Preflight report could not be written: {exc}", file=sys.stderr)
        return 2

    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
