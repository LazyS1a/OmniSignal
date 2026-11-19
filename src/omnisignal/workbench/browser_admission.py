"""One normal browser request at a time across same-account collector processes.

The persistent file is only an OS lock, never a lease or a model lock. Do not
unlink it on release: another process may already have opened the same inode.
"""
from contextlib import contextmanager
import errno
import math
import os
from pathlib import Path
import stat
import time


LOCK_ENV = "OMNISIGNAL_WORKBENCH_BROWSER_LOCK"


class BrowserAdmissionError(ValueError):
    """Static machine-readable error; does not include filesystem or URLs."""


def lock_path():
    configured = os.getenv(LOCK_ENV)
    path = Path(configured).expanduser() if configured else Path.home() / ".omnisignal" / "runtime" / "browser.lock"
    if not path.is_absolute():
        raise BrowserAdmissionError("unsafe_browser_lock")
    return path


def _safe_components(path):
    # Do not resolve first: that would hide a symlink/junction in an ancestor.
    for item in (path, *path.parents):
        if item.is_symlink() or (hasattr(item, "is_junction") and item.is_junction()):
            raise BrowserAdmissionError("unsafe_browser_lock")


def _open(path):
    _safe_components(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    _safe_components(path)
    parent = path.parent.stat()
    if os.name != "nt" and (parent.st_uid != os.getuid() or stat.S_IMODE(parent.st_mode) & 0o077):
        raise BrowserAdmissionError("unsafe_browser_lock")
    if path.exists():
        value = path.lstat()
        if not stat.S_ISREG(value.st_mode) or value.st_nlink != 1:
            raise BrowserAdmissionError("unsafe_browser_lock")
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags, 0o600)
    try:
        os.set_inheritable(fd, False)
        opened = os.fstat(fd)
        _safe_components(path)
        current = path.lstat()
        if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
                or (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino)
                or (os.name != "nt" and (opened.st_uid != os.getuid() or stat.S_IMODE(opened.st_mode) & 0o077))):
            raise BrowserAdmissionError("unsafe_browser_lock")
        return fd
    except BaseException:
        os.close(fd)
        raise


def _try_lock(fd):
    try:
        if os.name == "nt":
            import msvcrt
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError as exc:
        if exc.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
            return False
        raise BrowserAdmissionError("browser_lock_failed") from None


def _unlock(fd):
    if os.name == "nt":
        import msvcrt
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def browser_slot(*, wait_seconds=60, heartbeat=None, stop=None):
    """Bounded cross-process admission, separate from the browser's own timeout.

    heartbeat() is called at most every five seconds while waiting; stop()
    returning true aborts. Callbacks
    must be quick/nonblocking and must not launch a browser. Callback exceptions
    propagate, with the file descriptor closed. All callers must use the same
    account and LOCK_ENV setting. POSIX checks private ownership/mode; Windows
    uses the account profile's inherited ACL, not a newly invented ACL policy.
    """
    if type(wait_seconds) not in (int, float) or not math.isfinite(wait_seconds) or not 0 <= wait_seconds <= 60:
        raise BrowserAdmissionError("invalid_browser_wait")
    if (heartbeat is not None and not callable(heartbeat)) or (stop is not None and not callable(stop)):
        raise BrowserAdmissionError("invalid_browser_callback")
    try:
        fd = _open(lock_path())
    except OSError:
        raise BrowserAdmissionError("browser_lock_failed") from None
    acquired = False
    deadline = time.monotonic() + wait_seconds
    next_heartbeat = 0
    try:
        while True:
            if stop is not None and stop():
                raise BrowserAdmissionError("browser_admission_stopped")
            if _try_lock(fd):
                acquired = True
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"0")
                break
            if heartbeat is not None and time.monotonic() >= next_heartbeat:
                heartbeat()
                next_heartbeat = time.monotonic() + 5
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise BrowserAdmissionError("browser_busy")
            time.sleep(min(0.2, remaining))
        yield
    finally:
        try:
            if acquired:
                _unlock(fd)
        finally:
            os.close(fd)
