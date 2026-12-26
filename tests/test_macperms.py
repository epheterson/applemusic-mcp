"""macOS permission reads (never prompt) and the status lines built from them."""

import pytest

from applemusic_mcp import capabilities, macperms


def test_automation_codes_map_to_states():
    assert macperms._state(0) == macperms.ALLOWED
    assert macperms._state(-1743) == macperms.DENIED
    assert macperms._state(-1744) == macperms.NOT_ASKED
    assert macperms._state(-600) == macperms.NOT_RUNNING
    assert macperms._state(-50) == macperms.UNKNOWN


def test_off_macos_reports_nothing(monkeypatch):
    monkeypatch.setattr(macperms.sys, "platform", "linux")
    assert macperms.automation("com.apple.Music") is None
    assert macperms.accessibility() is None
    assert macperms.report_lines(capabilities.parse(None, None), "your terminal") == []


def _fake(monkeypatch, states, ax, macos="26.4"):
    monkeypatch.setattr(macperms.sys, "platform", "darwin")
    monkeypatch.setattr(macperms.platform, "mac_ver", lambda: (macos, ("", "", ""), "arm64"))
    monkeypatch.setattr(macperms, "automation", lambda bundle: states[bundle])
    monkeypatch.setattr(macperms, "accessibility", lambda: ax)


ALL_OK = {
    "com.apple.Music": macperms.ALLOWED,
    "com.apple.Safari": macperms.ALLOWED,
    "com.apple.systemevents": macperms.ALLOWED,
}


def test_music_level_checks_only_music(monkeypatch):
    _fake(monkeypatch, ALL_OK, False)
    lines = macperms.report_lines(capabilities.parse("music", None), "your terminal")
    assert lines == [
        "macOS permissions (granted to your terminal):",
        "  Automation > Music         allowed",
        "      Used for: your library, playlists and playback in Music.app",
    ]


def test_web_level_adds_safari(monkeypatch):
    _fake(monkeypatch, ALL_OK, False)
    lines = macperms.report_lines(capabilities.parse("web", None), "your terminal")
    assert "  Automation > Safari        allowed" in lines
    assert "      Used for: signing in, and the Safari web player" in lines
    assert not any("Accessibility" in line for line in lines)


def test_ui_scripting_adds_accessibility_and_system_events(monkeypatch):
    _fake(monkeypatch, ALL_OK, False)
    lines = macperms.report_lines(capabilities.parse(None, None), "your terminal")
    i = lines.index("  Accessibility              not granted")
    assert lines[i + 1].startswith("      Used for: playing catalog songs that aren't in your")
    assert lines[i + 2] == (
        "      Fix: System Settings > Privacy & Security > Accessibility > your terminal"
    )
    assert "  Automation > System Events allowed" in lines


@pytest.mark.parametrize(
    "macos, pane",
    [
        ("15.6", "Accessibility"),
        ("26.4", "Accessibility"),
        ("27.0", "Device Control and Data Access"),
        ("27.2.1", "Device Control and Data Access"),
        ("27.3", "System & App Protection Override"),
        ("28.0", "System & App Protection Override"),
        ("", "Accessibility"),
    ],
)
def test_ui_permission_uses_the_name_this_macos_shows(monkeypatch, macos, pane):
    _fake(monkeypatch, ALL_OK, False, macos)
    assert macperms.ui_permission() == pane
    lines = macperms.report_lines(capabilities.parse(None, None), "your terminal")
    assert any(line.startswith(f"  {pane}") and line.endswith(" not granted") for line in lines)
    assert f"      Fix: System Settings > Privacy & Security > {pane} > your terminal" in lines


def test_system_events_not_running_is_started_then_checked(monkeypatch):
    states = iter([macperms.NOT_RUNNING, macperms.ALLOWED])
    started = []
    monkeypatch.setattr(macperms.sys, "platform", "darwin")
    monkeypatch.setattr(
        macperms,
        "automation",
        lambda b: next(states) if b == "com.apple.systemevents" else macperms.ALLOWED,
    )
    monkeypatch.setattr(macperms, "accessibility", lambda: True)
    monkeypatch.setattr(macperms, "_start_hidden", lambda b: started.append(b))
    monkeypatch.setattr(macperms.time, "sleep", lambda s: None)
    lines = macperms.report_lines(capabilities.parse(None, None), "your terminal")
    assert started == ["com.apple.systemevents"]
    assert "  Automation > System Events allowed" in lines


def test_denied_gives_the_fix_and_the_reset(monkeypatch):
    _fake(monkeypatch, dict(ALL_OK, **{"com.apple.Music": macperms.DENIED}), True)
    lines = macperms.report_lines(capabilities.parse("music", None), "your terminal")
    assert lines[1:] == [
        "  Automation > Music         denied",
        "      Used for: your library, playlists and playback in Music.app",
        "      Fix: System Settings > Privacy & Security > Automation > your terminal > Music",
        "      Not listed? `tccutil reset AppleEvents <the app's bundle id>`, then you're asked again",
    ]


def test_not_asked_and_not_running(monkeypatch):
    _fake(monkeypatch, dict(ALL_OK, **{"com.apple.Music": macperms.NOT_ASKED}), True)
    lines = macperms.report_lines(capabilities.parse("music", None), "your terminal")
    assert lines[1] == "  Automation > Music         not asked yet (macOS asks on first use)"
    _fake(monkeypatch, dict(ALL_OK, **{"com.apple.Music": macperms.NOT_RUNNING}), True)
    lines = macperms.report_lines(capabilities.parse("music", None), "your terminal")
    assert lines[1] == "  Automation > Music         not checked (open Music and run this again)"


def test_cli_status_prints_the_permissions_for_the_terminal(monkeypatch, tmp_path, capsys):
    import sys
    import types

    from applemusic_mcp import cli

    monkeypatch.setattr(cli, "get_config_dir", lambda: tmp_path)
    monkeypatch.setitem(
        sys.modules,
        "applemusic_mcp.auth",
        types.SimpleNamespace(developer_token_info=lambda: None, has_user_token=lambda: False),
    )
    monkeypatch.setattr(cli, "get_developer_token", lambda: None)
    calls = []
    monkeypatch.setattr(
        macperms, "report_lines", lambda level, who: calls.append(who) or ["PERMS LINE"]
    )
    assert cli.cmd_status(types.SimpleNamespace()) == 0
    assert calls == ["your terminal"]
    assert "PERMS LINE" in capsys.readouterr().out


def test_config_status_shows_the_mcp_clients_permissions(monkeypatch):
    from applemusic_mcp import server

    calls = []
    monkeypatch.setattr(
        macperms, "report_lines", lambda level, who: calls.append(who) or ["PERMS LINE"]
    )
    monkeypatch.setattr(server.amp_api, "session_status", lambda: "ok")
    out = server.config(action="status")
    assert calls == ["your MCP client app"]
    assert "\nPERMS LINE\n" in out

