"""One bounded cloud plan run; caller retains scheduling and finish_run.

Uses the existing source discovery, parser, advertised ArchiveCursor and request
fetcher. Does not use legacy three-image ProjectProgress completion marks.
"""
import hashlib
import json
import sqlite3

from omnisignal.knowledge.design_collection import FetchError
from omnisignal.knowledge.design_sources import discover
from . import ad_source, potw_source
from .acquisition import ArchiveCursor, ProjectRetry, source_budget
from .collection import _discover, _extract, project_id, explain
from .collection_tasks import PLAN_SOURCES
from .plan_pipeline import PlanExecutor


def _claims(store, plan_id, run_id):
    with store.db() as db:
        return db.execute("""SELECT count(*) FROM collection_task_events e
            JOIN collection_tasks t ON t.id=e.task_id
            WHERE t.plan_id=? AND e.run_id=? AND e.action='claimed'""",
            (plan_id, run_id)).fetchone()[0]


def _refresh_key(plan_id, identity):
    return 'collector.cloud-refresh.v1:' + hashlib.sha256((plan_id + '\n' + identity).encode()).hexdigest()


def _recent(store, key, interval):
    with store.db() as db:
        row = db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
    if row is None:
        return False
    try:
        value = json.loads(row['value'])
        at = value['checked_at']
        return type(at) in (int, float) and 0 <= store.clock() - at < interval
    except (ValueError, TypeError, KeyError):
        return False


def _mark_checked(store, key):
    with store.db() as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                   (key, json.dumps({'checked_at': store.clock()})))


