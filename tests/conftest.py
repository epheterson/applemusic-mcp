"""Shared test fixtures."""

import json
import os
import socket
import subprocess
from unittest.mock import patch

import pytest

_real_popen_init = subprocess.Popen.__init__
_real_socket_connect = socket.socket.connect
_LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost", "0.0.0.0"}


def live_gate_set():
    return bool(os.environ.get("TEST_API") or os.environ.get("TEST_UI"))


@pytest.fixture(autouse=True)
def _reset_throttle_state():
    """The 429 marker is module-level process state (it has to be — it outlives a
    single call). Clear it between tests so a throttle asserted in one test can't
    make the next one's genuine "not found" report as rate-limited."""
    from applemusic_mcp import amp_api

    amp_api.reset_throttle_state()
    yield
    amp_api.reset_throttle_state()


@pytest.fixture(autouse=True)
def _no_real_macos_permission_reads(request, monkeypatch):
    """status reads TCC and may start System Events: never on the dev Mac in a
    unit test. test_macperms fakes what it needs itself."""
    from applemusic_mcp import macperms

    if request.module.__name__.endswith("test_macperms"):
        return
    if request.node.get_closest_marker("ui") or request.node.get_closest_marker("ui_live"):
        return  # live gates read the real permissions

    monkeypatch.setattr(macperms, "automation", lambda bundle_id: macperms.ALLOWED)
    monkeypatch.setattr(macperms, "accessibility", lambda: True)
    monkeypatch.setattr(macperms, "_start_hidden", lambda bundle_id: None)


@pytest.fixture(autouse=True)
def _block_external_network(request):
    """Hard guarantee: no test outside the explicit live gates (`ui` / `ui_live`)
    may open a real external socket. Apple's API is external, so this proves the
    mocked suite never touches the real account — a stray un-mocked amp-api call
    raises instead of silently hammering the library. Localhost is allowed (the
    auth server tests bind a real loopback socket)."""
    if request.node.get_closest_marker("ui") or request.node.get_closest_marker("ui_live"):
        yield
        return

    def _guard(self, address, *args, **kwargs):
        host = address[0] if isinstance(address, tuple) else address
        if host not in _LOCAL_HOSTS:
            raise RuntimeError(
                f"Blocked a real network connection to {host!r} in a non-live test "
                "— mock the boundary (responses / monkeypatch). Real API calls only "
                "belong in the TEST_API / TEST_UI live gates."
            )
        return _real_socket_connect(self, address, *args, **kwargs)

    with patch.object(socket.socket, "connect", _guard):
        yield


@pytest.fixture(autouse=True)
def _unrestricted_level(monkeypatch):
    """Tests run unrestricted unless they set a permission level themselves, so
    a level exported in the developer's shell can't leak into the suite."""
    monkeypatch.delenv("APPLEMUSIC_LEVEL", raising=False)
    monkeypatch.delenv("APPLEMUSIC_ALLOW_UI", raising=False)


def _refuse_osascript(monkeypatch):
    """Refuse at process launch, which every caller reaches however it imported
    ``run_applescript``. ``pytest.fail`` isn't an ``Exception``, so code that
    swallows errors can't hide the refusal."""

    def _guard(self, args, *rest, **kwargs):
        program = args if isinstance(args, str) else args[0]
        if "osascript" in str(program):
            pytest.fail(
                "Blocked real AppleScript outside a live test — mock run_applescript "
                "(or the helper that calls it) instead of driving Music.app or Safari. "
                "Live AppleScript belongs in the ui / ui_live gates."
            )
        _real_popen_init(self, args, *rest, **kwargs)

    monkeypatch.setattr(subprocess.Popen, "__init__", _guard)


@pytest.fixture(scope="session", autouse=True)
def _block_applescript_without_live_gate():
    """Covers class, module, and session hooks, which run outside the per-test guard."""
    with pytest.MonkeyPatch.context() as monkeypatch:
        if not live_gate_set():
            _refuse_osascript(monkeypatch)
        yield


@pytest.fixture(autouse=True)
def _block_live_applescript(request, monkeypatch):
    """With a live gate set, only ``ui`` / ``ui_live`` tests may run AppleScript."""
    if request.node.get_closest_marker("ui") or request.node.get_closest_marker("ui_live"):
        return
    _refuse_osascript(monkeypatch)


