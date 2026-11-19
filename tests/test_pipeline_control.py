from concurrent.futures import ThreadPoolExecutor
import threading

import pytest

from omnisignal.workbench.pipeline_control import PipelineControl, admission_allowed, EXPECTED_COMPONENTS
from omnisignal.workbench.store import Store, Conflict
from omnisignal.workbench.analysis import AnalysisService
from test_workbench_analysis import prepared, FakeProvider
from test_analysis_concurrency_review import Calls, IsolatedProvider, prepared as dual_prepared, queue


def pause(control, stage='analysis'):
    return control.update({stage: True}, control.snapshot()['config']['revision'], 'tester', 'Synthetic pause test')


def test_controls_persist_with_revision_conflict_and_audit(tmp_path):
    store = Store(tmp_path)
    control = PipelineControl(store)
    assert control.allows('analysis')
    result = pause(control)
    assert result['runtime']['analysis']['state'] == 'pausing'
    assert not PipelineControl(Store(tmp_path)).allows('analysis')
    with pytest.raises(Conflict):
        control.update({'analysis': False}, 0, 'tester', 'stale update')
    assert control.snapshot()['events'][0]['details']['after'] == {'analysis': True}
    with store.db() as db:
        assert db.execute('SELECT COUNT(*) FROM assets').fetchone()[0] == 0


def test_claim_gate_and_pause_use_same_write_order(tmp_path):
    store = Store(tmp_path)
    control = PipelineControl(store)
    started = threading.Event()
    with ThreadPoolExecutor() as pool:
        with store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            assert admission_allowed(store, 'analysis', db=db)
            def updating():
                started.set()
                return pause(control)
            pending = pool.submit(updating)
            assert started.wait(2)
            assert not pending.done()
        pending.result(5)
    with store.db() as db:
        db.execute('BEGIN IMMEDIATE')
        assert not admission_allowed(store, 'analysis', db=db)


def test_all_components_must_ack_and_stale_ack_never_proves_pause(tmp_path):
    now = [100.0]
    store = Store(tmp_path, clock=lambda: now[0])
    control = PipelineControl(store)
    pause(control, 'collection')
    for component in EXPECTED_COMPONENTS['collection'][:-1]:
        control.observe('collection', component, 0)
    assert control.snapshot()['runtime']['collection']['state'] == 'pausing'
    assert control.observe('collection', 'zcool', 0, observed_revision=0) is False
    control.observe('collection', 'zcool', 0, observed_revision=1)
    assert control.snapshot()['runtime']['collection']['state'] == 'paused'
    now[0] += 61
    assert control.snapshot()['runtime']['collection']['state'] == 'paused'
    assert control.snapshot()['observations_ttl_seconds'] == 90
    now[0] += 30
    assert control.snapshot()['runtime']['collection']['state'] == 'pausing'


def test_corrupt_config_closes_admission(tmp_path):
    store = Store(tmp_path)
    with store.db() as db:
        db.execute("INSERT INTO meta VALUES('pipeline_control_v1','{}')")
    assert admission_allowed(store, 'analysis') is False


def test_paused_single_worker_keeps_job_and_quota_untouched(prepared):
    store, asset = prepared
    service = AnalysisService(store, FakeProvider(), worker_count=1)
    job = service.enqueue(asset['id'], asset['revision'], 'test')
    control = PipelineControl(store)
    pause(control)
    assert service.run_pending() is None
    with store.db() as db:
        assert db.execute('SELECT status FROM analysis_jobs WHERE id=?', (job['id'],)).fetchone()[0] == 'queued'
        assert db.execute('SELECT COALESCE(SUM(used),0) FROM analysis_usage').fetchone()[0] == 0
    control.update({'analysis': False}, 1, 'test', 'resume')
    assert service.run_pending()['status'] == 'completed'


