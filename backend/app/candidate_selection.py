"""Select exactly one review-ready candidate from a clip-pack CSV.

Ported from PR #386 (single_clip_render.load_selected_candidate): the
candidate-CSV half of that draft is self-contained review-metadata parsing.
It never selects, opens, or renders media -- it only validates that the
explicitly numbered row is marked renderable and that its clip bounds are
finite, ordered, within the renderer limit, and consistent with the stated
duration. The stable-snapshot and terminal-report halves of #386 remain
separate chunks; that PR stays open/draft and is not merged here.
"""
from __future__ import annotations

import csv
import math
from pathlib import Path
from typing import Any

from .clipping import MAX_CLIP_SECONDS


def _strict_candidate_csv_lines(handle):
    """Stream candidate CSV lines, rejecting NUL and malformed quoting.

    DictReader accepts NUL as ordinary field content (ported from PR #412),
    and even with strict=True it accepts a quote embedded in an unquoted
    field (ported from PR #388). Check each physical line before CSV parsing
    so headers, selected rows, unselected trailing rows, and multiline
    quoted fields all fail closed, without reading the whole file at once.
    Properly quoted fields, escaped double quotes, and multiline quoted
    fields remain valid.
    """
    state = "field_start"
    for line in handle:
        if "\x00" in line:
            raise csv.Error("NUL character found in candidate CSV")
        for character in line:
            if state == "field_start":
                if character == '"':
                    state = "quoted"
                elif character == "," or character in "\r\n":
                    state = "field_start"
                else:
                    state = "unquoted"
            elif state == "unquoted":
                if character == '"':
                    raise csv.Error("quote found inside an unquoted candidate field")
                if character == "," or character in "\r\n":
                    state = "field_start"
            elif state == "quoted":
                if character == '"':
                    state = "after_quote"
            else:  # after_quote
                if character == '"':
                    state = "quoted"
                elif character == "," or character in "\r\n":
                    state = "field_start"
                else:
                    raise csv.Error("unexpected character after a closing candidate quote")
        yield line


def load_selected_candidate(csv_path: str | Path, row_number: int) -> dict[str, Any]:
    """Load one explicitly numbered, review-ready candidate from a clip-pack CSV.

    Row numbers are one-based data rows (the header is not counted). This
    function only reads review metadata; it never selects or opens media.
    """
    if isinstance(row_number, bool) or not isinstance(row_number, int) or row_number < 1:
        raise ValueError("candidate row must be a positive one-based integer")
    if not isinstance(csv_path, (str, Path)) or (
        isinstance(csv_path, str) and not csv_path.strip()
    ):
        raise ValueError("candidate CSV path must be a non-empty string or pathlib.Path")
    try:
        path = Path(csv_path).expanduser()
        # Ported from PR #420: reject a NUL in the filesystem path explicitly
        # before open(), instead of leaking a raw OS-boundary ValueError.
        if "\x00" in str(path):
            raise ValueError("candidate CSV path must not contain NUL characters")
        # Accept an optional UTF-8 BOM from spreadsheet exports while keeping
        # the generated clip-pack CSV format unchanged.
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            # DictReader is permissive by default: malformed quoting may be
            # accepted, extra cells are stored under the None key, and short
            # rows silently receive None values. Make all three conditions
            # explicit failures, and parse the complete file so malformed
            # trailing rows cannot hide behind an earlier selected row.
            # Use a unique mapping key so a user-supplied CSV header cannot collide
            # with DictReader's overflow-cell bucket.
            extra_fields_key = object()
            reader = csv.DictReader(
                _strict_candidate_csv_lines(handle),
                restkey=extra_fields_key,
                restval=None,
                strict=True,
            )
            required = {"source_id", "start_seconds", "end_seconds", "duration_seconds", "renderable"}
            headers = reader.fieldnames
            if not headers or not required.issubset(set(headers)):
                raise ValueError("candidate CSV is missing required review columns")
            if any(header is None or not str(header).strip() for header in headers) or len(headers) != len(set(headers)):
                raise ValueError("candidate CSV contains blank or duplicate column names")
            selected = None
            for number, row in enumerate(reader, start=1):
                if row.get(extra_fields_key) is not None:
                    raise ValueError(f"candidate row {number} has more values than its header")
                if any(row.get(column) is None for column in required):
                    raise ValueError(f"candidate row {number} is missing required values")
                if number == row_number:
                    selected = row
    except (OSError, csv.Error, UnicodeError, RuntimeError, TypeError) as exc:
        # RuntimeError: expanduser() home failure (PR #427). TypeError:
        # path conversion/open boundary failure (PR #419). Format the
        # detail safely (PR #430): an exception whose __str__ raises must
        # not mask the controlled ValueError with a secondary failure.
        try:
            detail = str(exc)
        except BaseException:
            detail = "<unavailable>"
        raise ValueError(
            f"candidate CSV could not be read: {type(exc).__name__}: {detail}"
        ) from exc
    if selected is None:
        raise ValueError(f"candidate row {row_number} does not exist")
    if str(selected.get("renderable", "")).strip().lower() != "true":
        raise ValueError(f"candidate row {row_number} is not marked renderable")
    source_id = str(selected.get("source_id", "")).strip()
    if not source_id:
        raise ValueError(f"candidate row {row_number} has no source_id")
    try:
        start = float(selected["start_seconds"])
        end = float(selected["end_seconds"])
        duration = float(selected["duration_seconds"])
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"candidate row {row_number} has invalid clip bounds") from exc
    if not all(math.isfinite(value) for value in (start, end, duration)):
        raise ValueError(f"candidate row {row_number} has non-finite clip bounds")
    if start < 0 or end <= start or end - start > MAX_CLIP_SECONDS:
        raise ValueError(f"candidate row {row_number} has clip bounds outside renderer limits")
    if duration <= 0 or abs((end - start) - duration) > 0.05:
        raise ValueError(f"candidate row {row_number} duration does not match its clip bounds")
    return {
        "row_number": row_number,
        "source_id": source_id,
        "start_seconds": start,
        "end_seconds": end,
        "duration_seconds": duration,
    }
