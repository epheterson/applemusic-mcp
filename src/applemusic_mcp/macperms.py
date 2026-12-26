"""macOS privacy permissions, read without ever showing a prompt.

Automation (Apple Events) comes from AEDeterminePermissionToAutomateTarget
with askUserIfNeeded=false, and Accessibility from AXIsProcessTrusted. Both
describe the app macOS holds responsible for this process: the terminal for
the CLI, the MCP client for the server. Off macOS every read is None.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import platform
import struct
import subprocess
import sys
import time
from typing import Optional

from .capabilities import Level

ALLOWED = "allowed"
DENIED = "denied"
NOT_ASKED = "not asked"
NOT_RUNNING = "not running"
UNKNOWN = "unknown"

_CODES = {0: ALLOWED, -1743: DENIED, -1744: NOT_ASKED, -600: NOT_RUNNING}


def _state(code: int) -> str:
    return _CODES.get(code, UNKNOWN)


def _fourcc(s: str) -> int:
    return struct.unpack(">I", s.encode())[0]


class _AEDesc(ctypes.Structure):
    _fields_ = [("descriptorType", ctypes.c_uint32), ("dataHandle", ctypes.c_void_p)]


def automation(bundle_id: str) -> Optional[str]:
    """Whether this process may send Apple Events to ``bundle_id``."""
    if sys.platform != "darwin":
        return None
    try:
        cs = ctypes.CDLL(ctypes.util.find_library("CoreServices"))
        cs.AECreateDesc.argtypes = [
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_long,
            ctypes.POINTER(_AEDesc),
        ]
        cs.AEDeterminePermissionToAutomateTarget.argtypes = [
            ctypes.POINTER(_AEDesc),
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_bool,
        ]
        cs.AEDeterminePermissionToAutomateTarget.restype = ctypes.c_int32
        desc = _AEDesc()
        raw = bundle_id.encode()
        if cs.AECreateDesc(_fourcc("bund"), raw, len(raw), ctypes.byref(desc)):
            return UNKNOWN
        try:
            code = cs.AEDeterminePermissionToAutomateTarget(
                ctypes.byref(desc), _fourcc("****"), _fourcc("****"), False
            )
        finally:
            cs.AEDisposeDesc(ctypes.byref(desc))
        return _state(code)
    except (OSError, AttributeError):
        return UNKNOWN


def accessibility() -> Optional[bool]:
    """Whether this process is trusted for Accessibility (UI scripting)."""
    if sys.platform != "darwin":
        return None
    try:
        ax = ctypes.CDLL(ctypes.util.find_library("ApplicationServices"))
        ax.AXIsProcessTrusted.restype = ctypes.c_bool
        return bool(ax.AXIsProcessTrusted())
    except (OSError, AttributeError):
        return None


def ui_permission() -> str:
    """What this macOS calls the permission for clicking in other apps, as
    listed under Privacy & Security."""
    version = tuple(int(n) for n in platform.mac_ver()[0].split(".") if n)
    if version >= (27, 3):
        return "System & App Protection Override"
    if version >= (27,):
        return "Device Control and Data Access"
    return "Accessibility"


_COL = 26  # label column width, so the states line up
_INDENT = "      "


def _row(label: str, state: str) -> str:
    return f"  {label:<{_COL}} {state}".rstrip()


def _start_hidden(bundle_id: str) -> None:
    """Launch a background app without bringing it forward."""
    subprocess.run(["open", "-g", "-j", "-b", bundle_id], capture_output=True, timeout=5)


def _automation_rows(app: str, bundle_id: str, used_for: str, who: str) -> list[str]:
    state = automation(bundle_id)
    if state == NOT_RUNNING and bundle_id == "com.apple.systemevents":
        # A background agent macOS starts on demand; start it so it can be read.
        try:
            _start_hidden(bundle_id)
        except (subprocess.SubprocessError, OSError):
            pass
        for _ in range(10):
            time.sleep(0.2)
            state = automation(bundle_id)
            if state != NOT_RUNNING:
                break
    label = f"Automation > {app}"
    shown = {
        ALLOWED: "allowed",
        DENIED: "denied",
        NOT_ASKED: "not asked yet (macOS asks on first use)",
        NOT_RUNNING: f"not checked (open {app} and run this again)",
    }.get(state, "couldn't check")
    rows = [_row(label, shown), f"{_INDENT}Used for: {used_for}"]
    if state == DENIED:
        rows += [
            f"{_INDENT}Fix: System Settings > Privacy & Security > Automation > {who} > {app}",
            f"{_INDENT}Not listed? `tccutil reset AppleEvents <the app's bundle id>`, "
            "then you're asked again",
        ]
    return rows


def report_lines(level: Level, who: str) -> list[str]:
    """Status lines for the permissions ``level`` needs. ``who`` names the app
    macOS asks (e.g. "your terminal"). Empty off macOS."""
    if sys.platform != "darwin":
        return []
    lines = [f"macOS permissions (granted to {who}):"]
    lines += _automation_rows(
        "Music", "com.apple.Music", "your library, playlists and playback in Music.app", who
    )
    if level.web:
        lines += _automation_rows(
            "Safari", "com.apple.Safari", "signing in, and the Safari web player", who
        )
    if level.ui:
        trusted = accessibility()
        state = {True: "granted", False: "not granted"}.get(trusted, "couldn't check")
        lines += [
            _row(ui_permission(), state),
            f"{_INDENT}Used for: playing catalog songs that aren't in your library, and "
            "catalog search without the sign-in (clicks in Music.app)",
        ]
        if trusted is False:
            lines.append(
                f"{_INDENT}Fix: System Settings > Privacy & Security > {ui_permission()} > {who}"
            )
        lines += _automation_rows(
            "System Events",
            "com.apple.systemevents",
            "the clicks and keystrokes above (macOS routes them through System Events)",
            who,
        )
    return lines
