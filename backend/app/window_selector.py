"""Deterministic, review-only selection of non-overlapping mapped clip windows.

Ported from PR #10 and adapted to the current main line: candidates are paired
with ``media_sync.MediaBounds`` (the measured-offset mapping that superseded
PR #10's ``video_chat_sync.VideoWindow``) instead of the old window type.

This ranks already-detected candidates by their existing chat-activity score.
It does not inspect video, infer entertainment value, or authorize rendering.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Iterable

from .clipping import MAX_CLIP_SECONDS
from .media_sync import MediaBounds
from .models import CandidateMoment


def _finite_number(value: object, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a finite number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{label} must be a finite number")
    return number


@dataclass(frozen=True)
class SelectionPolicy:
    max_clips: int = 5
    min_gap_seconds: float = 5.0
    max_total_duration_seconds: float = 300.0

    def __post_init__(self) -> None:
        if isinstance(self.max_clips, bool) or not isinstance(self.max_clips, int):
            raise ValueError("max_clips must be an integer")
        if self.max_clips < 1:
            raise ValueError("max_clips must be at least one")
        min_gap = _finite_number(self.min_gap_seconds, "min_gap_seconds")
        if min_gap < 0:
            raise ValueError("min_gap_seconds must be finite and non-negative")
        object.__setattr__(self, "min_gap_seconds", min_gap)
        max_total = _finite_number(
            self.max_total_duration_seconds, "max_total_duration_seconds"
        )
        if max_total <= 0:
            raise ValueError("max_total_duration_seconds must be finite and positive")
        object.__setattr__(self, "max_total_duration_seconds", max_total)


def select_review_windows(
    candidates: Iterable[CandidateMoment],
    bounds: Iterable[MediaBounds],
    policy: SelectionPolicy | None = None,
) -> list[dict[str, object]]:
    """Select high-scoring, separated windows; return them chronologically.

    Candidates and mapped bounds are paired by their input order. Every pair
    is validated before any ranking occurs; windows longer than the clip
    limit are skipped, never truncated into eligibility.
    """
    if policy is not None and not isinstance(policy, SelectionPolicy):
        raise ValueError("policy must be a SelectionPolicy")
    policy = policy or SelectionPolicy()
    candidate_list = list(candidates)
    bounds_list = list(bounds)
    if len(candidate_list) != len(bounds_list):
        raise ValueError("each candidate must have exactly one mapped window")

    pairs: list[tuple[CandidateMoment, MediaBounds]] = []
    for candidate, window in zip(candidate_list, bounds_list):
        if not isinstance(candidate, CandidateMoment):
            raise ValueError("candidates must be CandidateMoment values")
        if not isinstance(window, MediaBounds):
            raise ValueError("bounds must be MediaBounds values")
        if (
            isinstance(candidate.score, bool)
            or not isinstance(candidate.score, int)
            or not 0 <= candidate.score <= 100
            or isinstance(candidate.peak_message_count, bool)
            or not isinstance(candidate.peak_message_count, int)
            or candidate.peak_message_count < 0
        ):
            raise ValueError("candidate score or peak message count is outside valid bounds")
        start = _finite_number(window.start_seconds, "window start_seconds")
        end = _finite_number(window.end_seconds, "window end_seconds")
        if start < 0 or end <= start:
            raise ValueError("mapped window has invalid bounds")
        if end - start > MAX_CLIP_SECONDS:
            continue
        pairs.append((candidate, window))

    ranked = sorted(
        pairs,
        key=lambda pair: (
            -pair[0].score,
            -pair[0].peak_message_count,
            pair[1].start_seconds,
            pair[0].source_id,
        ),
    )
    chosen: list[tuple[CandidateMoment, MediaBounds]] = []
    total_duration = 0.0
    for candidate, window in ranked:
        duration = window.end_seconds - window.start_seconds
        if len(chosen) >= policy.max_clips:
            break
        if total_duration + duration > policy.max_total_duration_seconds:
            continue
        separated = all(
            window.end_seconds + policy.min_gap_seconds <= other.start_seconds
            or other.end_seconds + policy.min_gap_seconds <= window.start_seconds
            for _, other in chosen
        )
        if not separated:
            continue
        chosen.append((candidate, window))
        total_duration += duration

    result = []
    for candidate, window in sorted(chosen, key=lambda pair: pair[1].start_seconds):
        result.append({
            "source_id": candidate.source_id,
            **window.to_dict(),
            "candidate_score": candidate.score,
            "peak_message_count": candidate.peak_message_count,
            "selection_reason": (
                "Highest-ranked eligible chat-activity candidate within the "
                "configured clip-count, duration, and separation limits."
            ),
            "status": "needs_review",
            "human_review_required": True,
            "render_approved": False,
        })
    return result
