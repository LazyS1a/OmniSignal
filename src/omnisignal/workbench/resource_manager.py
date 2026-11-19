"""Resource admission overlay. Never owns leases, quotas, or business task state.

Executors sample outside their claim transaction, then call admit(db=...) inside
BEGIN IMMEDIATE and enforce proposed_limit against the real ledger. A decision
is not a claim or executor acknowledgment. Preview never samples or writes.
"""
import copy
import hashlib
import json
import math
import sqlite3
from pathlib import Path
import shutil
import socket
import uuid

from .pipeline_control import read_config, STAGES
from .store import encode, require

CONFIG_KEY = 'resource_config_v2'
RUNTIME_KEY = 'resource_runtime_v2'
TTL = 90
MIB = 1024 * 1024
MODES = ('balanced', 'throughput', 'resource_saver', 'maintenance')
LIMITS = {'balanced': 2, 'throughput': 2, 'resource_saver': 1, 'maintenance': 0}
RECOVERY_RESERVE = 128 * MIB
MIN_WORKING_SET = 64 * MIB
DISK_RESERVE = 512 * MIB


def _read(db, key, default):
    row = db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
    return json.loads(row[0]) if row else copy.deepcopy(default)


def _finite(value, minimum=0):
    return type(value) in (int, float) and math.isfinite(value) and value >= minimum


def _runtime(db):
    value = _read(db, RUNTIME_KEY, {})
    require(isinstance(value, dict), 'resource_runtime_invalid')
    if not value:
        return value
    observation, cpu = value.get('observation'), value.get('cpu')
    require(isinstance(observation, dict) and isinstance(cpu, dict), 'resource_runtime_invalid')
    require(all(_finite(observation.get(k)) for k in ('observed_at', 'valid_until'))
            and observation['valid_until'] >= observation['observed_at']
            and isinstance(observation.get('resource_domain_id'), str)
            and observation.get('quality') in ('measured', 'unavailable'), 'resource_runtime_invalid')
    fields = ('memory_current_bytes', 'memory_limit_bytes', 'disk_free_bytes',
              'cpu_quota_cores', 'cpu_usage_usec', 'cpu_throttled_usec', 'cpu_utilization_of_quota')
    require(all(observation.get(k) is None or _finite(observation[k]) for k in fields), 'resource_runtime_invalid')
    require(observation.get('cpu_quota_cores') is None or observation['cpu_quota_cores'] > 0,
            'resource_runtime_invalid')
    require(type(cpu.get('pressured')) is bool and _finite(cpu.get('changed_at'))
            and all(type(cpu.get(k)) is int and cpu[k] >= 0 for k in ('high', 'low')), 'resource_runtime_invalid')
    return value


def _default():
    return {'schema_version': 2, 'revision': 0, 'enabled': False,
            'mode': 'balanced', 'mode_revision': 0, 'maintenance': None,
            'desired': {'analysis_max_inflight': 2}, 'updated_at': None,
            'actor': None, 'reason': None}


def _number(path):
    try:
        return int(path.read_text().strip())
    except (OSError, ValueError):
        return None


def _pairs(path):
    try:
        return {k: int(v) for k, v in (line.split() for line in path.read_text().splitlines())}
    except (OSError, ValueError):
        return {}