def test_dual_worker_pause_allows_paid_inflight_commit(dual_prepared):
    store, assets = dual_prepared
    calls = Calls(hold=True)
    service = AnalysisService(store, IsolatedProvider(calls), worker_count=2)
    jobs = queue(service, assets[:2])
    with ThreadPoolExecutor() as pool:
        task = pool.submit(service.run_pending)
        assert calls.one.wait(5)
        pause(PipelineControl(store))
        assert service.run_pending() is None
        calls.release.set()
        assert task.result(10)['status'] == 'completed'
    assert len(calls.calls) == 1
    with store.db() as db:
        states = [db.execute('SELECT status FROM analysis_jobs WHERE id=?', (job['id'],)).fetchone()[0] for job in jobs]
        assert sorted(states) == ['completed', 'queued']
        assert db.execute('SELECT SUM(used) FROM analysis_usage').fetchone()[0] == 1


def test_pause_after_preparation_is_rechecked_atomically(dual_prepared, monkeypatch):
    store, assets = dual_prepared
    calls = Calls()
    service = AnalysisService(store, IsolatedProvider(calls), worker_count=2)
    queue(service, assets[:1])
    original = service._prepare_image
    def prepare(job_id):
        result = original(job_id)
        pause(PipelineControl(store))
        return result
    monkeypatch.setattr(service, '_prepare_image', prepare)
    assert service.run_pending() is None
    assert calls.calls == []


@pytest.mark.parametrize('workers', [1, 2])
def test_ready_journal_is_recovered_while_paused(prepared, monkeypatch, workers):
    store, asset = prepared
    provider = FakeProvider() if workers == 1 else IsolatedProvider(Calls())
    service = AnalysisService(store, provider, worker_count=workers)
    job = service.enqueue(asset['id'], asset['revision'], 'test')
    original = service._persist_journal
    monkeypatch.setattr(service, '_persist_journal', lambda *_: None)
    assert service.run_pending() is None
    assert service.journal.read(job['id'])['phase'] == 'ready'
    pause(PipelineControl(store))
    monkeypatch.setattr(service, '_persist_journal', original)
    assert service.run_pending()['status'] == 'completed'
    assert service.journal.read(job['id']) is None
    assert (provider.calls if workers == 1 else len(provider.calls.calls)) == 1


@pytest.mark.parametrize('workers', [1, 2])
def test_waiting_remote_can_reconcile_behind_paused_queue(prepared, workers):
    import httpx
    from test_workbench_nova_analysis import provider, completed
    store, asset = prepared
    posts = []
    def uncertain(request):
        if request.url.path.endswith('/config'):
            return httpx.Response(200, json={'ready': True, 'model': 'test'})
        if request.method == 'POST':
            posts.append(request)
            return httpx.Response(202, json={'id': 'remote-job', 'status': 'running'})
        raise httpx.ReadTimeout('Synthetic unknown receipt')
    service = AnalysisService(store, provider(uncertain, sleep=lambda _: None), worker_count=workers)
    job = service.enqueue(asset['id'], asset['revision'], 'test')
    assert service.run_pending()['status'] == 'waiting_remote'
    pause(PipelineControl(store))
    with store.db() as db:
        db.execute('UPDATE analysis_jobs SET next_poll_at=0 WHERE id=?', (job['id'],))
    def reconcile(request):
        assert request.method == 'GET'
        return httpx.Response(200, json=completed('remote-job'))
    restored = AnalysisService(store, provider(reconcile), worker_count=workers)
    assert restored.run_pending()['status'] == 'completed'
    assert len(posts) == 1
    assert restored.configuration()['used'] == 1


@pytest.mark.parametrize('workers', [1, 2])
def test_resource_block_defers_without_charging_or_failing(prepared, monkeypatch, workers):
    from contextlib import contextmanager
    from omnisignal.knowledge import resource_control
    store, asset = prepared
    provider = FakeProvider() if workers == 1 else IsolatedProvider(Calls())
    service = AnalysisService(store, provider, worker_count=workers)
    job = service.enqueue(asset['id'], asset['revision'], 'test')
    @contextmanager
    def blocked(*args, **kwargs):
        raise resource_control.ResourceBlocked('memory_headroom_low')
        yield
    with monkeypatch.context() as patch:
        patch.setattr(resource_control, 'image_slot', blocked)
        assert service.run_pending() is None
    with store.db() as db:
        assert db.execute('SELECT status FROM analysis_jobs WHERE id=?', (job['id'],)).fetchone()[0] == 'queued'
        assert db.execute('SELECT COALESCE(SUM(used),0) FROM analysis_usage').fetchone()[0] == 0
    assert service.journal.read(job['id']) is None
    assert PipelineControl(store).snapshot()['runtime']['analysis']['state'] == 'blocked'
    assert service.run_pending() is None  # persisted resource cooldown
    with store.db() as db:
        db.execute('UPDATE analysis_jobs SET next_poll_at=0 WHERE id=?', (job['id'],))
    assert service.run_pending()['status'] == 'completed'


