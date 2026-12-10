"""Project qualification: authoritative evidence, no model calls or publishing.

Disk/signature work occurs outside the SQLite write transaction. The final event
CAS rechecks the complete input binding; first-qualified is unique per scope.
"""
from __future__ import annotations
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import uuid

from .image_storage import image_path as stored_image_path
from .store import Conflict, asset_from_row, encode, require
from . import project_cases
from .filesystem_paths import sha256_file

RULE_VERSION = 'project-completeness-2'
SCOPE = 'producer_published'


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()


def initialize_schema(db):
    db.execute('''CREATE TABLE IF NOT EXISTS case_qualification_events(
        id TEXT PRIMARY KEY,case_id TEXT NOT NULL,scope TEXT NOT NULL,event_type TEXT NOT NULL,
        project_revision INTEGER NOT NULL,rule_version TEXT NOT NULL,binding_hash TEXT NOT NULL,
        occurred_at TEXT NOT NULL,actor TEXT NOT NULL,document TEXT NOT NULL)''')
    db.execute("CREATE UNIQUE INDEX IF NOT EXISTS case_first_qualified ON case_qualification_events(case_id,scope) WHERE event_type='first_qualified'")
    db.execute('''CREATE TABLE IF NOT EXISTS case_qualification_state(
        case_id TEXT NOT NULL,scope TEXT NOT NULL,status TEXT NOT NULL,binding_hash TEXT NOT NULL,
        document TEXT NOT NULL,checked_at TEXT NOT NULL,PRIMARY KEY(case_id,scope))''')


def _table(db, name):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def inputs(db, case_id):
    case = project_cases.get_case(db, case_id)
    proof = case.get('source_snapshot')
    if proof and not proof['stale'] and proof['manifest']['coverage_state'] == 'snapshot_complete':
        selected = {b['asset_id'] for b in proof['bindings'].values()}
        case['members'] = [m for m in case['members'] if m['asset_id'] in selected]
        case['hero_asset_id'] = next((m['asset_id'] for m in case['members'] if m['role']=='hero'),None)
    require(len(case['members']) <= 500, 'project_evaluation_member_limit')
    assets, related = {}, {}
    for member in case['members']:
        aid = member['asset_id']
        row = db.execute('SELECT * FROM assets WHERE id=?', (aid,)).fetchone()
        assets[aid] = asset_from_row(row) if row else None
        related[aid] = {}
        for table in ('publication_use_grants', 'publication_library_grants', 'publication_target_deliveries', 'analysis_jobs'):
            if _table(db, table):
                # Bind the actual rows, including failed/unknown state, never replay them.
                related[aid][table] = [dict(r) for r in db.execute('SELECT * FROM '+table+' WHERE asset_id=? ORDER BY rowid', (aid,))]
        if _table(db, 'analysis_details') and _table(db, 'analysis_jobs'):
            related[aid]['analysis_details'] = [dict(r) for r in db.execute('SELECT d.* FROM analysis_details d JOIN analysis_jobs j ON j.id=d.job_id WHERE j.asset_id=? ORDER BY d.job_id', (aid,))]
    return {'case': case, 'assets': assets, 'related': related}


