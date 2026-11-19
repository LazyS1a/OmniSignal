"""Prepare a dedicated local profile; optionally open it for USER login.

This is not a collector and does not inspect cookies, page content, account
details, storage_state, or credentials. Run `login` yourself in a local terminal.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from omnisignal.knowledge.release import KnowledgeError, _lock
from omnisignal.workbench.browser_collection import BrowserCollectionError, prepare_profile

SOURCE_URLS = {
    "pinterest": "https://www.pinterest.com/",
    "huaban": "https://huaban.com/",
    "zcool": "https://www.zcool.com.cn/",
    "behance": "https://www.behance.net/",
    "pexels": "https://www.pexels.com/",
}


def _profile(directory):
    root = prepare_profile(directory)
    chromium = root / "chromium"
    # The marker only establishes ownership of root. A nested link must never
    # redirect the actual browser into an existing personal user-data directory.
    if chromium.is_symlink() or chromium.resolve() != chromium.absolute():
        raise BrowserCollectionError("profile_unmanaged")
    if chromium.exists() and not chromium.is_dir():
        raise BrowserCollectionError("profile_unmanaged")
    return root, chromium


def prepare(directory):
    root, _ = _profile(directory)
    with _lock(root):
        return {"state": "profile_prepared", "playwright_installed": importlib.util.find_spec("playwright") is not None,
                "browser_started": False, "login_verified": False, "collection_verified": False}


def _session_result(state, phase, browser_started=False):
    return {"state": state, "phase": phase, "browser_started": browser_started,
            "login_verified": False, "collection_verified": False}


def _launch_state(error):
    # Inspect only the in-memory startup error. Never inspect or alter profile
    # locks. Broad words such as "profile" or "locked" are not reliable evidence.
    try:
        message = str(error).lower()
    except Exception:
        return "browser_unavailable"
    if ("failed to create a processsingleton" in message
            or "profile appears to be in use by another" in message
            or ("singletonlock" in message and "file exists" in message)):
        return "profile_busy"
    return "browser_unavailable"


def login(directory, source="pinterest"):
    if source not in SOURCE_URLS:
        return _session_result("unsupported_source", "configuration"), 2
    if not sys.stdin.isatty():
        return _session_result("interactive_terminal_required", "terminal"), 2
    try:
        if importlib.util.find_spec("playwright") is None:
            return _session_result("browser_unavailable", "browser_dependency"), 2
        from playwright.sync_api import (sync_playwright, Error as PlaywrightError,
                                        TimeoutError as PlaywrightTimeoutError)
    except Exception:
        return _session_result("browser_unavailable", "browser_dependency"), 2

    phase, started = "profile_prepare", False
    try:
        root, chromium = _profile(directory)
        phase = "profile_lock"
        with _lock(root):
            phase = "browser_start"
            with sync_playwright() as runtime:
                # Normal visible browser. No imported cookies, fingerprint changes,
                # proxy rotation, stealth options, CDP attachment or login automation.
                context = runtime.chromium.launch_persistent_context(str(chromium), headless=False,
                    chromium_sandbox=True, accept_downloads=False)
                started = True
                try:
                    phase = "page_create"
                    page = context.new_page()
                    for previous in context.pages:
                        if previous is not page:
                            previous.close()
                    phase, navigation_state = "landing_navigation", None
                    try:
                        page.goto(SOURCE_URLS[source], wait_until="domcontentloaded", timeout=30000)
                    except PlaywrightTimeoutError:
                        navigation_state = "landing_timeout"
                    except PlaywrightError:
                        navigation_state = "landing_navigation_error"
                    # A closed page/driver must not be advertised as a usable
                    # retained window, including after a navigation error.
                    if page.is_closed():
                        return _session_result("browser_closed", phase, started), 2
                    if navigation_state:
                        print(json.dumps({"state": navigation_state, "phase": phase}))
                        print("浏览器保持打开；请在其地址栏自行输入目标网站地址并正常操作。不会自动重试或处理验证。")
                    print("请在新打开的专用浏览器中自行正常登录。不要把密码、验证码输入这个终端。")
                    print("本脚本不会读取或判断登录状态，也不会采集、分析、发布或启用计划。")
                    phase = "operator_wait"
                    input("操作结束后回到此终端，直接按 Enter 关闭浏览器并释放会话锁：")
                finally:
                    try:
                        context.close()
                    except Exception:
                        pass
                phase = "browser_close"
    except BrowserCollectionError as error:
        return _session_result(error.code, phase, started), 2
    except KnowledgeError as error:
        state = "profile_busy" if phase == "profile_lock" and str(error) == "publisher is locked" else "browser_unavailable"
        return _session_result(state, phase, started), 2
    except (EOFError, KeyboardInterrupt):
        raise
    except Exception as error:
        state = _launch_state(error) if phase == "browser_start" else "browser_unavailable"
        return _session_result(state, phase, started), 2
    return _session_result("manual_session_closed", "operator_session", started), 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Omni 来源专用会话准备；不采集、不读取账号资料。")
    parser.add_argument("action", choices=("prepare", "login"),
                        help="prepare 只建空专用目录；login 由用户在本机终端打开可见浏览器并自行登录")
    parser.add_argument("--profile-dir", required=True, type=Path,
                        help="全新空目录或 Omni 自己标记的专用目录的绝对路径；不要填现有个人浏览器目录")
    parser.add_argument("--source", choices=tuple(SOURCE_URLS), default="pinterest",
                        help="正常打开的来源网站；每个来源使用独立专用目录，默认 Pinterest")
    args = parser.parse_args(argv)
    try:
        if args.action == "prepare":
            result, code = prepare(args.profile_dir), 0
        else:
            result, code = login(args.profile_dir, args.source)
    except BrowserCollectionError as error:
        result, code = {"state": error.code, "phase": "profile_prepare"}, 2
    except (EOFError, KeyboardInterrupt):
        result, code = {"state": "operator_closed", "phase": "operator_wait"}, 130
    except Exception:
        # Unexpected setup failures are still sanitized. Browser startup failures
        # have their own fixed state and phase in login(), without raw diagnostics.
        result, code = {"state": "session_unavailable", "phase": "session_setup"}, 2
    print(json.dumps(result, ensure_ascii=False))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
