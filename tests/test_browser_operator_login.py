"""Offline operator-session checks; no real website, credentials or browser."""
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
import sys

import pytest
import yaml


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import pinterest_browser_session as session
import browser_login_desktop as desktop
from omnisignal.knowledge.release import _lock, KnowledgeError


class PlaywrightNavigationError(Exception):
    pass


class LandingTimeout(PlaywrightNavigationError):
    pass


@pytest.fixture
def browser(monkeypatch):
    seen = {"closed": False, "page_closed": False, "goto": [], "input": 0, "launch": []}
    page = SimpleNamespace(goto=lambda url, **kw: seen["goto"].append((url, kw)),
                           is_closed=lambda: seen["page_closed"])
    context = SimpleNamespace(pages=[], new_page=lambda: page,
                              close=lambda: seen.update(closed=True))
    def launch(path, **options):
        seen["launch"].append((path, options))
        if seen.get("launch_error"):
            raise seen["launch_error"]
        return context
    class Controller:
        def __enter__(self):
            return SimpleNamespace(chromium=SimpleNamespace(launch_persistent_context=launch))
        def __exit__(self, *_):
            return False
    monkeypatch.setitem(sys.modules, "playwright.sync_api", SimpleNamespace(
        sync_playwright=Controller, Error=PlaywrightNavigationError, TimeoutError=LandingTimeout))
    original_spec = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object() if name == "playwright" else original_spec(name))
    monkeypatch.setattr(session.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    def finish(_):
        assert seen["closed"] is False
        seen["input"] += 1
    monkeypatch.setattr("builtins.input", finish)
    return seen, page


@pytest.mark.parametrize("source", tuple(session.SOURCE_URLS))
def test_each_source_uses_normal_landing_page_and_sandbox(tmp_path, browser, source):
    seen, _ = browser
    result, code = session.login(tmp_path / source, source)
    assert code == 0 and result["login_verified"] is False
    assert result["collection_verified"] is False
    assert seen["goto"] == [(session.SOURCE_URLS[source], {"wait_until": "domcontentloaded", "timeout": 30000})]
    assert seen["launch"][0][0] == str(tmp_path / source / "chromium")
    assert seen["launch"][0][1] == {"headless": False, "chromium_sandbox": True, "accept_downloads": False}
    assert seen["input"] == 1 and seen["closed"] is True


def test_landing_timeout_keeps_browser_open_for_user_without_retry(tmp_path, browser, monkeypatch, capsys):
    seen, page = browser
    def timeout(url, **options):
        seen["goto"].append((url, options))
        raise LandingTimeout("synthetic private navigation detail")
    monkeypatch.setattr(page, "goto", timeout)
    result, code = session.login(tmp_path / "pinterest")
    assert code == 0 and result["state"] == "manual_session_closed"
    assert len(seen["goto"]) == 1 and seen["input"] == 1 and seen["closed"]
    output = capsys.readouterr().out
    assert "浏览器保持打开" in output and "private navigation" not in output


def test_navigation_error_keeps_manual_window_and_lock_without_retry(tmp_path, browser, monkeypatch, capsys):
    seen, page = browser
    directory = tmp_path / "zcool"
    def navigation_error(url, **options):
        seen["goto"].append((url, options))
        raise PlaywrightNavigationError("net::ERR_CONNECTION_RESET private-account --user-data-dir=secret-profile")
    def finish(_):
        assert seen["closed"] is False and seen["page_closed"] is False
        with pytest.raises(KnowledgeError, match="locked"):
            with _lock(directory):
                pytest.fail("profile lock was released before the operator finished")
        seen["input"] += 1
    monkeypatch.setattr(page, "goto", navigation_error)
    monkeypatch.setattr("builtins.input", finish)
    result, code = session.login(directory, "zcool")
    assert code == 0 and result["state"] == "manual_session_closed"
    assert result["browser_started"] is True and result["login_verified"] is False
    assert seen["goto"] == [(session.SOURCE_URLS["zcool"], {"wait_until": "domcontentloaded", "timeout": 30000})]
    assert seen["input"] == 1 and seen["closed"]
    output = capsys.readouterr().out
    assert json.loads(output.splitlines()[0]) == {"state": "landing_navigation_error", "phase": "landing_navigation"}
    assert "浏览器保持打开" in output
    assert all(value not in output for value in ("ERR_CONNECTION_RESET", "private-account", "secret-profile", str(directory)))
    with _lock(directory):
        pass


@pytest.mark.parametrize("error_type", [LandingTimeout, PlaywrightNavigationError, None])
def test_closed_page_is_not_advertised_as_retained_window(tmp_path, browser, monkeypatch, capsys, error_type):
    seen, page = browser
    directory = tmp_path / "closed"
    def closed_navigation(url, **options):
        seen["goto"].append((url, options))
        seen["page_closed"] = True
        if error_type:
            raise error_type("synthetic private closed-page diagnostics")
    monkeypatch.setattr(page, "goto", closed_navigation)
    result, code = session.login(directory)
    assert code == 2 and result["state"] == "browser_closed"
    assert result["phase"] == "landing_navigation" and result["browser_started"]
    assert seen["input"] == 0 and seen["closed"]
    assert len(seen["goto"]) == 1
    output = capsys.readouterr().out
    assert "保持打开" not in output and "private closed-page" not in output
    with _lock(directory):
        pass


@pytest.mark.parametrize("message,state", [
    ("Failed to create a ProcessSingleton for your profile directory. secret-profile", "profile_busy"),
    ("SingletonLock: File exists (17); secret-profile", "profile_busy"),
    ("The profile appears to be in use by another Chromium process: secret-profile", "profile_busy"),
    ("profile locked for some unrelated reason; secret-profile", "browser_unavailable"),
    ("Target page, context or browser has been closed --private-command-line", "browser_unavailable"),
])
def test_startup_failure_has_fixed_state_and_releases_lock(tmp_path, browser, capsys, message, state):
    seen, _ = browser
    directory = tmp_path / "startup"
    seen["launch_error"] = PlaywrightNavigationError(message)
    result, code = session.login(directory)
    assert code == 2 and result == {"state": state, "phase": "browser_start", "browser_started": False,
                                   "login_verified": False, "collection_verified": False}
    assert len(seen["launch"]) == 1 and not seen["goto"] and seen["input"] == 0
    assert capsys.readouterr().out == ""
    assert "secret-profile" not in json.dumps(result) and "private-command-line" not in json.dumps(result)
    with _lock(directory):
        pass


def test_known_application_profile_lock_conflict_is_reported_without_launch(tmp_path, browser):
    seen, _ = browser
    directory, _ = session._profile(tmp_path / "busy")
    with _lock(directory):
        result, code = session.login(directory)
    assert code == 2 and result["state"] == "profile_busy" and result["phase"] == "profile_lock"
    assert not seen["launch"]


def test_main_prints_only_sanitized_startup_result(tmp_path, browser, capsys):
    seen, _ = browser
    directory = tmp_path / "private-location"
    seen["launch_error"] = PlaywrightNavigationError("raw-launch-error --user-data-dir=private-location account=private-name")
    assert session.main(["login", "--profile-dir", str(directory), "--source", "zcool"]) == 2
    output = capsys.readouterr().out
    result = json.loads(output)
    assert result["state"] == "browser_unavailable" and result["phase"] == "browser_start"
    assert all(value not in output for value in ("raw-launch-error", "private-location", "private-name", "user-data-dir"))


def test_page_state_check_failure_does_not_claim_a_retained_window(tmp_path, browser, monkeypatch, capsys):
    seen, page = browser
    def unavailable():
        raise PlaywrightNavigationError("private driver failure")
    monkeypatch.setattr(page, "is_closed", unavailable)
    result, code = session.login(tmp_path / "page-state")
    assert code == 2 and result["state"] == "browser_unavailable"
    assert result["phase"] == "landing_navigation" and seen["closed"] and not seen["input"]
    assert capsys.readouterr().out == ""


def test_user_session_keeps_exclusive_profile_lock_until_close(tmp_path, browser, monkeypatch):
    directory = tmp_path / "pinterest"
    def finish(_):
        with pytest.raises(KnowledgeError, match="locked"):
            with _lock(directory):
                pytest.fail("profile lock was not exclusive")
    monkeypatch.setattr("builtins.input", finish)
    assert session.login(directory)[1] == 0
    with _lock(directory):
        pass


def test_sources_keep_separate_profiles_and_reject_unknown_source(tmp_path, browser):
    seen, _ = browser
    assert session.login(tmp_path / "pinterest", "pinterest")[1] == 0
    seen["closed"] = False
    assert session.login(tmp_path / "huaban", "huaban")[1] == 0
    assert seen["launch"][0][0] != seen["launch"][1][0]
    assert session.login(tmp_path / "unknown", "../unknown")[0]["state"] == "unsupported_source"
    assert len(seen["launch"]) == 2 and not (tmp_path / "unknown").exists()


def test_login_requires_interactive_terminal_before_launch(tmp_path, browser, monkeypatch):
    seen, _ = browser
    monkeypatch.setattr(session.sys, "stdin", SimpleNamespace(isatty=lambda: False))
    assert session.login(tmp_path / "pinterest")[0]["state"] == "interactive_terminal_required"
    assert not seen["launch"]


@pytest.mark.parametrize("source", tuple(session.SOURCE_URLS))
def test_desktop_passes_source_and_preserves_bounded_non_root_vnc(tmp_path, monkeypatch, source):
    commands = []
    monkeypatch.setattr(desktop, "os", SimpleNamespace(name="posix", getuid=lambda: 1000,
        environ={"HOME": "/tmp/omnisignal-test"}, killpg=lambda *_: None))
    monkeypatch.setattr(desktop.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    # Simulate only the desktop dependencies; do not create /tmp or launch tools.
    original_exists = Path.exists
    monkeypatch.setattr(Path, "mkdir", lambda *_, **__: None)
    monkeypatch.setattr(Path, "exists", lambda p: True if str(p).replace("\\", "/") == "/tmp/.X11-unix/X99" else original_exists(p))
    def popen(command, **options):
        commands.append((command, options))
        return SimpleNamespace(pid=len(commands), poll=lambda: None, wait=lambda **_: 0)
    monkeypatch.setattr(desktop.subprocess, "Popen", popen)
    assert desktop.main(["--source", source, "--profile-dir", str(tmp_path / source)]) == 0
    login = commands[-1][0]
    assert login[-2:] == ["--source", source]
    assert commands[-1][1]["start_new_session"] is True
    vnc = next(command for command, _ in commands if command[0] == "x11vnc")
    assert "-localhost" in vnc and "-nopw" in vnc
    assert commands[-1][1]["env"]["DISPLAY"] == ":99"


def test_compose_exposes_only_loopback_and_only_selected_source_profile():
    path = SCRIPTS.parent / "deploy/compose.browser-login.yaml"
    service = yaml.safe_load(path.read_text(encoding="utf-8"))["services"]["browser-login"]
    assert service["ports"] == ["127.0.0.1:6080:6080"]
    assert service["read_only"] and service["stdin_open"] and service["tty"]
    assert len(service["volumes"]) == 1
    volume = service["volumes"][0]
    assert volume["source"].endswith("/${OMNISIGNAL_BROWSER_SOURCE:-pinterest}")
    assert volume["target"] == "/app/browser-sessions/${OMNISIGNAL_BROWSER_SOURCE:-pinterest}"
    assert volume["bind"]["create_host_path"] is False
    assert service["command"][-2:] == ["--max-seconds", "1200"]
