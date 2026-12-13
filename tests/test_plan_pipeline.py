"""Real Store + task kernel + spool, offline synthetic source callbacks."""
import io
import json
import threading

import pytest
from PIL import Image

from omnisignal.knowledge.design_collection import FetchError
from omnisignal.workbench.collection import project_id
from omnisignal.workbench.collector_pipeline import GatewayError
from omnisignal.workbench.plan_pipeline import PlanExecutor, PlanGateway
from omnisignal.workbench.store import Store

URLS = {'bpando': 'https://bpando.org/2026/11/13/fixture/',
        'potw': 'https://packagingoftheworld.com/2026/11/fixture.html',
        'adsofbrands': 'https://adsofbrands.net/en/ads/fixture/123',
        'itsnicethat': 'https://www.itsnicethat.com/articles/fixture'}


def png(n=1, size=500):
    buffer = io.BytesIO()
    Image.new('RGB', (size, size), (n, 20, 50)).save(buffer, 'PNG')
    return buffer.getvalue()


class Fetcher:
    def __init__(self, data=None):
        self.calls = []
        self.data = data or png()

    def get(self, url, *, image=False):
        assert image is True
        self.calls.append(url)
        return self.data


@pytest.fixture
def env(tmp_path, monkeypatch):
    for name in ('OMNISIGNAL_WORKBENCH_COLLECTION_DAILY_IMAGES',
                 'OMNISIGNAL_WORKBENCH_COLLECTION_SOURCE_QUOTAS',
                 'OMNISIGNAL_WORKBENCH_COLLECTION_RESERVATIONS'):
        monkeypatch.delenv(name, raising=False)
    clock = [1800000000.0]
    return Store(tmp_path / 'store', clock=lambda: clock[0], recover_publications=False), clock


def start(store, source='bpando'):
    plan = store.create_plan({'name': 'fixture', 'source_id': source, 'request_limit': 50}, 'test')
    plan = store.control_plan(plan['id'], {'action': 'resume', 'expected_revision': plan['revision']}, 'test')
    return plan, store.claim_plan(plan['id'], force=True)


def executor(store, plan, run, fetcher, **kw):
    return PlanExecutor(store, plan['id'], run, plan['source_id'], fetcher, min_free=0, **kw)


def process(worker, n=5, url=None, **kw):
    url = url or URLS[worker.source]
    article = {'title': 'Fixture', 'text': 'Observed fixture source text.',
               'candidates': [{'url': f'https://example.test/{i}.png', 'alt': f'view {i}'} for i in range(n)]}
    return worker.process_article(article, b'<fixture/>', url, project_id(worker.source, url), **kw)


@pytest.mark.parametrize('source', sorted(URLS))
def test_four_cloud_sources_use_real_plan_owner_and_receipts(env, source):
    store, _ = env
    plan, run = start(store, source)
    fetcher = Fetcher()
    worker = executor(store, plan, run, fetcher)
    result = process(worker)
    assert len(fetcher.calls) == 5  # outer three-image sampling is gone
    assert result['selected_candidates_acquired']
    assert result['coverage']['verified_count'] == 5
    assert result['project_complete'] is False
    assert result['source_snapshot'] == 'recorded'
    with store.db() as db:
        proof = json.loads(db.execute('SELECT document FROM project_source_snapshots').fetchone()[0])
    assert proof['manifest']['coverage_state'] != 'snapshot_complete'
    assert proof['proof']['source_id'] == source
    assert result['imported'] == 1  # same SHA, five task receipts
    with store.db() as db:
        assert db.execute('SELECT count(*) FROM collection_task_receipts').fetchone()[0] == 5
        assert db.execute("SELECT count(*) FROM collection_tasks WHERE owner_kind='plan_run' AND plan_id=?", (plan['id'],)).fetchone()[0] == 5
        assert db.execute('SELECT count(*) FROM local_collection_imports').fetchone()[0] == 0
    assert process(worker)['imported'] == 0
    assert len(fetcher.calls) == 5


def test_twenty_bound_and_restart_incremental_without_redownload(env):
    store, clock = env
    plan, run = start(store)
    fetcher = Fetcher()
    first = executor(store, plan, run, fetcher)
    result = process(first, 5, max_images=2)
    assert len(fetcher.calls) == 2 and not result['selected_candidates_acquired']
    store.finish_run(plan['id'], run, 'partial', 'fixture', result['imported'])
    clock[0] += 301
    next_run = store.claim_plan(plan['id'], force=True)
    second = executor(store, plan, next_run, fetcher)
    assert second.spool.root == first.spool.root
    recovered = second.recover(max_images=20)
    assert recovered['drain']['remaining'] == 0 and len(fetcher.calls) == 5
    assert process(second, 6)['coverage']['verified_count'] == 6
    assert len(fetcher.calls) == 6


