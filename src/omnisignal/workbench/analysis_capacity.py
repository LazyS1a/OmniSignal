"""Read-only analysis queue observability; never admission, recovery or billing."""
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json

STATES = ('queued', 'running', 'waiting_remote', 'completed', 'failed', 'interrupted', 'stale')
ACTIVE = ('queued', 'running', 'waiting_remote')


def instant(value):
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return parsed.astimezone(timezone.utc) if parsed.utcoffset() is not None else None
    except (AttributeError, TypeError, ValueError):
        return None


def _columns(db, name):
    return {r['name'] for r in db.execute('PRAGMA table_info(' + name + ')')}


def _object(value):
    try:
        value = json.loads(value)
        return value if isinstance(value, dict) else None
    except (TypeError, ValueError):
        return None


def summarize(db, start, end, *, scope_id, observed_at, previous=None, workers=None):
    """Use caller's sqlite3.Row, read-only transaction and snapshot end time.

    Completions use finished_at, unlike the created_at quality cohort. Inventory
    is current snapshot state, not a historical reconstruction. No raw IDs/text.
    """
    begin, finish, observed = instant(start), instant(end), instant(observed_at)
    if begin is None or finish is None or finish <= begin or observed is None or observed < finish:
        raise ValueError('invalid_window')
    if not isinstance(scope_id, str) or not scope_id.strip() or len(scope_id) > 200:
        raise ValueError('invalid_scope')
    if workers is not None and (type(workers) is not int or workers not in (1, 2)):
        raise ValueError('invalid_observed_worker_count')
    scope = hashlib.sha256(scope_id.encode()).hexdigest()
    cols = _columns(db, 'analysis_jobs')
    if not {'id', 'status', 'created_at'} <= cols:
        raise ValueError('jobs_schema_unavailable')
    optional = ','.join(k if k in cols else 'NULL AS ' + k for k in ('finished_at', 'charged'))
    rows = db.execute('SELECT status,created_at,' + optional + ' FROM analysis_jobs').fetchall()
    states, arrivals, completed = Counter(), 0, 0
    ages = {key: [] for key in ACTIVE}
    unknown_ages = Counter()
    unknown_finished = 0
    uncharged = 0
    for row in rows:
        state = row['status'] if row['status'] in STATES else 'unknown'
        states[state] += 1
        created = instant(row['created_at'])
        if created is not None and begin <= created < finish:
            arrivals += 1
        if state in ACTIVE:
            if created is not None and created <= observed:
                ages[state].append((observed - created).total_seconds())
            else:
                unknown_ages[state] += 1
            if row['charged'] == 0:
                uncharged += 1
        if state == 'completed':
            finished = instant(row['finished_at'])
            if finished is None:
                unknown_finished += 1
            elif begin <= finished < finish:
                completed += 1
    has_finished = 'finished_at' in cols
    hours = (finish - begin).total_seconds() / 3600
    completed_rate = completed / hours if has_finished else None
    inventory = {'total': None, 'analysis_states': {}, 'document_unreadable': None,
                 'eligible_for_analysis': None}
    if {'id', 'document'} <= _columns(db, 'assets'):
        asset_states, unreadable, count = Counter(), 0, 0
        for row in db.execute('SELECT document FROM assets'):
            count += 1
            document = _object(row['document'])
            if document is None:
                unreadable += 1
                continue
            state = document.get('analysis_status', 'not_analyzed')
            asset_states[state if state in ('not_analyzed', 'analyzing', 'analyzed') else 'unknown'] += 1
        inventory.update(total=count, analysis_states=dict(asset_states), document_unreadable=unreadable)
    quota_day = observed.date().isoformat()
    ledger = None
    if {'day', 'used'} <= _columns(db, 'analysis_usage'):
        row = db.execute('SELECT used FROM analysis_usage WHERE day=?', (quota_day,)).fetchone()
        ledger = row['used'] if row is not None else 0
        if type(ledger) is not int or ledger < 0:
            ledger = None
    backlog = {key: {'count': states[key], 'oldest_created_age_seconds': max(ages[key]) if ages[key] else None,
                     'unknown_age_count': unknown_ages[key]} for key in ACTIVE}
    trend = {'status': 'no_baseline', 'interval_seconds': None, 'queued_delta': None,
             'active_delta': None, 'sustained_growth_verified': None}
    if previous is not None:
        previous_time = instant(previous.get('observed_at')) if isinstance(previous, dict) else None
        prior = previous.get('queue', {}) if isinstance(previous, dict) else {}
        values = [prior.get(key, {}).get('count') for key in ACTIVE] if isinstance(prior, dict) and all(isinstance(prior.get(key),dict) for key in ACTIVE) else []
        if (isinstance(previous, dict) and previous.get('schema_version') == 'analysis-capacity-1'
                and previous.get('scope_fingerprint') == scope and previous_time is not None and previous_time < observed
                and len(values) == 3 and all(type(v) is int and v >= 0 for v in values)):
            trend.update(status='two_snapshot_observation', interval_seconds=(observed-previous_time).total_seconds(),
                         queued_delta=states['queued']-values[0], active_delta=sum(states[k] for k in ACTIVE)-sum(values))
        else:
            trend['status'] = 'incompatible_baseline'
    alerts = []
    if states['waiting_remote']:
        alerts.append('remote_result_pending_do_not_resubmit')
    if ages['queued'] and max(ages['queued']) >= 3600:
        alerts.append('queued_age_over_one_hour')
    if trend['queued_delta'] is not None and trend['queued_delta'] > 0:
        alerts.append('queued_increased_between_observations')
    if states['queued'] and has_finished and completed == 0:
        alerts.append('queued_without_observed_completion_in_window')
    return {'schema_version': 'analysis-capacity-1', 'scope_fingerprint': scope,
        'observed_at': observed.isoformat(), 'window': {'start': begin.isoformat(), 'end': finish.isoformat(), 'hours': hours},
        'retained_job_states': {s: states[s] for s in (*STATES, 'unknown')}, 'queue': backlog,
        'asset_inventory': inventory,
        'flow': {'arrivals_created_in_window': arrivals, 'completed_finished_in_window': completed if has_finished else None,
                 'completion_timestamp_available': has_finished, 'retained_completed_missing_finish': unknown_finished,
                 'calendar_completion_rate_per_hour': completed_rate,
                 'basis': 'finished_at completions and created_at arrivals; includes idle/calendar time, not saturated capacity'},
        'quota_observation': {'day': quota_day, 'timezone': 'UTC', 'ledger_used': ledger,
                              'uncharged_active_reservations': uncharged if 'charged' in cols else None,
                              'configured_limit': None, 'is_billed_requests': False},
        'workers_observed_by_caller': workers,
        'image_scenarios': [{'images': target, 'hours_at_observed_calendar_completion_rate': target/completed_rate if completed_rate else None}
                            for target in (500, 600, 800, 1000)],
        'trend': trend, 'advisory_alerts': alerts, 'automatic_actions': [],
        'effective_case_rate': None, 'cost_amount': None, 'cost_per_effective_case': None,
        'limitations': ['Read-only observations; no enqueue, retry, throttle, provider call or quota change.',
            'observed_at must be the real snapshot time; the flow window end can be earlier.',
            'Current inventory includes failed/unknown/prior inputs; not_analyzed does not imply permission or eligibility.',
            'Age uses original created_at, not latest queue transition; waiting_remote is unresolved, not a new-call backlog.',
            'Two snapshots do not prove sustained growth; deployment, deletion or retention can change counts.',
            'Scenario arithmetic is not a forecast; paid attempts, images and effective project cases differ.',
            'Quota UTC day differs from the Asia/Shanghai collection day; ledger is not a provider invoice.']}
