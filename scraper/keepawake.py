"""
Cross-platform keep-awake — prevents OS sleep while the scraper runs.

macOS  : spawns `caffeinate -i` as a background subprocess
Windows: calls SetThreadExecutionState via ctypes
Other  : logs a warning, no-op

Usage:
    from scraper.keepawake import start, stop

    token = start()
    try:
        ...your scraping work...
    finally:
        stop(token)
"""

import logging
import sys
from typing import Optional

logger = logging.getLogger("jobscope.keepawake")


def start() -> Optional[object]:
    """
    Start keep-awake for the current platform.
    Returns a token that must be passed to stop() for cleanup.
    """
    platform = sys.platform

    if platform == "darwin":
        return _start_macos()
    elif platform == "win32":
        return _start_windows()
    else:
        logger.warning(
            "Keep-awake not supported on platform '%s' — "
            "your system may sleep during a long scrape.",
            platform,
        )
        return None


def stop(token: Optional[object]) -> None:
    """Release the keep-awake. Pass the token returned by start()."""
    if token is None:
        return

    platform = sys.platform
    if platform == "darwin":
        _stop_macos(token)
    elif platform == "win32":
        _stop_windows()


# ---------------------------------------------------------------------------
# macOS — caffeinate
# ---------------------------------------------------------------------------

def _start_macos():
    import subprocess
    try:
        proc = subprocess.Popen(
            ["caffeinate", "-i"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        logger.info("Keep-awake started (macOS caffeinate, pid=%d)", proc.pid)
        return proc
    except FileNotFoundError:
        logger.warning("caffeinate not found — system may sleep during scrape")
        return None


def _stop_macos(proc) -> None:
    try:
        proc.terminate()
        proc.wait(timeout=3)
        logger.info("Keep-awake stopped (caffeinate terminated)")
    except Exception as exc:
        logger.warning("Could not stop caffeinate: %s", exc)


# ---------------------------------------------------------------------------
# Windows — SetThreadExecutionState
# ---------------------------------------------------------------------------

_ES_CONTINUOUS       = 0x80000000
_ES_SYSTEM_REQUIRED  = 0x00000001


def _start_windows():
    import ctypes
    try:
        ctypes.windll.kernel32.SetThreadExecutionState(
            _ES_CONTINUOUS | _ES_SYSTEM_REQUIRED
        )
        logger.info("Keep-awake started (Windows SetThreadExecutionState)")
        return True  # token is just a sentinel; cleanup uses ctypes directly
    except Exception as exc:
        logger.warning("Could not set Windows keep-awake: %s", exc)
        return None


def _stop_windows() -> None:
    import ctypes
    try:
        ctypes.windll.kernel32.SetThreadExecutionState(_ES_CONTINUOUS)
        logger.info("Keep-awake stopped (Windows execution state reset)")
    except Exception as exc:
        logger.warning("Could not reset Windows keep-awake: %s", exc)
