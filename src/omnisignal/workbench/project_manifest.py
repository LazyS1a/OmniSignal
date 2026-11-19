"""Bounded source observations and incremental acquisition plans (no I/O).

This is collector scheduling evidence, not Project Case qualification. Callers
must persist observations before enqueueing, and use normal receipt/relationship
transactions. URLs are exact observed URLs; this module invents no identities.
"""
from __future__ import annotations

import hashlib
import re
from datetime import datetime

from .source_completeness import digest

VERSION = 'project-discovery-v1'
SOURCES = frozenset({'behance', 'huaban', 'zcool', 'adsofbrands', 'potw', 'bpando', 'itsnicethat'})
LIMIT_REASONS = frozenset({'candidate_limit', 'parser_candidate_limit', 'project_budget', 'request_budget', 'legacy_three_image_sample'})
BLOCK_REASONS = frozenset({'robots_denied', 'access_denied', 'rate_limited', 'paused'})
STATES = frozenset({'observed', 'downloaded', 'upload_unknown', 'verified', 'rejected', 'retryable'})
SHA = re.compile(r'[0-9a-f]{64}')


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _sha(value):
    return isinstance(value, str) and SHA.fullmatch(value) is not None


def _bound(value):
    if type(value) is not int or not 1 <= value <= 1000:
        raise ValueError('invalid_manifest_budget')
    return value


def candidate_key(url):
    """Exact URL digest; content deduplication remains the store's concern."""
    if not _text(url):
        raise ValueError('invalid_candidate_url')
    return hashlib.sha256(url.encode()).hexdigest()


def observe(*, source_id, project_id, observed_at, candidates, parser_version,
            page_sha256, parser_exhausted=False, pagination_exhausted=False,
            continuation_present=False, issues=(), stop_reason=None, candidate_limit=100):
    """Record only candidates actually emitted by an identity-bound parser.

    Exhaustion flags must come from parser evidence, never array length. Legacy
    bounded parsers must supply their cap as a stop reason. No network access,
    rights, project identity or URL-host validation is granted by this function.
    The integration must supply the existing canonical source-item identity.
    """
    _bound(candidate_limit)
    if source_id not in SOURCES or not all(_text(v) for v in (project_id, observed_at, parser_version)) or not _sha(page_sha256):
        raise ValueError('invalid_manifest_observation')
    try:
        stamp = datetime.fromisoformat(observed_at.replace('Z', '+00:00'))
        if stamp.utcoffset() is None:
            raise ValueError()
    except ValueError:
        raise ValueError('invalid_manifest_timestamp') from None
    if any(type(v) is not bool for v in (parser_exhausted, pagination_exhausted, continuation_present)):
        raise ValueError('invalid_manifest_end_evidence')
    if not isinstance(candidates, (list, tuple)) or len(candidates) > 1000:
        raise ValueError('manifest_observation_limit')
    if not isinstance(issues, (list, tuple)) or any(not _text(i) for i in issues):
        raise ValueError('invalid_manifest_issues')
    if stop_reason is not None and not _text(stop_reason):
        raise ValueError('invalid_manifest_stop_reason')
    unique = {}
    for candidate in candidates:
        if not isinstance(candidate, dict) or not _text(candidate.get('basis')):
            raise ValueError('invalid_manifest_candidate')
        url = candidate.get('url')
        key = candidate_key(url)
        unique.setdefault(key, {'key': key, 'url': url, 'basis': candidate['basis']})
    problems = sorted(set(issues))
    if continuation_present:
        problems.append('continuation_present')
    if not parser_exhausted or not pagination_exhausted:
        problems.append('end_unproven')
    if not unique:
        problems.append('no_observed_candidates')
    reason = stop_reason
    if len(unique) > candidate_limit:
        reason = reason or 'candidate_limit'
        problems.append('candidate_limit')
    if reason in BLOCK_REASONS:
        state = 'blocked'
    elif reason in LIMIT_REASONS or 'candidate_limit' in problems:
        state = 'truncated'
    elif problems or reason:
        state = 'partial'
    else:
        state = 'snapshot_complete'
    result = {'schema_version': VERSION, 'source_id': source_id, 'project_id': project_id,
              'observed_at': observed_at, 'parser_version': parser_version, 'page_sha256': page_sha256,
              'scope': 'observed_source_item_static_images', 'discovery_state': state,
              'discovered_count': len(unique), 'candidate_count': min(len(unique), candidate_limit),
              'expected_count': len(unique) if state == 'snapshot_complete' else None,
              'observed_candidates': list(unique.values()),
              'candidates': list(unique.values())[:candidate_limit],
              'stop_reason': reason or (problems[0] if problems else 'explicit_snapshot_exhausted'),
              'issues': sorted(set(problems)), 'end_evidence': {
                  'parser_exhausted': parser_exhausted, 'pagination_exhausted': pagination_exhausted,
                  'continuation_present': continuation_present}}
    result['snapshot_hash'] = digest(result)
    return result


