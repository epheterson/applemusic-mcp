"""macOS privacy permissions, read without ever showing a prompt.

Automation (Apple Events) comes from AEDeterminePermissionToAutomateTarget
with askUserIfNeeded=false, and Accessibility from AXIsProcessTrusted. Both
describe the app macOS holds responsible for this process: the terminal for
the CLI, the MCP client for the server. Off macOS every read is None.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import struct
import sys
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


def _automation_line(label: str, bundle_id: str, app: str, who: str) -> str:
    state = automation(bundle_id)
    if state == ALLOWED:
        return f"  {label}: allowed"
    if state == DENIED:
        return (
            f"  {label}: denied. Turn it on in System Settings > Privacy & Security > "
            f"Automation > {who} > {app}. If it isn't listed, reset it with "
            "`tccutil reset AppleEvents <the app's bundle id>` and you'll be asked again."
        )
    if state == NOT_ASKED:
        return f"  {label}: not asked yet; macOS asks the first time it's used"
    if state == NOT_RUNNING:
        if app == "System Events":
            return f"  {label}: not checked, it starts on first use"
        return f"  {label}: not checked, {app} isn't running"
    return f"  {label}: couldn't check"


def report_lines(level: Level, who: str) -> list[str]:
    """Status lines for the permissions ``level`` needs. ``who`` names the app
    macOS asks (e.g. "your terminal"). Empty off macOS."""
    if sys.platform != "darwin":
        return []
    lines = [
        f"macOS permissions (granted to {who}):",
        _automation_line("Control Music", "com.apple.Music", "Music", who),
    ]
    if level.web:
        lines.append(
            _automation_line(
                "Control Safari (web player, sign-in)", "com.apple.Safari", "Safari", who
            )
        )
    if level.ui:
        trusted = accessibility()
        if trusted:
            lines.append("  Accessibility (UI scripting): granted")
        elif trusted is False:
            lines.append(
                "  Accessibility (UI scripting): not granted. System Settings > Privacy & "
                f"Security > Accessibility > {who}. Only playing catalog songs in Music.app "
                "needs it."
            )
        else:
            lines.append("  Accessibility (UI scripting): couldn't check")
        lines.append(
            _automation_line(
                "Control System Events (UI scripting)",
                "com.apple.systemevents",
                "System Events",
                who,
            )
        )
    return lines
