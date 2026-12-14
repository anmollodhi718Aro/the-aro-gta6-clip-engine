"""Durable, overwrite-safe terminal JSON reports for local render runs.

Ported in spirit from PR #386 (single_clip_render): reserve the report path
exclusively *before* touching media and persist a parseable RUNNING record,
so an interrupted run can never be mistaken for a completed one. The final
report replaces that record only through the still-open handle, and only
while the pathname still names the same inode. If the pathname was replaced
or the write fails, the complete terminal report goes to a separate
exclusive fallback file instead of overwriting whatever now sits at the
report path. Serialization is strict JSON (``allow_nan=False``) and always
happens before any file is modified, so a non-finite or unserializable
report can never truncate the trustworthy RUNNING record.
"""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Any, TextIO


class TerminalReportError(OSError):
    """A report could not be reserved or finished without overwrite risk.

    ``fallback_path`` names the exclusive fallback file that preserved the
    complete report text, when one was written.
    """

    def __init__(self, message: str, fallback_path: Path | None = None) -> None:
        super().__init__(message)
        self.fallback_path = fallback_path


def strict_json_text(report: Mapping[str, Any]) -> str:
    """Serialize a report as strict, finite JSON with a trailing newline.

    Raises ``ValueError`` for non-finite numbers (NaN/Infinity anywhere in
    the structure) and ``TypeError`` for unserializable values, before any
    file has been touched.
    """
    if not isinstance(report, Mapping):
        raise TypeError("report must be a mapping")
    return json.dumps(report, indent=2, ensure_ascii=True, allow_nan=False) + "\n"


def _resolved(path: Path) -> Path:
    try:
        return path.expanduser().resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise TerminalReportError(
            f"report path could not be validated safely: {exc}"
        ) from exc


def _require_not_protected(path: Path, protected_paths: tuple[Path, ...], what: str) -> None:
    resolved = _resolved(path)
    for protected in protected_paths:
        if resolved == _resolved(Path(protected)):
            raise TerminalReportError(
                f"{what} path must differ from the protected source/output paths"
            )


def _fsync_parent_directory(path: Path) -> None:
    """Persist a newly created file's directory entry where supported.

    POSIX requires syncing the containing directory after syncing a new file
    if the filename itself must survive a sudden crash. Windows has no
    portable equivalent through Python's file APIs, so it keeps file-level
    fsync only.
    """
    if os.name == "nt":
        return
    flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    descriptor = os.open(path.parent, flags)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _handle_matches_path(handle: TextIO, report_path: Path) -> bool:
    """True while the report pathname still names the open report inode."""
    try:
        descriptor_stat = os.fstat(handle.fileno())
        path_stat = report_path.lstat()
    except (OSError, ValueError):
        return False
    return (
        stat.S_ISREG(descriptor_stat.st_mode)
        and stat.S_ISREG(path_stat.st_mode)
        and descriptor_stat.st_dev == path_stat.st_dev
        and descriptor_stat.st_ino == path_stat.st_ino
    )


def _write_exclusive_fallback(
    report_path: Path, report_text: str, protected_paths: tuple[Path, ...]
) -> Path:
    """Persist report text beside a damaged reservation, never overwriting."""
    fallback_path = report_path.with_name(report_path.name + ".terminal-fallback.json")
    _require_not_protected(fallback_path, protected_paths, "terminal fallback")
    created = False
    try:
        with fallback_path.open("x", encoding="utf-8", newline="\n") as fallback:
            created = True
            written = fallback.write(report_text)
            if written != len(report_text):
                raise OSError(
                    f"terminal fallback write was incomplete "
                    f"({written} of {len(report_text)} characters)"
                )
            fallback.flush()
            os.fsync(fallback.fileno())
    except OSError as exc:
        if created:
            # Exclusive creation succeeded, so a short write/flush/fsync can
            # leave a partial sidecar. Name the exact path; never remove it
            # or imply that no fallback file exists.
            raise TerminalReportError(
                f"terminal fallback report may remain at {fallback_path}, "
                f"but its write or file synchronization failed: {exc}",
                fallback_path=fallback_path,
            ) from exc
        raise TerminalReportError(
            f"terminal fallback could not be created at {fallback_path}: {exc}"
        ) from exc
    try:
        _fsync_parent_directory(fallback_path)
    except OSError as exc:
        # The fallback file itself is fsynced; a directory-sync failure does
        # not undo its creation, so still report its exact path.
        raise TerminalReportError(
            f"fallback report exists at {fallback_path} and its contents were "
            f"fsynced, but parent-directory synchronization failed: {exc}",
            fallback_path=fallback_path,
        ) from exc
    return fallback_path


