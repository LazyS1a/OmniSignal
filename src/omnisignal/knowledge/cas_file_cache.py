"""Verified read-only CAS reads with opt-in, best-effort file-cache advice.

Only the O2 publication child and its explicit parent verification enter the scope. Advice never changes the
resource budget and does not prove that any pages were actually reclaimed.
"""
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import os
import re
import stat

_scope = ContextVar('omni_verified_cas_cache_scope', default=None)


@contextmanager
def cas_file_cache_scope(*, enabled=True):
    """Explicit publisher opt-in; returned counters describe advice, not bytes freed."""
    counters = dict(advice_attempted=0, advice_succeeded=0, advice_failed=0, advice_unsupported=0)
    token = _scope.set((os.getpid(), counters) if enabled else None)
    try:
        yield counters
    finally:
        _scope.reset(token)


def _advise_verified(fd):
    active = _scope.get()
    if active is None or active[0] != os.getpid():
        return
    counters = active[1]
    advise = getattr(os, 'posix_fadvise', None)
    dontneed = getattr(os, 'POSIX_FADV_DONTNEED', None)
    if not callable(advise) or dontneed is None:
        counters['advice_unsupported'] += 1
        return
    counters['advice_attempted'] += 1
    try:
        # Zero length means through EOF, including all full pages of this file.
        # No writes, fsync, global cache drop or memory-budget subtraction.
        advise(fd, 0, 0, dontneed)
    except (OSError, NotImplementedError):
        counters['advice_failed'] += 1
    else:
        counters['advice_succeeded'] += 1


def verify_cas_file(path, expected_sha256, *, max_bytes):
    """Verify without allocating a full encoded image; same advice boundary."""
    return _verified_cas(path, expected_sha256, max_bytes=max_bytes, retain=False)


def read_verified_cas(path, expected_sha256, *, max_bytes):
    return _verified_cas(path, expected_sha256, max_bytes=max_bytes, retain=True)


def _verified_cas(path, expected_sha256, *, max_bytes, retain):
    """Read a stable regular file fully, verify SHA, then advise on the same fd.

The expected SHA must come from the existing verified manifest/source binding.
This does not replace signature, descriptor, image or before-sign validation.
Invalid/truncated/changed/oversized files fail closed without cache advice.
"""
    from .release import KnowledgeError

    if not isinstance(expected_sha256, str) or re.fullmatch('[a-f0-9]{64}', expected_sha256) is None:
        raise KnowledgeError('invalid CAS expected hash')
    if type(max_bytes) is not int or max_bytes <= 0:
        raise KnowledgeError('invalid CAS read limit')
    flags = os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    fd = os.open(path, flags)
    try:
        with os.fdopen(fd, 'rb', closefd=False) as stream:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= max_bytes:
                raise KnowledgeError('missing/oversized CAS file')
            # Bound allocation by this file, not the (potentially much larger)
            # policy maximum. The extra byte detects growth beyond the stat.
            if retain:
                data = stream.read(before.st_size + 1)
                length = len(data)
                digest = hashlib.sha256(data).hexdigest()
            else:
                hasher = hashlib.sha256()
                length = 0
                while length <= before.st_size:
                    chunk = stream.read(min(1024 * 1024, before.st_size + 1 - length))
                    if not chunk:
                        break
                    length += len(chunk)
                    hasher.update(chunk)
                digest = hasher.hexdigest()
                data = None
            after = os.fstat(fd)
            identity = lambda value: (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns)
            if length != before.st_size or identity(before) != identity(after):
                raise KnowledgeError('CAS file changed during read')
            if digest != expected_sha256:
                raise KnowledgeError('CAS file hash mismatch')
            _advise_verified(fd)
            return data
    finally:
        os.close(fd)
