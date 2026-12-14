"""Measured conversion from UTC chat timestamps to local-media offsets.

This is the single-offset companion to ``clock_sync`` (which fits a linear
mapping from three or more measured anchors). Here the operator supplies one
measured offset together with its uncertainty; mapping refuses to proceed
when that uncertainty exceeds the caller's limit, so a rough estimate can
never silently shift a clip. Bounds are clamped to the actual media file,
and the requested (pre-clamp) bounds are preserved for review.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .clipping import MAX_CLIP_SECONDS, render_clip
from .models import CandidateMoment, parse_datetime


def _finite_number(value: object, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a finite number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{label} must be a finite number")
    return number


@dataclass(frozen=True)
class MeasuredOffset:
    """One operator-measured chat-to-media offset with its uncertainty.

    Sign convention: ``chat_time = media_time + chat_minus_media_seconds``.
    """

    chat_minus_media_seconds: float
    uncertainty_seconds: float
    measured_at: datetime
    method: str

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "chat_minus_media_seconds",
            _finite_number(self.chat_minus_media_seconds, "clock offset"),
        )
        uncertainty = _finite_number(self.uncertainty_seconds, "clock uncertainty")
        if uncertainty < 0:
            raise ValueError("clock uncertainty must be finite and nonnegative")
        object.__setattr__(self, "uncertainty_seconds", uncertainty)
        object.__setattr__(
            self, "measured_at", parse_datetime(self.measured_at).astimezone(timezone.utc)
        )
        if not isinstance(self.method, str) or not self.method.strip():
            raise ValueError("clock synchronization method is required")
        object.__setattr__(self, "method", self.method.strip())


@dataclass(frozen=True)
class MediaBounds:
    start_seconds: float
    end_seconds: float
    requested_start_seconds: float
    requested_end_seconds: float
    clipped_to_media_bounds: bool

    @property
    def duration_seconds(self) -> float:
        return self.end_seconds - self.start_seconds

    def to_dict(self) -> dict[str, float | bool]:
        return {
            "start_seconds": round(self.start_seconds, 3),
            "end_seconds": round(self.end_seconds, 3),
            "duration_seconds": round(self.duration_seconds, 3),
            "requested_start_seconds": round(self.requested_start_seconds, 3),
            "requested_end_seconds": round(self.requested_end_seconds, 3),
            "clipped_to_media_bounds": self.clipped_to_media_bounds,
        }


def candidate_media_bounds(
    candidate: CandidateMoment,
    offset: MeasuredOffset,
    media_start_utc: datetime,
    media_duration_seconds: float,
    *,
    max_uncertainty_seconds: float = 2.0,
) -> MediaBounds:
    """Map candidate timestamps into seconds relative to the local media file."""
    if not isinstance(candidate, CandidateMoment):
        raise ValueError("candidate must be a CandidateMoment")
    if not isinstance(offset, MeasuredOffset):
        raise ValueError("offset must be a MeasuredOffset")
    media_start = parse_datetime(media_start_utc).astimezone(timezone.utc)
    duration = _finite_number(media_duration_seconds, "media duration")
    if duration <= 0:
        raise ValueError("media duration must be finite and positive")
    max_uncertainty = _finite_number(
        max_uncertainty_seconds, "maximum sync uncertainty"
    )
    if max_uncertainty < 0:
        raise ValueError("maximum sync uncertainty must be finite and nonnegative")
    if offset.uncertainty_seconds > max_uncertainty:
        raise ValueError("clock synchronization uncertainty exceeds the allowed limit")
    # chat_time = media_time + offset, hence media_time = chat_time - offset.
    requested_start = (
        parse_datetime(candidate.clip_start).astimezone(timezone.utc) - media_start
    ).total_seconds() - offset.chat_minus_media_seconds
    requested_end = (
        parse_datetime(candidate.clip_end).astimezone(timezone.utc) - media_start
    ).total_seconds() - offset.chat_minus_media_seconds
    if requested_end <= requested_start:
        raise ValueError("mapped clip bounds are reversed or empty")
    if requested_end - requested_start > MAX_CLIP_SECONDS:
        raise ValueError(
            f"candidate exceeds the {MAX_CLIP_SECONDS:g}-second clip limit"
        )
    start = max(0.0, requested_start)
    end = min(duration, requested_end)
    if end <= start:
        raise ValueError("candidate does not overlap the supplied media file")
    return MediaBounds(
        round(start, 3),
        round(end, 3),
        requested_start,
        requested_end,
        start != requested_start or end != requested_end,
    )


def render_candidate(
    candidate: CandidateMoment,
    offset: MeasuredOffset,
    media_path: str | Path,
    output_path: str | Path,
    *,
    media_start_utc: datetime,
    media_duration_seconds: float,
    rights_confirmed: bool,
    max_uncertainty_seconds: float = 2.0,
    ffmpeg_binary: str = "ffmpeg",
) -> Path:
    """Render one candidate from an authorized local file through the clipper."""
    if rights_confirmed is not True:
        raise PermissionError("rendering requires explicit rights confirmation")
    bounds = candidate_media_bounds(
        candidate,
        offset,
        media_start_utc,
        media_duration_seconds,
        max_uncertainty_seconds=max_uncertainty_seconds,
    )
    return render_clip(
        media_path,
        output_path,
        bounds.start_seconds,
        bounds.end_seconds,
        rights_confirmed=True,
        ffmpeg_binary=ffmpeg_binary,
    )