def _signed_inventory(root, recipient, *, asset_ids=None):
    """Verify producer-owned files using configured signing trust; no receipt claim."""
    from cryptography.hazmat.primitives import serialization
    from omnisignal.knowledge import snapshot_v3
    from omnisignal.knowledge.release import load_private_key, verify_signature, _withdrawal_files, _load, _file
    from omnisignal.knowledge.scope import envelope_recipient
    from .publishing import current_publication_latest, _verified_chain
    root = Path(root)
    latest = current_publication_latest(root)
    require(latest is not None, 'project_release_missing')
    key_path = os.getenv('OMNISIGNAL_KNOWLEDGE_SIGNING_KEY_FILE', '')
    require(bool(key_path), 'project_release_trust_missing')
    private = load_private_key(key_path, root)
    public = private.public_key()
    key_id = os.getenv('OMNISIGNAL_KNOWLEDGE_KEY_ID') or 'ed25519-'+hashlib.sha256(public.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)).hexdigest()[:16]
    keys = {key_id: public}
    inventory = {}
    proof_paths = []
    if latest == snapshot_v3.read_snapshot_latest(root):
        manifest = snapshot_v3.read_manifest(root, latest['release_id'], keys)
        require(manifest['recipient'] == recipient, 'project_recipient_mismatch')
        # A project check authenticates the entire metadata inventory, but only
        # decodes the objects it depends on. Global package acceptance remains
        # the publisher/receiver's responsibility, not a per-project scan.
        records, objects = snapshot_v3.snapshot_inventory(root, manifest, verify_images=asset_ids is None)
        proof_paths.append(snapshot_v3.storage(root)/'releases'/manifest['release_id']/'manifest.json')
        proof_paths.extend(snapshot_v3.storage(root)/'parts'/p['sha256'] for p in manifest['parts'])
        for record in records:
            if asset_ids is not None and record['case_id'] not in asset_ids:
                continue
            case = record['case']
            # V3 paths are content addressed and validate_part validates that binding.
            shas = {Path(image['path']).stem for image in case['images']}
            if asset_ids is not None:
                for image in case['images']:
                    sha = Path(image['path']).stem
                    descriptor = {**objects[sha], 'path': image['path']}
                    data = snapshot_v3._bytes(root, 'objects', sha, snapshot_v3.MAX_IMAGE_BYTES)
                    snapshot_v3.validate_object(data, descriptor)
                    proof_paths.append(snapshot_v3.storage(root)/'objects'/sha)
            inventory[record['case_id']] = {'case': case, 'shas': sorted(shas)}
    else:
        chain = _verified_chain(root, key_id, private)
        require(bool(chain) and chain[0][0]['release_id'] == latest['release_id'], 'project_release_changed')
        for manifest, records, directory in reversed(chain):
            proof_paths.append(directory/'manifest.json')
            proof_paths.extend(directory/f['path'] for f in manifest['files'] if not f['path'].startswith('images/'))
            require(envelope_recipient(manifest) == recipient, 'project_recipient_mismatch')
            hashes = {entry['path']: entry['sha256'] for entry in manifest['files']}
            for record in records:
                if record['op'] == 'delete':
                    inventory.pop(record['case_id'], None)
                else:
                    case = record['case']
                    inventory[record['case_id']] = {'case': case, 'shas': sorted(hashes[image['path']] for image in case['images'])}
    withdrawals = []
    for path in _withdrawal_files(root):
        value = _load(path)
        verify_signature(value, keys)
        require(envelope_recipient(value) == recipient, 'project_withdrawal_recipient_mismatch')
        withdrawals.append(value)
        for aid in value.get('case_ids', []):
            inventory.pop(aid, None)
    return {'latest': latest, 'withdrawals': digest(withdrawals), 'members': inventory,
            'proof_files': {str(p):sha256_file(p) for p in proof_paths}}


def _cheap_publication_marker(root):
    """Detect release/withdrawal changes for display; never substitute for verification."""
    from .publishing import current_publication_latest
    from omnisignal.knowledge.release import _withdrawal_files
    return digest({'latest': current_publication_latest(root), 'withdrawals': [(p.name, sha256_file(p)) for p in _withdrawal_files(Path(root))]})


def _asset_file(store, asset):
    name = asset.get('image_file', '')
    require(isinstance(name, str) and name and Path(name).name == name, 'project_image_path_invalid')
    path = stored_image_path(store.images, name)
    require(path.is_file() and not path.is_symlink(), 'project_image_missing')
    return path


