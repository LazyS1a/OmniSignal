"""One process-safe heavy-image slot; admission protects new work, never recovery.

All workbench callers must use the same persistent root. This is a cooperative
reservation, not a memory limit: uninstrumented code can still allocate memory.
No SQLite connection, network request or model wait belongs inside this scope.
"""
from contextlib import contextmanager, ExitStack
from contextvars import ContextVar
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time

MIB = 1024 * 1024
RESERVATION_BYTES = 256 * MIB
RECOVERY_HEADROOM_BYTES = 128 * MIB
MIN_DECODE_BYTES = 64 * MIB
MIN_DISK_BYTES = 512 * MIB
RECOVERY_SECONDS = 30
_local = threading.local()
_root = ContextVar('omni_image_resource_root', default=None)
_on_memory_pressure = ContextVar('omni_image_idle_page_reclaim', default=None)
_admission_wait = ContextVar('omni_publication_admission_wait', default=None)


@contextmanager
def resource_scope(root, *, on_memory_pressure=None, admission_deadline=None,
                   admission_attempt_deadline=None, admission_wait_metrics=None):
    """Carry a root and optional best-effort reclaimer; neither grants admission.

    Only the publication child opts in. A nested/default scope disables the
    callback until it exits; unrelated analysis/collection must not inherit it.
    The callback must not decode or acquire another slot, and failures must not
    be interpreted as successful reclamation.
    """
    waiting = admission_deadline is not None or admission_attempt_deadline is not None
    if waiting and (on_memory_pressure is None or any(
            type(value) not in (int, float) or not math.isfinite(value)
            for value in (admission_deadline, admission_attempt_deadline))):
        raise ResourceBlocked('invalid_admission_deadline')
    if admission_wait_metrics is not None and not isinstance(admission_wait_metrics, dict):
        raise ResourceBlocked('invalid_admission_metrics')
    metrics = admission_wait_metrics if admission_wait_metrics is not None else {}
    if waiting:
        metrics.update(wait_count=0, wait_seconds=0.0, last_reason=None, deadline_exhausted=False)
    token = _root.set(Path(root).resolve())
    reclaim_token = _on_memory_pressure.set(on_memory_pressure)
    wait_token = _admission_wait.set((admission_deadline, admission_attempt_deadline, metrics) if waiting else None)
    try:
        yield
    finally:
        _admission_wait.reset(wait_token)
        _on_memory_pressure.reset(reclaim_token)
        _root.reset(token)


def current_root():
    return _root.get()


def estimate_decode_bytes(width, height):
    """Budget for decode plus RGB/RGBA transformations; not a hard allocation cap."""
    if type(width) is not int or type(height) is not int or not 0 < width * height <= 40_000_000 or min(width, height) <= 0:
        raise ResourceBlocked('image_dimensions_untrusted')
    return width * height * 12 + 32 * MIB


class ResourceBlocked(RuntimeError):
    def __init__(self, reason, *, observation=None):
        self.reason = reason
        # Numeric admission evidence only: never retain image bytes, paths,
        # caller objects or the complete mutable observation.
        self.observation = None if observation is None else {
            key: observation.get(source) for key, source in (
                ('required_bytes', 'reservation_bytes'),
                ('available_bytes', 'memory_available_bytes'),
                ('recovery_headroom_bytes', 'recovery_headroom_bytes'),
                ('memory_used_bytes', 'memory_used_bytes'),
                ('memory_limit_bytes', 'memory_limit_bytes'),
                ('disk_free_bytes', 'disk_free_bytes'))}
        super().__init__('resource_blocked:' + reason)


def _darwin_memory():
    """Estimate host headroom from free and inactive pages, excluding swap."""
    try:
        def sample(*args):
            return subprocess.check_output(
                args, text=True, stderr=subprocess.DEVNULL, timeout=2, env={"LC_ALL": "C"}
            )

        total = int(sample("/usr/sbin/sysctl", "-n", "hw.memsize"))
        stats = sample("/usr/bin/vm_stat")
        page = re.search(r"page size of (\d+) bytes", stats)
        counts = dict(re.findall(r"^Pages (free|inactive):\s*(\d+)\.\s*$", stats, re.MULTILINE))
        if page and int(page[1]) > 0 and total > 0:
            headroom = (int(counts["free"]) + int(counts["inactive"])) * int(page[1])
            if 0 <= headroom <= total:
                return total, total - headroom, headroom, "darwin_vm_stat"
    except (OSError, subprocess.SubprocessError, KeyError, ValueError):
        pass
    return None, None, None, "unknown"


