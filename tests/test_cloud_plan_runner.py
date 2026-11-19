"""Runner integration over real task ledger, spool and advertised page cursor."""
import json
import threading

import pytest

from omnisignal.knowledge.design_collection import FetchError
from omnisignal.workbench import cloud_plan_runner as runner
from omnisignal.workbench.acquisition import ArchiveCursor
from omnisignal.workbench.collection import SOURCE_CONFIGS, project_id
from omnisignal.workbench.plan_pipeline import PlanExecutor
from test_plan_pipeline import env, start, URLS, png, executor, process


class Network:
    def __init__(self):
        self.images, self.pages = [], []
        self.documents = {}

    def get(self, url, *, image=False):
        if image:
            self.images.append(url)
            return png()
        self.pages.append(url)
        return self.documents.get(url, b'<fixture/>')


def setup_discovery(monkeypatch, source='bpando', *, counts=(5,), listing=b'<fixture/>'):
    urls = [URLS[source]]
    if len(counts) > 1:
        assert source == 'bpando'
        urls.extend(f'https://bpando.org/2026/11/13/other-{i}/' for i in range(1, len(counts)))
    monkeypatch.setattr(runner, '_discover', lambda *args: (listing, urls))
    def article(site, raw, url):
        count = counts[urls.index(url)] if url in urls else 5
        return {'title': 'fixture', 'text': 'Original source text',
                'candidates': [{'url': f'https://example.test/{project_id(site, url)}-{i}.png'} for i in range(count)]}
    monkeypatch.setattr(runner, '_extract', article)
    return urls


def run(store, plan, run_id, network, **kw):
    return runner.run_cloud_plan(store, plan, run_id, network, threading.Event(),
        executor_factory=lambda *args, **options: PlanExecutor(*args, min_free=0, **options), **kw)


@pytest.mark.parametrize('source', sorted(URLS))
def test_four_sources_real_tasks_without_legacy_complete_or_run_finish(env, monkeypatch, source):
    store, _ = env
    plan, run_id = start(store, source)
    setup_discovery(monkeypatch, source)
    network = Network()
    result = run(store, plan, run_id, network)
    assert result['status'] == 'ok' and result['attempted_images'] == 5
    assert result['imported'] == 1 and result['projects'] == 1
    assert len(network.images) == 5
    with store.db() as db:
        assert db.execute("SELECT count(*) FROM meta WHERE key LIKE 'collection.project.v1:%'").fetchone()[0] == 0
        assert db.execute('SELECT status FROM runs WHERE id=?', (run_id,)).fetchone()[0] == 'running'
    assert result['project_coverages'][0]['coverage_state'] == 'partial'


def test_total_twenty_includes_recovery_then_new_project(env, monkeypatch):
    store, clock = env
    plan, run_id = start(store)
    network = Network()
    old = executor(store, plan, run_id, network)
    assert not process(old, 5, max_images=2)['selected_candidates_acquired']
    store.finish_run(plan['id'], run_id, 'partial', 'fixture', 1)
    clock[0] += 301
    run_id = store.claim_plan(plan['id'], force=True)
    setup_discovery(monkeypatch, counts=(25,))
    before = len(network.images)
    result = run(store, plan, run_id, network)
    assert result['attempted_images'] == 20
    assert len(network.images) - before == 20
    assert result['status'] == 'partial'
    assert result['stop_reason'] == 'project_tasks_pending'


def test_recovery_budget_exhaustion_never_discovers_new_pages(env, monkeypatch):
    store, clock = env
    plan, run_id = start(store)
    network = Network()
    process(executor(store, plan, run_id, network), 25, max_images=1)
    store.finish_run(plan['id'], run_id, 'partial', 'fixture', 1)
    clock[0] += 301
    run_id = store.claim_plan(plan['id'], force=True)
    monkeypatch.setattr(runner, '_discover', lambda *args: pytest.fail('must recover before discovery'))
    result = run(store, plan, run_id, network)
    assert result['attempted_images'] == 20 and result['stop_reason'] == 'recovery_pending'
    # Calling the bridge twice for one live run never resets its image budget.
    before = len(network.images)
    repeated = run(store, plan, run_id, network)
    assert repeated['attempted_images'] == 20
    assert repeated['stop_reason'] == 'run_image_budget'
    assert len(network.images) == before


def test_recent_check_not_permanent_complete_and_prevents_first_project_starvation(env, monkeypatch):
    store, clock = env
    plan, run_id = start(store)
    urls = setup_discovery(monkeypatch, counts=(1, 1, 1))
    network = Network()
    assert run(store, plan, run_id, network, project_limit=1)['projects'] == 1
    store.finish_run(plan['id'], run_id, 'partial', 'fixture', 1)
    clock[0] += 1
    run_id = store.claim_plan(plan['id'], force=True)
    assert run(store, plan, run_id, network, project_limit=1)['projects'] == 1
    assert network.pages == urls[:2]
    clock[0] += 86401
    store.finish_run(plan['id'], run_id, 'ok', 'fixture', 0)
    run_id = store.claim_plan(plan['id'], force=True)
    run(store, plan, run_id, network, project_limit=1)
    assert network.pages[-1] == urls[0]


