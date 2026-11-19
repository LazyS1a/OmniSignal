"""Child-only idle-page recovery never replaces shared resource admission."""
import io
import json
import os
import sys

import pytest
from PIL import Image

from omnisignal.knowledge import resource_control as rc
from omnisignal.workbench import allocator_reclaim as reclaim
from omnisignal.workbench import publication_process as pp


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(rc.shutil, 'disk_usage', lambda _: type('Disk', (), {'free': 2048*rc.MIB})())
    monkeypatch.setattr(reclaim, '_last_attempt', None)


def memory(available):
    return 768*rc.MIB, 768*rc.MIB-available, available, 'fixture'


def test_reclaim_once_inside_shared_slot_then_resample(tmp_path, monkeypatch):
    samples = iter([memory(300*rc.MIB), memory(700*rc.MIB)])
    monkeypatch.setattr(rc, '_memory', lambda: next(samples))
    calls = []
    def callback():
        calls.append(True)
        with pytest.raises(rc.ResourceBlocked, match='decode_slot_busy'):
            with rc.image_slot(tmp_path, 'other'):
                pytest.fail('shared OS slot was released before reclaim')
    budget = rc.estimate_decode_bytes(5760, 6480)
    with rc.resource_scope(tmp_path, on_memory_pressure=callback):
        with rc.image_slot(tmp_path, 'release', required_bytes=budget):
            with rc.image_slot(tmp_path, 'release', required_bytes=budget):
                pass
            with pytest.raises(rc.ResourceBlocked, match='nested_reservation_exceeded'):
                with rc.image_slot(tmp_path, 'release', required_bytes=budget+1):
                    pass
    assert calls == [True]
    assert budget == 37_324_800*12+32*rc.MIB
    assert rc.RECOVERY_HEADROOM_BYTES == 128*rc.MIB
    with pytest.raises(rc.ResourceBlocked, match='image_dimensions_untrusted'):
        rc.estimate_decode_bytes(40_000_001, 1)


@pytest.mark.parametrize('after,reason', [
    (memory(300*rc.MIB), 'task_memory_budget'),
    ((None, None, None, 'unknown'), 'memory_observation_unknown'),
])
def test_reclaim_return_value_never_grants_admission(tmp_path, monkeypatch, after, reason):
    samples = iter([memory(300*rc.MIB), after])
    monkeypatch.setattr(rc, '_memory', lambda: next(samples))
    with rc.resource_scope(tmp_path, on_memory_pressure=lambda: {'status': 'released'}):
        with pytest.raises(rc.ResourceBlocked, match=reason) as blocked:
            with rc.image_slot(tmp_path, 'release', required_bytes=500*rc.MIB):
                pytest.fail('reclaimer bypassed fresh admission')
    assert blocked.value.observation == {
        'required_bytes': 500*rc.MIB, 'available_bytes': after[2],
        'recovery_headroom_bytes': 128*rc.MIB, 'memory_used_bytes': after[1],
        'memory_limit_bytes': after[0], 'disk_free_bytes': 2048*rc.MIB}


def test_unexpected_callback_error_propagates_and_releases_slot(tmp_path, monkeypatch):
    monkeypatch.setattr(rc, '_memory', lambda: memory(300*rc.MIB))
    def unexpected():
        raise RuntimeError('unexpected callback error')
    with rc.resource_scope(tmp_path, on_memory_pressure=unexpected):
        with pytest.raises(RuntimeError, match='unexpected callback'):
            with rc.image_slot(tmp_path, 'release', required_bytes=500*rc.MIB):
                pass
    monkeypatch.setattr(rc, '_memory', lambda: memory(700*rc.MIB))
    with rc.image_slot(tmp_path, 'analysis'):
        pass


def test_default_nested_and_other_root_do_not_reclaim(tmp_path, monkeypatch):
    monkeypatch.setattr(rc, '_memory', lambda: memory(300*rc.MIB))
    calls = []
    def blocked(root):
        with pytest.raises(rc.ResourceBlocked, match='task_memory_budget'):
            with rc.image_slot(root, 'analysis', required_bytes=500*rc.MIB):
                pass
    blocked(tmp_path)
    with rc.resource_scope(tmp_path, on_memory_pressure=lambda: calls.append(True)):
        with rc.resource_scope(tmp_path):
            blocked(tmp_path)
        blocked(tmp_path/'other')
        blocked(tmp_path)
    blocked(tmp_path)
    assert calls == [True]


@pytest.mark.parametrize('guard', ['unknown', 'disk', 'corrupt', 'cooldown'])
def test_other_guards_never_trigger_reclaim(tmp_path, monkeypatch, guard):
    monkeypatch.setattr(rc, '_memory', lambda: memory(300*rc.MIB))
    if guard == 'unknown':
        monkeypatch.setattr(rc, '_memory', lambda: (None, None, None, 'unknown'))
    elif guard == 'disk':
        monkeypatch.setattr(rc.shutil, 'disk_usage', lambda _: type('Disk', (), {'free': 1})())
    elif guard == 'corrupt':
        path = rc._state_path(tmp_path)
        path.parent.mkdir(parents=True)
        path.write_text('broken')
    else:
        rc._write_state(tmp_path, {'reason': 'memory_headroom_low', 'blocked_at': 1, 'healthy_since': None})
    def unexpected():
        pytest.fail('non-task-budget guard invoked reclaimer')
    with rc.resource_scope(tmp_path, on_memory_pressure=unexpected), pytest.raises(rc.ResourceBlocked):
        with rc.image_slot(tmp_path, 'release', required_bytes=500*rc.MIB):
            pass