def check(store, db, snapshot, *, policy=None, publication_root=None):
    """Read-only evidence evaluation. The caller must not hold a write transaction."""
    from .review import fresh_review, validate_automated_quality
    from .taxonomy import fresh_taxonomy
    from .publication_use import existing_basis, library_recipient, validate_policy
    from .library_publication import target_root
    policy = validate_policy(policy)
    recipient = library_recipient(policy)
    root = target_root(store, policy, publication_root)
    case, assets = snapshot['case'], snapshot['assets']
    source = case['source_project']
    gates = {key: {'status': 'passed', 'reasons': []} for key in ('P0','P1','P2','P3','P4')}
    def fail(key, reason, unknown=False):
        gates[key]['status'] = 'unknown' if unknown else 'blocked'
        if reason not in gates[key]['reasons']:gates[key]['reasons'].append(reason)
    if source['identity_status'] != 'verified' or source['item_kind'] != 'project':
        fail('P0','independent_project_identity_unverified',True)
    snapshot_proof = case.get('source_snapshot')
    manifest = snapshot_proof['manifest'] if snapshot_proof else source['manifest']
    if not snapshot_proof or snapshot_proof['stale']:
        fail('P0','source_snapshot_missing_or_stale',True)
    if manifest['coverage_state'] != 'snapshot_complete':
        fail('P0','manifest_not_complete',True)
    else:
        counts=[manifest.get(k) for k in ('expected_count','discovered_count','candidate_count')]
        if not all(type(n) is int and n>0 for n in counts) or len(set(counts))!=1 or counts[0]!=len(case['members']):
            fail('P0','manifest_member_coverage_unproven',True)
    if not case['members']:fail('P0','project_images_missing')
    if not case['hero_asset_id'] or not set(case['required_roles']) <= {m['role'] for m in case['members']}:
        fail('P2','required_image_roles_missing')
    claims, file_facts = [], {}
    for member in case['members']:
        aid = member['asset_id'];asset = assets[aid]
        if asset is None:
            fail('P0','project_asset_missing');continue
        if asset.get('storage_consistency'):
            fail('P0','project_asset_storage_inconsistent')
        try:
            path = _asset_file(store, asset)
            with path.open('rb') as f: actual_sha = hashlib.file_digest(f,'sha256').hexdigest()
            require(actual_sha == asset['sha256'] == member['image_sha'], 'project_image_changed')
            file_facts[aid] = actual_sha
        except (ValueError, OSError):fail('P0','project_image_missing_or_changed')
        # Existing per-asset text/rights belong to the original source context.
        if asset.get('source_id') != source['source_id'] or asset.get('project_id') != source.get('legacy_project_id'):
            fail('P1','project_scoped_analysis_missing',True);fail('P3','project_scoped_use_basis_missing',True)
        try:
            review = fresh_review(asset)
            require(review is not None,'project_review_missing')
            if review['provenance']=='model_automated_review':validate_automated_quality(db,asset)
            claims.append({'asset_id':aid,'image_sha':asset['sha256'],'asset_revision':asset['revision'],
                           'source_job_id':review['source_job_id'],'summary_zh':review['summary_zh'],
                           'design':review['design'],'provenance':review['provenance']})
        except (ValueError, KeyError, TypeError):fail('P1','analysis_missing_or_stale',True)
        try:
            require(asset.get('status')=='accepted' and asset.get('publication_status')!='withdrawn','project_asset_not_accepted')
            require(fresh_taxonomy(asset) is not None,'project_taxonomy_missing')
        except (ValueError, KeyError, TypeError):fail('P2','asset_quality_missing_or_stale')
        try:
            if recipient is None and all(asset.get('permissions',{}).get(k)=='allowed' for k in ('display','export')):
                pass
            else:require(existing_basis(db,asset,recipient=recipient) is not None,'project_use_basis_missing')
        except (ValueError, KeyError, TypeError):fail('P3','use_basis_missing_or_stale',True)
    publication, marker = None, None
    if any(gates[k]['status']!='passed' for k in ('P0','P1','P2','P3')):
        fail('P4','prerequisite_evidence_incomplete',True)
    else:
        try:
            marker = _cheap_publication_marker(root)
            publication = _signed_inventory(root,recipient,asset_ids=set(assets))
            for aid,asset in assets.items():
                bound = publication['members'].get(aid)
                require(asset is not None and bound is not None and bound['case']['revision']==asset['revision']
                        and asset['sha256'] in bound['shas'],'project_release_member_stale')
                require(bound['case'].get('editorial',{}).get('project_id')==source.get('legacy_project_id'), 'project_release_context_mismatch')
        except (ValueError, OSError, KeyError, TypeError):fail('P4','signed_member_evidence_unavailable',True)
    qualified = all(g['status']=='passed' for g in gates.values())
    return {'case_id':case['id'],'project_revision':case['revision'],'rule_version':RULE_VERSION,'scope':SCOPE,
            'qualified':qualified,'gates':gates,'binding_hash':digest(snapshot),'file_hashes':file_facts,
            'publication_marker':marker,'publication_root':str(root),'recipient':recipient,'policy_hash':digest(policy),
            'release':publication['latest'] if publication else None,'claims':claims,
            'publication_proof_files':publication['proof_files'] if publication else {},
            'historical_only':bool(case['observations']) and all(o['historical'] for o in case['observations'])}


