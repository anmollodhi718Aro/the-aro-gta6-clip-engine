"""Local-only FFmpeg clipping with rights and collision-safe output handling."""

from __future__ import annotations

import math
import os
import stat
import subprocess
import tempfile
from pathlib import Path

from .render_validation import verify_rendered_media
from .source_snapshot import SnapshotError, create_verified_snapshot, verify_snapshot


MAX_CLIP_SECONDS = 180.0


class ClipRenderError(RuntimeError):
    """Raised when FFmpeg cannot produce or safely publish a valid clip."""

def _source_identity(source: Path) -> tuple[int, int, int, int, int, int]:
    """Return a stable identity for a regular, non-symlink source file.

    Ported in spirit from PR #386 (single_clip_render): the file probed for
    duration must be the same file FFmpeg renders. A symlink source or a
    source replaced/mutated between probe and publish fails closed instead
    of silently rendering different media than was rights-checked.
    """
    try:
        info = source.lstat()
    except OSError as exc:
        raise FileNotFoundError(f"input media file does not exist: {source}") from exc
    if stat.S_ISLNK(info.st_mode):
        raise ValueError("input media must not be a symbolic link")
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("input media must be a regular file")
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_mode)


def _require_unchanged_source(source: Path, identity: tuple[int, ...]) -> None:
    try:
        current = _source_identity(source)
    except (FileNotFoundError, ValueError) as exc:
        raise ClipRenderError("input media changed during rendering; clip not published") from exc
    if current != identity:
        raise ClipRenderError("input media changed during rendering; clip not published")


def probe_source_duration(input_path: str | Path, ffprobe_binary: str = "ffprobe") -> float:
    """Return the finite source duration, with clear errors for bad media/tools.

    Ported from PR #35 (video_clipper.probe_duration): without this check a
    clip end beyond the source media only failed opaquely inside FFmpeg.
    """
    if not isinstance(ffprobe_binary, str) or not ffprobe_binary.strip():
        raise ValueError("ffprobe_binary must be a non-empty executable name or path")
    command = [
        ffprobe_binary, "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(input_path),
    ]
    try:
        result = subprocess.run(command, check=True, capture_output=True, text=True, timeout=30)
    except FileNotFoundError as exc:
        raise ClipRenderError(f"ffprobe executable not found: {ffprobe_binary}") from exc
    except subprocess.TimeoutExpired as exc:
        raise ClipRenderError("ffprobe timed out while inspecting the source video") from exc
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or "").strip()
        raise ClipRenderError(detail or "ffprobe could not inspect the source video") from exc
    try:
        duration = float(result.stdout.strip())
    except (TypeError, ValueError) as exc:
        raise ClipRenderError("ffprobe did not return a valid media duration") from exc
    if not math.isfinite(duration) or duration <= 0:
        raise ClipRenderError("input media has no valid finite duration")
    return duration


def render_clip(
    input_path: str | Path,
    output_path: str | Path,
    start_seconds: float,
    end_seconds: float,
    *,
    rights_confirmed: bool,
    ffmpeg_binary: str = "ffmpeg",
    ffprobe_binary: str = "ffprobe",
    vertical: bool = False,
    require_audio: bool = False,
) -> Path:
    """Render and validate a bounded MP4 without overwriting prior output.

    Vertical mode creates a 1080x1920 canvas with a blurred, cover-scaled
    background and the complete source frame fitted in front.
    """
    if not isinstance(require_audio, bool):
        raise TypeError("require_audio must be an explicit boolean")
    if not isinstance(rights_confirmed, bool):
        raise TypeError("rights_confirmed must be an explicit boolean")
    if rights_confirmed is not True:
        raise PermissionError("media processing requires explicit rights confirmation")
    # Ported from PR #412: reject malformed path/binary arguments before any
    # Path conversion or subprocess call, so bad input fails closed with a
    # clear error instead of an opaque TypeError deep in the render.
    for name, value in (("input_path", input_path), ("output_path", output_path)):
        if not isinstance(value, (str, Path)) or (
            isinstance(value, str) and not value.strip()
        ):
            raise ValueError(f"{name} must be a non-empty string or pathlib.Path")
    for name, value in (
        ("ffmpeg_binary", ffmpeg_binary),
        ("ffprobe_binary", ffprobe_binary),
    ):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{name} must be a non-empty executable name or path")
        # Ported from PR #429 (extended to ffprobe too): a NUL byte can
        # never appear in an executable path; reject it with a clear
        # ValueError before any subprocess call.
        if "\x00" in value:
            raise ValueError(f"{name} must not contain NUL characters")

    source = Path(input_path).expanduser()
    if not source.is_absolute():
        source = Path.cwd() / source
    requested_destination = Path(output_path).expanduser()
    if not requested_destination.is_absolute():
        requested_destination = Path.cwd() / requested_destination
    if not requested_destination.name:
        raise ValueError("output_path must name an .mp4 file")
    # Resolve only the parent directory (PR #412). Resolving the final
    # component follows a dangling symlink and would publish the render at
    # the symlink target instead of the requested path. Keeping the final
    # name lexical means os.link() fails safely if a symlink appears later.
    if requested_destination.is_symlink():
        raise FileExistsError(
            f"output path is a symbolic link: {requested_destination}"
        )
    destination = requested_destination.parent.resolve() / requested_destination.name
    if destination.is_symlink():
        raise FileExistsError(f"output path is a symbolic link: {destination}")
    source_identity = _source_identity(source)
    # Compare against the resolved destination so a hard path alias of the
    # source cannot be used as the output either.
    if source.resolve() == destination:
        raise ValueError("output path must differ from input path")
    if destination.suffix.lower() != ".mp4":
        raise ValueError("output path must use the .mp4 extension")
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"output already exists: {destination}")
    if isinstance(start_seconds, bool) or isinstance(end_seconds, bool) or not isinstance(start_seconds, (int, float)) or not isinstance(end_seconds, (int, float)) or not math.isfinite(start_seconds) or not math.isfinite(end_seconds):
        raise ValueError("clip bounds must be finite numbers")
    if start_seconds < 0 or end_seconds <= start_seconds:
        raise ValueError("clip bounds must satisfy 0 <= start < end")
    duration = end_seconds - start_seconds
    if duration > MAX_CLIP_SECONDS:
        raise ValueError(f"clip duration cannot exceed {MAX_CLIP_SECONDS:g} seconds")

    # Probe and render consume one verified snapshot of the source, never
    # the original path twice (PR #386 stable-snapshot rule): a swap of the
    # original between probe and FFmpeg cannot change what gets rendered.
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        snapshot = create_verified_snapshot(source, destination.parent)
    except SnapshotError as exc:
        raise ClipRenderError(
            "input media changed during rendering; clip not published"
        ) from exc
    except OSError as exc:
        raise ClipRenderError(f"could not snapshot the source media: {exc}") from exc
    try:
        return _render_from_snapshot(
            source, source_identity, snapshot, destination,
            start_seconds, end_seconds, duration,
            ffmpeg_binary=ffmpeg_binary, ffprobe_binary=ffprobe_binary,
            vertical=vertical,
            require_audio=require_audio,
        )
    finally:
        snapshot.path.unlink(missing_ok=True)


