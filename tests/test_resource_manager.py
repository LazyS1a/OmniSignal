import json
from concurrent.futures import ThreadPoolExecutor
import threading

import pytest

from omnisignal.workbench.resource_manager import ResourceManager, deferred_wait, measure_resources, MIB
from omnisignal.workbench.pipeline_control import PipelineControl
from omnisignal.workbench.store import Store, Conflict


def setup(tmp_path):
    now = [100.]
    usage = [0]
    store = Store(tmp_path, clock=lambda: now[0])
    def sampler(at):
        return {'resource_domain_id': 'test', 'observed_at': at, 'valid_until': at + 90,
                'quality': 'measured', 'memory_current_bytes': 300*MIB, 'memory_limit_bytes': 768*MIB,
                'cpu_quota_cores': .5, 'cpu_usage_usec': usage[0], 'cpu_throttled_usec': usage[0]//10,
                'disk_free_bytes': 1024*MIB, 'cpu_utilization_of_quota': None}
    manager = ResourceManager(store, sampler=sampler)
    return manager, store, now, usage


def update(manager, **changes):
    return manager.update(changes, manager.configuration()['revision'], 'verified-admin', 'test change')


def window(manager, now, usage, utilization, duration=10):
    now[0] += duration
    usage[0] += int(utilization * duration * .5 * 1_000_000)
    return manager.sample()


def test_default_preview_read_only_disabled_and_no_fake_ack(tmp_path):
    manager, store, _, _ = setup(tmp_path)
    with store.db() as db:
        before = list(db.execute('SELECT * FROM meta'))
    result = manager.preview()
    assert result['admission'] == 'allow'
    assert result['would_admission'] == 'unknown'
    assert result['would_reason_code'] == 'resource_observation_unavailable'
    assert result['effective'] is None and result['observed_revision'] is None
    with store.db() as db:
        assert list(db.execute('SELECT * FROM meta')) == before
    update(manager, enabled=True)
    assert manager.admit('analysis', 'analysis')['admission'] == 'unknown'


def test_hysteresis_quota_normalization_persists_and_preview_does_not_advance(tmp_path):
    manager, store, now, usage = setup(tmp_path)
    update(manager, enabled=True)
    manager.sample()
    first = window(manager, now, usage, .9)
    assert first['observation']['cpu_utilization_of_quota'] == pytest.approx(.9)
    assert not first['cpu']['pressured']
    for _ in range(5):
        manager.preview()
    assert manager.preview()['proposed_limit'] == 2
    second = window(manager, now, usage, .9)
    assert second['cpu']['pressured']
    assert ResourceManager(store).preview()['proposed_limit'] == 1
    assert manager.preview('release', 'release')['admission'] == 'defer'
    assert window(manager, now, usage, .2)['cpu']['pressured']
    assert window(manager, now, usage, .2)['cpu']['pressured']
    assert not window(manager, now, usage, .2)['cpu']['pressured']
    assert manager.preview()['proposed_limit'] == 2


def test_stale_unknown_never_stops_inflight_or_disabled(tmp_path):
    manager, _, now, usage = setup(tmp_path)
    manager.sample()
    window(manager, now, usage, .2)
    update(manager, enabled=True)
    assert manager.preview()['admission'] == 'allow'
    now[0] += 91
    assert manager.preview()['admission'] == 'unknown'
    assert manager.preview(inflight=True)['admission'] == 'allow'
    update(manager, enabled=False)
    assert manager.preview()['admission'] == 'allow'


def test_maintenance_restore_manual_edits_cas_and_restart(tmp_path):
    manager, store, _, _ = setup(tmp_path)
    update(manager, enabled=True, mode='resource_saver')
    entered = update(manager, mode='maintenance')
    mid = entered['maintenance']['maintenance_id']
    PipelineControl(store).update({'analysis': True}, 0, 'admin', 'manual pause')
    assert ResourceManager(Store(tmp_path)).configuration()['maintenance']['maintenance_id'] == mid
    assert manager.preview('release', 'release')['reason_code'] == 'maintenance'
    assert manager.preview(inflight=True)['admission'] == 'allow'
    with pytest.raises(Conflict):
        manager.update({'mode': 'balanced'}, entered['revision'], 'admin', 'bad exit', maintenance_id='wrong')
    exited = manager.update({'mode': 'balanced'}, entered['revision'], 'admin', 'exit', maintenance_id=mid)
    assert exited['mode'] == 'resource_saver'
    assert exited['maintenance_exit']['manual_configuration_changed']
    assert manager.preview()['reason_code'] == 'manual_pause'
    assert PipelineControl(store).snapshot()['config']['stages']['analysis']['paused']
    with pytest.raises(Conflict):
        manager.update({'mode': 'balanced'}, exited['revision'], 'admin', 'duplicate exit', maintenance_id=mid)
    with pytest.raises(Conflict):
        manager.update({'enabled': False}, 0, 'admin', 'stale')
    with store.db() as db:
        assert db.execute("SELECT COUNT(*) FROM audit WHERE entity='resource_manager'").fetchone()[0] == 3


