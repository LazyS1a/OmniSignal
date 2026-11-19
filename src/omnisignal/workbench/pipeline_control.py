"""Persistent admission controls, independent of business task/permission state.

Pass an existing BEGIN IMMEDIATE connection to admission_allowed at claim time.
The read then linearizes with update; no lock is held over external work.
Already admitted work and reconciliation must not consult this gate again.
"""
import json
import sqlite3

from .store import encode, require

STAGES = ('collection', 'analysis', 'release')
EXPECTED_COMPONENTS = {'collection': ('cloud', 'behance', 'huaban', 'zcool'),
                       'analysis': ('analysis',), 'release': ('release',)}
CONFIG_KEY = 'pipeline_control_v1'
RUNTIME_KEY = 'pipeline_runtime_v1'
OBSERVATION_TTL_SECONDS = 90


def _config(db):
    row = db.execute('SELECT value FROM meta WHERE key=?', (CONFIG_KEY,)).fetchone()
    value = json.loads(row[0]) if row else {
        'revision': 0, 'stages': {stage: {'paused': False} for stage in STAGES}}
    require(isinstance(value, dict) and isinstance(value.get('stages'), dict), 'pipeline_config_invalid')
    require(type(value.get('revision')) is int and value['revision'] >= 0, 'pipeline_config_invalid')
    require(all(isinstance(value['stages'].get(s), dict) and type(value['stages'][s].get('paused')) is bool for s in STAGES),
            'pipeline_config_invalid')
    return value


def admission_allowed(store, stage, *, db=None):
    require(stage in STAGES, 'pipeline_stage_invalid')
    try:
        if db is not None:
            if _config(db)['stages'][stage]['paused']:
                return False
            from .resource_execution import decision
            component = 'cloud' if stage == 'collection' else stage
            return decision(store, stage, component, db)['admission'] == 'allow'
        with store.db() as connection:
            return admission_allowed(store, stage, db=connection)
    except (sqlite3.Error, ValueError, TypeError, KeyError):
        return False


read_config = _config


class PipelineControl:
    def __init__(self, store):
        self.store = store

    def allows(self, stage):
        return admission_allowed(self.store, stage)

    def update(self, changes, expected_revision, actor, reason):
        require(isinstance(changes, dict) and changes and set(changes) <= set(STAGES), 'pipeline_stages_invalid')
        require(all(type(value) is bool for value in changes.values()), 'pipeline_pause_must_be_boolean')
        require(type(expected_revision) is int, 'pipeline_revision_invalid')
        require(isinstance(reason, str) and 0 < len(reason.strip()) <= 500, '请填写不超过 500 字的操作原因')
        require(isinstance(actor, str) and 0 < len(actor) <= 200, 'pipeline_actor_invalid')
        with self.store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            config = _config(db)
            require(config['revision'] == expected_revision, '运行配置已变化，请刷新后重试')
            before = {stage: config['stages'][stage]['paused'] for stage in changes}
            for stage, paused in changes.items():
                config['stages'][stage]['paused'] = paused
            config['revision'] += 1
            db.execute('INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)', (CONFIG_KEY, encode(config)))
            self.store.audit(db, 'pipeline', actor, 'pipeline_control_changed',
                {'revision': config['revision'], 'before': before, 'after': changes, 'reason': reason.strip()})
        return self.snapshot()

    def observe(self, stage, component, active, state=None, reason=None, observed_revision=None):
        """Report only this component's observed state, never infer remote health.

        A component must call this after checking its real admission gate. Expired
        acknowledgments become unknown, not paused. Active counts are observations.
        """
        require(stage in STAGES and isinstance(component, str) and 0 < len(component) <= 100, 'pipeline_observer_invalid')
        require(type(active) is int and active >= 0, 'pipeline_active_invalid')
        require(state in (None, 'running', 'pausing', 'paused', 'blocked', 'unknown'), 'pipeline_state_invalid')
        require(reason is None or isinstance(reason, str) and len(reason) <= 500, 'pipeline_reason_invalid')
        with self.store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            config = _config(db)
            if observed_revision is not None and observed_revision != config['revision']:
                return False
            # Re-read local ledger counts in the same write boundary as the
            # config acknowledgment. A caller's earlier zero can race a claim
            # followed by a pause and would otherwise falsely acknowledge idle.
            if (stage, component) == ('analysis', 'analysis'):
                active = db.execute("SELECT COUNT(*) FROM analysis_jobs WHERE status='running'").fetchone()[0]
            elif (stage, component) == ('collection', 'cloud'):
                active = db.execute("SELECT COUNT(*) FROM runs WHERE status='running'").fetchone()[0]
            row = db.execute('SELECT value FROM meta WHERE key=?', (RUNTIME_KEY,)).fetchone()
            runtime = json.loads(row[0]) if row else {}
            paused = config['stages'][stage]['paused']
            inferred_state = ('pausing' if active else 'paused') if paused else 'running'
            item = {'observed_revision': config['revision'], 'observed_at': self.store.clock(),
                    'active': active, 'state': state or inferred_state,
                    'reason': reason}
            # A caller must not label active work as paused.
            if item['state'] == 'paused' and active:
                item['state'] = 'pausing'
            runtime.setdefault(stage, {})[component] = item
            db.execute('INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)', (RUNTIME_KEY, encode(runtime)))
        return True

    def snapshot(self):
        with self.store.db() as db:
            config = _config(db)
            row = db.execute('SELECT value FROM meta WHERE key=?', (RUNTIME_KEY,)).fetchone()
            observations = json.loads(row[0]) if row else {}
            events = [dict(row) for row in db.execute("SELECT actor,action,at,details FROM audit WHERE entity='pipeline' ORDER BY rowid DESC LIMIT 30")]
        runtime = {}
        now = self.store.clock()
        for stage in STAGES:
            components = observations.get(stage, {})
            fresh = [item for item in components.values() if 0 <= now-item['observed_at'] <= OBSERVATION_TTL_SECONDS
                     and item['observed_revision'] == config['revision']]
            stale = (len(fresh) != len(components) or
                     not set(EXPECTED_COMPONENTS[stage]).issubset(components))
            active = sum(item['active'] for item in fresh)
            paused = config['stages'][stage]['paused']
            if stale:
                state = 'pausing' if paused else 'unknown'
            elif any(x['state'] == 'blocked' for x in fresh):
                state = 'blocked'
            elif paused:
                state = 'pausing' if active or any(x['state'] != 'paused' for x in fresh) else 'paused'
            else:
                state = 'running' if all(x['state'] == 'running' for x in fresh) else 'unknown'
            runtime[stage] = {'state': state, 'active': active if not stale else None,
                'requested_revision': config['revision'],
                'observed_revision': min((x['observed_revision'] for x in fresh), default=None),
                'observed_at': max((x['observed_at'] for x in fresh), default=None),
                'reason': '等待执行器确认；恢复对账不受暂停影响' if stale else next((x['reason'] for x in fresh if x['reason']), None),
                'components': components}
        for event in events:
            event['details'] = json.loads(event['details'])
        return {'config': config, 'runtime': runtime, 'events': events,
                'observations_ttl_seconds': OBSERVATION_TTL_SECONDS}
