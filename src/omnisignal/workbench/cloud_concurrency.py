"""Opt-in two-lane cloud stages with a durable discovery/execution boundary.

Uses real plan runs, task receipts, request admission and the existing worker
process lock. Threads are never killed or released on a synthetic timeout.
"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import hashlib
import json
import os
import threading

from omnisignal.knowledge.design_collection import FetchError
from omnisignal.knowledge.design_sources import discover
from . import ad_source, potw_source
from .acquisition import ArchiveCursor, ProjectRetry, source_budget, record_plan_turn
from .cloud_plan_runner import _claims, _recent, _refresh_key, _mark_checked
from .collection_tasks import PLAN_SOURCES
from .plan_pipeline import PlanExecutor, PlanGateway

_ADMISSION = threading.RLock()
_DECODE = threading.Lock()
_STATE_PREFIX = 'collector.cloud-source.v1:'
_BLOCKED = frozenset({'robots_denied', 'http_401', 'http_403', 'http_429', 'access_barrier',
                      'access_denied', 'identity_conflict', 'rate_limited'})
_TRANSIENT = frozenset({'network_error', 'response_timeout', 'source_fetch_error', 'source_fetcher_unavailable'})


def enabled():
    # Exact opt-in. Unknown values cannot accidentally increase concurrency.
    return os.getenv('OMNISIGNAL_WORKBENCH_CLOUD_CONCURRENCY', '0') == '2'


def _read(db, source):
    row = db.execute('SELECT value FROM meta WHERE key=?', (_STATE_PREFIX + source,)).fetchone()
    return json.loads(row['value']) if row else {}


def _save(store, source, **updates):
    with store.db() as db:
        db.execute('BEGIN IMMEDIATE')
        state = {**_read(db, source), **updates, 'source_id': source, 'updated_at': store.clock()}
        db.execute('INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                   (_STATE_PREFIX + source, json.dumps(state, separators=(',', ':'))))
    return state


def source_states(store):
    """Read-only operator view. No credentials, URLs or response bodies."""
    with store.db() as db:
        return [_read(db, source) or {'source_id': source, 'phase': 'idle'} for source in sorted(PLAN_SOURCES)]


def claim_legacy_cloud(store, plan, *, force=False):
    """Prevent same-source overlap even if opt-in changes in a live process."""
    from .collection import cloud_plan_v22_enabled
    with _ADMISSION:
        with store.db() as db:
            active = db.execute("SELECT 1 FROM plans p JOIN runs r ON r.id=p.active_run "
                "WHERE json_extract(p.document,'$.source_id')=? AND r.status='running' LIMIT 1",
                (plan['source_id'],)).fetchone()
            pending = db.execute("SELECT 1 FROM collection_tasks WHERE source_id=? AND owner_kind='plan_run' "
                "AND status NOT IN ('committed','duplicate','failed','cancelled') LIMIT 1",
                (plan['source_id'],)).fetchone()
        # Disabling both opt-ins is not permission to replay uncertain durable
        # work through the old direct importer.
        return None if active or (pending and not cloud_plan_v22_enabled(plan['source_id'])) else store.claim_plan(plan['id'], force=force)


def _pending_count(store, plan_id):
    prefix = 'collector.plan-candidate.v1:' + hashlib.sha256(plan_id.encode()).hexdigest() + ':'
    with store.db() as db:
        return db.execute("SELECT count(*) FROM meta WHERE key LIKE ? AND json_extract(value,'$.state')='pending'",
                          (prefix + '%',)).fetchone()[0]


def retry_due(store, plan, state=None):
    """Use the existing sweep cadence to resume backlog after source cooldown.

    Fresh successful plans retain their normal interval. Request budget, source
    ownership and enabled state still pass through Store.claim_plan unchanged.
    """
    if not plan['enabled'] or plan.get('active_run'):
        return False
    if state is None:
        with store.db() as db:
            state = _read(db, plan['source_id'])
    if state.get('phase') != 'idle' or not state.get('retry_at') or state['retry_at'] > store.clock():
        return False
    return bool(_pending_count(store, plan['id']) or
                (state.get('plan_id') == plan['id'] and state.get('last_reason') in _TRANSIENT))


class StagingExecutor(PlanExecutor):
    """Reuse canonical candidate journal/metadata without executing images.

    Parent process_article persists manifest, journal and task registration, then
    calls recover. This override is a no-drain boundary; no image fetch/import.
    Its returned acquired/coverage fields keep their real meaning (usually false).
    """
    def recover(self, *, max_images=20):
        records, phases, created = self._sync()
        return {'drain': {'remaining': len(self.spool.rows()), 'states': self.spool.counts(), 'paused': False},
                'phase_counts': phases, 'imported': created, 'records': records,
                'stop_reason': None if self.gateway.active(self.source) else 'paused'}


class SerialImportGateway(PlanGateway):
    def upload(self, *args):
        # Two source lanes do not double image decoding / local import memory.
        # Network reads happen outside this shared gate.
        with _DECODE:
            return super().upload(*args)


class ExecutionExecutor(PlanExecutor):
    def _download(self, candidate):
        original = self.fetcher
        error = None
        try:
            data = original.get(candidate['meta']['source_image_url'], image=True)
        except FetchError as exc:
            data, error = None, exc
        class AlreadyFetched:
            def get(_, url, *, image=False):
                if error is not None:
                    raise error
                return data
        # Preserve PlanExecutor's exact validation and error classification.
        # Each executor has one download lane, so this local substitution has
        # no other reader; it performs zero additional network requests.
        with _DECODE:
            self.fetcher = AlreadyFetched()
            try:
                yield from super()._download(candidate)
            finally:
                self.fetcher = original


@dataclass
class Session:
    collector: object
    plan: dict
    run_id: str
    fetcher: object
    min_free: int
    discovered: bool = False
    recover_only: bool = False
    imported: int = 0
    projects: int = 0
    discovery_partial: bool = False
    discovery_counts: dict = field(default_factory=dict)
    staged: list = field(default_factory=list)
    result: dict | None = None
    done: threading.Event = field(default_factory=threading.Event)

    @property
    def source(self):
        return self.plan['source_id']

    def executor(self, staging=False):
        cls = StagingExecutor if staging else ExecutionExecutor
        instance = cls(self.collector.store, self.plan['id'], self.run_id, self.source,
                       self.fetcher, min_free=self.min_free,
                       gateway=SerialImportGateway(self.collector.store, self.plan['id'], self.run_id, self.source))
        instance.pipeline.decode_lock = _DECODE
        return instance

    def execute(self):
        store = self.collector.store
        budget = 20 - _claims(store, self.plan['id'], self.run_id)
        if budget <= 0:
            return {'finish': True, 'status': 'partial', 'reason': 'run_image_budget'}
        executor = self.executor()
        if self.collector._stopping.is_set():
            executor.pipeline.pause()
        outcome = executor.recover(max_images=budget)
        self.imported += outcome['imported']
        for staged in self.staged:
            project = staged['manifest']['project_id']
            selected = {c['key'] for c in staged['manifest']['candidates']}
            rows = outcome['records'].get(project, [])
            acquired = {r['candidate_key'] for r in rows if r['state'] == 'verified'}
            rejected = {r['candidate_key'] for r in rows if r.get('reason') == 'confirmed_preupload_image_quality'}
            if selected and selected <= acquired:
                _mark_checked(store, _refresh_key(self.plan['id'], project))
            elif selected and selected <= acquired | rejected:
                ProjectRetry(store, project).fail('no_usable_images')
        if outcome['stop_reason'] or self.collector._stopping.is_set():
            return {'finish': True, 'status': 'stopped', 'reason': outcome['stop_reason'] or 'worker_stopped'}
        # rows() excludes blocked; journal pending does not. Do not let an
        # unresolved access/identity/spool error admit new discovery.
        pending = executor._journal(pending_only=True)
        if pending:
            return {'finish': True, 'status': 'partial', 'reason': outcome['drain'].get('wait_reason') or 'recovery_pending'}
        if self.discovered or self.recover_only:
            rejected = any(r['state'] == 'rejected' for rows in outcome['records'].values() for r in rows)
            return {'finish': True, 'status': 'partial' if rejected or self.discovery_partial else 'ok',
                    'reason': 'quality_rejections' if rejected else 'discovery_partial' if self.discovery_partial else 'drained'}
        return {'phase': 'discover'}

    def discover(self):
        from .collection import _discover, _extract, project_id, SOURCE_CONFIGS
        store, site = self.collector.store, self.source
        if source_budget(store, site)['allowed_remaining'] == 0:
            return {'finish': True, 'status': 'stopped', 'reason': 'source_quota'}
        executor = self.executor(staging=True)
        config = SOURCE_CONFIGS[site]
        listing, urls = _discover(site, config, self.fetcher)
        if not urls:
            raise FetchError('listing_structure_changed')
        cursor = ArchiveCursor(store, site, config['listing'])
        cursor.observe(listing, config['listing'])
        raw_limit = os.getenv('OMNISIGNAL_WORKBENCH_COLLECTION_PROJECT_LIMIT', '2')
        limit = int(raw_limit) if raw_limit in {str(n) for n in range(1, 101)} else 2
        limit = min(2, limit)  # bounded persistent handoff: <=2 *100 candidates
        seen, visited, page_url = set(), set(), None
        attempts = 0
        for page_number in range(4):
            bounded, unresolved = False, False
            for url in urls:
                identity = project_id(site, url)
                if identity in seen:
                    continue
                seen.add(identity)
                if _recent(store, _refresh_key(self.plan['id'], identity), 86400):
                    self.discovery_counts['recent'] = self.discovery_counts.get('recent', 0) + 1
                    continue
                retry = ProjectRetry(store, identity)
                if retry.deferred:
                    self.discovery_counts['backoff'] = self.discovery_counts.get('backoff', 0) + 1
                    unresolved = True
                    self.discovery_partial = True
                    continue
                if self.projects >= limit or attempts >= 6:
                    bounded = True
                    break
                attempts += 1
                try:
                    raw = self.fetcher.get(url)
                    article = _extract(site, raw, url)
                    staged = executor.process_article(article, raw, url, identity)
                    if staged['stop_reason']:
                        raise FetchError('paused')
                    # This stage only acknowledges durable observation/registration,
                    # not image acquisition. Execution runs in a separate pool job.
                    self.staged.append(staged)
                    self.imported += staged['imported']
                    self.projects += 1
                except ValueError as error:
                    reason = str(error) if str(error) in ProjectRetry.REASONS else 'article_parse'
                    retry.fail(reason)
                    self.discovery_counts[reason] = self.discovery_counts.get(reason, 0) + 1
                    unresolved = True
                    self.discovery_partial = True
            if bounded:
                break
            if page_url:
                cursor.defer(page_url) if unresolved else cursor.complete(page_url)
            if page_number == 3 or self.projects >= limit or attempts >= 6:
                break
            page_url = cursor.next(excluding=visited)
            if not page_url:
                break
            page = self.fetcher.get(page_url)
            visited.add(page_url)
            cursor.observe(page, page_url)
            urls = (potw_source.discover(page, page_url) if site == 'potw' else
                    ad_source.discover(page) if site == 'adsofbrands' else discover(site, page))
            if not urls:
                raise FetchError('listing_structure_changed')
        self.discovered = True
        return {'phase': 'execute'}


class CloudDispatcher:
    """At most four source sessions, two executing stages, one stage per source.

    Real plan ownership is held across discovery -> execution. A slow stage
    retains its slot and ownership until it really returns; no Future timeout
    releases an active run. The other lane can finish and take another source.
    """
    def __init__(self, collector, *, min_free=5 * 1024**3):
        self.collector, self.store, self.min_free = collector, collector.store, min_free
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix='cloud-stage')
        self.lock = threading.RLock()
        self.sessions, self.completed = {}, []
        self.closed = False

    def submit(self, plan_id, *, force=False):
        from .collection import cloud_plan_v22_enabled, cloud_plan_recovery_pending, SOURCE_CONFIGS
        from .source_readiness import source_readiness
        with _ADMISSION, self.lock:
            if self.closed or self.collector._stopping.is_set():
                return None
            plan = next((p for p in self.store.list_plans(raw=True) if p['id'] == plan_id), None)
            if not plan or not cloud_plan_v22_enabled(plan['source_id']):
                return None
            from .pipeline_control import admission_allowed
            if not admission_allowed(self.store, 'collection') and not cloud_plan_recovery_pending(self.store, plan):
                return None
            source = plan['source_id']
            if source in self.sessions:
                return None
            with self.store.db() as db:
                old = _read(db, source)
                # Includes another collector instance in this process, and any
                # still-live plan left by a worker whose lock has not exited.
                active = db.execute("SELECT 1 FROM plans p JOIN runs r ON r.id=p.active_run "
                    "WHERE json_extract(p.document,'$.source_id')=? AND r.status='running' LIMIT 1", (source,)).fetchone()
            if active or (not force and (old.get('phase') == 'blocked' or old.get('retry_at', 0) > self.store.clock())):
                return None
            if source_readiness(source)['state'] != 'ready':
                return None
            from .browser_jobs import session_state
            if not force and session_state(self.store, source).get('state') in {'expired', 'blocked'}:
                return None
            run_id = self.store.claim_plan(plan_id, force=force or retry_due(self.store, plan, old))
            if run_id is None:
                return None

            def reserve():
                if not admission_allowed(self.store, 'collection'):
                    raise FetchError('paused')
                if self.collector._stopping.is_set():
                    raise FetchError('worker_stopped')
                self.store.heartbeat()
                if not self.store.reserve_request(plan_id, run_id):
                    raise FetchError('request_blocked')
                return True

            try:
                original = self.collector._build_fetcher(source, SOURCE_CONFIGS[source], reserve)
                original.stop_event = self.collector._stopping
            except Exception:
                self.store.finish_run(plan_id, run_id, 'failed', 'source_fetcher_unavailable', 0)
                _save(self.store, source, phase='idle', last_reason='source_fetcher_unavailable',
                      plan_id=plan_id, run_id=run_id, retry_at=self.store.clock() + 60)
                return None
            class Guarded:
                def get(_, url, *, image=False):
                    if not admission_allowed(self.store, 'collection'):
                        raise FetchError('paused')
                    if self.collector._stopping.is_set():
                        raise FetchError('worker_stopped')
                    from .collection_tasks import _active_owner
                    from .store import Conflict
                    try:
                        with self.store.db() as db:
                            _active_owner(db, {'kind': 'plan_run', 'plan_id': plan_id, 'run_id': run_id,
                                'source_id': source, 'actor': 'collector'}, self.store.clock())
                    except Conflict:
                        raise FetchError('paused') from None
                    return original.get(url, image=image)
            session = Session(self.collector, plan, run_id, Guarded(), self.min_free)
            session.recover_only = cloud_plan_recovery_pending(self.store, plan)
            self.sessions[source] = session
            record_plan_turn(self.store, plan)
            # Always start with execution/reconciliation. Empty recovery yields
            # discovery; a restart never refetches a durable candidate first.
            self._schedule(session, 'execute')
            return session

    def _schedule(self, session, phase):
        _save(self.store, session.source, phase=phase, plan_id=session.plan['id'], run_id=session.run_id,
              queued=True, lane_limit=2, pending_candidates=_pending_count(self.store, session.plan['id']))
        future = self.pool.submit(self._stage, session, phase)
        future.add_done_callback(lambda result: self._completed(session, result))

    def _stage(self, session, phase):
        _save(self.store, session.source, phase=phase, queued=False)
        if self.collector._stopping.is_set():
            return {'finish': True, 'status': 'stopped', 'reason': 'worker_stopped'}
        try:
            return session.execute() if phase == 'execute' else session.discover()
        except FetchError as error:
            from .collection import public_fetch_reason
            code = error.code if error.code in _BLOCKED else public_fetch_reason(error.code,'source_fetch_error')
            return {'finish': True, 'status': 'partial' if session.imported else 'failed', 'reason': code}
        except Exception as error:
            # Never persist raw exception messages, URLs or payloads.
            return {'finish': True, 'status': 'partial' if session.imported else 'failed', 'reason': 'stage_error',
                    'diagnostic': {'phase': phase, 'type': type(error).__name__[:64]}}

    def _completed(self, session, future):
        with _ADMISSION, self.lock:
            try:
                outcome = future.result()
                if not outcome.get('finish') and not self.closed and not self.collector._stopping.is_set():
                    self._schedule(session, outcome['phase'])
                    return
                reason = outcome.get('reason', 'worker_stopped')
                status = outcome.get('status', 'stopped')
                from .collection import explain
                message = {'drained': '本轮已持久化的图片任务已处理，项目完整性仍按来源证据判断。',
                    'recovery_pending': '已有图片任务仍待处理或对账，保留队列后稍后继续。',
                    'run_image_budget': '本轮图片任务预算已用完，未完成任务已保留。',
                    'source_quota': '来源新增图片额度已用完，已有任务与回执保留。',
                    'quality_rejections': '部分图片未通过质量检查，拒绝证据已保留。',
                    'discovery_partial': '部分项目未完成发现，已有候选已持久化。',
                    'stage_error': '来源阶段未完成，已保留检查点供恢复。'}.get(reason, explain(reason))
                diagnostic = outcome.get('diagnostic')
                if reason == 'discovery_partial' and session.discovery_counts:
                    counts = ', '.join(f'{code}={count}' for code, count in sorted(session.discovery_counts.items()))
                    message += f' 本轮记录：{counts}。'
                if diagnostic:
                    stage = '项目发现' if diagnostic['phase']=='discover' else '图片处理'
                    message = f"{stage}阶段异常（{diagnostic['type']}），已保留检查点。"
                self.store.finish_run(session.plan['id'], session.run_id, status, message, session.imported)
                with self.store.db() as db:
                    prior = _read(db, session.source)
                failures = min(10, prior.get('failures', 0) + 1) if status != 'ok' else 0
                delay = min(3600, 60 * 2 ** max(0, failures - 1)) if failures else 0
                state = _save(self.store, session.source, phase='blocked' if reason in _BLOCKED else 'idle',
                    queued=False, failures=failures, last_reason=reason, last_status=status, last_diagnostic=diagnostic,
                    discovery_counts=dict(session.discovery_counts),
                    retry_at=self.store.clock() + delay, imported=session.imported,
                    pending_candidates=_pending_count(self.store, session.plan['id']))
                session.result = {'run_id': session.run_id, 'status': status, 'reason': message, 'reason_code': reason,
                    'imported': session.imported, 'projects_discovered': session.projects, 'executor': 'cloud-stages-v1',
                    'source_state': state, 'attempted_images': _claims(self.store, session.plan['id'], session.run_id)}
                self.completed.append(session.result)
            except Exception:
                # The stage has returned, but final persistence is uncertain.
                # Keep source ownership fenced and expose a safe failure; do not
                # reclaim a possibly-live Store run or leak driver diagnostics.
                session.result = {'run_id': session.run_id, 'status': 'failed',
                    'reason': '阶段收尾状态尚未确认，已保留来源占用以避免重复执行。',
                    'reason_code': 'stage_checkpoint_unavailable', 'imported': session.imported}
                session.done.set()
                self.collector._wake.set()
                return
            finally:
                # Only reached after stage completion; never on a live timeout.
                if session.result is not None and session.result['reason_code'] != 'stage_checkpoint_unavailable':
                    self.sessions.pop(session.source, None)
                    session.done.set()
                self.collector._wake.set()

    def poll(self):
        with self.lock:
            results, self.completed = self.completed, []
            return results

    def run_sync(self, plan_id, *, force=False):
        session = self.submit(plan_id, force=force)
        if session is None:
            return None
        session.done.wait()
        with self.lock:
            self.completed = [r for r in self.completed if r['run_id'] != session.run_id]
        return session.result

    def close(self):
        with self.lock:
            self.closed = True
        self.pool.shutdown(wait=True, cancel_futures=False)