def test_failed_archive_page_stays_pending(env, monkeypatch):
    store, _ = env
    plan, run_id = start(store)
    archive = 'https://bpando.org/page/2/'
    setup_discovery(monkeypatch, counts=(1,), listing=f'<a href="{archive}">next</a>'.encode())
    network = Network()
    network.documents[archive] = b'<html>changed or empty</html>'
    result = run(store, plan, run_id, network, project_limit=10)
    assert result['stop_reason'] == 'listing_structure_changed'
    cursor = ArchiveCursor(store, 'bpando', SOURCE_CONFIGS['bpando']['listing'])
    assert archive in cursor.state['pending'] and archive not in cursor.state['done']


def test_successful_archive_observation_can_advance_listing_only(env, monkeypatch):
    store, _ = env
    plan, run_id = start(store)
    archive = 'https://bpando.org/page/2/'
    detail = 'https://bpando.org/2026/11/13/archive-fixture/'
    setup_discovery(monkeypatch, counts=(1,), listing=f'<a href="{archive}">next</a>'.encode())
    network = Network()
    network.documents[archive] = f'<a href="{detail}">project</a>'.encode()
    result = run(store, plan, run_id, network, project_limit=10)
    assert result['projects'] == 2
    cursor = ArchiveCursor(store, 'bpando', SOURCE_CONFIGS['bpando']['listing'])
    assert archive in cursor.state['done']
    assert all(c['coverage_state'] == 'partial' for c in result['project_coverages'])


def test_stopped_worker_does_not_discover(env, monkeypatch):
    store, _ = env
    plan, run_id = start(store)
    stop = threading.Event()
    stop.set()
    monkeypatch.setattr(runner, '_discover', lambda *args: pytest.fail('stopped'))
    result = runner.run_cloud_plan(store, plan, run_id, Network(), stop,
        executor_factory=lambda *args, **kw: PlanExecutor(*args, min_free=0, **kw))
    assert result['status'] == 'stopped' and result['attempted_images'] == 0


@pytest.mark.parametrize('code', ['robots_denied', 'budget_exhausted', 'http_429'])
def test_original_fetcher_failure_does_not_mark_project_checked(env, monkeypatch, code):
    store, _ = env
    plan, run_id = start(store)
    setup_discovery(monkeypatch)
    class Denied(Network):
        def get(self, *args, **kwargs):
            raise FetchError(code)
    result = run(store, plan, run_id, Denied())
    assert result['stop_reason'] == code
    assert result['attempted_images'] == 0
    with store.db() as db:
        assert db.execute("SELECT count(*) FROM meta WHERE key LIKE 'collector.cloud-refresh.v1:%'").fetchone()[0] == 0


def test_full_new_image_quota_allows_receipt_recovery_but_no_discovery(env, monkeypatch):
    store, _ = env
    monkeypatch.setenv('OMNISIGNAL_WORKBENCH_COLLECTION_DAILY_IMAGES', '1')
    plan, run_id = start(store)
    network = Network()
    worker = executor(store, plan, run_id, network)
    assert process(worker, 1)['imported'] == 1
    monkeypatch.setattr(runner, '_discover', lambda *args: pytest.fail('full quota must not discover'))
    result = run(store, plan, run_id, network)
    assert result['stop_reason'] == 'source_quota'
    assert result['attempted_images'] == 1


def test_confirmed_bad_first_project_is_partial_backoff_then_good_project_runs(env, monkeypatch):
    from omnisignal.workbench.acquisition import ProjectRetry
    store, clock = env
    plan, run_id = start(store)
    urls = setup_discovery(monkeypatch, counts=(1, 1))
    bad_project = project_id('bpando', urls[0])
    class QualityNetwork(Network):
        def get(self, url, *, image=False):
            if image:
                self.images.append(url)
                return png(size=64) if bad_project in url else png()
            return super().get(url, image=image)
    network = QualityNetwork()
    result = run(store, plan, run_id, network)
    assert result['status'] == 'partial' and result['imported'] == 1
    assert result['projects'] == 1 and result['skipped'] == 1
    assert result['project_coverages'][0]['verified_count'] == 0
    assert ProjectRetry(store, bad_project).deferred
    with store.db() as db:
        assert db.execute('SELECT count(*) FROM collection_task_receipts').fetchone()[0] == 1
    store.finish_run(plan['id'], run_id, 'partial', 'fixture', 1)
    clock[0] += 301
    run_id = store.claim_plan(plan['id'], force=True)
    run(store, plan, run_id, network)
    assert len(network.images) == 2  # no retry of the rejected task
    clock[0] += 86401
    store.finish_run(plan['id'], run_id, 'partial', 'fixture', 0)
    run_id = store.claim_plan(plan['id'], force=True)
    result = run(store, plan, run_id, network)
    assert result['status'] == 'partial'
    assert len(network.images) == 2  # source revisit is not failed-image retry


def test_ambiguous_bad_first_project_still_blocks_good_project(env, monkeypatch):
    store, _ = env
    plan, run_id = start(store)
    urls = setup_discovery(monkeypatch, counts=(1, 1))
    bad_project = project_id('bpando', urls[0])
    class Challenge(Network):
        def get(self, url, *, image=False):
            if image:
                self.images.append(url)
                return b'<html>challenge</html>' if bad_project in url else png()
            return super().get(url, image=image)
    network = Challenge()
    result = run(store, plan, run_id, network)
    assert result['stop_reason'] == 'project_tasks_pending'
    assert result['imported'] == result['projects'] == 0
    assert len(network.images) == 1