def reconcile(manifest, records=(), *, project_budget=100):
    """Evaluate durable per-candidate records and plan only safe missing work.

    Records are keyed by (source_id, project_id, candidate_key), never SHA alone.
    A verified record requires a durable import receipt, SHA, and confirmation
    of this source-item relationship, including duplicate-content imports.
    Uncertain uploads go to reconcile_keys, never download_keys/upload_keys.
    Prior snapshots' successful receipts can be reused only for the exact URL
    in the same source item; changed bytes at stable URLs require explicit refresh
    outside this incremental collector contract.
    """
    _bound(project_budget)
    payload = {k: v for k, v in manifest.items() if k != 'snapshot_hash'}
    if manifest.get('schema_version') != VERSION or digest(payload) != manifest.get('snapshot_hash'):
        raise ValueError('invalid_manifest_integrity')
    known = {c['key']: c for c in manifest['candidates']}
    rows = {}
    for record in records:
        if (record.get('source_id'), record.get('project_id')) != (manifest['source_id'], manifest['project_id']):
            raise ValueError('manifest_relationship_conflict')
        key, state = record.get('candidate_key'), record.get('state')
        if not _sha(key) or state not in STATES or key in rows:
            raise ValueError('invalid_manifest_record')
        if state in {'downloaded', 'upload_unknown', 'verified'} and not _sha(record.get('image_sha256')):
            raise ValueError('manifest_content_proof_missing')
        if state == 'verified' and (not _text(record.get('receipt_id')) or record.get('relationship_confirmed') is not True):
            raise ValueError('manifest_receipt_proof_missing')
        if state in {'rejected', 'retryable'} and not _text(record.get('reason')):
            raise ValueError('manifest_failure_reason_missing')
        rows[key] = record
    states = {key: rows.get(key, {}).get('state', 'observed') for key in known}
    missing = [key for key, state in states.items() if state in {'observed', 'retryable', 'downloaded'}]
    selected = set(missing[:project_budget])
    acquired = sum(state in {'downloaded', 'upload_unknown', 'verified'} for state in states.values())
    verified = sum(state == 'verified' for state in states.values())
    # A removed image must not hide an earlier uncertain upload. Reconcile that
    # durable task even when it is absent from the latest source observation.
    unknown = [key for key, row in rows.items() if row['state'] == 'upload_unknown']
    state = manifest['discovery_state']
    reason = manifest['stop_reason']
    if state != 'blocked' and len(missing) > project_budget:
        state, reason = 'truncated', 'project_budget'
    elif state == 'snapshot_complete' and verified != len(known):
        state, reason = 'partial', 'upload_unknown' if unknown else 'acquisition_incomplete'
    if state == 'blocked':
        selected.clear()
    return {'snapshot_hash': manifest['snapshot_hash'], 'coverage_state': state,
            'discovered_count': manifest['discovered_count'], 'candidate_count': len(known),
            'expected_count': manifest['expected_count'], 'acquired_count': acquired,
            'verified_count': verified, 'rejected_count': sum(s == 'rejected' for s in states.values()),
            'stop_reason': reason,
            'download_keys': [k for k in known if k in selected and states[k] != 'downloaded'],
            'upload_keys': [k for k in known if k in selected and states[k] == 'downloaded'],
            'reconcile_keys': unknown,
            'rediscovery_required': manifest['discovery_state'] != 'snapshot_complete'}


def observe_cloud_article(*, source_id, project_id, observed_at, article, document,
                          candidate_limit=100):
    """Bridge existing four cloud parsers without inventing end evidence.

    Those parsers return selected candidates, not exhaustive image inventories.
    Ads of Brands slices at six; POTW stops at eight. Reaching either bound is
    conservatively truncated (not proof that an extra image exists). BP&O and
    INT still lack explicit pagination/unsupported-media end evidence. Keep
    partial until parser-specific proof is implemented and independently tested.
    """
    if source_id not in {'adsofbrands', 'potw', 'bpando', 'itsnicethat'}:
        raise ValueError('unsupported_cloud_manifest_source')
    if isinstance(document, str):
        document = document.encode()
    if not isinstance(document, bytes) or not document:
        raise ValueError('manifest_page_missing')
    candidates = article['candidates']
    cap = {'adsofbrands': 6, 'potw': 8}.get(source_id)
    return observe(source_id=source_id, project_id=project_id, observed_at=observed_at,
                   candidates=[{'url': c['url'], 'basis': 'parser_content_container'} for c in candidates],
                   parser_version='cloud-bounded-adapters-v1', page_sha256=hashlib.sha256(document).hexdigest(),
                   issues=('parser_end_evidence_missing',), candidate_limit=candidate_limit,
                   stop_reason='parser_candidate_limit' if cap and len(candidates) >= cap else None)
