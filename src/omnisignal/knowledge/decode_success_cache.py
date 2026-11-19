"""Bounded, process-local evidence of successful pixel validation.

Keys contain only digests and policy metadata. Never store input bytes, pixels,
exceptions, filesystem trust, signatures or permissions. Concurrent cold misses
may validate twice: the lock never covers decoding or resource admission.
"""
from collections import OrderedDict
import os
from threading import Lock

MAX_ENTRIES = 2048
POLICY_VERSION = 'publication-pixel-validation-v1'
ENV = 'OMNISIGNAL_DECODE_SUCCESS_CACHE'
_entries = OrderedDict()
_lock = Lock()
_hits = 0
_misses = 0
_decode_attempts = 0
_decode_successes = 0


def enabled():
    return os.getenv(ENV, 'false').lower() in ('true', '1')


def contains(key):
    global _hits, _misses
    with _lock:
        if key in _entries:
            _entries.move_to_end(key)
            _hits += 1
            return True
        _misses += 1
        return False


def remember(key):
    with _lock:
        _entries[key] = True
        _entries.move_to_end(key)
        while len(_entries) > MAX_ENTRIES:
            _entries.popitem(last=False)


def clear():
    global _hits, _misses, _decode_attempts, _decode_successes
    with _lock:
        _entries.clear()
        _hits = _misses = 0
        _decode_attempts = _decode_successes = 0


def note_decode_started():
    global _decode_attempts
    with _lock:
        _decode_attempts += 1


def note_decode_succeeded():
    global _decode_successes
    with _lock:
        _decode_successes += 1


def statistics():
    with _lock:
        return {'entries': len(_entries), 'hits': _hits, 'misses': _misses,
                'max_entries': MAX_ENTRIES, 'policy_version': POLICY_VERSION,
                'pixel_decode_attempts': _decode_attempts, 'pixel_decode_successes': _decode_successes,
                'decode_counter_scope': 'current_process_native_decoder'}


# Stable diagnostic API: counts only, never data, hashes or filesystem paths.
cache_stats = statistics
cache_clear = clear


def _after_fork():
    global _lock, _entries, _hits, _misses, _decode_attempts, _decode_successes
    _lock = Lock()
    _entries = OrderedDict()
    _hits = _misses = 0
    _decode_attempts = _decode_successes = 0


if hasattr(os, 'register_at_fork'):
    os.register_at_fork(after_in_child=_after_fork)
