import io
from concurrent.futures import ThreadPoolExecutor

from PIL import Image, ImageFile
import pytest
from omnisignal.knowledge import decode_success_cache as cache, release, resource_control as rc
from test_knowledge_release import setup


def png(color='red', size=(48, 32)):
    out = io.BytesIO()
    with Image.new('RGB', size, color) as im:
        im.save(out, 'PNG')
    return out.getvalue()


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setenv(cache.ENV, 'true')
    monkeypatch.delenv('OMNISIGNAL_ISOLATED_PUBLICATION_DECODE', raising=False)
    cache.clear()
    yield
    cache.clear()


def counter(monkeypatch):
    calls = []
    original = release._image_decode
    def decode(data):
        calls.append(len(data))
        return original(data)
    monkeypatch.setattr(release, '_image_decode', decode)
    return calls


@pytest.mark.parametrize('value', [None, 'false', '0', 'invalid'])
def test_disabled_always_decodes_without_cache(monkeypatch, value):
    if value is None:
        monkeypatch.delenv(cache.ENV)
    else:
        monkeypatch.setenv(cache.ENV, value)
    calls = counter(monkeypatch)
    data = png()
    release._image(data)
    release._image(data)
    assert len(calls) == 2
    assert cache.statistics()['entries'] == 0


def test_switching_off_ignores_warm_cache(monkeypatch):
    calls = counter(monkeypatch)
    data = png()
    release._image(data)
    monkeypatch.setenv(cache.ENV, 'false')
    release._image(data)
    release._image(data)
    assert len(calls) == 3


def test_actual_bytes_hashed_every_lookup_and_one_decode(monkeypatch):
    calls = counter(monkeypatch)
    hashes = []
    digest = release.digest
    def hashed(data):
        hashes.append(len(data))
        return digest(data)
    monkeypatch.setattr(release, 'digest', hashed)
    data = png()
    for _ in range(4):
        release._image(data)
    assert len(calls) == 1 and len(hashes) == 4
    assert cache.statistics()['hits'] == 3
    assert cache.cache_stats()['pixel_decode_attempts'] == cache.cache_stats()['pixel_decode_successes'] == 1
    release._image(png('blue'))
    assert len(calls) == 2


@pytest.mark.parametrize('policy', ['version', 'pixels', 'bytes', 'pillow_pixels', 'truncated'])
def test_policy_change_forces_validation(monkeypatch, policy):
    calls = counter(monkeypatch)
    data = png()
    release._image(data)
    if policy == 'version':
        monkeypatch.setattr(cache, 'POLICY_VERSION', 'changed')
    elif policy == 'pixels':
        monkeypatch.setattr(release, 'MAX_IMAGE_PIXELS', 2000)
    elif policy == 'bytes':
        monkeypatch.setattr(release, 'MAX_IMAGE_BYTES', len(data))
    elif policy == 'pillow_pixels':
        monkeypatch.setattr(Image, 'MAX_IMAGE_PIXELS', 10000)
    else:
        monkeypatch.setattr(ImageFile, 'LOAD_TRUNCATED_IMAGES', True)
    release._image(data)
    assert len(calls) == 2


def test_restrictive_policy_and_mutation_cannot_reuse_success(monkeypatch):
    data = png()
    release._image(data)
    with pytest.raises(release.KnowledgeError):
        release._image(data[:60])
    monkeypatch.setattr(release, 'MAX_IMAGE_PIXELS', 10)
    with pytest.raises(release.KnowledgeError):
        release._image(data)
    monkeypatch.setattr(release, 'MAX_IMAGE_BYTES', 10)
    with pytest.raises(release.KnowledgeError):
        release._image(data)


def test_failure_is_not_cached(monkeypatch):
    calls = counter(monkeypatch)
    for _ in range(2):
        with pytest.raises(release.KnowledgeError):
            release._image(b'not an image')
    assert len(calls) == 2 and cache.statistics()['entries'] == 0
    assert cache.cache_stats()['pixel_decode_attempts'] == 2
    assert cache.cache_stats()['pixel_decode_successes'] == 0


def test_real_resource_denial_not_cached_then_recovery(monkeypatch, tmp_path):
    calls = counter(monkeypatch)
    data = png()
    # Large enough for small-image baseline, insufficient for the task estimate.
    monkeypatch.setattr(rc, 'estimate_decode_bytes', lambda *_: 512*rc.MIB)
    monkeypatch.setattr(rc, '_memory', lambda: (768*rc.MIB, 300*rc.MIB, 468*rc.MIB, 'test'))
    with rc.resource_scope(tmp_path):
        with pytest.raises(rc.ResourceBlocked, match='task_memory_budget'):
            release._image(data)
        assert not calls and cache.statistics()['entries'] == 0
        monkeypatch.setattr(rc, '_memory', lambda: (768*rc.MIB, 64*rc.MIB, 704*rc.MIB, 'test'))
        release._image(data)
        # A hit does not allocate pixels and therefore needs no decode admission.
        monkeypatch.setattr(rc, '_memory', lambda: (768*rc.MIB, 750*rc.MIB, 18*rc.MIB, 'test'))
        release._image(data)
    assert len(calls) == 1


def test_concurrent_bounded_lru_contains_no_payload(monkeypatch):
    monkeypatch.setattr(cache, 'MAX_ENTRIES', 2)
    inputs = [png(color) for color in ('red', 'blue', 'green')]
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(release._image, inputs*10))
    assert cache.statistics()['entries'] == 2
    assert all(v is True for v in cache._entries.values())
    assert all(isinstance(k[0], str) and len(k[0]) == 64 for k in cache._entries)
    calls = counter(monkeypatch)
    release._image(inputs[0])
    cache.clear()
    release._image(inputs[0])
    assert len(calls) == 2


def test_signed_package_cold_warm_and_tamper_still_rejected(setup, monkeypatch):
    calls = counter(monkeypatch)
    base, _ = setup
    release.publish_release(**base)
    directory = base['root']/'releases/release-1'
    trusted = {'test-key': base['private_key'].public_key()}
    release.verify_release(directory, trusted)
    assert len(calls) == 1  # build, internal verification, independent verification
    (directory/'images/test.png').write_bytes(png('blue'))
    with pytest.raises(release.KnowledgeError):
        release.verify_release(directory, trusted)
    assert len(calls) == 1  # actual manifest SHA check rejects before decode


def test_fork_reset_reinitializes_process_local_state():
    release._image(png())
    assert cache.statistics()['entries'] == 1
    previous_lock = cache._lock
    cache._after_fork()
    assert cache._lock is not previous_lock and cache.statistics()['entries'] == 0


def test_snapshot_outer_cache_respects_validation_policy_version(monkeypatch):
    from omnisignal.knowledge import snapshot_v3
    snapshot_v3._IMAGE_CACHE.clear()
    calls = counter(monkeypatch)
    data = png()
    snapshot_v3._image_descriptor(data, release.digest(data))
    monkeypatch.setattr(cache, 'POLICY_VERSION', 'changed-snapshot-policy')
    snapshot_v3._image_descriptor(data, release.digest(data))
    assert len(calls) == 2
    snapshot_v3._IMAGE_CACHE.clear()