def test_decode_slot_released_before_model_request(prepared):
    from omnisignal.knowledge.resource_control import image_slot
    store, asset = prepared
    provider = FakeProvider()
    def call(*_):
        from copy import deepcopy
        from test_workbench_analysis import SUGGESTION
        with image_slot(store.root, 'release', required_bytes=1):
            with store.db() as db:
                db.execute('BEGIN IMMEDIATE')
        return deepcopy(SUGGESTION)
    provider.callback = call
    service = AnalysisService(store, provider, worker_count=1)
    service.enqueue(asset['id'], asset['revision'], 'test')
    assert service.run_pending()['status'] == 'completed'


def test_stale_idle_observation_cannot_ack_pause_after_new_claim(dual_prepared):
    store, assets = dual_prepared
    calls = Calls(hold=True)
    service = AnalysisService(store, IsolatedProvider(calls), worker_count=2)
    queue(service, assets[:1])
    control = PipelineControl(store)
    # The observer sampled zero before the worker claimed; its eventual ack
    # must derive current activity under the configuration write boundary.
    stale_active = 0
    with ThreadPoolExecutor() as pool:
        task = pool.submit(service.run_pending)
        try:
            assert calls.one.wait(5)
            pause(control)
            control.observe('analysis', 'analysis', stale_active)
            runtime = control.snapshot()['runtime']['analysis']
            assert runtime['state'] == 'pausing'
            assert runtime['active'] == 1
        finally:
            calls.release.set()
        assert task.result(10)['status'] == 'completed'
    control.observe('analysis', 'analysis', 1)
    assert control.snapshot()['runtime']['analysis']['state'] == 'paused'


@pytest.mark.parametrize('workers', [1, 2])
def test_resource_deferred_head_does_not_starve_later_images_and_survives_restart(dual_prepared, monkeypatch, workers):
    from omnisignal.knowledge.resource_control import ResourceBlocked
    import time
    store, assets = dual_prepared
    calls = Calls()
    service = AnalysisService(store, IsolatedProvider(calls), worker_count=workers)
    jobs = queue(service, assets[:2])
    original = service._image
    # stamp() is second-resolution; equal timestamps sort by random job UUID.
    # This fixture explicitly needs the blocked image to be the queue head.
    with store.db() as db:
        for index, job in enumerate(jobs):
            db.execute('UPDATE analysis_jobs SET created_at=? WHERE id=?',
                       (f'2026-01-01T00:00:0{index}+00:00', job['id']))
    def image(asset):
        if asset['id'] == assets[0]['id']:
            raise ResourceBlocked('memory_headroom_low')
        return original(asset)
    monkeypatch.setattr(service, '_image', image)
    assert service.run_pending() is None
    with store.db() as db:
        deferred = dict(db.execute('SELECT * FROM analysis_jobs WHERE id=?', (jobs[0]['id'],)).fetchone())
        assert deferred['status'] == 'queued' and deferred['next_poll_at'] > time.time()
        assert deferred['charged'] == 0 and deferred['started_at'] is None
    # A new service instance still skips the deferred head, even though its
    # image method is now healthy. Only the second provider is called.
    restored = AnalysisService(store, IsolatedProvider(calls), worker_count=workers)
    result = restored.run_pending()
    assert result['id'] == jobs[1]['id'] and result['status'] == 'completed'
    assert calls.calls == [assets[1]['id']]
    assert restored.run_pending() is None
    with store.db() as db:
        assert db.execute('SELECT status FROM analysis_jobs WHERE id=?', (jobs[0]['id'],)).fetchone()[0] == 'queued'
        assert db.execute('SELECT SUM(used) FROM analysis_usage').fetchone()[0] == 1
    assert restored.journal.read(jobs[0]['id']) is None
