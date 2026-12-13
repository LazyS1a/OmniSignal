"""503 upload deferral must preserve bytes and reconcile before reusing them."""
import httpx
from test_collector_pipeline import setup, add, env
from omnisignal.workbench.collector_pipeline import CollectorPipeline
from omnisignal.workbench.collector_spool import Spool


def test_http503_preserves_spool_and_reconciles_before_upload_retry(env, tmp_path, monkeypatch):
    app, client, clock, leases, gateway, spool, calls, download = setup(env, tmp_path)
    pipeline = CollectorPipeline(spool, gateway, download)
    task_id = add(pipeline)
    original = client.request
    requests = []
    def blocked(method, url, **kwargs):
        requests.append((method, url))
        if method == 'POST' and url.endswith('/assets'):
            return httpx.Response(503, json={'detail': 'resource_blocked'}, headers={'Retry-After': '30'})
        return original(method, url, **kwargs)
    monkeypatch.setattr(client, 'request', blocked)
    pipeline.run_once()
    assert len(calls) == 1
    assert len([url for method, url in requests if url.endswith('/assets')]) == 1
    assert spool.rows()[0]['state'] == 'unknown'
    assert spool.cached(spool.rows()[0]) is not None
    assert gateway.outcome('behance', task_id)['status'] == 'reconciling'
    requests.clear()
    def restored(method, url, **kwargs):
        requests.append((method, url))
        return original(method, url, **kwargs)
    monkeypatch.setattr(client, 'request', restored)
    from omnisignal.knowledge import resource_control
    with monkeypatch.context() as pressured:
        pressured.setattr(resource_control, '_memory', lambda: (805306368, 786432000, 18874368, 'cgroup_v2'))
        for _ in range(2):
            CollectorPipeline(Spool(spool.root, min_free=0), gateway, download).run_once()
        assert not any(method == 'POST' and url.endswith(('/claim','/assets')) for method, url in requests)
        outcome = gateway.outcome('behance', task_id)
        assert (outcome['status'], outcome['generation']) == ('reconciling', 1)
        assert len(calls) == 1
    requests.clear()
    CollectorPipeline(Spool(spool.root, min_free=0), gateway, download).run_once()
    assert len(calls) == 1
    assert not spool.rows()
    assert gateway.outcome('behance', task_id)['status'] == 'committed'
    actions = [url.rsplit('/', 1)[-1] for method, url in requests if method == 'POST']
    assert actions.index('reconcile') < actions.index('claim') < actions.index('assets')
    with app.state.store.db() as db:
        assert db.execute('SELECT count(*) FROM collection_task_receipts').fetchone()[0] == 1


def test_shared_store_scope_deferral_keeps_bytes_then_recovers(env, tmp_path, monkeypatch):
    from contextlib import contextmanager
    from omnisignal.workbench import collector_pipeline as module
    from omnisignal.knowledge.resource_control import ResourceBlocked
    app, client, clock, leases, gateway, spool, calls, download = setup(env, tmp_path)
    gateway.store = app.state.store  # same contract as cloud PlanGateway
    seen = []
    busy = [True]
    @contextmanager
    def slot(root, stage, **kwargs):
        seen.append(root)
        if busy[0]:
            raise ResourceBlocked('decode_slot_busy')
        yield
    monkeypatch.setattr(module, 'image_slot', slot)
    pipeline = CollectorPipeline(spool, gateway, download)
    task_id = add(pipeline)
    pipeline.run_once()
    row = spool.rows()[0]
    assert row['state'] == 'pending' and row['error'] == 'resource_blocked'
    assert spool.cached(row) is not None
    assert gateway.outcome('behance', task_id)['status'] == 'validating'
    assert seen == [app.state.store.root]
    busy[0] = False
    clock[0] += 301
    leases['behance'] = client.post('/workbench/api/local-agent/behance/claim', json={}).json()
    assert leases['behance']['should_run']
    CollectorPipeline(Spool(spool.root, min_free=0), gateway, download).run_once()
    assert len(calls) == 1
    assert gateway.outcome('behance', task_id)['status'] == 'committed'
