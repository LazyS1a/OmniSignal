"""Read-only, aggregate analysis quality observations, never a quality verdict.

Uses the caller's SQLite snapshot. No Store/Service construction, schema writes,
model calls, retry or raw source/model/account values in returned reports.
"""
from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import json
import re

from omnisignal.knowledge.taxonomy import TAXONOMY, TAXONOMY_VERSION
from .schema_diagnostics import safe_diagnostic


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True,
                                     separators=(',', ':')).encode()).hexdigest()


def _object(value):
    try:
        parsed = json.loads(value) if isinstance(value, str) else value
        return parsed if isinstance(parsed, dict) else None
    except (TypeError, ValueError):
        return None


def _columns(db, name):
    return {r['name'] for r in db.execute('PRAGMA table_info(' + name + ')')}


def _time(value):
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return parsed.astimezone(timezone.utc) if parsed.utcoffset() is not None else None
    except (ValueError, TypeError, AttributeError):
        return None


def _taxonomy(value):
    """Return only application-owned outcome labels, never observed field values."""
    taxonomy = value.get('taxonomy')
    tags = taxonomy.get('tags') if isinstance(taxonomy, dict) else None
    result = {}
    for field, choices in TAXONOMY.items():
        if not isinstance(tags, dict) or field not in tags:
            result[field] = 'missing'
        elif not isinstance(tags[field], list):
            result[field] = 'type_error'
        elif any(not isinstance(v, str) for v in tags[field]):
            result[field] = 'item_type_error'
        elif any(v not in choices for v in tags[field]):
            result[field] = 'enum_error'
        elif len(tags[field]) != len(set(tags[field])):
            result[field] = 'duplicate_label'
        elif not tags[field]:
            result[field] = 'empty'
        else:
            result[field] = 'valid_shape'
    return result