def measure_resources(now, disk_path, cgroup_root=Path('/sys/fs/cgroup')):
    """cgroup v2 only; unsupported/unbounded values stay null, never host RAM.

Walk visible ancestors to honor stricter parent CPU quota and memory limits.
Container namespaces may hide ancestors; that limitation is explicit.
"""
    root = Path(cgroup_root)
    group = root
    if root == Path('/sys/fs/cgroup'):
        try:
            relative = next(line[3:] for line in Path('/proc/self/cgroup').read_text().splitlines()
                            if line.startswith('0::'))
            candidate = root / relative.lstrip('/')
            if candidate.is_dir() and '..' not in Path(relative).parts:
                group = candidate
        except (OSError, StopIteration):
            pass
    quotas, memory_limits = [], []
    for parent in (group, *group.parents):
        if parent != root and root not in parent.parents:
            break
        try:
            quota, period = (parent / 'cpu.max').read_text().split()
            if quota != 'max' and int(period) > 0 and int(quota) > 0:
                quotas.append(int(quota) / int(period))
        except (OSError, ValueError):
            pass
        limit = _number(parent / 'memory.max')
        if limit is not None and limit > 0:
            memory_limits.append(limit)
    stat = _pairs(group / 'memory.stat')
    cpu = _pairs(group / 'cpu.stat')
    try:
        disk_free = shutil.disk_usage(disk_path).free
    except OSError:
        disk_free = None
    current = _number(group / 'memory.current')
    domain = hashlib.sha256((socket.gethostname() + ':' + str(group)).encode()).hexdigest()[:20]
    return {'resource_domain_id': domain, 'observed_at': now, 'valid_until': now + TTL,
            'memory_current_bytes': current,
            'memory_limit_bytes': min(memory_limits) if memory_limits else None,
            'memory_anon_bytes': stat.get('anon'), 'memory_file_bytes': stat.get('file'),
            'memory_kernel_bytes': stat.get('kernel'), 'processes': [],
            'process_diagnostics': 'unavailable',
            'cpu_quota_cores': min(quotas) if quotas else None,
            'cpu_usage_usec': cpu.get('usage_usec'), 'cpu_throttled_usec': cpu.get('throttled_usec'),
            'cpu_utilization_of_quota': None, 'cpu_throttled_usec_delta': None,
            'disk_free_bytes': disk_free, 'recovery_reserve_bytes': RECOVERY_RESERVE,
            'database_health': 'unknown',
            'quality': 'measured' if current is not None and memory_limits else 'unavailable',
            'quality_reason': 'visible_cgroup_v2_ancestors_only' if memory_limits else 'finite_cgroup_v2_budget_unavailable'}


