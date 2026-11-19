import json
import time
from concurrent.futures import ThreadPoolExecutor

from test_analysis_concurrency_review import prepared as dual_prepared, Calls, IsolatedProvider, queue
from test_workbench_api import app, client, BASE
from omnisignal.workbench.analysis import AnalysisService
from omnisignal.workbench.resource_manager import ResourceManager, RUNTIME_KEY
from omnisignal.workbench.resource_execution import snapshot
from omnisignal.knowledge.resource_control import ResourceBlocked


def healthy(store, mode='balanced'):
    manager = ResourceManager(store)
    manager.update({'enabled': True, 'mode': mode}, 0, 'admin', 'fixture')
    at = store.clock()
    value = {'observation': {'resource_domain_id': 'fixture', 'observed_at': at, 'valid_until': at+90,
             'quality': 'measured', 'memory_current_bytes': 100*1024**2, 'memory_limit_bytes': 768*1024**2,
             'disk_free_bytes': 1024**3, 'database_health': 'healthy', 'cpu_utilization_of_quota': .2},
             'cpu': {'pressured': False, 'high': 0, 'low': 0, 'changed_at': at}}
    with store.db() as db:
        db.execute('INSERT OR REPLACE INTO meta VALUES(?,?)', (RUNTIME_KEY, json.dumps(value)))
    return manager


def test_saver_atomic_claim_limit_and_inflight_completion(dual_prepared):
    store, assets = dual_prepared
    manager = healthy(store, 'resource_saver')
    calls = Calls(hold=True)
    service = AnalysisService(store, IsolatedProvider(calls), worker_count=2)
    queue(service, assets[:2])
    with ThreadPoolExecutor() as pool:
        first = pool.submit(service.run_pending)
        assert calls.one.wait(5)
        try:
            assert service.run_pending() is None
            assert len(calls.calls) == 1
            ack = next(v for v in snapshot(store)['decisions'] if v['stage']=='analysis')
            assert ack['effective'] == 1 and ack['observed_revision'] == 1
            manager.update({'mode': 'maintenance'}, 1, 'admin', 'drain')
        finally:
            calls.release.set()
        assert first.result(10)['status'] == 'completed'
    assert service.run_pending() is None
    with store.db() as db:
        assert db.execute('SELECT SUM(used) FROM analysis_usage').fetchone()[0] == 1


def test_resource_deferral_has_fixed_deadline_and_no_charge(dual_prepared, monkeypatch):
    store, assets = dual_prepared
    healthy(store)
    service = AnalysisService(store, IsolatedProvider(Calls()), worker_count=2)
    job = queue(service, assets[:1])[0]
    service._resource_deferred(ResourceBlocked('task_memory_budget'), job['id'])
    key = 'resource-wait-v2:analysis:' + job['id']
    with store.db() as db:
        wait = json.loads(db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()[0])
        wait['first_deferred_at'] = time.time()-901
        wait['deadline_at'] = time.time()-1
        wait['next_attempt_at'] = time.time()-1
        db.execute('UPDATE meta SET value=? WHERE key=?', (json.dumps(wait), key))
    service._resource_deferred(ResourceBlocked('task_memory_budget'), job['id'])
    with store.db() as db:
        stopped = json.loads(db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()[0])
        assert stopped['state'] == 'blocked' and stopped['deadline_at'] == wait['deadline_at']
        assert db.execute('SELECT charged FROM analysis_jobs WHERE id=?', (job['id'],)).fetchone()[0] == 0
    assert service.run_pending() is None


def test_resource_api_auth_csrf_cas_and_readonly_preview(app):
    viewer = client(app, 'viewer')
    admin = client(app)
    path = BASE+'/operations/resource-manager'
    data = {'changes': {'mode': 'maintenance'}, 'expected_revision': 0, 'reason': 'safe maintenance'}
    assert viewer.get(path).status_code == 200
    assert viewer.put(path, json=data).status_code == 403
    csrf = admin.headers.pop('X-CSRF-Token')
    assert admin.put(path, json=data).status_code == 403
    admin.headers['X-CSRF-Token'] = csrf
    with app.state.store.db() as db:
        before = list(db.execute('SELECT * FROM meta'))
    assert admin.get(path).status_code == 200
    with app.state.store.db() as db:
        assert list(db.execute('SELECT * FROM meta')) == before
    result = admin.put(path, json=data)
    assert result.status_code == 200, result.text
    assert all(d['admission']=='blocked' for d in result.json()['decisions'])
    assert admin.put(path, json=data).status_code == 409


def test_expired_wait_cannot_start_model_after_resource_recovers(dual_prepared):
    store, assets = dual_prepared
    healthy(store)
    calls = Calls()
    service = AnalysisService(store, IsolatedProvider(calls), worker_count=2)
    job = queue(service, assets[:1])[0]
    service._resource_deferred(ResourceBlocked('task_memory_budget'), job['id'])
    key = 'resource-wait-v2:analysis:' + job['id']
    with store.db() as db:
        wait = json.loads(db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()[0])
        wait.update(deadline_at=time.time()-1, next_attempt_at=time.time()-1)
        db.execute('UPDATE meta SET value=? WHERE key=?', (json.dumps(wait), key))
        db.execute('UPDATE analysis_jobs SET next_poll_at=0 WHERE id=?', (job['id'],))
    assert service.run_pending() is None
    assert calls.calls == []
    with store.db() as db:
        assert json.loads(db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()[0])['state'] == 'blocked'
        assert db.execute('SELECT charged FROM analysis_jobs WHERE id=?', (job['id'],)).fetchone()[0] == 0
