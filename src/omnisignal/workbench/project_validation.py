"""Read-only retained-evidence audit; never qualifies, publishes or repairs cases."""
from datetime import datetime, timezone
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3

from . import project_cases, project_snapshots, case_qualification

TABLES = {'assets', 'project_cases', 'project_source_projects', 'project_observations',
          'project_case_members', 'project_occurrences', 'case_qualification_events', 'case_qualification_state'}
EVENTS = {'first_qualified', 'first_observed_qualified', 'qualification_checked', 'qualification_observed',
          'requalified', 'qualified_revision', 'disqualified'}


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _number(value):
    return value if type(value) is int and value >= 0 else None


def _changes(case, baseline):
    if baseline is None:
        return {'status': 'no_baseline', 'website_change_verified': None}
    previous = next((item for item in baseline['cases'] if item['case_id'] == case['case_id']), None)
    if previous is None:
        return {'status': 'not_in_baseline', 'website_change_verified': None}
    old = {m['asset_id']: m for m in previous['members']}
    new = {m['asset_id']: m for m in case['members']}
    shared = old.keys() & new.keys()
    return {'status': 'compared', 'revision_changed': previous['revision'] != case['revision'],
            'revision_regressed': previous['revision'] > case['revision'],
            'added_members': sorted(new.keys() - old.keys()), 'removed_members': sorted(old.keys() - new.keys()),
            'sha_changed': sorted(k for k in shared if old[k]['image_sha'] != new[k]['image_sha']),
            'role_changed': sorted(k for k in shared if old[k]['role'] != new[k]['role']),
            'asset_revision_changed': sorted(k for k in shared if old[k].get('asset_revision') != new[k].get('asset_revision')),
            'snapshot_changed': previous['snapshot']['id'] != case['snapshot']['id'],
            'first_qualified_delta': case['first_qualified_events'] - previous['first_qualified_events'],
            'website_change_verified': None}


def validate_baseline(value):
    if not isinstance(value, dict) or value.get('schema_version') != 1 or not isinstance(value.get('cases'), list) or len(value['cases']) > 5:
        raise ValueError('invalid_validation_baseline')
    ids = []
    for item in value['cases']:
        if not isinstance(item, dict) or not re.fullmatch(r'pc_[0-9a-f]{64}', str(item.get('case_id', ''))):
            raise ValueError('invalid_validation_baseline')
        ids.append(item['case_id'])
        if _number(item.get('revision')) is None or _number(item.get('first_qualified_events')) is None or not isinstance(item.get('snapshot'), dict) or 'id' not in item['snapshot']:
            raise ValueError('invalid_validation_baseline')
        if not isinstance(item.get('members'), list) or len(item['members']) > 500:
            raise ValueError('invalid_validation_baseline')
        for member in item['members']:
            if (not isinstance(member, dict) or not re.fullmatch(r'[0-9a-f]{32}', str(member.get('asset_id', '')))
                    or not re.fullmatch(r'[0-9a-f]{64}', str(member.get('image_sha', '')))
                    or member.get('role') not in project_cases.ROLES):
                raise ValueError('invalid_validation_baseline')
    if len(set(ids)) != len(ids):
        raise ValueError('invalid_validation_baseline')
    return value


