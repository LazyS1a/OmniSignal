"""Real admission locks and read-only unadmitted status; no business execution."""
from contextlib import contextmanager
from types import SimpleNamespace
import sqlite3

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
import pytest

from omnisignal.knowledge.release import KnowledgeError, _lock
from omnisignal.workbench import auth, publication_pilot as pilot
from omnisignal.workbench.app import body
from omnisignal.workbench.operations_api import install
from omnisignal.workbench.store import Conflict, Store

ID = 'admission-only'
URL = '/workbench/api/operations/publication-pilots/' + ID
PAYLOAD = {'asset_ids': ['synthetic-asset'], 'expected_revisions': {'synthetic-asset': 1},
           'reason': 'synthetic admission test'}


def run(store, editorial):
    return pilot.run_pilot(store, editorial, ID, PAYLOAD['asset_ids'],
                           PAYLOAD['expected_revisions'], 'synthetic-admin', PAYLOAD['reason'])


def files(directory):
    # Windows byte-range locks deny reading the held byte; metadata stays readable.
    return {str(p.relative_to(directory)): (p.stat().st_size if p.name == '.publish.lock' else p.read_bytes(), p.stat().st_mtime_ns)
            for p in directory.rglob('*') if p.is_file()}


def business_counts(store):
    with sqlite3.connect(store.path) as db:
        tables = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        return {name: db.execute('SELECT count(*) FROM "' + name + '"').fetchone()[0]
                for name in tables}


@pytest.fixture
def unadmitted(tmp_path, monkeypatch):
    store = Store(tmp_path)
    def forbidden(*args, **kwargs):
        pytest.fail('unadmitted request must not execute business work')
    editorial = SimpleNamespace(configuration=forbidden)
    monkeypatch.setattr(pilot, 'publish_store_assets', forbidden)
    monkeypatch.setattr(pilot, 'select_publication_batch', forbidden)
    monkeypatch.setattr(pilot.publication_process, 'build_candidate', forbidden)
    return store, editorial


@pytest.mark.parametrize('held', ['pilot', 'editorial'])
def test_concurrent_lock_contention_returns_409_and_get_stays_read_only(unadmitted, monkeypatch, held):
    store, editorial = unadmitted
    before = business_counts(store)
    directory = pilot._directory(store, ID)
    app = FastAPI()
    monkeypatch.setattr(auth, 'session', lambda request:
                        {'actor': 'synthetic-admin', 'role': 'admin', 'csrf': 'synthetic-csrf'})
    @app.exception_handler(Conflict)
    async def conflict(request, exc):
        return JSONResponse({'detail': str(exc)}, status_code=409)
    @app.exception_handler(ValueError)
    async def invalid(request, exc):
        return JSONResponse({'detail': str(exc)}, status_code=422)
    install(app, store, editorial, body)
    held_path = directory if held == 'pilot' else store.root / '.auto-editorial'
    # API work runs in another thread while this thread owns the real OS lock.
    with TestClient(app) as client, _lock(held_path):
        response = client.post(URL, json=PAYLOAD, headers={'X-CSRF-Token': 'synthetic-csrf'})
        assert response.status_code == 409
        assert response.json()['detail'] == 'publication_pilot_busy'
        snapshot = files(directory)
        assert set(snapshot) == {'.publish.lock'}
        monkeypatch.setattr(store, 'db', lambda: pytest.fail('unadmitted GET must not open DB'))
        assert client.get(URL).json() == {'pilot_id': ID, 'state': 'not_found'}
        assert files(directory) == snapshot
        if held == 'editorial':
            with _lock(directory):
                pass  # Failed second lock acquisition released the first lock.
    assert business_counts(store) == before
    assert not (store.root / '.publication-process-v1').exists()


@pytest.mark.parametrize('name', ['intent.json', 'status.json', 'intent.tmp', 'status.tmp', 'unexpected.tmp'])
def test_partial_or_corrupt_state_never_becomes_not_found(unadmitted, name):
    store, editorial = unadmitted
    directory = pilot._directory(store, ID)
    with _lock(directory):
        (directory / name).write_text('{broken', encoding='utf-8')
    before = files(directory)
    with pytest.raises(Conflict, match='pilot_state_unreadable'):
        pilot.status(store, ID)
    assert files(directory) == before
    with pytest.raises(Conflict, match='pilot_state_unreadable'):
        run(store, editorial)
    assert files(directory) == before


@pytest.mark.parametrize('message', ['publisher is locked', 'invalid signing identity'])
def test_business_knowledge_error_is_not_translated(unadmitted, message):
    store, editorial = unadmitted
    def fail_config():
        raise KnowledgeError(message)
    editorial.configuration = fail_config
    with pytest.raises(KnowledgeError, match=message):
        run(store, editorial)
    assert pilot.status(store, ID)['state'] == 'not_found'


def test_non_contention_lock_error_is_not_translated(unadmitted, monkeypatch):
    store, editorial = unadmitted
    @contextmanager
    def invalid_lock(path):
        raise KnowledgeError('unsafe publisher path')
        yield
    monkeypatch.setattr(pilot, '_lock', invalid_lock)
    with pytest.raises(KnowledgeError, match='unsafe publisher path'):
        run(store, editorial)
    assert not pilot._directory(store, ID).exists()


def test_absent_get_creates_nothing(unadmitted, monkeypatch):
    store, _ = unadmitted
    before = files(store.root)
    monkeypatch.setattr(store, 'db', lambda: pytest.fail('absent GET must not open DB'))
    assert pilot.status(store, ID) == {'pilot_id': ID, 'state': 'not_found'}
    assert files(store.root) == before
