import hashlib
import os

import pytest

from omnisignal.knowledge import cas_file_cache as cache
from omnisignal.knowledge.release import KnowledgeError


@pytest.fixture
def sample(tmp_path, monkeypatch):
    payload = b'synthetic CAS only' * 16
    path = tmp_path / 'object'
    path.write_bytes(payload)
    calls = []

    def advise(fd, offset, length, advice):
        # Advice uses the still-open original fd after the complete read.
        assert os.lseek(fd, 0, os.SEEK_CUR) == len(payload)
        with pytest.raises(OSError):
            os.write(fd, b'x')
        calls.append((offset, length, advice))

    monkeypatch.setattr(cache.os, 'posix_fadvise', advise, raising=False)
    monkeypatch.setattr(cache.os, 'POSIX_FADV_DONTNEED', 4, raising=False)
    return path, payload, hashlib.sha256(payload).hexdigest(), calls


def read(sample, **kwargs):
    path, payload, sha, _ = sample
    return cache.read_verified_cas(path, kwargs.get('sha', sha), max_bytes=kwargs.get('limit', len(payload)))


def test_default_off_and_scope_restores(sample):
    assert read(sample) == sample[1]
    assert sample[3] == []
    with cache.cas_file_cache_scope() as counters:
        assert read(sample) == sample[1]
    assert counters['advice_succeeded'] == 1
    assert sample[3] == [(0, 0, 4)]
    read(sample)
    assert len(sample[3]) == 1


def test_streaming_verification_does_not_return_image_and_checks_hash(sample):
    path, payload, sha, calls = sample
    with cache.cas_file_cache_scope() as counters:
        assert cache.verify_cas_file(path, sha, max_bytes=len(payload)) is None
    assert counters['advice_succeeded'] == 1
    with cache.cas_file_cache_scope() as counters, pytest.raises(KnowledgeError):
        cache.verify_cas_file(path, '0' * 64, max_bytes=len(payload))
    assert counters['advice_attempted'] == 0


def test_streaming_reads_are_bounded(tmp_path, monkeypatch):
    payload = b'x' * (3 * 1024 * 1024 + 7)
    path = tmp_path / 'large'; path.write_bytes(payload)
    original = os.fdopen; sizes = []
    class Reader:
        def __init__(self, stream): self.stream = stream
        def __enter__(self): return self
        def __exit__(self, *args): return self.stream.__exit__(*args)
        def read(self, size):
            sizes.append(size)
            return self.stream.read(size)
    monkeypatch.setattr(cache.os, 'fdopen', lambda *a, **k: Reader(original(*a, **k)))
    cache.verify_cas_file(path, hashlib.sha256(payload).hexdigest(), max_bytes=len(payload))
    assert len(sizes) >= 4 and max(sizes) <= 1024 * 1024


@pytest.mark.parametrize('kind', ['hash', 'oversized', 'empty', 'invalid_hash', 'invalid_limit'])
def test_invalid_reads_never_advise(sample, kind):
    kwargs = {}
    if kind == 'hash': kwargs['sha'] = '0' * 64
    if kind == 'oversized': kwargs['limit'] = 1
    if kind == 'empty': sample[0].write_bytes(b'')
    if kind == 'invalid_hash': kwargs['sha'] = 'not-a-sha'
    if kind == 'invalid_limit': kwargs['limit'] = True
    with cache.cas_file_cache_scope() as counters, pytest.raises(KnowledgeError):
        read(sample, **kwargs)
    assert counters['advice_attempted'] == 0
    assert sample[3] == []


@pytest.mark.parametrize('unsupported', [True, False])
def test_optional_advice_cannot_break_verified_read(sample, monkeypatch, unsupported):
    def failed(*args):
        raise OSError('synthetic unsupported filesystem')
    monkeypatch.setattr(cache.os, 'posix_fadvise', None if unsupported else failed)
    with cache.cas_file_cache_scope() as counters:
        assert read(sample) == sample[1]
    assert counters['advice_unsupported' if unsupported else 'advice_failed'] == 1


def test_nested_disabled_and_process_boundary(sample, monkeypatch):
    with cache.cas_file_cache_scope() as counters:
        with cache.cas_file_cache_scope(enabled=False):
            read(sample)
        read(sample)
        original_pid = os.getpid()
        monkeypatch.setattr(cache.os, 'getpid', lambda: original_pid + 1)
        read(sample)
    assert counters['advice_attempted'] == 1


def test_concurrent_file_change_never_advise(sample, monkeypatch):
    original = os.fstat
    calls = 0
    def changed(fd):
        nonlocal calls
        calls += 1
        if calls == 2:
            sample[0].write_bytes(b'changed')
        return original(fd)
    monkeypatch.setattr(cache.os, 'fstat', changed)
    with cache.cas_file_cache_scope() as counters, pytest.raises(KnowledgeError, match='changed'):
        read(sample)
    assert counters['advice_attempted'] == 0


@pytest.mark.skipif(os.name != 'posix', reason='POSIX no-follow and nonblocking file types')
@pytest.mark.parametrize('kind', ['symlink', 'fifo', 'directory'])
def test_nonregular_or_symlink_rejected_without_advice(sample, kind):
    original, payload, sha, calls = sample
    path = original.parent / ('invalid-' + kind)
    if kind == 'symlink':
        path.symlink_to(original)
    elif kind == 'fifo':
        os.mkfifo(path)
    else:
        path.mkdir()
    with cache.cas_file_cache_scope() as counters:
        with pytest.raises((OSError, KnowledgeError)):
            cache.read_verified_cas(path, sha, max_bytes=len(payload))
    assert counters['advice_attempted'] == 0
    assert calls == []
    assert original.read_bytes() == payload


@pytest.mark.parametrize('valid', [False, True])
def test_descriptor_closed_after_success_or_hash_failure(sample, monkeypatch, valid):
    original_open = os.open
    descriptors = []
    def tracked_open(*args, **kwargs):
        fd = original_open(*args, **kwargs)
        descriptors.append(fd)
        return fd
    monkeypatch.setattr(cache.os, 'open', tracked_open)
    with cache.cas_file_cache_scope():
        if valid:
            assert read(sample) == sample[1]
        else:
            with pytest.raises(KnowledgeError, match='hash mismatch'):
                read(sample, sha='0' * 64)
    assert len(descriptors) == 1
    with pytest.raises(OSError):
        os.fstat(descriptors[0])


def test_growth_after_initial_stat_is_bounded_and_never_advised(sample, monkeypatch):
    original_fstat = os.fstat
    original_fdopen = os.fdopen
    count = 0
    requested = []
    def grow_after_stat(fd):
        nonlocal count
        observed = original_fstat(fd)
        count += 1
        if count == 1:
            with sample[0].open('ab') as stream:
                stream.write(b'g' * 4096)
        return observed
    class Reader:
        def __init__(self, stream): self.stream = stream
        def __enter__(self): return self
        def __exit__(self, *args): return self.stream.__exit__(*args)
        def read(self, size):
            requested.append(size)
            return self.stream.read(size)
    monkeypatch.setattr(cache.os, 'fstat', grow_after_stat)
    monkeypatch.setattr(cache.os, 'fdopen', lambda *args, **kwargs: Reader(original_fdopen(*args, **kwargs)))
    with cache.cas_file_cache_scope() as counters:
        with pytest.raises(KnowledgeError, match='changed'):
            read(sample)
    assert requested == [len(sample[1]) + 1]
    assert counters['advice_attempted'] == 0
    assert sample[3] == []