def record(db, result, *, actor, at):
    require(db.in_transaction,'case_qualification_transaction_required')
    case_id = result['case_id']
    require(digest(inputs(db,case_id))==result['binding_hash'],'case_evidence_changed')
    prior = db.execute('SELECT * FROM case_qualification_state WHERE case_id=? AND scope=?',(case_id,SCOPE)).fetchone()
    prior_doc=json.loads(prior['document']) if prior else None
    if prior_doc == result:return result
    first=db.execute("SELECT 1 FROM case_qualification_events WHERE case_id=? AND scope=? AND event_type='first_qualified'",(case_id,SCOPE)).fetchone()
    historical_first=db.execute("SELECT 1 FROM case_qualification_events WHERE case_id=? AND scope=? AND event_type='first_observed_qualified'",(case_id,SCOPE)).fetchone()
    if result['qualified']:
        if result['historical_only']:kind='first_observed_qualified' if not historical_first and not first else 'qualification_observed'
        elif not first and not historical_first:kind='first_qualified'
        elif prior and prior['status']=='qualified':kind='qualified_revision'
        else:kind='requalified'
    else:kind='disqualified' if prior and prior['status']=='qualified' else 'qualification_checked'
    db.execute('INSERT INTO case_qualification_events VALUES(?,?,?,?,?,?,?,?,?,?)',
               (uuid.uuid4().hex,case_id,SCOPE,kind,result['project_revision'],RULE_VERSION,result['binding_hash'],at,actor,encode(result)))
    db.execute('''INSERT INTO case_qualification_state VALUES(?,?,?,?,?,?) ON CONFLICT(case_id,scope)
        DO UPDATE SET status=excluded.status,binding_hash=excluded.binding_hash,document=excluded.document,checked_at=excluded.checked_at''',
        (case_id,SCOPE,'qualified' if result['qualified'] else 'pending',result['binding_hash'],encode(result),at))
    return result


def evaluate(store, case_id, expected_revision, actor, *, policy=None, publication_root=None):
    from .library_publication import target_root
    from .publication_candidate import publication_locks
    root=target_root(store,policy,publication_root)
    # Publication lock first, then short database final CAS: same order as activation.
    with publication_locks(root):
        with store.db() as db:
            db.execute('BEGIN')
            snapshot=inputs(db,case_id)
            require(type(expected_revision) is int and snapshot['case']['revision']==expected_revision,'project_revision_conflict')
            result=check(store,db,snapshot,policy=policy,publication_root=publication_root)
        with store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            return record(db,result,actor=actor,at=datetime.fromtimestamp(store.clock(),timezone.utc).isoformat())