def test_failed_trim_defers_and_native_attempt_retains_30_second_cooldown(tmp_path, monkeypatch):
    monkeypatch.setattr(rc, '_memory', lambda: memory(300*rc.MIB))
    monkeypatch.setattr(reclaim, '_observation', lambda: {})
    clock, trims, reports = [100.0], [], []
    monkeypatch.setattr(reclaim, '_clock', lambda: clock[0])
    def failed_trim():
        trims.append(True)
        raise OSError('synthetic unavailable allocator')
    monkeypatch.setattr(reclaim, '_trim', failed_trim)
    def callback():
        reports.append(reclaim.release_idle_pages())
    with rc.resource_scope(tmp_path, on_memory_pressure=callback):
        for now in (100, 129, 130):
            clock[0] = now
            with pytest.raises(rc.ResourceBlocked, match='task_memory_budget'):
                with rc.image_slot(tmp_path, 'release', required_bytes=500*rc.MIB):
                    pass
    assert [r['status'] for r in reports] == ['failed', 'cooldown', 'failed']
    assert len(trims) == 2
    assert reclaim.COOLDOWN_SECONDS == 30


@pytest.mark.parametrize('native,outcome', [(False, 'ready'), (True, 'ready'), (False, 'deferred')])
def test_child_continuous_real_pixel_decodes_reclaim_and_recheck(tmp_path, monkeypatch, native, outcome):
    if native and sys.platform != 'linux':
        pytest.skip('native GNU allocator reclamation requires Linux')
    if native:
        import ctypes
        if not hasattr(ctypes.CDLL(None), 'gnu_get_libc_version'):
            pytest.skip('native reclamation requires GNU libc')
    from omnisignal.knowledge import release, decode_success_cache as cache
    from omnisignal.workbench import publishing
    monkeypatch.setenv('OMNISIGNAL_ISOLATED_PUBLICATION_DECODE', 'false')
    monkeypatch.setenv('OMNISIGNAL_DECODE_SUCCESS_CACHE', 'false')
    attempt = tmp_path/'.publication-process-v1'/'fixture'/'nonce'
    shadow = tmp_path/'candidate'
    attempt.mkdir(parents=True)
    shadow.mkdir()
    request = {'root': str(tmp_path), 'shadow': str(shadow), 'selected': [], 'actor': 'fixture',
               'publication_id': 'fixture', 'recipient': None, 'nonce': 'nonce',
               'knowledge_dir': os.getenv('OMNISIGNAL_KNOWLEDGE_DIR'),
               'source_commit': os.getenv('OMNISIGNAL_SOURCE_COMMIT')}
    (attempt/'request.json').write_text(json.dumps(request))
    import time
    (attempt.parent/'status.json').write_text(json.dumps({'id':'fixture','state':'running',
        'attempt':'nonce','created_at':int(time.time()),'deadline':int(time.time())+900,'attempts':1}))
    data = []
    for color in ('red', 'green', 'blue'):
        output = io.BytesIO()
        with Image.new('RGBA', (2000, 2000), color) as image:
            image.save(output, format='PNG')
        data.append(output.getvalue())
    # First two native pixel decodes pass. The third admission is short by one
    # byte; only the post-reclaim observation allows it. No RSS claim is made.
    budget = rc.estimate_decode_bytes(2000, 2000)
    short = budget+rc.RECOVERY_HEADROOM_BYTES-1
    samples = iter([memory(700*rc.MIB), memory(700*rc.MIB),
                    memory(short), memory(700*rc.MIB if outcome == 'ready' else short)])
    monkeypatch.setattr(rc, '_memory', lambda: next(samples, memory(short)))
    if outcome == 'deferred':
        # Exhaust only the original short attempt; never rerun earlier decodes.
        clock = [100.0]
        monkeypatch.setattr(pp, 'CHILD_TIMEOUT', 2)
        monkeypatch.setattr(rc.time, 'monotonic', lambda: clock[0])
        monkeypatch.setattr(rc.time, 'sleep', lambda seconds: clock.__setitem__(0, clock[0]+seconds))
    if not native:
        monkeypatch.setattr(reclaim, '_trim', lambda: ('no_effect', 0))
    before = cache.cache_stats()['pixel_decode_successes']
    def publish(*args, **kwargs):
        for encoded in data:
            release._image(encoded)
        return {'version': 'fixture'}
    monkeypatch.setattr(publishing, 'publish_assets', publish)
    assert pp.child(attempt) == 0
    result = json.loads((attempt/'result.json').read_text())
    assert result['status'] == ('blocked' if outcome == 'deferred' else outcome)
    metrics = result['metrics']['allocator_reclaim']
    assert metrics['requests'] == 1
    assert metrics['last']['status'] in ('released', 'no_effect')
    assert result['metrics']['decode_cache']['pixel_decode_successes']-before == (3 if outcome == 'ready' else 2)
    observation = result['metrics']['resource_blocked_observation']
    if outcome == 'deferred':
        assert result['reason'] == 'publication_admission_deadline'
        assert result['metrics']['admission_wait']['deadline_exhausted'] is True
        assert result['metrics']['admission_wait']['last_reason'] == 'task_memory_budget'
        assert observation['required_bytes'] == budget
        assert observation['available_bytes'] == short
        assert observation['recovery_headroom_bytes'] == 128*rc.MIB
        assert set(observation) == {'required_bytes', 'available_bytes', 'recovery_headroom_bytes',
                                    'memory_used_bytes', 'memory_limit_bytes', 'disk_free_bytes'}
    else:
        assert observation is None
    assert rc.current_root() is None