def _memory():
    """Finite cgroup v2 budget when available; host fallback only outside it."""
    cg = Path('/sys/fs/cgroup')
    if (cg / 'memory.max').exists():
        try:
            maximum = int((cg / 'memory.max').read_text().strip())
            used = int((cg / 'memory.current').read_text().strip())
            if maximum > 0 and used >= 0:
                return maximum, used, max(0, maximum-used), 'cgroup_v2'
        except (OSError, ValueError):
            return None, None, None, 'unknown_cgroup_budget'
    if sys.platform == "darwin":
        return _darwin_memory()
    if os.name == 'nt':
        try:
            import ctypes
            class Memory(ctypes.Structure):
                _fields_ = [('length', ctypes.c_ulong), ('load', ctypes.c_ulong)] + [
                    (name, ctypes.c_ulonglong) for name in ('total', 'available', 'page_total', 'page_available', 'virtual_total', 'virtual_available', 'extended')]
            info = Memory(); info.length = ctypes.sizeof(info)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(info)):
                return info.total, info.total-info.available, info.available, 'windows_host'
        except (OSError, AttributeError):
            pass
    # Do not infer a container's budget from host MemAvailable.
    return None, None, None, 'unknown'


def _state_path(root):
    return Path(root) / '.resource-control-v1' / 'protection.json'


def _read_state(root):
    try:
        state = json.loads(_state_path(root).read_text())
        if not isinstance(state, dict):
            raise ValueError()
        if state and (set(state) != {'reason', 'blocked_at', 'healthy_since'}
                      or not isinstance(state['reason'], str) or not state['reason']
                      or not isinstance(state['blocked_at'], (int, float)) or not math.isfinite(state['blocked_at'])
                      or (state['healthy_since'] is not None and
                          (not isinstance(state['healthy_since'], (int, float)) or not math.isfinite(state['healthy_since'])))):
            raise ValueError()
        return state
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        raise ResourceBlocked('protection_state_unreadable') from None


def _write_state(root, state):
    try:
        _write_state_atomic(root, state)
    except OSError:
        raise ResourceBlocked('protection_state_unwritable') from None


def _write_state_atomic(root, state):
    path = _state_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.tmp')
    with temporary.open('w', encoding='utf-8') as stream:
        os.chmod(temporary, 0o600)
        json.dump(state, stream)
        stream.flush(); os.fsync(stream.fileno())
    os.replace(temporary, path)


def snapshot(root, *, required_bytes=RESERVATION_BYTES):
    maximum, used, available, basis = _memory()
    try:
        disk = shutil.disk_usage(Path(root))
        disk_free = disk.free
    except OSError:
        disk_free = None
        disk = None
    try:
        state = _read_state(root)
        state_error = None
    except ResourceBlocked as exc:
        state = {}; state_error = exc.reason
    reason = ('memory_observation_unknown' if available is None else
              'memory_headroom_low' if available < MIN_DECODE_BYTES+RECOVERY_HEADROOM_BYTES else
              'disk_observation_unknown' if disk_free is None else
              'disk_headroom_low' if disk_free < MIN_DISK_BYTES else None)
    protection_reason = state_error or reason or state.get('reason')
    return {'memory': {'current_bytes': used, 'limit_bytes': maximum, 'headroom_bytes': available, 'basis': basis},
            'disk': {'free_bytes': disk_free, 'total_bytes': getattr(disk, 'total', None)},
            'cpu': {'percent': None, 'basis': 'not_sampled'},
            'protection': {'blocked': bool(protection_reason), 'reason': protection_reason,
                           'healthy_since': state.get('healthy_since'), 'recovery_seconds': RECOVERY_SECONDS},
            'memory_limit_bytes': maximum, 'memory_used_bytes': used,
            'memory_available_bytes': available, 'memory_basis': basis,
            'disk_free_bytes': disk_free, 'cpu_percent': None,
            'cpu_basis': 'not_sampled', 'decode_slots': 1,
            'reservation_bytes': required_bytes, 'recovery_headroom_bytes': RECOVERY_HEADROOM_BYTES,
            'minimum_disk_bytes': MIN_DISK_BYTES, 'recovery_seconds': RECOVERY_SECONDS,
            'pressure_reason': reason, 'protection_reason': state_error or state.get('reason'),
            'task_budget_reason': ('task_memory_budget' if available is not None and available < required_bytes+RECOVERY_HEADROOM_BYTES else None),
            'healthy_since': state.get('healthy_since'), 'observed_at': time.time()}