def recheck_next(store, *, policy=None, publication_root=None):
    """Existing editorial worker, one case per pass. A poison case cannot monopolize the cursor."""
    from .library_publication import target_root
    key = 'case_qualification_scan_cursor'
    with store.db() as db:
        db.execute('BEGIN IMMEDIATE')
        cursor = db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
        case = db.execute('SELECT id, revision FROM project_cases WHERE id>? ORDER BY id LIMIT 1',
                          (cursor[0] if cursor else '',)).fetchone()
        if case is None:
            case = db.execute('SELECT id, revision FROM project_cases ORDER BY id LIMIT 1').fetchone()
        if case is None:
            return
        db.execute('INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)', (key,case['id']))
    case_id, revision = case['id'], case['revision']
    root = target_root(store,policy,publication_root)
    with store.db() as db:
        db.execute('BEGIN')
        row = db.execute('SELECT document FROM case_qualification_state WHERE case_id=? AND scope=?',
                         (case_id,SCOPE)).fetchone()
        prior = json.loads(row[0]) if row else None
        if (prior and prior['rule_version'] == RULE_VERSION and prior['policy_hash'] == digest(policy)
                and prior['publication_root'] == str(root) and prior['binding_hash'] == digest(inputs(db,case_id))):
            if prior['qualified']:
                if state(db,case_id,store=store,policy=policy,publication_root=publication_root)['qualified']:
                    return
            elif any(prior['gates'][gate]['status'] != 'passed' for gate in ('P0','P1','P2','P3')):
                if 'project_image_missing_or_changed' not in prior['gates']['P0']['reasons']:
                    return
            else:
                from .publishing import current_publication_latest
                if not current_publication_latest(root) and prior.get('publication_marker') == _cheap_publication_marker(root):
                    return
    return evaluate(store,case_id,revision,'system:case-qualification',policy=policy,publication_root=publication_root)


def state(db, case_id, *, store=None, policy=None, publication_root=None):
    row=db.execute('SELECT * FROM case_qualification_state WHERE case_id=? AND scope=?',(case_id,SCOPE)).fetchone()
    if row is None:return {'status':'unknown','qualified':None,'reason':'qualification_not_checked'}
    result=json.loads(row['document'])
    if result['rule_version']!=RULE_VERSION or result['binding_hash']!=digest(inputs(db,case_id)):
        return {'status':'stale','qualified':False,'reason':'case_evidence_changed','checked_at':row['checked_at']}
    if result['qualified'] and store is not None:
        try:
            from .library_publication import target_root
            require(str(target_root(store,policy,publication_root))==result['publication_root'],'project_target_changed')
            require(digest(policy)==result['policy_hash'],'project_policy_changed')
            require(_cheap_publication_marker(result['publication_root'])==result['publication_marker'],'project_release_changed')
            require(bool(result.get('publication_proof_files')),'project_release_proof_missing')
            for name,wanted in result['publication_proof_files'].items():
                require(sha256_file(Path(name))==wanted,'project_release_proof_changed')
            snapshot=inputs(db,case_id)
            for aid,wanted in result['file_hashes'].items():
                with _asset_file(store,snapshot['assets'][aid]).open('rb') as stream:
                    require(hashlib.file_digest(stream,'sha256').hexdigest()==wanted,'project_image_changed')
        except (ValueError,OSError,KeyError,TypeError):
            return {'status':'stale','qualified':False,'reason':'files_publication_or_policy_changed','checked_at':row['checked_at']}
    # Full signature/analysis checks are explicit; the monitor labels this last checked.
    return {'status':row['status'],'qualified':result['qualified'],'gates':result['gates'],
            'checked_at':row['checked_at'],'verification':'last_checked','rule_version':RULE_VERSION}
