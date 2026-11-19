"""Pilot route auth boundaries, with fake publication work (no signing/network)."""
import sys
from types import ModuleType, SimpleNamespace

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
import pytest

from omnisignal.workbench import auth
from omnisignal.workbench.app import body
from omnisignal.workbench.operations_api import install
from omnisignal.workbench.store import Conflict, Store


@pytest.fixture
def api(tmp_path, monkeypatch):
    store = Store(tmp_path)
    app = FastAPI()
    app.state.store = store
    identity = {'actor': 'authenticated-admin', 'role': 'admin', 'csrf': 'synthetic-csrf'}
    session = [identity]
    # Replace only session lookup, exercising real principal/admin/CSRF/origin checks.
    monkeypatch.setattr(auth, 'session', lambda request: session[0])
    calls = []
    pilot = ModuleType('omnisignal.workbench.publication_pilot')
    def run(*args):
        calls.append(('run', args))
        return {'state': 'test-only'}
    def status(*args):
        calls.append(('status', args))
        return {'state': 'test-only'}
    pilot.run_pilot = run
    pilot.status = status
    monkeypatch.setitem(sys.modules, pilot.__name__, pilot)
    @app.exception_handler(Conflict)
    async def conflict_handler(request, exc):
        return JSONResponse({'detail': str(exc)}, status_code=409)
    install(app, store, SimpleNamespace(configuration=lambda: {}), body)
    with TestClient(app) as client:
        yield SimpleNamespace(client=client, session=session, calls=calls, store=store)


PATH = '/workbench/api/operations/publication-pilots/synthetic-pilot'
PAYLOAD = {'asset_ids': ['synthetic-asset'], 'expected_revisions': {'synthetic-asset': 1},
           'reason': 'Synthetic authorization test'}
HEADERS = {'X-CSRF-Token': 'synthetic-csrf'}


def test_pilot_requires_login_for_status_and_run(api):
    api.session[0] = None
    assert api.client.get(PATH).status_code == 401
    assert api.client.post(PATH, json=PAYLOAD, headers=HEADERS).status_code == 401
    assert api.calls == []


@pytest.mark.parametrize('role', ['viewer', 'operator'])
def test_pilot_requires_admin_even_for_status(api, role):
    api.session[0]['role'] = role
    assert api.client.get(PATH).status_code == 403
    assert api.client.post(PATH, json=PAYLOAD, headers=HEADERS).status_code == 403
    assert api.calls == []


@pytest.mark.parametrize('headers', [{}, {'X-CSRF-Token': 'wrong'},
                                   {**HEADERS, 'Origin': 'https://untrusted.invalid'}])
def test_pilot_run_rejects_missing_csrf_wrong_csrf_and_cross_origin(api, headers):
    assert api.client.post(PATH, json=PAYLOAD, headers=headers).status_code == 403
    assert api.calls == []


def test_pilot_actor_cannot_be_injected_and_valid_call_uses_authenticated_identity(api):
    rejected = api.client.post(PATH, json={**PAYLOAD, 'actor': 'injected-actor'}, headers=HEADERS)
    assert rejected.status_code == 409
    assert api.calls == []
    accepted = api.client.post(PATH, json=PAYLOAD, headers=HEADERS)
    assert accepted.status_code == 200
    kind, arguments = api.calls[0]
    assert kind == 'run'
    assert arguments[2] == 'synthetic-pilot'
    assert arguments[3] == PAYLOAD['asset_ids']
    assert arguments[4] == PAYLOAD['expected_revisions']
    assert arguments[5] == 'authenticated-admin'
    assert arguments[6] == PAYLOAD['reason']


def test_pilot_status_does_not_execute_publication(api):
    assert api.client.get(PATH).status_code == 200
    assert [kind for kind, _ in api.calls] == ['status']


def test_pilot_rejects_oversized_or_duplicate_key_payload_before_execution(api):
    assert api.client.post(PATH, json={**PAYLOAD, 'reason': 'x' * 5000}, headers=HEADERS).status_code == 413
    assert api.client.post(PATH, content='{"asset_ids":[],"asset_ids":[]}',
                           headers={**HEADERS, 'Content-Type': 'application/json'}).status_code == 422
    assert api.calls == []