def _render_from_snapshot(
    source, source_identity, snapshot, destination,
    start_seconds, end_seconds, duration, *,
    ffmpeg_binary, ffprobe_binary, vertical, require_audio=False,
) -> Path:
    media_duration = probe_source_duration(snapshot.path, ffprobe_binary)
    _require_unchanged_source(source, source_identity)
    try:
        verify_snapshot(snapshot)
    except SnapshotError as exc:
        raise ClipRenderError(
            "input media changed during rendering; clip not published"
        ) from exc
    if end_seconds > media_duration:
        raise ValueError(
            f"clip end {end_seconds:g}s exceeds source media duration {media_duration:g}s"
        )

    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{destination.stem}-", suffix=".mp4", dir=destination.parent
    )
    os.close(descriptor)
    temporary_output = Path(temporary_name)
    temporary_output.unlink()

    command = [
        ffmpeg_binary,
        "-nostdin",
        "-hide_banner",
        "-loglevel", "error",
        "-n",
        "-ss", f"{start_seconds:.3f}",
        "-i", str(snapshot.path),
        "-t", f"{duration:.3f}",
    ]

    if vertical:
        filter_graph = (
            "[0:v]split=2[bg][fg];"
            "[bg]scale=1080:1920:force_original_aspect_ratio=increase,"
            "crop=1080:1920,boxblur=20:10[bg];"
            "[fg]scale=1080:1920:force_original_aspect_ratio=decrease[fg];"
            "[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1[v]"
        )
        command.extend(["-filter_complex", filter_graph])

    command.extend([
        "-map", "[v]" if vertical else "0:v:0",
        "-map", "0:a?",
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-crf", "23",
    ])
    if vertical:
        command.extend(["-pix_fmt", "yuv420p"])
    command.extend([
        "-c:a", "aac",
        "-movflags", "+faststart",
        str(temporary_output),
    ])

    try:
        try:
            subprocess.run(command, check=True, capture_output=True, text=True, timeout=180)
        except FileNotFoundError as exc:
            raise ClipRenderError(f"FFmpeg executable not found: {ffmpeg_binary}") from exc
        except subprocess.TimeoutExpired as exc:
            raise ClipRenderError("FFmpeg clip render timed out") from exc
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or "").strip()
            raise ClipRenderError(detail or "FFmpeg failed to render the clip") from exc

        if not temporary_output.is_file() or temporary_output.stat().st_size == 0:
            raise ClipRenderError("FFmpeg completed without creating a valid output file")

        try:
            verify_rendered_media(
                temporary_output,
                expected_duration_seconds=duration,
                vertical=vertical,
                require_audio=require_audio,
                ffprobe_binary=ffprobe_binary,
            )
        except (OSError, RuntimeError, ValueError) as exc:
            raise ClipRenderError(f"rendered output failed media validation: {exc}") from exc

        _require_unchanged_source(source, source_identity)
        try:
            verify_snapshot(snapshot)
        except SnapshotError as exc:
            raise ClipRenderError(
                "input media changed during rendering; clip not published"
            ) from exc
        try:
            os.link(temporary_output, destination)
        except FileExistsError:
            raise FileExistsError(
                f"output was created by another render: {destination}; existing file preserved"
            ) from None
        except OSError as exc:
            raise ClipRenderError(
                "could not safely publish the clip without overwriting an existing output"
            ) from exc
    finally:
        temporary_output.unlink(missing_ok=True)

    return destination
