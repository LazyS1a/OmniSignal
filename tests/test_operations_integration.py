"""Real local auth, SQLite and signed packages; no external or paid calls."""
import pytest
from test_workbench_api import app, client
from test_workbench_auto_editorial import setup
from test_publish_short_transactions import ready, publish
from omnisignal.workbench.pipeline_control import PipelineControl
from omnisignal.workbench.store import Conflict
from omnisignal.workbench import publishing
from omnisignal.knowledge.resource_control import ResourceBlocked


def test_operations_requires_auth_admin_csrf_and_revision(app):
    from fastapi.testclient import TestClient
    assert TestClient(app).get('/workbench/api/operations').status_code == 401
    web = client(app, 'viewer')
    assert web.get('/workbench/api/operations').status_code == 200
    payload = {'changes': {'analysis': True}, 'expected_revision': 0, 'reason': 'offline acceptance'}
    assert web.put('/workbench/api/operations', json=payload).status_code == 403
    web = client(app)
    csrf = web.headers.pop('X-CSRF-Token')
    assert web.put('/workbench/api/operations', json=payload).status_code == 403
    web.headers['X-CSRF-Token'] = csrf
    value = web.put('/workbench/api/operations', json=payload)
    assert value.status_code == 200, value.text
    assert value.json()['config']['stages']['analysis']['paused']
    assert value.json()['runtime']['analysis']['state'] == 'pausing'
    assert value.json()['events'][0]['reason'] == 'offline acceptance'
    assert web.put('/workbench/api/operations', json=payload).status_code == 409
    assert 'api_key' not in str(value.json()).lower()


def test_release_pause_blocks_new_build_but_replay_remains_available(setup):
    store, auto, item = ready(setup)
    control = PipelineControl(store)
    control.update({'release': True}, 0, 'tester', 'pause build')
    with pytest.raises(Conflict, match='publication_paused'):
        publish(store, auto, item)
    assert not (store.root / 'published' / 'latest.json').exists()
    control.update({'release': False}, 1, 'tester', 'resume')
    result = publish(store, auto, item)
    control.update({'release': True}, 2, 'tester', 'pause again')
    replay = publish(store, auto, item)
    assert replay['replayed'] and replay['version'] == result['version']


def test_pause_during_release_allows_inflight_commit(setup, monkeypatch):
    store, auto, item = ready(setup)
    original = publishing.publish_assets
    def build(*args, **kwargs):
        PipelineControl(store).update({'release': True}, 0, 'tester', 'drain inflight')
        return original(*args, **kwargs)
    monkeypatch.setattr(publishing, 'publish_assets', build)
    result = publish(store, auto, item)
    assert result['status'] == 'published'
    assert PipelineControl(store).snapshot()['runtime']['release']['state'] == 'paused'


def test_resource_blocked_preserves_unpublished_revision(setup, monkeypatch):
    store, auto, item = ready(setup)
    prior = store.asset(item['id'])
    from omnisignal.knowledge import resource_control
    from contextlib import contextmanager
    @contextmanager
    def blocked(*args, **kwargs):
        raise ResourceBlocked('task_memory_budget')
        yield
    monkeypatch.setattr(resource_control, 'image_slot', blocked)
    with pytest.raises(ResourceBlocked):
        publish(store, auto, item)
    assert store.asset(item['id']) == prior
    assert not (store.root / 'published' / 'latest.json').exists()
