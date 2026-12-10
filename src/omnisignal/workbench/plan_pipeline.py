"""Local plan-run gateway for the existing durable collector pipeline.

No scheduler, external leases or provider calls. The caller owns the live plan
run and the original budgeted fetcher. All business writes use Store/kernel.
"""
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3

from . import collection_tasks as tasks
from . import quota_admission
from .collector_pipeline import CollectorPipeline, GatewayError, _validate_static_image
from .collector_spool import Spool, Backpressure
from .project_manifest import candidate_key, observe_cloud_article, reconcile
from .store import Conflict


class PlanGateway:
    supported_sources = tasks.PLAN_SOURCES

    def __init__(self, store, plan_id, run_id, source_id, *, check_claim=None):
        if source_id not in self.supported_sources:
            raise ValueError('unsupported_plan_source')
        self.store = store
        self.owner = {'kind': 'plan_run', 'plan_id': plan_id, 'run_id': run_id,
                      'source_id': source_id, 'actor': 'collector'}
        self.check_claim = check_claim

    def _source(self, source):
        if source != self.owner['source_id']:
            raise GatewayError('plan_source_mismatch')

    def active(self, source):
        self._source(source)
        try:
            with self.store.db() as db:
                tasks._active_owner(db, self.owner, self.store.clock())
            return True
        except (Conflict, sqlite3.Error):
            return False

    def task(self, source, action, args):
        self._source(source)
        try:
            with self.store.db() as db:
                db.execute('BEGIN IMMEDIATE')
                at = self.store.clock()
                if action == 'register':
                    return tasks.register(db, self.owner, at=at, **args)
                if action == 'claim':
                    # Authenticate the actual plan/run and task owner before
                    # deriving an admission budget or excluding this task's hold.
                    tasks._active_owner(db, self.owner, at)
                    tasks.get_task(db, args['task_id'], self.owner)
                    quota_admission.check_claim(self.store, db, source, args['task_id'])
                    # Optional hooks can add checks in tests, never replace the
                    # mandatory production shared-ledger admission check.
                    if self.check_claim and self.check_claim is not quota_admission.check_claim:
                        self.check_claim(self.store, db, source, args['task_id'])
                    return tasks.claim(db, owner=self.owner, at=at, **args)
                if action == 'checkpoint':
                    return tasks.checkpoint(db, owner=self.owner, at=at, **args)
                if action == 'reconcile':
                    from omnisignal.knowledge.resource_control import image_work_memory_block
                    return tasks.reconcile(db, owner=self.owner, at=at,
                                           reopen=image_work_memory_block(self.store.root) is None, **args)
                raise GatewayError('unsupported_plan_task_action')
        except (Conflict, sqlite3.Error):
            raise GatewayError('plan_task_rejected') from None

    def outcome(self, source, task_id):
        self._source(source)
        try:
            with self.store.db() as db:
                return tasks.outcome(db, task_id, self.owner)
        except (Conflict, sqlite3.Error):
            raise GatewayError('plan_outcome_unavailable') from None

    def upload(self, source, meta, data, context):
        self._source(source)
        metadata = deepcopy(meta)
        metadata.setdefault('collection_evidence', {})['image_sha256'] = hashlib.sha256(data).hexdigest()
        try:
            return self.store.import_asset(metadata, data, actor='collector', deduplicate_images=True,
                collection_task=context,
                collection_plan={k: self.owner[k] for k in ('plan_id', 'run_id')})
        except Exception:
            # The transaction may have committed before an I/O response error.
            # Let the pipeline ask the durable task receipt, never replay here.
            raise GatewayError('plan_import_outcome_unknown') from None