def run_cloud_plan(store, plan, run_id, fetcher, stopping, *, config=None, max_images=20,
                   project_limit=2, revisit_seconds=86400, check_claim=None,
                   executor_factory=PlanExecutor):
    """Return a result for the owning WorkbenchCollector to finish exactly once.

    max_images caps NEW image-task claims over recovery plus every project drain,
    including duplicate-content images. Read-only receipt recovery needs no new
    image attempt. Prior unfinished work is drained before source discovery.
    Project revisits are bounded by a last-observed timestamp, never permanent
    complete. A checked project can be observed again after revisit_seconds.
    """
    site, plan_id = plan['source_id'], plan['id']
    if site not in PLAN_SOURCES:
        raise ValueError('unsupported_cloud_plan_source')
    if type(max_images) is not int or not 1 <= max_images <= 20:
        raise ValueError('invalid_cloud_run_image_budget')
    if type(project_limit) is not int or not 1 <= project_limit <= 100:
        raise ValueError('invalid_cloud_run_project_budget')
    if type(revisit_seconds) is not int or not 60 <= revisit_seconds <= 604800:
        raise ValueError('invalid_cloud_revisit_interval')
    if config is None:
        from .collection import SOURCE_CONFIGS
        config = SOURCE_CONFIGS[site]
    imported, projects, attempts, skipped = 0, 0, 0, 0
    phase_counts, coverages = {}, []
    status, reason, stop_reason = 'ok', '本次云端任务检查完成。', None
    page_url = None
    cursor = None
    executor = None

    class GuardedFetcher:
        def get(self, url, *, image=False):
            from .pipeline_control import admission_allowed
            if not admission_allowed(store, 'collection'):
                raise FetchError('paused')
            if stopping.is_set():
                raise FetchError('worker_stopped')
            # Existing fetcher/reserve still checks live plan and actual request
            # budgets; this wrapper does not create a network-policy shortcut.
            return fetcher.get(url, image=image)

    def remaining():
        return max(0, max_images - _claims(store, plan_id, run_id))

    def result():
        return {'status': status, 'reason': reason, 'stop_reason': stop_reason,
                'imported': imported, 'projects': projects, 'skipped': skipped,
                'attempted_images': _claims(store, plan_id, run_id),
                'phase_counts': phase_counts, 'project_coverages': coverages,
                'executor': 'plan-v22', 'budget': max_images}

    try:
        if not remaining():
            status, reason, stop_reason = 'partial', '本轮图片任务预算已用完。', 'run_image_budget'
            return result()
        guarded = GuardedFetcher()
        executor = executor_factory(store, plan_id, run_id, site, guarded, check_claim=check_claim)
        # Resume first, including receipt-only cleanup while paused/stopped.
        if stopping.is_set():
            executor.pipeline.pause()
        recovered = executor.recover(max_images=remaining())
        imported += recovered['imported']
        phase_counts = recovered['phase_counts']
        if stopping.is_set() or recovered['stop_reason']:
            stop_reason = recovered['stop_reason'] or 'paused'
            status, reason = 'stopped', '采集已停止，已有任务与回执保留。'
            return result()
        if recovered['drain']['remaining']:
            if recovered['drain'].get('wait_reason'):
                stop_reason = recovered['drain']['wait_reason']
                status, reason = 'partial', explain(stop_reason)
                return result()
            status, reason, stop_reason = 'partial', '优先恢复的图片任务尚未完成，暂不发现新项目。', 'recovery_pending'
            return result()
        if not remaining():
            status, reason, stop_reason = 'partial', '本轮图片任务预算已用完。', 'run_image_budget'
            return result()
        if source_budget(store, site)['allowed_remaining'] == 0:
            status, reason, stop_reason = 'stopped', '来源新增额度已用完，保留已有任务。', 'source_quota'
            return result()
        listing, urls = _discover(site, config, guarded)
        if not urls:
            raise FetchError('listing_structure_changed')
        cursor = ArchiveCursor(store, site, config['listing'])
        cursor.observe(listing, config['listing'])
        seen, visited_pages = set(), set()
        attempt_limit = max(6, project_limit * 3)
        for page_number in range(4):
            bounded, unresolved = False, False
            for url in urls:
                identity = project_id(site, url)
                if identity in seen:
                    continue
                seen.add(identity)
                refresh = _refresh_key(plan_id, identity)
                if _recent(store, refresh, revisit_seconds):
                    continue
                retry = ProjectRetry(store, identity)
                if retry.deferred:
                    skipped += 1
                    unresolved = True
                    continue
                if stopping.is_set():
                    raise FetchError('worker_stopped')
                if (not remaining() or projects >= project_limit or attempts >= attempt_limit
                        or source_budget(store, site)['allowed_remaining'] == 0):
                    bounded = True
                    break
                attempts += 1
                try:
                    raw = guarded.get(url)
                    article = _extract(site, raw, url)
                except ValueError as error:
                    skipped += 1
                    unresolved = True
                    retry.fail(str(error) if str(error) in ProjectRetry.REASONS else 'article_parse')
                    continue
                acquired = executor.process_article(article, raw, url, identity, max_images=remaining())
                imported += acquired['imported']
                phase_counts = acquired['phase_counts']
                coverages.append({'project_id': identity, **acquired['coverage']})
                if acquired['stop_reason']:
                    status, reason, stop_reason = 'stopped', '来源访问或计划状态已停止，未完成任务保留。', acquired['stop_reason']
                    return result()
                if not acquired['selected_candidates_acquired']:
                    if acquired['drain'].get('wait_reason'):
                        stop_reason = acquired['drain']['wait_reason']
                        status, reason = 'partial', explain(stop_reason)
                        return result()
                    unresolved = True
                    skipped += 1
                    if acquired.get('selected_candidates_resolved') and acquired.get('quality_rejected_count', 0):
                        # Only explicit server-failed, never-uploaded image
                        # quality rejects may stop occupying this list's head.
                        # Keep partial and backoff; never mark project complete
                        # or retry the terminal image task automatically.
                        retry.fail('no_usable_images')
                        continue
                    # Stop discovery while this project's durable tasks need
                    # recovery; never bury them under more fresh page work.
                    status, reason, stop_reason = 'partial', '项目图片任务尚未全部取得回执。', 'project_tasks_pending'
                    return result()
                projects += 1
                retry.clear()
                _mark_checked(store, refresh)
            if bounded:
                status, reason, stop_reason = 'partial', '本轮项目、图片或来源预算达到边界。', 'run_budget'
                break
            if page_url:
                if unresolved:
                    cursor.defer(page_url)
                else:
                    # This completes considering the listing page's observed
                    # projects, never source/project snapshot completeness.
                    cursor.complete(page_url)
            if page_number == 3 or projects >= project_limit or attempts >= attempt_limit or not remaining():
                break
            page_url = cursor.next(excluding=visited_pages)
            if not page_url:
                break
            page = guarded.get(page_url)
            visited_pages.add(page_url)
            cursor.observe(page, page_url)
            urls = (potw_source.discover(page, page_url) if site == 'potw' else
                    ad_source.discover(page) if site == 'adsofbrands' else discover(site, page))
            if not urls:
                raise FetchError('listing_structure_changed')
        if skipped and status == 'ok':
            status, reason = 'partial', '部分项目解析或任务未完成，稍后按原退避策略重查。'
    except FetchError as error:
        stop_reason = error.code
        status = 'stopped' if error.code in {'paused', 'budget_exhausted', 'worker_stopped', 'request_blocked'} else 'partial' if imported else 'failed'
        reason = explain(error.code)
    except (ValueError, OSError, sqlite3.Error):
        # Metadata/SQLite/spool errors do not authorize advancing a page.
        status, reason, stop_reason = 'partial' if imported else 'failed', '任务状态或项目解析失败，保留检查点。', 'cloud_pipeline_error'
    return result()