def test_crossed_receipt_cannot_advance_cloud_project_or_import_count(env, monkeypatch):
    store, _ = env
    plan, run = start(store)
    fetcher = Fetcher()
    worker = executor(store, plan, run, fetcher)
    read = worker.gateway.outcome

    def crossed(*args):
        result = read(*args)
        if result["receipt"]:
            result["receipt"]["image_sha"] = "0" * 64
        return result

    monkeypatch.setattr(worker.gateway, "outcome", crossed)
    result = process(worker, 1)
    assert not result["selected_candidates_resolved"] and result["imported"] == 0
    assert result["coverage"]["verified_count"] == 0
    assert result["phase_counts"] == {"receipt_mismatch": 1}
    monkeypatch.setattr(worker.gateway, "outcome", read)
    recovered = process(worker, 1)
    assert recovered["selected_candidates_acquired"] and recovered["imported"] == 1
    assert process(worker, 1)["imported"] == 0 and len(fetcher.calls) == 1


def test_same_sha_across_plans_and_projects_retains_relationships(env):
    store, _ = env
    one, run1 = start(store)
    two, run2 = start(store)
    fetcher = Fetcher()
    first = executor(store, one, run1, fetcher)
    second = executor(store, two, run2, fetcher)
    assert first.spool.root != second.spool.root
    process(first, 1)
    process(second, 1, url='https://bpando.org/2026/11/13/other/')
    # Even the same source-item in another plan cannot collide with plan owner.
    process(second, 1)
    with store.db() as db:
        assert db.execute('SELECT count(*) FROM assets').fetchone()[0] == 1
        assert db.execute('SELECT count(*) FROM project_cases').fetchone()[0] == 2
        assert db.execute('SELECT count(*) FROM collection_task_receipts').fetchone()[0] == 3


def test_unknown_committed_response_is_never_reimported_even_paused(env, monkeypatch):
    store, _ = env
    plan, run = start(store)
    fetcher = Fetcher()
    worker = executor(store, plan, run, fetcher)
    original = worker.gateway.upload
    uploads = []
    def lost(*args):
        uploads.append(1)
        original(*args)
        raise GatewayError('response_lost')
    monkeypatch.setattr(worker.gateway, 'upload', lost)
    process(worker, 1)
    store.control_plan(plan['id'], {'action': 'pause', 'expected_revision': plan['revision']}, 'test')
    restarted = executor(store, plan, run, fetcher)
    result = restarted.recover()
    assert result['drain']['remaining'] == 0
    assert len(uploads) == len(fetcher.calls) == 1


def test_unknown_before_commit_reconciles_and_reuses_cached_bytes(env, monkeypatch):
    store, _ = env
    plan, run = start(store)
    fetcher = Fetcher()
    worker = executor(store, plan, run, fetcher)
    original = worker.gateway.upload
    monkeypatch.setattr(worker.gateway, 'upload', lambda *args: (_ for _ in ()).throw(GatewayError('unknown')))
    result = process(worker, 1)
    assert not result['selected_candidates_acquired']
    assert result['coverage']['reconcile_keys']
    assert not result['selected_candidates_resolved']
    monkeypatch.setattr(worker.gateway, 'upload', original)
    result = worker.recover()
    assert result['drain']['remaining'] == 0 and len(fetcher.calls) == 1
    assert result['imported'] == 1


def test_pause_and_robots_stop_preserve_pending(env):
    store, _ = env
    plan, run = start(store)
    fetcher = Fetcher()
    store.control_plan(plan['id'], {'action': 'pause', 'expected_revision': plan['revision']}, 'test')
    worker = executor(store, plan, run, fetcher)
    result = process(worker, 2)
    assert not fetcher.calls and not result['selected_candidates_acquired']
    assert len(worker._journal(pending_only=True)) == 2
    assert not worker.gateway.active(worker.source)


def test_original_fetcher_errors_stop_without_cursor_success(env):
    store, _ = env
    plan, run = start(store)
    class Denied:
        def get(self, url, *, image):
            raise FetchError('robots_denied')
    result = process(executor(store, plan, run, Denied()), 2)
    assert not result['selected_candidates_acquired']
    assert result['drain']['paused']
    assert result['coverage']['coverage_state'] == 'blocked'
    assert result['stop_reason'] == 'robots_denied'
    assert result['imported'] == 0


@pytest.mark.parametrize("stage,kind,prefix,expected", [
    ("image","image/png",b"\x89PNG\r\n\x1a\n","image_response_too_large"),
    ("image","image/jpeg",b"<html>","response_too_large"),
    ("robots","image/png",b"\x89PNG\r\n\x1a\n","response_too_large"),
    ("image","text/html",b"<html>","response_too_large"),
])
def test_oversized_response_scope(monkeypatch,stage,kind,prefix,expected):
    from omnisignal.knowledge.design_collection import PublicFetcher, OversizedResponse
    fetcher=PublicFetcher([])
    def fail(*args):
        raise OversizedResponse(kind,prefix)
    monkeypatch.setattr(fetcher,'check_access',fail if stage=='robots' else lambda url: True)
    monkeypatch.setattr(fetcher,'_request',fail)
    with pytest.raises(FetchError) as exc:
        fetcher.get('https://example.test/asset',image=True)
    assert exc.value.code==expected