def image_work_memory_block(root):
    """Use the same cgroup headroom floor as the decode slot before claiming work."""
    _, _, available, basis = _memory()
    if basis != 'cgroup_v2':
        return None
    if available < MIN_DECODE_BYTES + RECOVERY_HEADROOM_BYTES:
        return 'memory_headroom'
    try:
        state = _read_state(root)
    except ResourceBlocked:
        return None  # the decode slot still enforces its own persisted state
    since = state.get('healthy_since')
    # The first healthy decode-slot check starts the cooldown. The gate cannot
    # block that check when no healthy sample has been recorded yet.
    if state.get('reason') == 'memory_headroom_low' and since is not None:
        if 0 <= time.time() - since < RECOVERY_SECONDS:
            return 'resource_recovery_cooldown'
    return None


@contextmanager
def image_slot(root, stage, *, required_bytes=RESERVATION_BYTES, wait_seconds=0):
    """Optional publication-only waiting surrounds admission, never the body.

    The publication scope supplies the original wall-clock deadline and this
    attempt's monotonic deadline. Failed admissions release the OS slot before
    sleeping so smaller images may proceed. No default caller gains retries.
    """
    if type(wait_seconds) not in (int, float) or not math.isfinite(wait_seconds) or not 0 <= wait_seconds <= 2:
        raise ResourceBlocked('invalid_wait_budget')
    policy = _admission_wait.get() if current_root() == Path(root).resolve() and stage == 'release' else None
    if policy is None:
        with _image_slot_once(root, stage, required_bytes=required_bytes, wait_seconds=wait_seconds):
            yield
        return
    original_deadline, attempt_deadline, metrics = policy
    last_observation = None
    while True:
        remaining = min(original_deadline-time.time(), attempt_deadline-time.monotonic())
        if remaining <= 0:
            metrics['deadline_exhausted'] = True
            raise ResourceBlocked('publication_admission_deadline', observation=last_observation)
        admitted = ExitStack()
        try:
            # No slot polling here: our bounded sleep happens after releasing it.
            admitted.enter_context(_image_slot_once(root, stage, required_bytes=required_bytes,
                                                    wait_seconds=0))
        except ResourceBlocked as exc:
            admitted.close()
            if exc.reason not in {'task_memory_budget', 'decode_slot_busy'}:
                raise
            if exc.reason == 'task_memory_budget':
                evidence = exc.observation
                fields = ('required_bytes', 'available_bytes', 'recovery_headroom_bytes',
                          'memory_used_bytes', 'memory_limit_bytes', 'disk_free_bytes')
                if (not isinstance(evidence, dict) or any(
                        type(evidence.get(key)) not in (int, float)
                        or not math.isfinite(evidence[key]) or evidence[key] < 0 for key in fields)
                        or evidence['required_bytes'] != required_bytes
                        or evidence['memory_limit_bytes'] <= 0
                        or evidence['recovery_headroom_bytes'] != RECOVERY_HEADROOM_BYTES
                        or evidence['disk_free_bytes'] < MIN_DISK_BYTES
                        or evidence['available_bytes'] >= required_bytes+RECOVERY_HEADROOM_BYTES):
                    # A callback merely naming a retryable reason is not proof
                    # of a measured, recoverable task-budget shortage.
                    raise
            metrics['last_reason'] = exc.reason
            # ResourceBlocked stores a compact, differently named observation.
            # Preserve its evidence through deadline expiry without widening it.
            if exc.observation is not None:
                last_observation = {
                    'reservation_bytes': exc.observation['required_bytes'],
                    'memory_available_bytes': exc.observation['available_bytes'],
                    'recovery_headroom_bytes': exc.observation['recovery_headroom_bytes'],
                    'memory_used_bytes': exc.observation['memory_used_bytes'],
                    'memory_limit_bytes': exc.observation['memory_limit_bytes'],
                    'disk_free_bytes': exc.observation['disk_free_bytes']}
            remaining = min(original_deadline-time.time(), attempt_deadline-time.monotonic())
            if remaining <= 0:
                continue
            delay = min(1.0 if exc.reason == 'task_memory_budget' else 0.1, remaining)
            metrics['wait_count'] += 1
            began = time.monotonic()
            try:
                time.sleep(delay)
            finally:
                metrics['wait_seconds'] += max(0.0, time.monotonic()-began)
        except BaseException:
            admitted.close()
            raise
        else:
            if min(original_deadline-time.time(), attempt_deadline-time.monotonic()) <= 0:
                admitted.close()
                metrics['deadline_exhausted'] = True
                raise ResourceBlocked('publication_admission_deadline', observation=last_observation)
            # Deliberately outside the admission exception handler. Retrying an
            # exception from a caller's decode/body would replay expensive work.
            try:
                yield
            finally:
                admitted.close()
            return