def test_desired_changes_during_maintenance_survive_and_hard_limits(tmp_path):
    manager, _, _, _ = setup(tmp_path)
    enter = update(manager, mode='maintenance')
    changed = update(manager, desired={'analysis_max_inflight': 1})
    exit_config = manager.update({'mode': 'throughput'}, changed['revision'], 'admin', 'exit',
                                 maintenance_id=enter['maintenance']['maintenance_id'])
    assert exit_config['desired']['analysis_max_inflight'] == 1
    for desired in ({'analysis_max_inflight': 3}, {'download_concurrency': 9}, {'analysis_max_inflight': True}):
        with pytest.raises(Conflict):
            update(manager, desired=desired)


def test_memory_estimates_fairness_and_fixed_deadline(tmp_path):
    manager, _, now, usage = setup(tmp_path)
    update(manager, enabled=True)
    manager.sample()
    window(manager, now, usage, .2)
    assert manager.preview(estimated_peak_bytes=400*MIB)['reason_code'] == 'memory_headroom'
    assert manager.preview(estimated_peak_bytes=10*MIB)['admission'] == 'allow'
    wait = deferred_wait(None, now=100, task_id='large', reason='memory', deadline_seconds=60)
    assert wait['attempt_count'] == 0
    assert wait == deferred_wait(wait, now=101, task_id='large', reason='memory')
    resumed = deferred_wait(json.loads(json.dumps(wait)), now=130, task_id='large', reason='memory')
    assert resumed['deadline_at'] == 160
    blocked = deferred_wait(resumed, now=160, task_id='large', reason='memory')
    assert blocked['state'] == 'blocked'
    assert deferred_wait(blocked, now=1000, task_id='large', reason='memory') == blocked


def test_cgroup_measurement_finite_quota_and_unknown(tmp_path):
    group = tmp_path / 'cgroup'
    group.mkdir()
    for name, content in {'cpu.max': '50000 100000', 'cpu.stat': 'usage_usec 5000\nthrottled_usec 40',
                          'memory.current': str(100*MIB), 'memory.max': str(768*MIB),
                          'memory.stat': 'anon 100\nfile 200\nkernel 30'}.items():
        (group / name).write_text(content)
    observation = measure_resources(100, tmp_path, group)
    assert observation['cpu_quota_cores'] == .5
    assert observation['memory_limit_bytes'] == 768*MIB
    assert observation['memory_file_bytes'] == 200
    assert observation['cpu_utilization_of_quota'] is None
    (group / 'memory.max').write_text('max')
    assert measure_resources(100, tmp_path, group)['quality'] == 'unavailable'


def test_manual_pause_still_blocks_disabled_policy(tmp_path):
    manager, store, _, _ = setup(tmp_path)
    PipelineControl(store).update({'analysis': True}, 0, 'admin', 'pause')
    assert manager.preview()['admission'] == 'blocked'
    assert manager.preview(inflight=True)['admission'] == 'allow'


def test_cas_update_waits_for_existing_claim_transaction(tmp_path):
    manager, store, _, _ = setup(tmp_path)
    started = threading.Event()
    with ThreadPoolExecutor() as pool:
        with store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            assert manager.admit('analysis', 'analysis', db=db)['admission'] == 'allow'
            def change():
                started.set()
                return update(manager, enabled=True, mode='maintenance')
            pending = pool.submit(change)
            assert started.wait(2)
            assert not pending.done()
        pending.result(5)
    with store.db() as db:
        db.execute('BEGIN IMMEDIATE')
        assert manager.admit('analysis', 'analysis', db=db)['reason_code'] == 'maintenance'


def test_modes_preserve_hard_caps_and_different_headroom(tmp_path):
    manager, _, now, usage = setup(tmp_path)
    manager.sample()
    window(manager, now, usage, .2)
    update(manager, enabled=True)
    assert manager.preview('collection', 'cloud')['proposed_limit'] == 4
    assert manager.preview(estimated_peak_bytes=330*MIB)['admission'] == 'defer'
    update(manager, mode='throughput')
    assert manager.preview(estimated_peak_bytes=330*MIB)['admission'] == 'allow'
    assert manager.preview()['proposed_limit'] == 2
    assert manager.preview('release', 'release')['proposed_limit'] == 1
    update(manager, mode='resource_saver')
    assert manager.preview()['proposed_limit'] == 1
    assert manager.preview('collection', 'cloud')['proposed_limit'] == 1


@pytest.mark.parametrize('raw', ['[', '[]', '{}', '{"mode":"balanced","enabled":false}',
                                '{"schema_version":2,"mode":"maintenance","enabled":true}'])