def test_oversized_cloud_image_allows_next_image_once(env):
    store,_=env
    plan,run=start(store)
    class Mixed(Fetcher):
        def get(self,url,*,image=False):
            if url.endswith('/0.png'):
                self.calls.append(url)
                raise FetchError('image_response_too_large')
            return super().get(url,image=image)
    fetcher=Mixed()
    worker=executor(store,plan,run,fetcher)
    result=process(worker,2)
    assert result['quality_rejected_count']==1 and result['imported']==1
    assert result['coverage']['coverage_state']=='partial'
    assert not result['stop_reason']
    assert process(executor(store,plan,run,fetcher),2)['imported']==0
    assert len(fetcher.calls)==2


def test_cloud_image_quality_not_relaxed_to_pipeline_32_pixels(env):
    store, _ = env
    plan, run = start(store)
    result = process(executor(store, plan, run, Fetcher(png(size=64))), 1)
    assert not result['selected_candidates_acquired']
    assert result['phase_counts']['failed'] == 1
    assert result['imported'] == 0
    assert result['selected_candidates_resolved']
    assert result['quality_rejected_count'] == 1
    assert result['coverage']['verified_count'] == 0
    assert result['coverage']['coverage_state'] == 'partial'


def test_decode_failure_cannot_masquerade_as_quality_rejection(env):
    store, _ = env
    plan, run = start(store)
    worker = executor(store, plan, run, Fetcher(b'<html>access challenge</html>'))
    result = process(worker, 1)
    assert not result['selected_candidates_resolved']
    assert result['quality_rejected_count'] == 0
    assert worker.spool.counts() == {'blocked': 1}


def test_quality_isolation_checks_upload_history_across_all_generations(env, monkeypatch):
    store, _ = env
    plan, run = start(store)
    worker = executor(store, plan, run, Fetcher(png(size=64)))
    original_reject = worker.spool.reject
    monkeypatch.setattr(worker.spool, 'reject', lambda *args: False)
    process(worker, 1)
    task_id = worker._journal()[0][1]['task_id']
    with store.db() as db:
        db.execute("INSERT INTO collection_task_events(task_id,generation,action,at,run_id,actor) VALUES(?,0,'uploading',?,?,'collector')",
                   (task_id, store.clock() - 1, run))
    monkeypatch.setattr(worker.spool, 'reject', original_reject)
    result = process(worker, 1)
    assert not result['selected_candidates_resolved']
    assert result['quality_rejected_count'] == 0
    assert worker.spool.counts() == {'blocked': 1}


def test_journal_restores_registration_spool_crash_gap(env, monkeypatch):
    store, _ = env
    plan, run = start(store)
    fetcher = Fetcher()
    worker = executor(store, plan, run, fetcher)
    def crash(*args, **kwargs):
        raise OSError('crash before spool enqueue')
    monkeypatch.setattr(worker.spool, 'enqueue', crash)
    with pytest.raises(OSError):
        process(worker, 1)
    assert len(worker._journal(pending_only=True)) == 1
    restarted = executor(store, plan, run, fetcher)
    assert restarted.recover()['imported'] == 1
    assert len(fetcher.calls) == 1


def test_download_and_local_import_overlap_with_single_lane_each(env, monkeypatch):
    store, _ = env
    plan, run = start(store)
    second_download = threading.Event()
    class ConcurrentFetcher(Fetcher):
        def get(self, url, *, image=False):
            if self.calls:
                second_download.set()
            return super().get(url, image=image)
    worker = executor(store, plan, run, ConcurrentFetcher())
    original = worker.gateway.upload
    def upload(*args):
        assert second_download.wait(5), 'download must overlap import lane'
        return original(*args)
    monkeypatch.setattr(worker.gateway, 'upload', upload)
    result = process(worker, 2)
    assert result['selected_candidates_acquired']
    assert worker.pipeline.downloads == worker.pipeline.uploads == 1


def test_hard_crash_unknown_upload_requires_expiry_before_recovery(env, monkeypatch):
    store, clock = env
    plan, run = start(store)
    fetcher = Fetcher()
    worker = executor(store, plan, run, fetcher)
    class Crash(BaseException):
        pass
    def crash(*args):
        raise Crash()
    monkeypatch.setattr(worker.gateway, 'upload', crash)
    with pytest.raises(Crash):
        process(worker, 1)
    restarted = executor(store, plan, run, fetcher)
    result = restarted.recover()
    assert result['phase_counts']['uploading'] == 1 and result['imported'] == 0
    clock[0] += 301
    assert restarted.recover()['imported'] == 1
    assert len(fetcher.calls) == 1


def test_large_unicode_description_fits_spool_without_changing_identity(env):
    store, _ = env
    plan, run = start(store)
    worker = executor(store, plan, run, Fetcher())
    url = URLS['bpando']
    result = worker.process_article({'title': 'fixture', 'text': '正文' * 9000,
        'candidates': [{'url': 'https://example.test/a.png'}]}, b'fixture', url, project_id('bpando', url))
    assert result['selected_candidates_acquired']