@pytest.fixture(autouse=True)
def _playlist_names_follow_get_playlists(monkeypatch):
    """Name resolution reads ``asc.get_playlist_names``; by default derive it from
    ``asc.get_playlists`` at call time, as its real fallback does, so tests that
    stub ``get_playlists`` keep driving resolution. test_applescript_cov captures the
    real function at import to test it."""

    def _names():
        ok, playlists = asc.get_playlists()
        return (True, [p.get("name", "") for p in playlists]) if ok else (False, playlists)

    monkeypatch.setattr(asc, "get_playlist_names", _names)


@pytest.fixture(autouse=True)
def _isolate_browser_profile(request, tmp_path, monkeypatch):
    """Never let a non-live test touch the real Chrome profile. `clear_session`
    (hit by logout/reset on both the CLI and the `config` tool) rmtree's
    PROFILE_DIR — point it at a throwaway dir so a test can't wipe the user's
    signed-in browser session. The live gates need the real profile, so they're
    exempt."""
    if request.node.get_closest_marker("ui") or request.node.get_closest_marker("ui_live"):
        yield
        return
    try:
        from applemusic_mcp import browser

        monkeypatch.setattr(browser, "PROFILE_DIR", tmp_path / "chrome-profile")
    except Exception:
        pass
    yield


# Tests use file-based token storage (not the OS keychain) for determinism and so
# the fixtures that write token JSON files keep working. The keychain path is
# exercised explicitly in test_auth.py.
os.environ.setdefault("APPLEMUSIC_NO_KEYRING", "1")

# Redirect ALL persistent state (config / Chrome profile / cache / exports) to a
# throwaway home for the whole session, BEFORE importing any applemusic_mcp module
# (the path roots are read at import). This is the filesystem analogue of the
# network/AppleScript guards: a test can never touch the user's real ~/.config,
# ~/.applemusic-mcp, or ~/.cache, no matter what it forgets to mock.
import tempfile as _tempfile

os.environ.setdefault("APPLEMUSIC_MCP_HOME", _tempfile.mkdtemp(prefix="amc-test-home-"))

from applemusic_mcp import applescript as asc
from applemusic_mcp import audit_log


# Never hit Apple's network to harvest a web token during tests. amp-api's
# resolve_web_token() harvests when nothing is cached; stub the harvest (the
# network boundary) so the real resolver logic still runs but offline. Tests that
# need the real harvest (test_harvest) restore it; tests that control harvesting
# monkeypatch it per-test, which overrides this.
@pytest.fixture(autouse=True)
def _stub_web_token_harvest():
    from applemusic_mcp import auth

    with patch.object(auth, "harvest_developer_token", return_value="TEST_WEB_TOKEN"):
        yield


# The verify and rollback waits exist for Music.app's real sync lag. Against mocks
# they only cost wall time (about 30s of the suite), so zero them for every test.
@pytest.fixture(autouse=True)
def _no_music_app_settle_waits(monkeypatch):
    from applemusic_mcp import server

    monkeypatch.setattr(server, "_VERIFY_DELAY_S", 0)
    monkeypatch.setattr(server, "_ROLLBACK_SETTLE_S", 0)


# Mock audit log for all tests to avoid polluting real audit log
@pytest.fixture(autouse=True)
def mock_audit_log_for_all_tests(tmp_path):
    """Ensure all tests use a temp audit log, not the real one."""
    audit_dir = tmp_path / ".cache" / "applemusic-mcp"
    audit_dir.mkdir(parents=True)
    log_path = audit_dir / "audit_log.jsonl"
    with patch.object(audit_log, "get_audit_log_path", return_value=log_path):
        yield log_path


# Test debris markers. A playlist/folder is debris if its name starts with
# one of these prefixes, or exactly matches one of the legacy single names.
_TEST_NAME_PREFIXES = ("_TEST_", "_VERIFY", "_UI_TEST_", "_SNAPSHOT_TEST_")
_TEST_NAME_EXACT = ("__TEST_PLAYLIST__", "🧪 Integration Test Playlist")