def test_malformed_config_fails_closed_but_reconciliation_skips_reads(tmp_path, raw, monkeypatch):
    from omnisignal.workbench.resource_manager import CONFIG_KEY
    manager, store, _, _ = setup(tmp_path)
    with store.db() as db:
        db.execute('INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)', (CONFIG_KEY, raw))
    assert manager.preview()['reason_code'] == 'resource_config_invalid'
    assert manager.admit('analysis', 'analysis')['admission'] == 'unknown'
    monkeypatch.setattr(store, 'db', lambda: pytest.fail('reconciliation must not read policy DB'))
    result = manager.admit('analysis', 'analysis', inflight=True)
    assert result['admission'] == 'allow' and result['requested_revision'] is None
    assert result['observation']['quality'] == 'unavailable'


@pytest.mark.parametrize('raw', ['[', '[]', '{"observation":{}}',
                                '{"observation":{"observed_at":"wrong"},"cpu":{}}'])
def test_malformed_runtime_preview_reports_unknown_and_disabled_admit_skips_it(tmp_path, raw, monkeypatch):
    from omnisignal.workbench import resource_manager as rm
    manager, store, _, _ = setup(tmp_path)
    with store.db() as db:
        db.execute('INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)', (rm.RUNTIME_KEY, raw))
    result = manager.preview()
    assert result['admission'] == 'allow'
    assert result['would_admission'] == 'unknown' and result['would_reason_code'] == 'resource_runtime_invalid'
    with monkeypatch.context() as patch:
        patch.setattr(rm, '_runtime', lambda db: pytest.fail('disabled admission must skip runtime'))
        assert manager.admit('analysis', 'analysis')['admission'] == 'allow'
    update(manager, enabled=True)
    assert manager.admit('analysis', 'analysis')['admission'] == 'unknown'
    assert manager.preview()['reason_code'] == 'resource_runtime_invalid'


def test_maintenance_blocks_when_disabled_and_cannot_disable_to_resume(tmp_path):
    manager, _, _, _ = setup(tmp_path)
    entered = update(manager, mode='maintenance')
    for enabled in (True, False):
        update(manager, enabled=enabled)
        assert manager.preview()['reason_code'] == 'maintenance'
        assert manager.admit('collection', 'cloud')['admission'] == 'blocked'
        assert manager.admit('analysis', 'analysis', inflight=True)['admission'] == 'allow'
    manager.update({'mode': 'balanced'}, manager.configuration()['revision'], 'admin', 'exit',
                   maintenance_id=entered['maintenance']['maintenance_id'])
    assert manager.admit('analysis', 'analysis')['admission'] == 'allow'


def test_stale_same_domain_preserves_pressure_until_three_low_windows(tmp_path):
    manager, _, now, usage = setup(tmp_path)
    update(manager, enabled=True)
    manager.sample()
    window(manager, now, usage, .9)
    window(manager, now, usage, .9)
    assert manager.preview()['proposed_limit'] == 1
    now[0] += 91
    assert manager.sample()['cpu']['pressured']
    assert manager.preview()['admission'] == 'unknown'
    window(manager, now, usage, .9)
    assert manager.preview()['proposed_limit'] == 1
    assert window(manager, now, usage, .2)['cpu']['pressured']
    assert window(manager, now, usage, .2)['cpu']['pressured']
    assert not window(manager, now, usage, .2)['cpu']['pressured']


def test_new_domain_starts_unknown_and_requires_new_pressure_windows(tmp_path):
    manager, _, now, usage = setup(tmp_path)
    update(manager, enabled=True)
    manager.sample()
    window(manager, now, usage, .9)
    window(manager, now, usage, .9)
    sampler = manager.sampler
    manager.sampler = lambda at: dict(sampler(at), resource_domain_id='new-domain')
    window(manager, now, usage, .9)
    assert manager.preview()['admission'] == 'unknown'
    assert not window(manager, now, usage, .9)['cpu']['pressured']
    assert window(manager, now, usage, .9)['cpu']['pressured']


def test_disk_floor_is_original_512_mib(tmp_path):
    manager, _, now, usage = setup(tmp_path)
    sampler = manager.sampler
    manager.sampler = lambda at: dict(sampler(at), disk_free_bytes=511*MIB)
    update(manager, enabled=True)
    manager.sample()
    window(manager, now, usage, .2)
    assert manager.preview()['reason_code'] == 'disk_recovery_reserve'


@pytest.mark.parametrize('quota', ['0', '-1'])
def test_native_invalid_cpu_quota_is_unknown(tmp_path, quota):
    group = tmp_path/'cgroup'; group.mkdir()
    (group/'cpu.max').write_text(quota + ' 100000')
    assert measure_resources(100, tmp_path, group)['cpu_quota_cores'] is None