class PlanExecutor:
    """One plan's spool, with one download and one concurrent local import.

    Candidate journals in existing meta survive a crash between task registration
    and spool enqueue. They are independent of legacy ProjectProgress.complete.
    A new run for the SAME plan reuses spool/journal and fences old task attempts.
    """
    def __init__(self, store, plan_id, run_id, source_id, fetcher, *, spool_root=None,
                 min_free=5 * 1024**3, check_claim=None, gateway=None):
        self.store, self.source = store, source_id
        self.gateway = gateway or PlanGateway(store, plan_id, run_id, source_id, check_claim=check_claim)
        self.namespace = hashlib.sha256(plan_id.encode()).hexdigest()
        self.prefix = 'collector.plan-candidate.v1:' + self.namespace + ':'
        self.observation_prefix = 'collector.plan-observation.v1:' + self.namespace + ':'
        self.spool = Spool(Path(spool_root or store.root / 'collector-spool') / self.namespace, min_free=min_free)
        self.fetcher = fetcher
        self.stop_reason = None
        self.pipeline = CollectorPipeline(self.spool, self.gateway, self._download,
                                          downloads=1, uploads=1, per_source=1, queue_size=2, validate_image=self._validate_image)

    def _download(self, candidate):
        from omnisignal.knowledge.curation import inspect_image
        from omnisignal.knowledge.design_collection import FetchError
        from omnisignal.knowledge.release import KnowledgeError
        from .automatic_sources import SourceFailure
        try:
            data = self.fetcher.get(candidate['meta']['source_image_url'], image=True)
        except FetchError as error:
            # Original fetcher enforces robots, pause, rate and request budgets.
            from .collection import public_fetch_reason
            if error.code == 'image_response_too_large':
                raise SourceFailure('response_too_large') from None
            self.pipeline.pause()
            self.stop_reason = {'robots_denied': 'robots_denied', 'http_401': 'access_denied',
                'http_403': 'access_denied', 'http_429': 'rate_limited',
                'budget_exhausted': 'request_budget', 'paused': 'paused',
                'worker_stopped': 'paused', 'plan_paused': 'paused'}.get(error.code, public_fetch_reason(error.code,'source_fetch_stopped'))
            raise GatewayError('plan_fetch_stopped') from None
        yield data

    def _validate_image(self, data):
        from omnisignal.knowledge.curation import inspect_image
        from omnisignal.knowledge.release import KnowledgeError
        from .automatic_sources import SourceFailure
        # Retain cloud quality checks (320px and aspect ratio), not just the
        # generic pipeline's broad decoding checks. SHA dedup is still Store's.
        try:
            inspect_image(data, set())
        except KnowledgeError as error:
            # small_or_banner is raised only AFTER successful image decode.
            # Generic decode/spool errors might instead be a challenge/response
            # fault, so those remain blocking and are not quality-isolated.
            if str(error) == 'small_or_banner':
                raise SourceFailure('invalid_image') from None
            raise

    def _save(self, key, value):
        with self.store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                       (key, json.dumps(value, separators=(',', ':'), ensure_ascii=True)))

    def _journal(self, *, pending_only=False):
        with self.store.db() as db:
            query = 'SELECT key,value FROM meta WHERE key LIKE ?'
            if pending_only:
                query += " AND json_extract(value,'$.state')='pending'"
            # Keys are stable hashes; old rows are retained, not erased on run end.
            return [(r['key'], json.loads(r['value'])) for r in db.execute(query, (self.prefix + '%',))]

    def _enqueue(self, key, entry):
        task_id = self.pipeline.enqueue(self.source, meta=entry['meta'],
            image_identity=entry['candidate_key'],
            identity_version='plan-url-v1:' + self.namespace[:24],
            image_candidate={'url': entry['meta']['source_image_url'], 'basis': 'project-detail'})
        if entry.get('task_id') != task_id:
            entry['task_id'] = task_id
            self._save(key, entry)
        return task_id

    def _restore(self):
        if not self.gateway.active(self.source):
            return
        for key, entry in self._journal(pending_only=True):
            try:
                self._enqueue(key, entry)
            except Backpressure:
                break

    def _reclassify_cached_animation(self, task_id, proof):
        """Refine only an old, proven pre-upload failure using existing bytes.

        No task retry, download, generation change or receipt is performed.
        Unknown uploads and unverified/corrupt spool blobs remain blocking.
        """
        from PIL import Image
        from .automatic_sources import SourceFailure
        if (proof.get('status') != 'failed' or proof.get('receipt') is not None
                or 'receipt' not in proof or proof.get('ever_upload_started') is not False):
            return
        with self.spool.runner():
            with self.spool.db() as db:
                raw = db.execute('SELECT * FROM jobs WHERE task_id=?', (task_id,)).fetchone()
            if raw is None:
                return
            row = dict(raw)
            if (row['source'] != self.source or row['state'] != 'blocked'
                    or row['error'] != 'invalid_spool_or_image'):
                return
            try:
                data = self.spool.cached(row)  # exact size and SHA verification
                if data is None:
                    return
                with self.pipeline.decode_lock:
                    _validate_static_image(data)
            except SourceFailure as error:
                if str(error) != 'unsupported_image':
                    return
            except (ValueError, OSError, Image.DecompressionBombError):
                return
            else:
                return  # static images do not prove the historical fault
            with self.spool.db() as db:
                db.execute('BEGIN IMMEDIATE')
                db.execute("UPDATE jobs SET error='unsupported_image' WHERE task_id=? AND source=? "
                           "AND state='blocked' AND error='invalid_spool_or_image' AND sha=? AND size=?",
                           (task_id, self.source, row['sha'], row['size']))

    def _sync(self):
        records, phases, created = {}, {}, 0
        with self.spool.db() as db:
            digests = dict(db.execute('SELECT task_id,sha FROM jobs WHERE source=?', (self.source,)))
        for key, entry in self._journal():
            task_id = entry.get('task_id')
            if not task_id:
                continue
            outcome = self.gateway.outcome(self.source, task_id)
            try:
                receipt = tasks.confirmed_import(outcome, task_id, self.source, digests.get(task_id))
                status = outcome['status']
            except tasks.ReceiptMismatch:
                self.spool.hold_mismatched_receipt(task_id)
                receipt, status = None, 'receipt_mismatch'
            phases[status] = phases.get(status, 0) + 1
            record = {'source_id': self.source, 'project_id': entry['meta']['project_id'],
                      'candidate_key': entry['candidate_key'], 'state': 'observed'}
            if receipt is not None:
                record.update(state='verified', image_sha256=receipt['image_sha'],
                              receipt_id=task_id, relationship_confirmed=True)
                if entry['state'] != 'done':
                    created += int(receipt['created'])
                    entry['state'] = 'done'
                    self._save(key, entry)
            elif status in {'uploading', 'reconciling'}:
                with self.store.db() as db:
                    row = tasks.get_task(db, task_id, self.gateway.owner)
                record.update(state='upload_unknown', image_sha256=row['image_sha'])
            elif status in {'failed', 'cancelled'}:
                record.update(state='rejected', reason='task_' + status)
                if status == 'failed':
                    with self.store.db() as db:
                        actions = {r['action'] for r in db.execute(
                            'SELECT action FROM collection_task_events WHERE task_id=?', (task_id,))}
                    # Inspect every generation. Missing failure evidence is not
                    # sufficient proof that this is a pre-upload terminal task.
                    proof = {**outcome, 'ever_upload_started': 'failed' not in actions or
                             bool(actions & {'uploading', 'reconciling', 'committed', 'duplicate'})}
                    self._reclassify_cached_animation(task_id, proof)
                    if self.spool.reject(task_id, proof):
                        record['reason'] = 'confirmed_preupload_image_quality'
                        if entry['state'] != 'rejected':
                            entry['state'] = 'rejected'
                            self._save(key, entry)
            elif status == 'staged':
                with self.store.db() as db:
                    row = tasks.get_task(db, task_id, self.gateway.owner)
                record.update(state='downloaded', image_sha256=row['image_sha'])
            records.setdefault(record['project_id'], []).append(record)
        return records, phases, created

    def recover(self, *, max_images=20):
        """Drain persisted work before any source discovery; no cursor updates."""
        if type(max_images) is not int or not 1 <= max_images <= 20:
            raise ValueError('invalid_plan_batch_limit')
        self._restore()
        drain = self.pipeline.run_once(sources={self.source}, max_tasks=max_images)
        records, phases, created = self._sync()
        return {'drain': drain, 'phase_counts': phases, 'imported': created, 'records': records,
                'stop_reason': self.stop_reason or (None if self.gateway.active(self.source) else 'paused')}

    def process_article(self, article, document, source_url, project_id, *, max_images=20):
        if type(max_images) is not int or not 1 <= max_images <= 20:
            raise ValueError('invalid_plan_batch_limit')
        from .project_identity import _identity
        from .collection import _image_description
        identity = _identity(self.source, source_url)
        if identity is None or identity[2] != project_id:
            raise ValueError('plan_project_identity_mismatch')
        observed_at = datetime.fromtimestamp(self.store.clock(), timezone.utc).isoformat()
        manifest = observe_cloud_article(source_id=self.source, project_id=project_id,
            observed_at=observed_at, article=article, document=document)
        # Persist the actual observed inventory before tasks or cursor progress.
        self._save(self.observation_prefix + manifest['snapshot_hash'], manifest)
        self._restore()
        existing = dict(self._journal())
        original = {candidate_key(c['url']): c for c in reversed(article['candidates'])}
        for position, candidate in enumerate(manifest['candidates'], start=1):
            key = self.prefix + hashlib.sha256((project_id + '\n' + candidate['key']).encode()).hexdigest()
            if key in existing:
                continue
            meta = {'title': article['title'][:500], 'description': _image_description(article,
                        original[candidate['key']], index=position, total=len(manifest['candidates']))[:20000],
                    'brand': '', 'source_id': self.source, 'project_id': project_id,
                    'source_url': source_url, 'source_image_url': candidate['url'],
                    'collection_evidence': {'basis': 'project-detail', 'source_id': self.source,
                        'page_url': source_url, 'image_url_sha256': candidate['key'],
                        'project_id': project_id, 'native_id': identity[1]}}
            # Spool's JSON limit includes escaped Unicode. Bound only display
            # description; identities and evidence are never silently trimmed.
            while len(json.dumps(meta, ensure_ascii=True).encode()) > 12000 and meta['description']:
                meta['description'] = meta['description'][:len(meta['description']) // 2]
            entry = {'state': 'pending', 'meta': meta, 'candidate_key': candidate['key'], 'task_id': None}
            self._save(key, entry)
            if self.gateway.active(self.source):
                try:
                    self._enqueue(key, entry)
                except Backpressure:
                    pass  # Journal retains unregistered candidate for recovery.
        result = self.recover(max_images=max_images)
        coverage = reconcile(manifest, result['records'].get(project_id, []))
        if result['stop_reason']:
            coverage.update(coverage_state='blocked' if result['stop_reason'] in
                {'robots_denied', 'access_denied', 'rate_limited', 'paused'} else 'partial',
                stop_reason=result['stop_reason'])
        # All selected candidate receipts, not page exhaustion, permit moving
        # this work cursor. Project completeness remains a separate state.
        selected = {c['key'] for c in manifest['candidates']}
        verified = {r['candidate_key'] for r in result['records'].get(project_id, []) if r['state'] == 'verified'}
        snapshot_status = None
        if verified & selected and isinstance(self.gateway, PlanGateway) and self.gateway.active(self.source):
            from .project_snapshots import MAX_CAPTURE_BYTES, register
            from .store import Conflict
            try:
                page = document.decode('utf-8') if isinstance(document, bytes) else document
                if len(page.encode()) > MAX_CAPTURE_BYTES:
                    snapshot_status = 'capture_size_limit'
                else:
                    with self.store.db() as db:
                        case = db.execute('''SELECT c.id,c.revision FROM project_cases c JOIN
                            project_source_projects p ON c.source_project_id=p.id
                            WHERE p.source_id=? AND p.native_project_id=?''', (self.source,identity[1])).fetchone()
                    if case is not None:
                        register(self.store,case['id'],case['revision'],source_url,page,200,'collector',
                                 plan_owner=self.gateway.owner,observation=manifest)
                        snapshot_status = 'recorded'
            except UnicodeError:
                snapshot_status = 'capture_encoding_unsupported'
            except Conflict as error:
                if str(error) != 'project_revision_conflict':
                    raise
                # Keep the project cursor until this capture is recorded against its latest revision.
                raise GatewayError('project_revision_conflict') from error
        quality_rejected = {r['candidate_key'] for r in result['records'].get(project_id, [])
                            if r['state'] == 'rejected' and r.get('reason') == 'confirmed_preupload_image_quality'}
        return {**result, 'manifest': manifest, 'coverage': coverage, 'source_snapshot': snapshot_status,
                'selected_candidates_acquired': bool(selected) and selected <= verified,
                'selected_candidates_resolved': bool(selected) and selected <= verified | quality_rejected,
                'quality_rejected_count': len(selected & quality_rejected),
                'project_complete': coverage['coverage_state'] == 'snapshot_complete'}