def _sweep_test_debris():
    """Delete all test playlists AND folders from the live Music library.

    Idempotent and duplicate-safe: Music.app cheerfully allows duplicate
    names, so the sweep matches by prefix and deletes every hit.

    Covers BOTH collections. `folder playlist` is a *separate* collection
    that `every user playlist` does NOT include — the earlier teardown
    looped only user playlists, so every test folder (`_TEST_RENAME_FOLDER_`
    et al.) leaked forever. Folders are swept first so deleting a folder
    also takes any test playlists nested inside it.

    Skipped without a live gate, when a match may be the user's own playlist.
    """
    if not live_gate_set():
        return
    if not asc.is_available():
        return

    # Single-name targets to delete unconditionally if present.
    for name in _TEST_NAME_EXACT:
        try:
            asc.delete_playlist(name)
        except Exception:
            pass

    # Prefix-match sweep over folders then user playlists, in one shell-out.
    conds = " or ".join(f'(pn starts with "{p}")' for p in _TEST_NAME_PREFIXES)
    asc.run_applescript(
        f"""
tell application "Music"
    repeat with p in (every folder playlist)
        try
            set pn to name of p
            if {conds} then
                try
                    delete p
                end try
            end if
        end try
    end repeat
    repeat with p in (every user playlist)
        try
            set pn to name of p
            if {conds} then
                try
                    delete p
                end try
            end if
        end try
    end repeat
end tell"""
    )


# Clean up test playlists/folders before AND after the test session.
@pytest.fixture(scope="session", autouse=True)
def cleanup_test_playlists():
    """Safety net that keeps the user's Music library free of test debris.

    Sweeps known test markers across all test classes:
    - Single names (legacy): __TEST_PLAYLIST__, 🧪 Integration Test Playlist
    - Prefixed: _TEST_*, _VERIFY*, _UI_TEST_, _SNAPSHOT_TEST_

    Runs the sweep TWICE:
    - Pre-clean (before yield) heals debris left by a previously interrupted
      run (Ctrl-C, timeout, crash) so this run starts from a clean library.
    - Teardown (after yield) removes this run's debris.

    Each test should still clean up its own debris inline, but an assertion
    failure aborts a test before its inline cleanup runs — so without this
    net the library slowly fills with `_TEST_*` junk.
    """
    _sweep_test_debris()  # pre-clean
    yield
    _sweep_test_debris()  # teardown


@pytest.fixture
def temp_config_dir(tmp_path):
    """Create a temporary config directory."""
    config_dir = tmp_path / ".config" / "applemusic-mcp"
    config_dir.mkdir(parents=True)
    return config_dir


@pytest.fixture
def mock_config_dir(temp_config_dir, monkeypatch):
    """Patch get_config_dir to use temp directory."""
    from applemusic_mcp import auth

    monkeypatch.setattr(auth, "DEFAULT_CONFIG_DIR", temp_config_dir)
    return temp_config_dir


@pytest.fixture
def sample_config():
    """Sample configuration data."""
    return {
        "team_id": "TEST_TEAM_ID",
        "key_id": "TEST_KEY_ID",
        "private_key_path": "~/.config/applemusic-mcp/AuthKey_TEST.p8",
    }


@pytest.fixture
def sample_private_key():
    """Sample EC private key for testing (not a real key)."""
    # This is a test-only key, generated for testing purposes
    return """-----BEGIN PRIVATE KEY-----
MIGHAgEAMBMGByqGSM49AgEGCCqGSM49AwEHBG0wawIBAQQgtest1234567890
abcdefghijklmnopqrstuvwxyzABCDEFGHhRANCAARtest1234567890abcdefgh
ijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890abcdefghi
-----END PRIVATE KEY-----"""


@pytest.fixture
def configured_config_dir(mock_config_dir, sample_config, sample_private_key):
    """Config directory with config.json and private key."""
    # Write config
    config_file = mock_config_dir / "config.json"
    with open(config_file, "w") as f:
        json.dump(sample_config, f)

    # Write fake private key
    key_file = mock_config_dir / "AuthKey_TEST.p8"
    with open(key_file, "w") as f:
        f.write(sample_private_key)

    # Update config to use actual path
    sample_config["private_key_path"] = str(key_file)
    with open(config_file, "w") as f:
        json.dump(sample_config, f)

    return mock_config_dir


@pytest.fixture
def mock_developer_token():
    """A mock developer token."""
    return "eyJhbGciOiJFUzI1NiIsInR5cCI6IkpXVCIsImtpZCI6IlRFU1RfS0VZX0lEIn0.eyJpc3MiOiJURVNUX1RFQU1fSUQiLCJpYXQiOjE3MDAwMDAwMDAsImV4cCI6MTcxNTAwMDAwMH0.test_signature"


@pytest.fixture
def mock_user_token():
    """A mock music user token."""
    return "Atest1234567890abcdefghijklmnopqrstuvwxyz"


@pytest.fixture
def mock_api_headers(mock_developer_token, mock_user_token):
    """Mock API headers."""
    return {
        "Authorization": f"Bearer {mock_developer_token}",
        "Music-User-Token": mock_user_token,
        "Content-Type": "application/json",
    }
