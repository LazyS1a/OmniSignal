"""Append-only source snapshots. No download, AI, permission or release changes.

Authenticated operators supply a captured page through the normal API; the
server replays the parser and binds its image URLs to retained import evidence.
This is accountable collector evidence, not a cryptographic source attestation.
Raw HTML is never persisted here. Capture time is server receipt time.
"""
from datetime import datetime, timezone
import hashlib
import json

from .source_completeness import digest

MAX_CAPTURE_BYTES = 4_000_000
MAX_CAPTURE_REQUEST_BYTES = 5_000_000


def initialize_schema(db):
    db.execute('''CREATE TABLE IF NOT EXISTS project_source_snapshots(
        id TEXT PRIMARY KEY, case_id TEXT NOT NULL REFERENCES project_cases(id),
        project_revision INTEGER NOT NULL, relation_hash TEXT NOT NULL,
        document TEXT NOT NULL, actor TEXT NOT NULL, created_at TEXT NOT NULL)''')
    db.execute('CREATE INDEX IF NOT EXISTS project_snapshots_case ON project_source_snapshots(case_id,created_at)')


def relation_hash(case):
    return digest({'members': sorted((m['asset_id'], m['image_sha']) for m in case['members']),
                   'observations': case['observations'],
                   'source_observation': case['source_project']['observation_key']})


def current(db, case):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='project_source_snapshots' AND type='table'").fetchone():
        return None
    row = db.execute('SELECT * FROM project_source_snapshots WHERE case_id=? ORDER BY rowid DESC LIMIT 1', (case['id'],)).fetchone()
    if row is None:
        return None
    value = json.loads(row['document'])
    value.update(id=row['id'], observed_at=row['created_at'], stale=row['relation_hash'] != relation_hash(case))
    if value['stale']:
        value['manifest'] = {**value['manifest'], 'coverage_state': 'partial', 'truncation_reason': 'project_relations_changed'}
    return value


def prepare(store, case_id, expected_revision, source_url, document, http_status):
    """Replay bounded HTML outside a write transaction; no embedded JS executed."""
    from .store import require
    from . import project_cases
    from .automatic_sources import parse_behance
    require(type(expected_revision) is int, 'project_revision_invalid')
    require(isinstance(document, str) and 0 < len(document.encode()) <= MAX_CAPTURE_BYTES, 'project_snapshot_page_size')
    require(type(http_status) is int and http_status == 200, 'project_snapshot_http_status')
    require(isinstance(source_url, str), 'project_snapshot_source_url')
    parsed = parse_behance(document, source_url, http_status)
    with store.db() as db:
        db.execute('BEGIN')
        case = project_cases.get_case(db, case_id)
        require(case['revision'] == expected_revision, 'project_revision_conflict')
        source = case['source_project']
        require(source['source_id'] == 'behance' and parsed['native_id'] == source['native_project_id'], 'project_snapshot_identity_conflict')
        source_proof = parsed['completeness']
        wanted = set(source_proof['image_url_hashes'])
        bindings, missing, ambiguous = {}, [], []
        for member in case['members']:
            row = db.execute('SELECT document FROM assets WHERE id=?', (member['asset_id'],)).fetchone()
            if row is None:
                continue
            asset = json.loads(row[0]); evidence = asset.get('collection_evidence') or {}
            url = asset.get('source_image_url')
            if not isinstance(url, str):
                continue
            key = hashlib.sha256(url.encode()).hexdigest()
            # Original attribution must agree. Shared assets need project-scoped
            # import evidence; do not borrow another project's analysis or rights.
            if key not in wanted or asset.get('source_id') != 'behance' or asset.get('project_id') != source.get('legacy_project_id'):
                continue
            if not (evidence.get('image_url_sha256') == key and evidence.get('image_sha256') == asset.get('sha256') == member['image_sha']
                    and str(evidence.get('native_id')) == source['native_project_id'] and evidence.get('basis') == 'project-detail'):
                continue
            binding = {'asset_id': asset['id'], 'image_sha': member['image_sha']}
            if key in bindings and bindings[key] != binding:
                ambiguous.append(key)
            bindings[key] = binding
        missing = sorted(wanted - bindings.keys())
        complete = source_proof['discovery_state'] == 'snapshot_complete' and not missing and not ambiguous and bool(wanted)
        # A duplicate content occurrence is valid, but the current member ledger
        # counts assets. Until occurrence-level role selection is supported, fail
        # closed instead of silently equating two URL occurrences with two assets.
        if len({v['asset_id'] for v in bindings.values()}) != len(bindings):
            complete = False
            ambiguous.append('same_asset_multiple_occurrences')
        manifest = {'coverage_state': 'snapshot_complete' if complete else source_proof['discovery_state'],
                    'expected_count': source_proof['expected_count'], 'discovered_count': source_proof['discovered_count'],
                    'candidate_count': source_proof['candidate_count'], 'basis': source_proof['parser_version'],
                    'truncation_reason': None if complete else ('images_not_acquired' if missing else 'image_bindings_ambiguous' if ambiguous else source_proof['stop_reason'])}
        if not complete and manifest['coverage_state'] == 'snapshot_complete':
            manifest['coverage_state'] = 'partial'
        return {'case_id': case_id, 'expected_revision': expected_revision, 'relation_hash': relation_hash(case),
                'page_hash': hashlib.sha256(document.encode()).hexdigest(), 'source_url': parsed['source_url'],
                'proof': source_proof, 'manifest': manifest, 'acquired_count': len(bindings),
                'bindings': bindings, 'missing_image_url_hashes': missing, 'ambiguous_image_url_hashes': ambiguous,
                'excluded_member_count': len(case['members']) - len({v['asset_id'] for v in bindings.values()}),
                'evidence_origin': 'authenticated_operator_page_capture'}


