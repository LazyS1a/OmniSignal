"""OS process contention and abrupt-exit evidence; no browser/site is opened."""
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from omnisignal.workbench.browser_admission import browser_slot, BrowserAdmissionError, LOCK_ENV, lock_path


@pytest.fixture
def private_lock(tmp_path, monkeypatch):
    path = tmp_path / "private" / "browser.lock"
    monkeypatch.setenv(LOCK_ENV, str(path))
    return path


def holder(*, crash=False):
    code = """
import os,sys
from omnisignal.workbench.browser_admission import browser_slot
with browser_slot(wait_seconds=2):
    print('locked',flush=True)
    sys.stdin.readline()
    if sys.argv[1]=='crash': os._exit(72)
"""
    proc = subprocess.Popen([sys.executable, "-c", code, "crash" if crash else "normal"],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    assert proc.stdout.readline().strip() == "locked"
    return proc


def finish(proc):
    if proc.poll() is None:
        proc.communicate("release\n", timeout=5)


def test_process_contention_calls_heartbeat_and_times_out(private_lock):
    proc = holder()
    beats = []
    try:
        started = time.monotonic()
        with pytest.raises(BrowserAdmissionError, match="^browser_busy$"):
            with browser_slot(wait_seconds=0.3, heartbeat=lambda: beats.append(1)):
                pytest.fail("second process acquired occupied browser")
        assert beats and 0.25 <= time.monotonic() - started < 3
    finally:
        finish(proc)
    with browser_slot(wait_seconds=0):
        assert private_lock.is_file()


@pytest.mark.parametrize("crash", [False, True])
def test_process_exit_releases_without_deleting_lock(private_lock, crash):
    proc = holder(crash=crash)
    finish(proc)
    assert proc.returncode == (72 if crash else 0)
    inode = private_lock.stat().st_ino
    with browser_slot(wait_seconds=0):
        assert private_lock.stat().st_ino == inode


def test_forced_process_termination_releases(private_lock):
    proc = holder()
    proc.kill()
    proc.communicate(timeout=5)
    with browser_slot(wait_seconds=0):
        pass


def test_stop_and_callback_failure_do_not_unlock_other_process(private_lock):
    proc = holder()
    beats = []
    try:
        with pytest.raises(BrowserAdmissionError, match="browser_admission_stopped"):
            with browser_slot(wait_seconds=5, heartbeat=lambda: beats.append(1), stop=lambda: bool(beats)):
                pytest.fail("stop ignored")
        def broken():
            raise RuntimeError("synthetic heartbeat failure")
        with pytest.raises(RuntimeError, match="heartbeat failure"):
            with browser_slot(wait_seconds=5, heartbeat=broken):
                pytest.fail("callback failure ignored")
        with pytest.raises(BrowserAdmissionError, match="browser_busy"):
            with browser_slot(wait_seconds=0):
                pytest.fail("waiter released another owner's lock")
    finally:
        finish(proc)
    with browser_slot(wait_seconds=0):
        pass


def test_body_failure_releases_and_same_process_contention_is_exclusive(private_lock):
    with pytest.raises(RuntimeError):
        with browser_slot(wait_seconds=0):
            with pytest.raises(BrowserAdmissionError, match="browser_busy"):
                with browser_slot(wait_seconds=0):
                    pytest.fail("nested access escaped OS lock")
            raise RuntimeError("synthetic body failure")
    with browser_slot(wait_seconds=0):
        pass


@pytest.mark.parametrize("wait", [-1, 61, float("nan"), float("inf"), True, "3"])
def test_wait_bounds(private_lock, wait):
    with pytest.raises(BrowserAdmissionError, match="invalid_browser_wait"):
        with browser_slot(wait_seconds=wait):
            pytest.fail("invalid timeout accepted")


def test_shared_default_does_not_depend_on_cwd(tmp_path, monkeypatch):
    monkeypatch.delenv(LOCK_ENV, raising=False)
    original = lock_path()
    monkeypatch.chdir(tmp_path)
    assert lock_path() == original == Path.home() / ".omnisignal" / "runtime" / "browser.lock"


def test_lock_and_parent_symlinks_rejected(private_lock, tmp_path, monkeypatch):
    target = tmp_path / "target"
    target.mkdir(mode=0o700)
    file = target / "real.lock"
    file.write_bytes(b"sentinel")
    private_lock.parent.mkdir(mode=0o700)
    try:
        private_lock.symlink_to(file)
    except OSError:
        pytest.skip("host does not permit symlink creation")
    with pytest.raises(BrowserAdmissionError, match="unsafe_browser_lock"):
        with browser_slot():
            pytest.fail("symlink lock accepted")
    assert file.read_bytes() == b"sentinel"
    link = tmp_path / "linked-parent"
    link.symlink_to(target, target_is_directory=True)
    monkeypatch.setenv(LOCK_ENV, str(link / "new.lock"))
    with pytest.raises(BrowserAdmissionError, match="unsafe_browser_lock"):
        with browser_slot():
            pytest.fail("symlink parent accepted")
    assert not (target / "new.lock").exists()


def test_directory_and_hardlink_rejected(private_lock, tmp_path):
    private_lock.mkdir(parents=True, mode=0o700)
    with pytest.raises(BrowserAdmissionError, match="unsafe_browser_lock"):
        with browser_slot():
            pytest.fail("directory accepted")
    private_lock.rmdir()
    other = tmp_path / "other.lock"
    other.write_bytes(b"sentinel")
    os.link(other, private_lock)
    with pytest.raises(BrowserAdmissionError, match="unsafe_browser_lock"):
        with browser_slot():
            pytest.fail("hardlink accepted")


@pytest.mark.skipif(os.name == "nt", reason="POSIX ownership/mode boundary")
def test_world_readable_lock_is_rejected(private_lock):
    private_lock.parent.mkdir(mode=0o700)
    private_lock.write_bytes(b"0")
    private_lock.chmod(0o644)
    with pytest.raises(BrowserAdmissionError, match="unsafe_browser_lock"):
        with browser_slot():
            pytest.fail("non-private file accepted")
