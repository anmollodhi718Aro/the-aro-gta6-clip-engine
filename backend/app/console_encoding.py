"""Make CLI console output safe for Unicode paths on Windows.

Windows consoles default to a legacy code page (e.g. cp1252/charmap), so
printing a path containing characters outside that code page raises
UnicodeEncodeError and the CLI reports failure after doing its work.
Reconfiguring stdout/stderr to UTF-8 with errors="replace" keeps the
useful path in the message and never crashes on unprintable characters.
"""
from __future__ import annotations

import sys


def configure_console_encoding() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (ValueError, OSError):
                pass