def summarize(db, start, end):
    """Aggregate a created_at cohort inside an existing read-only transaction.

    Windows are timezone-aware and half-open. First attempts are first among
    retained jobs for (asset, source revision, input_binding), not inferred paid
    calls. Deleted history and unavailable historical versions remain unknown.
    """
    begin, finish = _time(start), _time(end)
    if begin is None or finish is None or finish <= begin:
        raise ValueError('invalid_quality_window')
    columns = _columns(db, 'analysis_jobs')
    if not {'id', 'asset_id', 'created_at', 'status'} <= columns:
        raise ValueError('jobs_schema_unavailable')
    optional = ('revision', 'asset_revision', 'input_binding', 'provider', 'suggestion', 'failure_diagnostic', 'details_sha256')
    selected = ','.join(k if k in columns else 'NULL AS ' + k for k in optional)
    rows = [dict(r) for r in db.execute('SELECT id,asset_id,created_at,status,' + selected + ' FROM analysis_jobs')]
    cohort = [r for r in rows if (at := _time(r['created_at'])) is not None and begin <= at < finish]
    earliest = {}
    for r in rows:
        at = _time(r['created_at'])
        if at is None or type(r['revision']) is not int or not isinstance(r['input_binding'], str) or not r['input_binding']:
            continue
        identity = (r['asset_id'], r['revision'], r['input_binding'])
        rank = (at, str(r['id']))
        if identity not in earliest or rank < earliest[identity]: earliest[identity] = rank
    have_details = {'job_id', 'document'} <= _columns(db, 'analysis_details')
    asset_columns = _columns(db, 'assets')
    have_assets = {'id', 'document', 'created_at'} <= asset_columns
    have_indexed_asset = {'revision', 'status'} <= asset_columns
    have_members = {'case_id', 'asset_id', 'image_sha'} <= _columns(db, 'project_case_members') and {'id', 'revision'} <= _columns(db, 'project_cases')
    groups, batch_groups = {}, defaultdict(Counter)
    fields = {key: Counter() for key in TAXONOMY}
    diagnostics, bindings, attempts = Counter(), Counter(), Counter()
    natural_assets, project_bindings = set(), set()
    normalizations = Counter()
    observed = malformed = unavailable = 0
    for job in cohort:
        suggestion = _object(job['suggestion'])
        row = db.execute('SELECT document FROM analysis_details WHERE job_id=?', (job['id'],)).fetchone() if have_details else None
        details = _object(row['document']) if row else None
        if details and isinstance(details.get('system_normalizations'), list):
            for name in {'envelope_nested_details', 'envelope_flat_details', 'taxonomy_missing'}:
                if name in details['system_normalizations']: normalizations[name] += 1
        version = {'provider_fingerprint': _digest(job['provider']) if isinstance(job['provider'], str) else None,
                   'model_fingerprint': _digest(suggestion['model_version']) if suggestion and isinstance(suggestion.get('model_version'), str) else None,
                   'details_versions_fingerprint': _digest({k: details.get(k) for k in ('schema_version', 'skill_version', 'prompt_version', 'validator_version')}) if details else None}
        version_id = _digest(version)
        group = groups.setdefault(version_id, {**version, 'version_group': version_id, 'jobs': 0,
                                              'statuses': Counter(), 'taxonomy_fields': {key: Counter() for key in TAXONOMY}})
        group['jobs'] += 1
        state = job['status'] if job['status'] in {'queued', 'running', 'waiting_remote', 'completed', 'failed', 'interrupted', 'stale'} else 'unknown'
        group['statuses'][state] += 1
        if state == 'completed' and suggestion:
            observed += 1
            for field, verdict in _taxonomy(suggestion).items():
                fields[field][verdict] += 1; group['taxonomy_fields'][field][verdict] += 1
        elif state == 'completed': malformed += 1
        else: unavailable += 1
        diagnostic = safe_diagnostic(job['failure_diagnostic'])
        if diagnostic: diagnostics[(diagnostic['code'], diagnostic['path'])] += 1
        identity = (job['asset_id'], job['revision'], job['input_binding'])
        origin = 'unknown' if identity not in earliest else ('first_retained_input_attempt' if earliest[identity][1] == str(job['id']) else 'repeat_input_attempt')
        attempts[origin] += 1
        hour = _time(job['created_at']).replace(minute=0, second=0, microsecond=0).isoformat()
        batch_groups[(hour, version_id)][origin] += 1
        asset_row = db.execute('SELECT * FROM assets WHERE id=?', (job['asset_id'],)).fetchone() if have_assets else None
        asset = _object(asset_row['document']) if asset_row else None
        if asset_row and origin == 'first_retained_input_attempt':
            created = _time(asset_row['created_at'])
            if created is not None and begin <= created < finish: natural_assets.add(job['asset_id'])
        binding = 'unknown'
        if details and asset and have_indexed_asset:
            from .store import asset_from_row
            asset = asset_from_row(asset_row)
            source = details.get('source')
            from .design_skills import details_digest
            sealed = (state == 'completed' and isinstance(asset.get('sha256'), str)
                      and re.fullmatch('[a-f0-9]{64}', asset['sha256']) is not None
                      and type(job['revision']) is int and job['revision'] > 0
                      and not asset.get('storage_consistency') and isinstance(source, dict) and details.get('job_id') == job['id'] and source.get('asset_id') == job['asset_id']
                      and source.get('revision') == job['revision'] and source.get('sha256') == asset.get('sha256')
                      and source.get('input_binding') == job['input_binding'] and bool(job['input_binding'])
                      and details_digest(details) == job['details_sha256']
                      and suggestion is not None and details.get('model_version') == suggestion.get('model_version'))
            current_revision = job['asset_revision'] if job['asset_revision'] is not None else job['revision']
            binding = 'current' if sealed and current_revision == asset.get('revision') else 'stale_or_invalid'
            if binding == 'current' and have_members:
                for member in db.execute('SELECT m.case_id,m.image_sha,c.revision FROM project_case_members m JOIN project_cases c ON c.id=m.case_id WHERE m.asset_id=?', (job['asset_id'],)):
                    if member['image_sha'] == asset.get('sha256'):
                        project_bindings.add((member['case_id'], member['revision'], job['asset_id'], asset['sha256']))
        bindings[binding] += 1
    return {'schema_version': 'analysis-quality-1.2', 'taxonomy_version': TAXONOMY_VERSION,
        'cohort_identity_fingerprint': _digest(sorted(str(r['id']) for r in cohort)),
        'jobs': len(cohort), 'retained_input_attempts': dict(attempts),
        'first_input_attempt_assets_created_in_window': len(natural_assets) if have_assets else None,
        'version_groups': [groups[key] for key in sorted(groups)],
        'natural_hour_groups': [{'hour_utc': hour, 'version_group': version, 'attempts': dict(values)} for (hour, version), values in sorted(batch_groups.items())],
        'taxonomy': {'completed_payloads_observed': observed, 'completed_payloads_unreadable': malformed,
                     'noncompleted_payloads_not_assessed': unavailable, 'recorded_system_normalizations': dict(normalizations), 'fields': {k: dict(v) for k, v in fields.items()},
                     'failed_response_diagnostics': [{'code': c, 'path': p, 'count': n} for (c,p),n in sorted(diagnostics.items())]},
        'binding': {'jobs': dict(bindings), 'current_project_member_bindings': len(project_bindings) if have_members else None,
                    'independent_design_projects': None},
        'human_quality': {'reviewed_samples': None, 'classification_accuracy': None, 'evidence_accuracy': None, 'usefulness': None},
        'limitations': ['Current retained job states, not an end-of-window historical reconstruction.',
            'First retained input attempt is not proof of a first paid call; deleted history is unknown.',
            'Version fingerprints describe recorded identities, not current API configuration or verified model quality.',
            'Failed raw responses are not stored; safe diagnostics cover only the first diagnosed failure.',
            'Empty task labels can be valid; missing fields, valid shapes and enum matches do not establish semantic correctness.',
            'Project bindings reuse existing member/revision/SHA records; no new project model or eligibility is inferred.']}


