"""Render one explicitly selected candidate with a durable terminal report.

This is the orchestration half of PR #386 (single_clip_render), rebuilt on
the pieces already ported to main: candidate_selection validates the one
review-ready CSV row, terminal_report reserves the report path *before*
media is touched, and clipping.render_clip probes/renders one verified
source snapshot and validates the output. Dry-run is the default: without
``execute=True`` and explicit rights confirmation nothing is rendered.
Upload and publishing are never performed or approved here; a human must
review the clip before any public action.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import stat
import sys
from pathlib import Path
from typing import Any

from .candidate_selection import load_selected_candidate
from .clipping import render_clip
from .terminal_report import reserve_terminal_report


def _sha256_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
            total += len(chunk)
    return digest.hexdigest(), total


def _validate_paths(source: Path, output: Path, report: Path) -> None:
    for name, path in (("source", source), ("output", output), ("report", report)):
        if "\x00" in str(path):
            raise ValueError(f"{name} path must not contain NUL characters")
    try:
        info = source.lstat()
    except OSError as exc:
        raise FileNotFoundError(f"source media does not exist: {source}") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise ValueError("source media must be a regular, non-symlink file")
    if output.suffix.lower() != ".mp4":
        raise ValueError("output path must use the .mp4 extension")
    if output.is_symlink() or output.exists():
        raise FileExistsError(f"output already exists: {output}")
    resolved_source = source.resolve()
    if resolved_source == output.parent.resolve() / output.name:
        raise ValueError("output path must differ from source path")
    if resolved_source == report.parent.resolve() / report.name:
        raise ValueError("report path must differ from source path")


def run_single_clip(
    candidate_csv: str | Path,
    row_number: int,
    source_path: str | Path,
    output_path: str | Path,
    report_path: str | Path,
    *,
    execute: bool = False,
    rights_confirmed: bool = False,
    vertical: bool = False,
    ffmpeg_binary: str = "ffmpeg",
    ffprobe_binary: str = "ffprobe",
) -> dict[str, Any]:
    """Plan (dry-run) or render one selected candidate; always write a report.

    The report is reserved before the source is hashed or rendered, so an
    interrupted run leaves a parseable RUNNING record instead of looking
    complete. Failures finish the report as FAILED and re-raise.
    """
    if not isinstance(execute, bool) or not isinstance(rights_confirmed, bool):
        raise TypeError("execute and rights_confirmed must be explicit booleans")
    candidate = load_selected_candidate(candidate_csv, row_number)
    source = Path(source_path).expanduser()
    output = Path(output_path).expanduser()
    report = Path(report_path).expanduser()
    _validate_paths(source, output, report)

    base: dict[str, Any] = {
        "candidate": candidate,
        "source": str(source),
        "output": str(output),
        "vertical": bool(vertical),
        "upload_approved": False,
        "publishing_approved": False,
        "manual_review_required": True,
    }
    reservation = reserve_terminal_report(
        report,
        {**base, "status": "RUNNING"},
        protected_paths=(source, output),
    )
    try:
        if not execute:
            final = {**base, "status": "DRY_RUN", "rendered": False}
            reservation.finish(final)
            return final
        if rights_confirmed is not True:
            raise PermissionError(
                "rendering requires explicit rights confirmation for this recording"
            )
        source_sha256, source_size = _sha256_file(source)
        rendered = render_clip(
            source,
            output,
            candidate["start_seconds"],
            candidate["end_seconds"],
            rights_confirmed=True,
            ffmpeg_binary=ffmpeg_binary,
            ffprobe_binary=ffprobe_binary,
            vertical=vertical,
        )
        output_sha256, output_size = _sha256_file(rendered)
        final = {
            **base,
            "status": "COMPLETED",
            "rendered": True,
            "output": str(rendered),
            "source_sha256": source_sha256,
            "source_size_bytes": source_size,
            "output_sha256": output_sha256,
            "output_size_bytes": output_size,
        }
        reservation.finish(final)
        return final
    except BaseException as exc:
        try:
            reservation.finish(
                {
                    **base,
                    "status": "FAILED",
                    "rendered": False,
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                }
            )
        except Exception:
            pass  # never mask the primary failure with a report failure
        raise
    finally:
        reservation.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Plan or render one explicitly selected candidate clip. "
            "Dry-run unless --execute and --confirm-rights are both given."
        )
    )
    parser.add_argument("--candidate-csv", required=True, type=Path)
    parser.add_argument("--row", required=True, type=int, help="one-based candidate row")
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path, help="new .mp4 output path")
    parser.add_argument("--report", required=True, type=Path, help="new JSON report path")
    parser.add_argument("--execute", action="store_true", help="actually render (default: dry-run)")
    parser.add_argument(
        "--confirm-rights",
        action="store_true",
        help="confirm you own or are authorized to edit this exact recording",
    )
    parser.add_argument("--vertical", action="store_true")
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--ffprobe", default="ffprobe")
    args = parser.parse_args(argv)
    try:
        result = run_single_clip(
            args.candidate_csv,
            args.row,
            args.source,
            args.output,
            args.report,
            execute=args.execute,
            rights_confirmed=args.confirm_rights,
            vertical=args.vertical,
            ffmpeg_binary=args.ffmpeg,
            ffprobe_binary=args.ffprobe,
        )
    except (OSError, ValueError, PermissionError, RuntimeError) as exc:
        print(f"Single clip stopped: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