class ResourceManager:
    def __init__(self, store, *, sampler=None):
        self.store = store
        self.sampler = sampler or (lambda now: measure_resources(now, Path(store.path).parent))

    def configuration(self, db=None):
        if db is None:
            with self.store.db() as connection:
                return self.configuration(connection)
        config = _read(db, CONFIG_KEY, _default())
        require(isinstance(config, dict), 'resource_config_invalid')
        require(config.get('schema_version') == 2 and config.get('mode') in MODES and type(config.get('enabled')) is bool,
                'resource_config_invalid')
        require(all(type(config.get(k)) is int and config[k] >= 0 for k in ('revision', 'mode_revision')),
                'resource_config_invalid')
        desired = config.get('desired')
        require(isinstance(desired, dict) and set(desired) == {'analysis_max_inflight'}
                and type(desired['analysis_max_inflight']) is int
                and 1 <= desired['analysis_max_inflight'] <= 2, 'resource_config_invalid')
        overlay = config.get('maintenance')
        if config['mode'] == 'maintenance':
            require(isinstance(overlay, dict) and isinstance(overlay.get('maintenance_id'), str)
                    and bool(overlay['maintenance_id']) and overlay.get('previous_mode') in MODES[:-1]
                    and type(overlay.get('pipeline_revision')) is int
                    and type(overlay.get('mode_revision')) is int, 'resource_config_invalid')
        else:
            require(overlay is None, 'resource_config_invalid')
        return config

    def update(self, changes, expected_revision, actor, reason, *, maintenance_id=None):
        """Caller authenticates admin + CSRF; actor is its verified identity."""
        require(isinstance(changes, dict) and changes and set(changes) <= {'enabled', 'mode', 'desired'},
                'resource_changes_invalid')
        require(type(expected_revision) is int, 'resource_revision_invalid')
        require(isinstance(actor, str) and 0 < len(actor) <= 200, 'resource_actor_invalid')
        require(isinstance(reason, str) and 0 < len(reason.strip()) <= 500, 'resource_reason_invalid')
        if 'enabled' in changes:
            require(type(changes['enabled']) is bool, 'resource_enabled_invalid')
        if 'mode' in changes:
            require(changes['mode'] in MODES, 'resource_mode_invalid')
        if 'desired' in changes:
            desired = changes['desired']
            require(isinstance(desired, dict) and set(desired) == {'analysis_max_inflight'}, 'resource_capability_unsupported')
            require(type(desired['analysis_max_inflight']) is int and 1 <= desired['analysis_max_inflight'] <= 2,
                    'resource_analysis_limit_invalid')
        with self.store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            config = self.configuration(db)
            require(config['revision'] == expected_revision, 'resource_revision_conflict')
            before = copy.deepcopy(config)
            manual = read_config(db)
            entering = changes.get('mode') == 'maintenance' and config['mode'] != 'maintenance'
            leaving = config['mode'] == 'maintenance' and changes.get('mode', 'maintenance') != 'maintenance'
            if entering:
                config['maintenance'] = {'maintenance_id': uuid.uuid4().hex, 'entered_at': self.store.clock(),
                    'actor': actor, 'previous_mode': config['mode'], 'previous_desired': copy.deepcopy(config['desired']),
                    'pipeline_revision': manual['revision'], 'mode_revision': config['mode_revision'] + 1}
            if leaving:
                overlay = config['maintenance']
                require(maintenance_id == overlay['maintenance_id'], 'resource_maintenance_conflict')
                # Exit returns to prior mode. Explicit desired edits during maintenance survive.
                changes = dict(changes, mode=overlay['previous_mode'])
                config['maintenance_exit'] = {'manual_configuration_changed': manual['revision'] != overlay['pipeline_revision']}
                config['maintenance'] = None
            elif maintenance_id is not None:
                require(config['maintenance'] is not None and maintenance_id == config['maintenance']['maintenance_id'],
                        'resource_maintenance_conflict')
            if 'mode' in changes and changes['mode'] != config['mode']:
                config['mode_revision'] += 1
            config.update(copy.deepcopy(changes))
            config.update(revision=config['revision'] + 1, updated_at=self.store.clock(), actor=actor, reason=reason.strip())
            db.execute('INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)', (CONFIG_KEY, encode(config)))
            self.store.audit(db, 'resource_manager', actor, 'resource_configuration_changed',
                             {'before': before, 'after': config})
            return config

    def sample(self):
        """Executor heartbeat. Two distinct >=1s windows trigger CPU pressure;
        three low windows + 30s cooldown release it. These are local defaults,
        not production-calibrated performance guarantees.
        """
        now = self.store.clock()
        observation = self.sampler(now)
        with self.store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            previous = _runtime(db)
            old = previous.get('observation', {})
            state = previous.get('cpu', {'pressured': False, 'high': 0, 'low': 0, 'changed_at': now})
            elapsed = now - old.get('observed_at', now)
            if old and 0 <= elapsed < 1:
                return previous  # overlapping heartbeats cannot invent consecutive windows
            same = old.get('resource_domain_id') == observation.get('resource_domain_id')
            if not same:
                state = {'pressured': False, 'high': 0, 'low': 0, 'changed_at': now}
            elif elapsed > TTL or elapsed < 0:
                state.update(high=0, low=0)  # Missing evidence cannot clear pressure.
            quota = observation.get('cpu_quota_cores')
            usage, prior_usage = observation.get('cpu_usage_usec'), old.get('cpu_usage_usec')
            if same and 1 <= elapsed <= TTL and _finite(quota) and quota > 0 and quota == old.get('cpu_quota_cores') and usage is not None and prior_usage is not None and usage >= prior_usage:
                utilization = (usage - prior_usage) / (elapsed * 1_000_000 * quota)
                observation['cpu_utilization_of_quota'] = utilization
                throttled, prior = observation.get('cpu_throttled_usec'), old.get('cpu_throttled_usec')
                if throttled is not None and prior is not None and throttled >= prior:
                    observation['cpu_throttled_usec_delta'] = throttled - prior
                state['high'] = state['high'] + 1 if utilization >= .85 else 0
                state['low'] = state['low'] + 1 if utilization <= .55 else 0
                if not state['pressured'] and state['high'] >= 2:
                    state.update(pressured=True, changed_at=now)
                elif state['pressured'] and state['low'] >= 3 and now - state['changed_at'] >= 30:
                    state.update(pressured=False, changed_at=now)
            else:
                state.update(high=0, low=0)
            observation['database_health'] = 'healthy'  # this very transaction successfully writes
            runtime = {'observation': observation, 'cpu': state}
            db.execute('INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)', (RUNTIME_KEY, encode(runtime)))
            return runtime

    def preview(self, stage='analysis', component='analysis', *, db=None, inflight=False, estimated_peak_bytes=0):
        require(stage in STAGES, 'resource_stage_invalid')
        require(type(estimated_peak_bytes) is int and estimated_peak_bytes >= 0, 'resource_estimate_invalid')
        if inflight:
            return self._safe_decision(stage, component, 'allow', 'inflight_reconciliation_exempt')
        config = None
        try:
            if db is None:
                with self.store.db() as connection:
                    return self.preview(stage, component, db=connection, estimated_peak_bytes=estimated_peak_bytes)
            config = self.configuration(db)
            return self._preview(stage, component, db=db, estimated_peak_bytes=estimated_peak_bytes)
        except (ValueError, TypeError, KeyError, AttributeError, sqlite3.Error):
            if config is not None:
                try:
                    if read_config(db)['stages'][stage]['paused']:
                        return self._safe_decision(stage, component, 'blocked', 'manual_pause', config)
                    if config['mode'] == 'maintenance':
                        return self._safe_decision(stage, component, 'blocked', 'maintenance', config)
                    if not config['enabled']:
                        return self._safe_decision(stage, component, 'allow', 'resource_policy_disabled', config,
                                                   would_reason='resource_runtime_invalid')
                except (ValueError, TypeError, KeyError, AttributeError, sqlite3.Error):
                    pass
            return self._safe_decision(stage, component, 'unknown',
                                       'resource_runtime_invalid' if config else 'resource_config_invalid', config)

    def _safe_decision(self, stage, component, admission, reason, config=None, *, would_reason=None):
        limit = 2 if stage == 'analysis' else (4 if stage == 'collection' and component == 'cloud' else 1)
        return {'stage': stage, 'component': component, 'resource_domain_id': None,
                'requested_revision': config['revision'] if config else None, 'observed_revision': None,
                'desired': config['desired'] if config else None, 'effective': None,
                'proposed_limit': limit if admission == 'allow' else 0,
                'admission': admission, 'would_admission': 'unknown' if would_reason else admission,
                'would_reason_code': would_reason or reason, 'would_limit': None,
                'reason_code': reason, 'reason_text': reason,
                'next_evaluation_at': self.store.clock() + 30 if admission == 'unknown' else None,
                'limiting_factors': [] if admission == 'allow' else [reason],
                'evidence_at': None, 'observation': {'quality': 'unavailable'},
                'enabled': config['enabled'] if config else None, 'mode': config['mode'] if config else None}

    def _preview(self, stage='analysis', component='analysis', *, db=None, inflight=False, estimated_peak_bytes=0):
        if db is None:
            with self.store.db() as connection:
                return self.preview(stage, component, db=connection, inflight=inflight, estimated_peak_bytes=estimated_peak_bytes)
        require(stage in STAGES, 'resource_stage_invalid')
        require(type(estimated_peak_bytes) is int and estimated_peak_bytes >= 0, 'resource_estimate_invalid')
        now = self.store.clock()
        config = self.configuration(db)
        manual = read_config(db)
        runtime = _runtime(db)
        observation = runtime.get('observation', {})
        fresh = bool(observation and observation['observed_at'] <= now <= observation['valid_until'])
        quality = observation.get('quality', 'unavailable') if fresh else ('stale' if observation else 'unavailable')
        limit = min(2, config['desired']['analysis_max_inflight'], LIMITS[config['mode']]) if stage == 'analysis' else (4 if stage == 'collection' and component == 'cloud' else 1)
        reserve = {'balanced': 160 * MIB, 'throughput': RECOVERY_RESERVE, 'resource_saver': 192 * MIB, 'maintenance': RECOVERY_RESERVE}[config['mode']]
        if config['mode'] == 'resource_saver' and stage == 'collection':
            limit = 1
        admission, reason = 'allow', 'resource_available'
        if inflight:
            reason = 'inflight_reconciliation_exempt'
        elif manual['stages'][stage]['paused']:
            admission, reason = 'blocked', 'manual_pause'
        elif config['mode'] == 'maintenance':
            admission, reason = 'blocked', 'maintenance'
        elif not fresh or quality != 'measured':
            admission, reason = 'unknown', 'resource_observation_' + quality
        elif observation.get('database_health') != 'healthy':
            admission, reason = 'defer', 'database_unavailable'
        elif observation.get('memory_current_bytes') is None or observation.get('memory_limit_bytes') is None:
            admission, reason = 'unknown', 'memory_unknown'
        elif observation['memory_current_bytes'] + max(MIN_WORKING_SET, estimated_peak_bytes) + reserve > observation['memory_limit_bytes']:
            admission, reason = 'defer', 'memory_headroom'
        elif observation.get('disk_free_bytes') is None:
            admission, reason = 'unknown', 'disk_unknown'
        elif observation['disk_free_bytes'] < DISK_RESERVE:
            admission, reason = 'defer', 'disk_recovery_reserve'
        elif observation.get('cpu_utilization_of_quota') is None:
            admission, reason = 'unknown', 'cpu_window_unknown'
        elif runtime.get('cpu', {}).get('pressured'):
            limit = min(limit, 1)
            if stage in ('collection', 'release'):
                admission, reason = 'defer', 'cpu_pressure'
            else:
                reason = 'cpu_reduced_concurrency'
        proposed, proposed_reason, policy_limit = admission, reason, limit
        if not config['enabled'] and reason not in ('manual_pause', 'maintenance', 'inflight_reconciliation_exempt'):
            admission, reason = 'allow', 'resource_policy_disabled'
            limit = 2 if stage == 'analysis' else (4 if stage == 'collection' and component == 'cloud' else 1)
        return {'stage': stage, 'component': component, 'resource_domain_id': observation.get('resource_domain_id'),
                'requested_revision': config['revision'], 'observed_revision': None,
                'desired': config['desired'], 'effective': None, 'proposed_limit': limit,
                'admission': admission, 'would_admission': proposed, 'would_reason_code': proposed_reason,
                'would_limit': policy_limit, 'reason_code': reason, 'reason_text': reason,
                'next_evaluation_at': now + 30 if admission in ('defer', 'unknown') else None,
                'limiting_factors': [] if reason in ('resource_available', 'resource_policy_disabled', 'inflight_reconciliation_exempt') else [reason],
                'evidence_at': observation.get('observed_at'), 'observation': dict(observation, quality=quality),
                'enabled': config['enabled'], 'mode': config['mode']}

    def admit(self, stage, component, **kwargs):
        """Read-only policy check. Caller must atomically enforce proposed_limit."""
        require(stage in STAGES, 'resource_stage_invalid')
        estimate = kwargs.get('estimated_peak_bytes', 0)
        require(type(estimate) is int and estimate >= 0, 'resource_estimate_invalid')
        if kwargs.get('inflight'):
            return self.preview(stage, component, **kwargs)
        db = kwargs.get('db')
        if db is None:
            with self.store.db() as connection:
                return self.admit(stage, component, **dict(kwargs, db=connection))
        try:
            config = self.configuration(db)
            manual = read_config(db)
            if not config['enabled']:
                reason = ('manual_pause' if manual['stages'][stage]['paused'] else
                          'maintenance' if config['mode'] == 'maintenance' else 'resource_policy_disabled')
                return self._safe_decision(stage, component, 'allow' if reason == 'resource_policy_disabled' else 'blocked', reason, config)
        except (ValueError, TypeError, KeyError, AttributeError, sqlite3.Error):
            pass
        return self.preview(stage, component, **kwargs)