def build_report(db, *, case_ids=None, limit=5, baseline=None):
    """Caller supplies a read-only transaction and sqlite3.Row connection."""
    if type(limit) is not int or not 1 <= limit <= 5:
        raise ValueError('validation_limit_invalid')
    if case_ids is not None and (not isinstance(case_ids, list) or not 1 <= len(case_ids) <= 5
                               or any(not isinstance(v, str) or not re.fullmatch(r'pc_[0-9a-f]{64}', v) for v in case_ids)
                               or len(set(case_ids)) != len(case_ids)):
        raise ValueError('validation_case_ids_invalid')
    if baseline is not None:
        validate_baseline(baseline)
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    missing = sorted(TABLES - tables)
    report = {'schema_version': 1, 'observed_at': datetime.now(timezone.utc).isoformat(),
              'mode': 'read_only_retained_evidence', 'status': 'blocked' if missing else 'reported',
              'missing_tables': missing, 'cases': [], 'same_sha_candidates': [],
              'limitations': ['No website, image-byte, signature, model or receiver verification was run.',
                              'Database consistency and cached qualification are not business acceptance.',
                              'Candidates are retained relationships, not proof of independent source projects.',
                              'Absence in a bounded sample does not prove absence in the library.']}
    if missing:
        return report
    chosen = case_ids or [r[0] for r in db.execute('SELECT id FROM project_cases ORDER BY updated_at DESC,id LIMIT ?', (limit,))]
    for cid in chosen:
        case = project_cases.get_case(db, cid)
        if len(case['members']) > 500:
            raise ValueError('validation_member_limit')
        members, faults = [], []
        for member in case['members']:
            row = db.execute('SELECT document,revision FROM assets WHERE id=?', (member['asset_id'],)).fetchone()
            asset = json.loads(row['document']) if row else None
            consistent = bool(asset and asset.get('sha256') == member['image_sha'])
            if not consistent:
                faults.append('member_asset_sha_mismatch_or_missing')
            if asset and asset.get('revision') != row['revision']:
                faults.append('asset_revision_projection_mismatch')
            members.append({'asset_id': member['asset_id'], 'image_sha': member['image_sha'], 'role': member['role'],
                            'asset_revision': _number(asset.get('revision')) if asset else None,
                            'asset_sha_matches': consistent})
        snapshot = project_snapshots.current(db, case)
        manifest = snapshot['manifest'] if snapshot else case['source_project']['manifest']
        counts = {r['event_type']: r['n'] for r in db.execute('''SELECT event_type,count(*) n FROM case_qualification_events
            WHERE case_id=? AND scope=? GROUP BY event_type''', (cid, case_qualification.SCOPE)) if r['event_type'] in EVENTS}
        if counts.get('first_qualified', 0) > 1 or counts.get('first_observed_qualified', 0) > 1:
            faults.append('duplicate_first_qualification_event')
        if counts.get('first_qualified', 0) and counts.get('first_observed_qualified', 0):
            faults.append('historical_and_live_first_events_coexist')
        state = case_qualification.state(db, cid)  # authoritative DB binding, no Store/files/network
        value = {'case_id': cid, 'revision': case['revision'], 'source_id': case['source_project']['source_id'],
                 'native_project_id': case['source_project']['native_project_id'],
                 'item_kind': case['source_project']['item_kind'], 'identity_status': case['source_project']['identity_status'],
                 'members': members, 'member_count': len(members), 'relation_hash': project_snapshots.relation_hash(case),
                 'snapshot': {'id': snapshot.get('id') if snapshot else None,
                              'stale': snapshot.get('stale') if snapshot else None,
                              'coverage_state': manifest['coverage_state'] if snapshot else 'unknown',
                              'descriptor_coverage_state': case['source_project']['manifest']['coverage_state'],
                              'expected_count': _number(manifest.get('expected_count')),
                              'discovered_count': _number(manifest.get('discovered_count')),
                              'candidate_count': _number(manifest.get('candidate_count')),
                              'acquired_count': _number(snapshot.get('acquired_count')) if snapshot else None},
                 'qualification': {'database_binding_status': state['status'],
                                   'last_checked_qualified': state.get('qualified'), 'current_qualified': None,
                                   'files_and_signatures_verified': False},
                 'first_qualified_events': counts.get('first_qualified', 0), 'event_counts': counts,
                 'integrity_issues': sorted(set(faults)), 'business_accepted': None}
        value['changes'] = _changes(value, baseline)
        value['evidence_digest'] = _digest({k: v for k, v in value.items() if k != 'changes'})
        report['cases'].append(value)
    # Bounded global discovery; exact same bytes can be a generic/logo asset.
    candidates = db.execute('''SELECT m.image_sha,count(DISTINCT c.source_project_id) projects
        FROM project_case_members m JOIN project_cases c ON c.id=m.case_id
        GROUP BY m.image_sha HAVING count(DISTINCT c.source_project_id)>1 ORDER BY m.image_sha LIMIT 21''').fetchall()
    report['same_sha_candidates_truncated'] = len(candidates) > 20
    for candidate in candidates[:20]:
        rows = db.execute('''SELECT m.case_id,m.asset_id FROM project_case_members m
            WHERE m.image_sha=? ORDER BY m.case_id,m.asset_id LIMIT 21''', (candidate['image_sha'],)).fetchall()
        report['same_sha_candidates'].append({'image_sha': candidate['image_sha'], 'source_project_count': candidate['projects'],
            'relationships': [dict(row) for row in rows[:20]], 'relationships_truncated': len(rows)>20,
            'independent_project_relationship_verified': None})
    return report


def read_report(database, **options):
    """No Store constructor, migrations, recovery or SQLite write transaction."""
    path = Path(database).resolve(strict=True)
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        return build_report(db, **options)