def validate_scorecard(value):
    """Pure offline validation. Returns a bounded record, never writes a DB."""
    keys = {'question_id', 'job_id', 'asset_id', 'asset_revision', 'image_sha256', 'case_id', 'case_revision',
            'reviewer', 'reviewed_at', 'scores', 'source_evidence', 'notes'}
    if not isinstance(value, dict) or set(value) != keys: raise ValueError('invalid_scorecard_fields')
    if value['question_id'] not in {f'Q{i:02}' for i in range(1, 11)}: raise ValueError('invalid_question')
    for key in ('job_id', 'asset_id', 'reviewer'):
        if not isinstance(value[key], str) or not 0 < len(value[key]) <= 200: raise ValueError('invalid_identity')
    if type(value['asset_revision']) is not int or value['asset_revision'] < 1: raise ValueError('invalid_revision')
    if not isinstance(value['image_sha256'], str) or not re.fullmatch('[a-f0-9]{64}', value['image_sha256']): raise ValueError('invalid_sha')
    if (value['case_id'] is None) != (value['case_revision'] is None): raise ValueError('invalid_case_binding')
    if value['case_id'] is not None and (not isinstance(value['case_id'], str) or not 0 < len(value['case_id']) <= 200 or type(value['case_revision']) is not int or value['case_revision'] < 1): raise ValueError('invalid_case_binding')
    if _time(value['reviewed_at']) is None: raise ValueError('invalid_review_time')
    scores = value['scores']
    if not isinstance(scores, dict) or set(scores) != {'classification', 'evidence', 'usefulness'} or any(v is not None and (type(v) is not int or v not in range(3)) for v in scores.values()): raise ValueError('invalid_scores')
    evidence = value['source_evidence']
    if not isinstance(evidence, list) or len(evidence) > 20 or any(not isinstance(v, str) or not 0 < len(v) <= 1000 for v in evidence): raise ValueError('invalid_source_evidence')
    if any(v is not None for v in scores.values()) and not evidence: raise ValueError('score_requires_evidence')
    if not isinstance(value['notes'], str) or len(value['notes']) > 2000: raise ValueError('invalid_notes')
    return json.loads(json.dumps(value))
