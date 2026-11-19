"""Bounded process-safe execution slots, task ownership and result writer.

OS locks are liveness authority; journal tokens/expiry are durable attempts.
No provider calls, quota bypass, or retry of unknown requests in this module.
"""
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import re
import time

from omnisignal.knowledge.release import _lock, KnowledgeError


@dataclass
class Claim:
    job: dict
    asset: dict
    provider: object
    image: bytes | None
    reconciling: bool
    attempt: dict


def try_lock(root):
    stack = ExitStack()
    try:
        stack.enter_context(_lock(root))
        return stack
    except KnowledgeError:
        stack.close()
        return None


def dual_owner_active(root):
    """Keep current single-worker mode from recovering a live dual owner.

Unmodified older binaries still require the deployment no-mixed-owner gate.
The caller holds the old scheduler lock, so a new dual claim cannot race it.
"""
    with ExitStack() as held:
        for index in range(2):
            slot = try_lock(root / '.analysis-concurrency-v1' / 'slots' / str(index))
            if slot is None:
                return True
            held.enter_context(slot)
        return False


class Coordinator:
    def __init__(self, service):
        self.service = service
        self.root = service.store.root / '.analysis-concurrency-v1'
        self.root.mkdir(mode=0o700, exist_ok=True)

    def task_lock(self, job_id):
        if not re.fullmatch(r'[a-f0-9]{32}', job_id):
            raise ValueError('invalid_analysis_task_id')
        return try_lock(self.root / 'tasks' / job_id)

    @contextmanager
    def serial_stage(self, name):
        began = time.monotonic()
        lock = None
        while lock is None:
            lock = try_lock(self.root / name)
            if lock is None:
                if time.monotonic()-began > 20:
                    raise TimeoutError('analysis_serial_stage_busy')
                time.sleep(.02)
        with lock:
            yield time.monotonic()-began

    def writer(self):
        return self.serial_stage('writer')

    def run(self):
        slot = None
        for index in range(2):
            slot = try_lock(self.root / 'slots' / str(index))
            if slot is not None:
                break
        if slot is None:
            return None
        with slot:
            recovered, blocked = self.recover()
            if recovered is not None:
                return recovered
            if blocked or self.service.provider is None:
                return None
            scheduler = try_lock(self.service.store.root / '.analysis-worker')
            if scheduler is None:
                return None
            task = None
            with scheduler:
                from .pipeline_control import admission_allowed
                allow_new = admission_allowed(self.service.store, 'analysis')
                with self.service.store.db() as db:
                    rows = db.execute("SELECT id FROM analysis_jobs WHERE (status='queued' AND ?=1 AND next_poll_at<=?) OR "
                        "(status='waiting_remote' AND next_poll_at<=?) ORDER BY created_at,id LIMIT 100",
                        (int(allow_new), time.time(), time.time())).fetchall()
                for row in rows:
                    # A damaged/staged prior attempt is never a new submission.
                    if self.service.journal.path(row['id']).exists():
                        continue
                    task = self.task_lock(row['id'])
                    if task is not None:
                        job_id = row['id']
                        break
            if task is None:
                return None
            with task:
                # Decode/resize outside SQLite and the scheduling critical section.
                from omnisignal.knowledge.resource_control import ResourceBlocked
                try:
                    with self.serial_stage('image-preparation'):
                        prepared = self.service._prepare_image(job_id)
                except ResourceBlocked as error:
                    self.service._resource_deferred(error, job_id)
                    return None
                if self.service._stop.is_set():
                    return None  # Unclaimed work remains queued during shutdown.
                scheduler = try_lock(self.service.store.root / '.analysis-worker')
                if scheduler is None:
                    return None
                with scheduler:
                    claim = self.service._claim_locked(job_id, prepared)
                if isinstance(claim, Claim):
                    return self.service._execute_claim(claim)
                return claim

    def recover(self):
        """Recover available owners; at most two unresolved attempts admit work."""
        pending = 0
        for job_id in self.service.journal.pending():
            task = self.task_lock(job_id)
            if task is None:
                # Active work is already bounded by execution slots.
                continue
            with task:
                try:
                    record = self.service.journal.read(job_id)
                except OSError:
                    return None, True
                except (ValueError, KeyError, TypeError):
                    pending += 1
                    continue
                result, blocked = self.service._recover_journal_locked([job_id], propagate_system_errors=True)
                if result is not None:
                    return result, False
                if blocked and record and record['phase'] == 'ready':
                    # A known result unable to commit is backpressure, not
                    # permission to buy another result while storage is faulty.
                    return None, True
                pending += bool(blocked)
        return None, pending >= 2
