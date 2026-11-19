import hashlib
import os
import pytest
from omnisignal.knowledge import cas_file_cache as cache
from omnisignal.knowledge.release import KnowledgeError
from omnisignal.workbench import publication_process as pp


def test_manifest_bound_parent_read_advises_only_after_exact_full_verification(tmp_path, monkeypatch):
    payload = b'private synthetic bytes' * 1024
    path = tmp_path/'object'; path.write_bytes(payload)
    sha = hashlib.sha256(payload).hexdigest()
    calls = []
    def advice(fd, offset, length, mode):
        assert os.lseek(fd, 0, os.SEEK_CUR) == len(payload)
        with pytest.raises(OSError): os.write(fd, b'x')
        calls.append((offset, length, mode))
    monkeypatch.setattr(cache.os, 'posix_fadvise', advice, raising=False)
    monkeypatch.setattr(cache.os, 'POSIX_FADV_DONTNEED', 4, raising=False)
    pp._verify_bound_file(path, sha, len(payload))
    assert not calls
    with cache.cas_file_cache_scope() as counters:
        pp._verify_bound_file(path, sha, len(payload))
        # Arbitrary hash reads cannot cause advice even within this scope.
        assert pp._stream_sha(path) == sha
    assert calls == [(0, 0, 4)] and counters['advice_succeeded'] == 1
    pp._verify_bound_file(path, sha, len(payload))
    assert len(calls) == 1


@pytest.mark.parametrize('fault', ['hash','smaller','larger'])
def test_parent_bound_file_failure_does_not_advise(tmp_path, monkeypatch, fault):
    path = tmp_path/'object'; path.write_bytes(b'example')
    calls = []
    monkeypatch.setattr(cache.os, 'posix_fadvise', lambda *a: calls.append(a), raising=False)
    monkeypatch.setattr(cache.os, 'POSIX_FADV_DONTNEED', 4, raising=False)
    sha = '0'*64 if fault == 'hash' else hashlib.sha256(b'example').hexdigest()
    size = {'hash':7,'smaller':6,'larger':8}[fault]
    with cache.cas_file_cache_scope() as counters, pytest.raises(KnowledgeError):
        pp._verify_bound_file(path, sha, size)
    assert not calls and counters['advice_attempted'] == 0
