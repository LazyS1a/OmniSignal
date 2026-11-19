"""Best-effort GNU libc idle-page release before an opt-in private build.

No GC, allocation-limit changes or assumptions that released bytes guarantee
admission. malloc_trim is MT-Safe, but not latency-free; throttle per process.
"""
import ctypes
from pathlib import Path
import sys
import threading
import time

COOLDOWN_SECONDS = 30
_lock = threading.Lock()
_last_attempt = None
_clock = time.monotonic


def _observation():
    result = {'rss_bytes': None, 'pss_bytes': None, 'anonymous_bytes': None, 'cgroup_bytes': None}
    try:
        values = dict(line.split(':', 1) for line in Path('/proc/self/smaps_rollup').read_text().splitlines() if ':' in line)
        for source, target in [('Rss', 'rss_bytes'), ('Pss', 'pss_bytes'), ('Anonymous', 'anonymous_bytes')]:
            if source in values:
                result[target] = int(values[source].split()[0])*1024
    except (OSError, ValueError, IndexError):
        pass
    try:
        result['cgroup_bytes'] = int(Path('/sys/fs/cgroup/memory.current').read_text().strip())
    except (OSError, ValueError):
        pass
    return result


def _trim():
    if sys.platform != 'linux':
        return 'unsupported', None
    library = ctypes.CDLL(None)
    try:
        version = library.gnu_get_libc_version
        trim = library.malloc_trim
    except AttributeError:
        return 'unsupported', None
    version.argtypes = []
    version.restype = ctypes.c_char_p
    if not version():
        return 'unsupported', None
    trim.argtypes = [ctypes.c_size_t]
    trim.restype = ctypes.c_int
    code = int(trim(0))
    return ('released' if code == 1 else 'no_effect'), code


def release_idle_pages():
    """Safe telemetry only; caller MUST still perform ordinary resource checks."""
    global _last_attempt
    if not _lock.acquire(blocking=False):
        return {'status': 'busy', 'attempted': False}
    try:
        now = _clock()
        if _last_attempt is not None and now-_last_attempt < COOLDOWN_SECONDS:
            return {'status': 'cooldown', 'attempted': False,
                    'retry_after_seconds': max(1, int(COOLDOWN_SECONDS-(now-_last_attempt)))}
        _last_attempt = now
        before = _observation()
        try:
            status, code = _trim()
        except Exception:
            status, code = 'failed', None
        return {'status': status, 'attempted': status != 'unsupported', 'return_code': code,
                'elapsed_ms': max(0, int((_clock()-now)*1000)), 'before': before, 'after': _observation()}
    finally:
        _lock.release()