def deferred_wait(existing, *, now, task_id, reason, deadline_seconds=900):
    """Pure update for metadata in the EXISTING durable task record.

    Never refresh first/deadline, never increment execution attempt_count, never
    reopen blocked/reconciling/complete work. Schedule other eligible candidates
    while this one's next_attempt_at is in the future (no unsafe FIFO bypass).
    """
    wait = copy.deepcopy(existing) if existing else {
        'task_id': task_id, 'first_deferred_at': now, 'deadline_at': now + deadline_seconds,
        'defer_count': 0, 'attempt_count': 0, 'state': 'eligible'}
    require(wait['task_id'] == task_id, 'resource_wait_identity_conflict')
    if wait['state'] in ('blocked', 'reconciling', 'complete'):
        return wait
    if now >= wait['deadline_at']:
        wait.update(state='blocked', last_reason='resource_wait_deadline', next_attempt_at=None)
        return wait
    if wait.get('next_attempt_at', 0) > now:
        return wait
    wait['defer_count'] += 1
    jitter = int(hashlib.sha256(f"{task_id}:{wait['defer_count']}".encode()).hexdigest()[:4], 16) % 11
    delay = min(120, 5 * 2 ** min(wait['defer_count'] - 1, 5) + jitter)
    wait.update(state='deferred', next_attempt_at=min(wait['deadline_at'], now + delay), last_reason=reason)
    return wait