@contextmanager
def _image_slot_once(root, stage, *, required_bytes=RESERVATION_BYTES, wait_seconds=0):
    """Bounded admission. Nested use on the same thread/root shares its slot.

    On pressure a persisted latch requires a *subsequent* healthy observation
    after a stable window. Manual pause state is deliberately never touched.
    OS locks release on process death; a stale latch only delays new work.
    """
    from .release import _lock, KnowledgeError
    if type(required_bytes) is not int or required_bytes <= 0:
        raise ResourceBlocked('invalid_reservation')
    if type(wait_seconds) not in (int, float) or not math.isfinite(wait_seconds) or not 0 <= wait_seconds <= 2:
        raise ResourceBlocked('invalid_wait_budget')
    root = Path(root).resolve()
    key = str(root)
    held = getattr(_local, 'held', {})
    if key in held:
        if required_bytes > held[key]:
            raise ResourceBlocked('nested_reservation_exceeded')
        yield
        return
    deadline = time.monotonic() + wait_seconds
    while True:
        lock = ExitStack()
        try:
            lock.enter_context(_lock(root / '.resource-control-v1' / 'decode-slot'))
            break
        except KnowledgeError:
            lock.close()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ResourceBlocked('decode_slot_busy') from None
            time.sleep(min(.025, remaining))
        except OSError:
            lock.close()
            raise ResourceBlocked('reservation_unavailable') from None
    with lock:
        observation = snapshot(root, required_bytes=required_bytes)
        state = _read_state(root)
        reclaim = _on_memory_pressure.get()
        if (reclaim is not None and current_root() == root and not state.get('reason')
                and observation['task_budget_reason'] == 'task_memory_budget'
                and observation['pressure_reason'] in (None, 'memory_headroom_low')
                and observation['disk_free_bytes'] is not None
                and observation['disk_free_bytes'] >= MIN_DISK_BYTES):
            # Still own the shared OS slot. Never trust a trim return value or
            # alter the budget: one fresh observation must pass every guard.
            # Unexpected callback errors propagate; unknown is never healthy.
            reclaim()
            observation = snapshot(root, required_bytes=required_bytes)
            state = _read_state(root)
        now = time.time()
        reason = observation['pressure_reason']
        if reason:
            _write_state(root, {'reason': reason, 'blocked_at': now, 'healthy_since': None})
            raise ResourceBlocked(reason, observation=observation)
        if state.get('reason'):
            since = state.get('healthy_since')
            if not isinstance(since, (float, int)) or since > now:
                state['healthy_since'] = now
                _write_state(root, state)
                raise ResourceBlocked('resource_recovery_cooldown', observation=observation)
            if now-since < RECOVERY_SECONDS:
                raise ResourceBlocked('resource_recovery_cooldown', observation=observation)
            _write_state(root, {})
        # An unusually large image is a per-task deferral. Do not reset a
        # shared protection latch and starve smaller images on every retry.
        if observation['task_budget_reason']:
            raise ResourceBlocked(observation['task_budget_reason'], observation=observation)
        _local.held = {**held, key: required_bytes}
        try:
            yield
        finally:
            _local.held = held
