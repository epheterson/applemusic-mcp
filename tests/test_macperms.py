"""macOS permission reads (never prompt) and the status lines built from them."""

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


def _fake(monkeypatch, states, ax):
    monkeypatch.setattr(macperms.sys, "platform", "darwin")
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
        "  Control Music: allowed",
    ]


def test_web_level_adds_safari(monkeypatch):
    _fake(monkeypatch, ALL_OK, False)
    lines = macperms.report_lines(capabilities.parse("web", None), "your terminal")
    assert "  Control Safari (web player, sign-in): allowed" in lines
    assert not any("Accessibility" in line for line in lines)


def test_ui_scripting_adds_accessibility_and_system_events(monkeypatch):
    states = dict(ALL_OK, **{"com.apple.systemevents": macperms.NOT_RUNNING})
    _fake(monkeypatch, states, False)
    lines = macperms.report_lines(capabilities.parse(None, None), "your terminal")
    assert any(
        line.startswith("  Accessibility (UI scripting): not granted. System Settings")
        for line in lines
    )
    assert "  Control System Events (UI scripting): not checked, it starts on first use" in lines


def test_denied_gives_the_fix_and_the_reset(monkeypatch):
    _fake(monkeypatch, dict(ALL_OK, **{"com.apple.Music": macperms.DENIED}), True)
    lines = macperms.report_lines(capabilities.parse("music", None), "your terminal")
    assert lines[1] == (
        "  Control Music: denied. Turn it on in System Settings > Privacy & Security > "
        "Automation > your terminal > Music. If it isn't listed, reset it with "
        "`tccutil reset AppleEvents <the app's bundle id>` and you'll be asked again."
    )


def test_not_asked_and_not_running(monkeypatch):
    _fake(monkeypatch, dict(ALL_OK, **{"com.apple.Music": macperms.NOT_ASKED}), True)
    lines = macperms.report_lines(capabilities.parse("music", None), "your terminal")
    assert lines[1] == "  Control Music: not asked yet; macOS asks the first time it's used"
    _fake(monkeypatch, dict(ALL_OK, **{"com.apple.Music": macperms.NOT_RUNNING}), True)
    lines = macperms.report_lines(capabilities.parse("music", None), "your terminal")
    assert lines[1] == "  Control Music: not checked, Music isn't running"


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
