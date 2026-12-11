"""Console logging that stays readable when several workers log at once."""

from __future__ import annotations

import sys
import threading
import time

_LOCK = threading.Lock()
_QUIET = False


def set_quiet(quiet: bool) -> None:
    global _QUIET
    _QUIET = quiet


def _emit(kind: str, role: str | None, message: str) -> None:
    if _QUIET:
        return
    stamp = time.strftime("%H:%M:%S")
    tag = f"{role:<17}" if role else " " * 17
    stream = sys.stderr if kind in ("warn", "error") else sys.stdout
    with _LOCK:
        stream.write(f"[{stamp}] {kind:<5} {tag} {message}\n")
        stream.flush()


def phase(name: str, message: str = "") -> None:
    _emit("=====", None, f"{name}{': ' + message if message else ''}")


def info(message: str, role: str | None = None) -> None:
    _emit("info", role, message)


def warn(message: str, role: str | None = None) -> None:
    _emit("warn", role, message)


def error(message: str, role: str | None = None) -> None:
    _emit("error", role, message)
