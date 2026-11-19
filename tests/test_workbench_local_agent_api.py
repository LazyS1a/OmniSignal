"""API-level local-agent control: auth, poll, control, report."""
import json
import base64
import pytest

from fastapi.testclient import TestClient

from omnisignal.workbench import auth
from omnisignal.workbench.app import create_app
from omnisignal.workbench.store import Store


def _subdir(parent, name):
    path = parent / name
    path.mkdir(parents=True, exist_ok=True)
    return path


def client_with(tmp_path, role='operator'):
    root = tmp_path
    users = root / 'users.json'
    users.write_text(json.dumps([
        {'username': 'admin', 'role': 'admin', 'password_hash': auth.password_hash('pw')},
        {'username': 'op', 'role': 'operator', 'password_hash': auth.password_hash('pw')},
        {'username': 'viewer', 'role': 'viewer', 'password_hash': auth.password_hash('pw')},
    ]), encoding='utf-8')
    import os
    os.environ['OMNISIGNAL_WORKBENCH_USERS_FILE'] = str(users)
    os.environ['OMNISIGNAL_WORKBENCH_WORKER'] = 'false'
    os.environ['OMNISIGNAL_WORKBENCH_SECURE_COOKIE'] = 'false'
    os.environ['OMNISIGNAL_KNOWLEDGE_SIGNING_KEY_FILE'] = ''
    os.environ['OMNISIGNAL_PREPARATION_DIR'] = ''
    client = TestClient(create_app(root))
    login = client.post('/workbench/api/session', json={'username': 'admin' if role == 'admin' else ('viewer' if role == 'viewer' else 'op'), 'password': 'pw'})
    client.headers['x-csrf-token'] = login.json()['csrf_token']
    return client


def test_default_disabled_and_poll_requires_operator(tmp_path):
    c = client_with(tmp_path)
    state = c.get('/workbench/api/local-agent/huaban').json()
    assert state['enabled'] is False
    assert c.get('/workbench/api/local-agent/huaban/poll').status_code == 200
    assert c.get('/workbench/api/local-agent/huaban/poll').json()['should_run'] is False
    viewer = client_with(_subdir(tmp_path, 'v'), 'viewer')
    assert viewer.get('/workbench/api/local-agent/huaban/poll').status_code == 403


def test_full_control_flow(tmp_path):
    c = client_with(tmp_path)
    state = c.get('/workbench/api/local-agent/huaban').json()
    r = c.post('/workbench/api/local-agent/huaban/control', json={
        'enabled': True, 'interval_minutes': 10, 'action': 'run_now',
        'expected_revision': state['revision']})
    assert r.status_code == 200 and r.json()['run_now'] is True
    assert c.get('/workbench/api/local-agent/huaban/poll').json()['reason'] == 'upgrade_required'
    poll = c.post('/workbench/api/local-agent/huaban/claim', json={}).json()
    assert poll['should_run'] is True and poll['reason'] == 'claimed'
    report = {'run_id': poll['run_id'], 'lease_token': poll['lease_token'], 'status': 'ok', 'feed_pins': 36, 'fresh_pins': 2,
              'collected': 2, 'ingested': 2, 'ingest_failed': 0, 'duration_seconds': 30.0,
              'finished_at': '2026-11-08T22:00:00+00:00'}
    rr = c.post('/workbench/api/local-agent/huaban/report', json=report)
    assert rr.status_code == 200
    after = c.get('/workbench/api/local-agent/huaban').json()
    assert after['last_run']['collected'] == 2
    assert after['last_run']['ingested'] == 0  # Server did not receive these claimed imports.
    assert after['run_now'] is False
    assert c.get('/workbench/api/local-agent/huaban/poll').json()['should_run'] is False


def test_disable_stops_poll_and_rejects_forged_report(tmp_path):
    c = client_with(tmp_path)
    state = c.get('/workbench/api/local-agent/huaban').json()
    c.post('/workbench/api/local-agent/huaban/control', json={'enabled': True,
        'expected_revision': state['revision']})
    current = c.get('/workbench/api/local-agent/huaban').json()
    c.post('/workbench/api/local-agent/huaban/control', json={'enabled': False,
        'expected_revision': current['revision']})
    assert c.get('/workbench/api/local-agent/huaban/poll').json()['should_run'] is False
    forged = c.post('/workbench/api/local-agent/huaban/report',
                    json={'status': 'ok', 'enabled': True})
    assert forged.status_code == 409


def test_unsupported_source_is_404(tmp_path):
    c = client_with(tmp_path)
    assert c.get('/workbench/api/local-agent/nope').status_code == 404


@pytest.mark.parametrize('source', ['huaban', 'zcool', 'behance'])
def test_leased_image_api_persists_bytes_and_measured_counts(tmp_path, source, monkeypatch):
    from test_workbench_local_agent_leases import payload, image
    monkeypatch.setenv('OMNISIGNAL_WORKBENCH_COLLECTION_DAILY_IMAGES', '500')
    c = client_with(tmp_path)
    route = '/workbench/api/local-agent/' + source
    state = c.get(route).json()
    assert c.post(route+'/control', json={'enabled':True, 'expected_revision':state['revision']}).status_code == 200
    claim = c.post(route+'/claim', json={}).json()
    token = {key:claim[key] for key in ('run_id','lease_token')}
    request = {**payload(claim,source), 'image_base64':base64.b64encode(image(1)).decode()}
    first = c.post(route+'/assets', json=request)
    assert first.status_code == 201, first.text
    assert first.json()['created'] is True
    assert c.get(first.json()['image_url']).content == image(1)
    assert c.post(route+'/assets', json=request).json()['created'] is False
    assert c.post(route+'/heartbeat', json=token).json()['ingested'] == 1
    finished = c.post(route+'/report', json={**token,'status':'ok','ingested':10000}).json()
    assert finished['last_run']['ingested'] == 1
    assert finished['quota']['used'] == 1
    assert 'lease_token' not in c.get(route).text
    assert c.post(route+'/assets', json=request).status_code == 409


def test_claim_requires_csrf_and_operator(tmp_path):
    c = client_with(tmp_path, 'viewer')
    assert c.post('/workbench/api/local-agent/huaban/claim', json={}).status_code == 403
    c = client_with(_subdir(tmp_path,'operator'))
    del c.headers['x-csrf-token']
    assert c.post('/workbench/api/local-agent/huaban/claim', json={}).status_code == 403
