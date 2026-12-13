"""Offline page bytes through the normal V2.2 runner, authenticated API and SQLite."""
import json
from functools import partial
from pathlib import Path

import pytest

from omnisignal.workbench import project_cases, project_snapshots
from omnisignal.workbench.automatic_sources import PublicReader
from test_project_foundation_integration import BASE, env, image
from test_source_agent_v22 import Client, agent, enable
from test_source_completeness import PAGE, document, module, wrapper


@pytest.fixture(autouse=True)
def temporary_spool_limit(monkeypatch):
    # The fixtures transfer a few tiny PNGs. Leave production's disk guard intact.
    from omnisignal.workbench import collector_spool
    monkeypatch.setattr(collector_spool, 'Spool', partial(collector_spool.Spool, min_free=64*1024**2))


class PageReader(PublicReader):
    """Only transport is replaced. Project parsing and the real collector are exercised."""
    def projects(self, cursor):
        return [{'source_url': PAGE}]

    def page(self, url):
        assert url == PAGE
        return self.fixture, 200

    def check(self, url):
        assert url == PAGE

    def image(self, candidate):
        n = int(Path(candidate['url']).stem)
        self.downloads.append(n)
        return image(n)


def collect(env, tmp_path, page, downloads, gateway=None):
    def reader(source, before_request):
        instance = PageReader(source, before_request=before_request, client=object())
        instance.fixture = page
        instance.downloads = downloads
        return instance
    enable(env[1])
    return agent.run_source(gateway or Client(env[1]), 'behance', mode='v22',
                            spool_path=tmp_path/'spool', max_images=5, reader_factory=reader)


def snapshot(store):
    with store.db() as db:
        case = project_cases.list_cases(db)[0]
        return project_cases.get_case(db, case['id'])['source_snapshot']


def test_partial_batch_then_complete_with_real_hash_bindings(env, tmp_path):
    store = env[0].state.store
    page = document(wrapper([module(i) for i in range(1, 7)]))
    downloads = []
    first = collect(env, tmp_path, page, downloads)
    assert first['status'] == 'ok', first
    assert first['source_snapshots'][0]['coverage_state'] == 'partial'
    assert snapshot(store)['manifest']['truncation_reason'] == 'images_not_acquired'
    second = collect(env, tmp_path, page, downloads)
    assert second['status'] == 'ok', second
    proof = snapshot(store)
    assert proof['evidence_origin'] == 'authenticated_collector_page_capture'
    assert proof['manifest']['coverage_state'] == 'snapshot_complete'
    assert proof['acquired_count'] == 6 and not proof['missing_image_url_hashes']
    assert downloads == list(range(1, 7))
    with store.db() as db:
        assert db.execute('SELECT count(*) FROM collection_task_receipts').fetchone()[0] == 6
        assert db.execute('SELECT count(*) FROM project_source_snapshots').fetchone()[0] == 2
        assert all('beconfig-store_state' not in r[0] for r in db.execute('SELECT document FROM project_source_snapshots'))


@pytest.mark.parametrize('legacy', [False, True])
def test_incomplete_page_stays_partial_and_old_server_remains_compatible(env, tmp_path, legacy):
    class OldServer(Client):
        def post(self, source, action, data):
            assert action != 'source-snapshot'
            result = super().post(source, action, data)
            result.pop('supports_project_snapshot', None)
            return result

    page = wrapper()
    page['project']['hasMore'] = True
    store = env[0].state.store
    result = collect(env, tmp_path, document(page), [], OldServer(env[1]) if legacy else None)
    assert result['status'] == 'ok'
    proof = snapshot(store)
    if legacy:
        assert proof is None
    else:
        assert proof['acquired_count'] == 1
        assert proof['manifest']['coverage_state'] == 'partial'
        assert 'continuation_present' in proof['proof']['issues']


def test_lost_snapshot_ack_recovers_without_redownload_or_counting_again(env, tmp_path):
    class LostAck(Client):
        def post(self, source, action, data):
            result = super().post(source, action, data)
            if action == 'source-snapshot':
                raise agent.AgentFailure('workbench_unreachable')
            return result

    page, downloads = document(wrapper()), []
    first = collect(env, tmp_path, page, downloads, LostAck(env[1]))
    assert first['status'] == 'failed' and first['error'] == 'workbench_unreachable'
    with env[0].state.store.db() as db:
        cursor = json.loads(db.execute("SELECT value FROM meta WHERE key='local-agent.v1:behance'").fetchone()[0])['cursor']
        assert cursor['pending_url'] == PAGE and cursor['seen'] == []
    retry = collect(env, tmp_path, page, downloads)
    assert retry['status'] == 'ok' and retry['source_snapshots'][0]['coverage_state'] == 'snapshot_complete'
    assert downloads == [1]
    with env[0].state.store.db() as db:
        for table in ('assets', 'collection_task_receipts', 'project_source_snapshots'):
            assert db.execute('SELECT count(*) FROM '+table).fetchone()[0] == 1


def test_snapshot_checks_lease_before_commit_and_forbids_client_manifest(env, tmp_path, monkeypatch):
    store, client, clock = env[0].state.store, env[1], env[2]
    page = document(wrapper())
    assert collect(env, tmp_path, page, [])['status'] == 'ok'
    enable(client)
    route = BASE+'/local-agent/behance'
    claim = client.post(route+'/claim', json={}).json()
    payload = {k: claim[k] for k in ('run_id', 'lease_token')}
    payload.update(source_url=PAGE, html=page, http_status=200)
    assert client.post(route+'/source-snapshot', json={**payload, 'coverage_state':'snapshot_complete'}).status_code == 409
    assert client.post(route+'/source-snapshot', json={**payload, 'source_url':PAGE.replace('123','456')}).status_code == 409
    assert client.post(route+'/source-snapshot', json={**payload, 'lease_token':'foreign'}).status_code == 409
    original = project_snapshots.prepare
    def expire(*args):
        result = original(*args)
        clock[0] += 100_000
        return result
    monkeypatch.setattr(project_snapshots, 'prepare', expire)
    response = client.post(route+'/source-snapshot', json=payload)
    assert response.status_code == 409 and response.json()['detail'] == 'collection_lease_expired'
    with store.db() as db:
        assert db.execute('SELECT count(*) FROM project_source_snapshots').fetchone()[0] == 1


def test_page_above_snapshot_limit_keeps_image_receipts_and_reports_missing_evidence(env, tmp_path):
    page = document(wrapper()).replace('</html>', '<!--' + 'x'*project_snapshots.MAX_CAPTURE_BYTES + '--></html>')
    result = collect(env, tmp_path, page, [])
    assert result['status'] == 'ok' and result['server_run']['ingested'] == 1
    assert result['source_snapshots'][0]['reason'] == 'capture_size_limit'
    assert snapshot(env[0].state.store) is None