def register_leased_capture(store, data, actor):
    """Resolve identity and revision from a project with real V2.2 import receipts."""
    from .local_agent import validate_lease
    from .source_adapters import project_identity
    from .store import require
    with store.db() as db:
        validate_lease(store, db, 'behance', data, actor)
        source = project_identity('behance', data['source_url'])
        case = db.execute('''SELECT c.id,c.revision FROM project_cases c
            JOIN project_source_projects p ON p.id=c.source_project_id
            WHERE p.source_id='behance' AND p.native_project_id=? AND EXISTS(
              SELECT 1 FROM collection_tasks t JOIN collection_task_receipts r ON r.task_id=t.id
              JOIN project_case_members m ON m.case_id=c.id AND m.asset_id=r.asset_id AND m.image_sha=r.image_sha
              WHERE t.owner_kind='source_lease' AND t.source_id=p.source_id AND t.project_id=?)''',
            (source['native_id'], source['project_id'])).fetchone()
        require(case is not None, 'project_snapshot_import_receipt_missing')
    return register(store, case['id'], case['revision'], data['source_url'], data['html'],
                    data['http_status'], actor, source_lease=data)


def register(store, case_id, expected_revision, source_url, document, http_status, actor, *, source_lease=None):
    from .store import require
    from . import project_cases
    value = prepare(store, case_id, expected_revision, source_url, document, http_status)
    # Volatile page markup/time must not produce new case versions when the
    # identity, structural snapshot and retained content bindings did not change.
    sid = 'ps_' + digest({k:v for k,v in value.items() if k not in ('page_hash', 'expected_revision')})
    if source_lease is not None:
        value['evidence_origin'] = 'authenticated_collector_page_capture'
    value['content_key'] = sid
    at = datetime.fromtimestamp(store.clock(), timezone.utc).isoformat()
    with store.db() as db:
        db.execute('BEGIN IMMEDIATE')
        if source_lease is not None:
            from .local_agent import validate_lease
            validate_lease(store, db, 'behance', source_lease, actor)
        case = project_cases.get_case(db, case_id)
        require(case['revision'] == expected_revision and relation_hash(case) == value['relation_hash'], 'project_revision_conflict')
        latest = db.execute('SELECT id,document FROM project_source_snapshots WHERE case_id=? ORDER BY rowid DESC LIMIT 1', (case_id,)).fetchone()
        if latest and json.loads(latest['document']).get('content_key') == sid:
            return current(db, case)
        # A source can return to an earlier content state. Keep each transition
        # rather than reusing an old row and accidentally leaving the newer state active.
        sid = 'ps_' + digest([sid, case['revision'], latest['id'] if latest else None])
        db.execute('INSERT INTO project_source_snapshots VALUES(?,?,?,?,?,?,?)',
                   (sid, case_id, expected_revision + 1, value['relation_hash'], json.dumps(value), actor, at))
        db.execute('UPDATE project_cases SET revision=revision+1,updated_at=? WHERE id=?', (at, case_id))
        store.audit(db, case_id, actor, 'project_source_snapshot_recorded', {'snapshot_id':sid,'discovery_state':value['proof']['discovery_state'],
                    'coverage_state':value['manifest']['coverage_state'],'acquired_count':value['acquired_count']})
        return current(db, project_cases.get_case(db, case_id))