class TerminalReportReservation:
    """An exclusively reserved report file holding a RUNNING record.

    Keep it open for the whole run and call :meth:`finish` exactly once with
    the terminal report. Use as a context manager or call :meth:`close`.
    """

    def __init__(
        self,
        path: Path,
        handle: TextIO,
        initial_report: Mapping[str, Any],
        protected_paths: tuple[Path, ...],
    ) -> None:
        self.path = path
        self.initial_report = dict(initial_report)
        self._handle = handle
        self._protected_paths = protected_paths
        self._finished = False

    def __enter__(self) -> "TerminalReportReservation":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        if not self._handle.closed:
            self._handle.close()

    def finish(self, report: Mapping[str, Any]) -> Path:
        """Write the terminal report; return the path that now holds it.

        On success that is the reserved report path. If the pathname was
        replaced or the write fails, the complete report is preserved at an
        exclusive fallback path and ``TerminalReportError`` is raised with
        ``fallback_path`` set, so the caller cannot mistake the damaged
        primary for the terminal record. If the report cannot be serialized
        as strict JSON, the RUNNING record stays intact and a small
        strict-JSON failure record goes to the fallback instead.
        """
        if self._finished:
            raise TerminalReportError("terminal report was already finished")
        self._finished = True
        try:
            terminal_text = strict_json_text(report)
        except (TypeError, ValueError) as exc:
            safe_failure = {
                **self.initial_report,
                "status": "FAIL",
                "terminal_report_serialization_failed": True,
                "render_result_status": (
                    report.get("status")
                    if isinstance(report, Mapping)
                    and isinstance(report.get("status"), str)
                    else None
                ),
                "output_inspection_required": True,
                "error": f"terminal report serialization failed ({type(exc).__name__})",
                "message": (
                    "Terminal report serialization failed. Inspect any output "
                    "file manually before retrying; the primary report "
                    "remains RUNNING."
                ),
            }
            fallback_path = _write_exclusive_fallback(
                self.path, strict_json_text(safe_failure), self._protected_paths
            )
            raise TerminalReportError(
                "terminal report could not be serialized as strict JSON; "
                f"the primary RUNNING report was preserved and a failure "
                f"record was written to {fallback_path}",
                fallback_path=fallback_path,
            ) from exc

        try:
            if not _handle_matches_path(self._handle, self.path):
                raise OSError("reserved report path was replaced before terminal update")
            self._handle.seek(0)
            written = self._handle.write(terminal_text)
            if written != len(terminal_text):
                raise OSError(
                    f"terminal report write was incomplete "
                    f"({written} of {len(terminal_text)} characters)"
                )
            self._handle.truncate()
            self._handle.flush()
            os.fsync(self._handle.fileno())
            if not _handle_matches_path(self._handle, self.path):
                raise OSError("reserved report path was replaced during terminal update")
        except OSError as write_exc:
            fallback_path = _write_exclusive_fallback(
                self.path, terminal_text, self._protected_paths
            )
            raise TerminalReportError(
                "terminal report write failed; the reserved report may be "
                f"partial and the complete report was preserved at "
                f"{fallback_path}. Primary write error: {write_exc}",
                fallback_path=fallback_path,
            ) from write_exc
        return self.path


def reserve_terminal_report(
    report_path: str | Path,
    initial_report: Mapping[str, Any],
    protected_paths: tuple[str | Path, ...] = (),
) -> TerminalReportReservation:
    """Exclusively reserve ``report_path`` and persist the RUNNING record.

    The report path must not alias any protected (source/output) path, must
    not already exist, and the initial report must serialize as strict
    finite JSON — checked before the file is created, so a bad report
    leaves nothing behind. If the initial write itself fails, the complete
    record is preserved at an exclusive fallback path and
    ``TerminalReportError`` is raised naming it; media must not be touched
    in that case.
    """
    path = Path(report_path).expanduser()
    protected = tuple(Path(p).expanduser() for p in protected_paths)
    _require_not_protected(path, protected, "report")
    initial_text = strict_json_text(initial_report)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("x+", encoding="utf-8", newline="\n")
    try:
        written = handle.write(initial_text)
        if written != len(initial_text):
            raise OSError(
                f"initial report write was incomplete "
                f"({written} of {len(initial_text)} characters)"
            )
        handle.flush()
        os.fsync(handle.fileno())
        _fsync_parent_directory(path)
        if not _handle_matches_path(handle, path):
            raise OSError("reserved report path no longer identifies the open report file")
    except OSError as write_exc:
        handle.close()
        fallback_path = _write_exclusive_fallback(path, initial_text, protected)
        raise TerminalReportError(
            "initial RUNNING report write failed; media was not inspected. "
            f"Complete reservation was preserved at {fallback_path}. "
            f"Primary write error: {write_exc}",
            fallback_path=fallback_path,
        ) from write_exc
    return TerminalReportReservation(path, handle, initial_report, protected)
