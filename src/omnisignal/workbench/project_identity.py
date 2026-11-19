"""Pure, bounded source-item descriptions. Identity is not case qualification.

Legacy imports without a recognizable detail URL remain usable without a new
relationship. Evidence consistency is checked, never converted into permissions.
No parser currently provides an authoritative exhaustive project manifest.
"""
from __future__ import annotations

import hashlib
import json
import re
from urllib.parse import urlsplit, urlunsplit


SOURCES = frozenset({'adsofbrands', 'potw', 'bpando', 'itsnicethat', 'huaban', 'zcool', 'behance'})
_EXTERNAL = frozenset({'huaban', 'zcool', 'behance'})
_KINDS = {'adsofbrands': 'ad_entry', 'potw': 'project', 'bpando': 'article',
          'itsnicethat': 'article', 'huaban': 'pin', 'zcool': 'project', 'behance': 'project'}
_HOSTS = {'adsofbrands': ('adsofbrands.net',), 'potw': ('packagingoftheworld.com', 'www.packagingoftheworld.com'),
          'bpando': ('bpando.org',), 'itsnicethat': ('www.itsnicethat.com', 'm.itsnicethat.com'),
          'huaban': ('huaban.com', 'www.huaban.com'), 'zcool': ('www.zcool.com.cn', 'zcool.com.cn'),
          'behance': ('www.behance.net', 'behance.net')}
_PATHS = {'adsofbrands': r'/en/ads/[A-Za-z0-9-]+/([0-9]+)',
          'potw': r'/\d{4}/\d{2}/[A-Za-z0-9_%.-]+\.html',
          'bpando': r'/\d{4}/\d{2}/\d{2}/[A-Za-z0-9-]+',
          'itsnicethat': r'/articles/[A-Za-z0-9-]+', 'huaban': r'/pins/([0-9]+)',
          'zcool': r'/work/([A-Za-z0-9_=-]+)\.html',
          'behance': r'/gallery/([0-9]+)(?:/[A-Za-z0-9_%.-]+)?'}
_MANIFEST_KEYS = {'coverage_state', 'discovered_count', 'expected_count', 'candidate_count', 'truncation_reason', 'basis'}
_STATES = {'unknown', 'partial', 'snapshot_complete', 'truncated', 'blocked'}
_BASES = {'unknown', 'legacy_unknown', 'cloud_candidate_sample', 'parser_candidates', 'pin_detail_file',
          'listing_preview', 'unverified_manifest'}
_REASONS = {None, 'legacy_three_image_sample', 'parser_candidate_limit', 'complete_unproven', 'unspecified_limit'}
_EVIDENCE_BASES = {'project-detail', 'project-cover', 'listing-preview', 'official-api'}
_SHA = re.compile(r'[0-9a-f]{64}')


def _fail(code):
    # Import locally: Store calls this module during normal asset ingestion.
    from .store import Conflict
    raise Conflict(code)


def _sha(value):
    return isinstance(value, str) and bool(_SHA.fullmatch(value))


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _identity(source, value):
    if not isinstance(value, str) or not value or len(value) > 4096 or '\\' in value or any(ord(c) < 32 for c in value):
        return None
    try:
        parts = urlsplit(value)
        if parts.scheme != 'https' or parts.hostname not in _HOSTS[source] or parts.username or parts.password or parts.port not in (None, 443):
            return None
        path = parts.path.rstrip('/')
        match = re.fullmatch(_PATHS[source], path)
        if not match:
            return None
        normalized = urlunsplit(('https', _HOSTS[source][0], path, '', ''))
        native = match.group(1) if match.lastindex else 'url:' + hashlib.sha256(normalized.encode()).hexdigest()
        # Existing four-source URL hash was based on the actual import URL host.
        legacy_url = urlunsplit(('https', parts.netloc.lower(), path, '', ''))
        legacy = source + '-' + hashlib.sha256((native if source in _EXTERNAL else legacy_url).encode()).hexdigest()[:20]
        return normalized, native, legacy
    except (ValueError, UnicodeError):
        return None


def sampled_manifest(count):
    """Describe the existing cloud sampler without changing its limits."""
    return {'coverage_state': 'truncated' if count > 3 else 'partial',
            'discovered_count': count, 'expected_count': None, 'candidate_count': min(count, 6),
            'truncation_reason': 'legacy_three_image_sample', 'basis': 'cloud_candidate_sample'}


def parsed_manifest(source, count):
    """Candidates observed by the existing bounded parser, never whole-site supply."""
    return {'coverage_state': 'truncated' if count >= 100 else 'partial',
            'discovered_count': count, 'expected_count': None, 'candidate_count': count,
            'truncation_reason': 'parser_candidate_limit' if count >= 100 else None,
            'basis': 'pin_detail_file' if source == 'huaban' else 'parser_candidates'}


def _manifest(value, *, historical):
    if value is None:
        return {'coverage_state': 'unknown', 'discovered_count': None, 'expected_count': None,
                'candidate_count': None, 'truncation_reason': None,
                'basis': 'legacy_unknown' if historical else 'unknown'}
    if not isinstance(value, dict) or set(value) != _MANIFEST_KEYS:
        _fail('invalid_project_manifest')
    result = dict(value)
    if not isinstance(result['coverage_state'], str) or not isinstance(result['basis'], str) or result['coverage_state'] not in _STATES or result['basis'] not in _BASES:
        _fail('invalid_project_manifest')
    if result['truncation_reason'] is not None and (not isinstance(result['truncation_reason'], str) or result['truncation_reason'] not in _REASONS):
        _fail('invalid_project_manifest')
    for key in ('discovered_count', 'expected_count', 'candidate_count'):
        number = result[key]
        if number is not None and (type(number) is not int or not 0 <= number <= 10000):
            _fail('invalid_project_manifest')
    discovered, candidates, expected = (result[k] for k in ('discovered_count', 'candidate_count', 'expected_count'))
    if discovered is not None and candidates is not None and candidates > discovered:
        _fail('invalid_project_manifest')
    if expected is not None and discovered is not None and expected < discovered:
        _fail('invalid_project_manifest')
    # An import payload is not an authoritative parser proof of exhaustiveness.
    if result['coverage_state'] == 'snapshot_complete':
        result.update(coverage_state='partial', truncation_reason='complete_unproven', basis='unverified_manifest')
    if result['coverage_state'] == 'truncated' and result['truncation_reason'] is None:
        result['truncation_reason'] = 'unspecified_limit'
    return result


def describe_import(meta, image_sha, *, historical=False):
    """Describe a seven-source import; return None for unidentifiable legacy data.

``verified`` means internally consistent source-item/content bindings. It does
not certify source authenticity, a complete design project, rights, or quality.
``historical`` changes only the missing-manifest label, never grants evidence.
"""
    if not isinstance(meta, dict) or not isinstance(meta.get('source_id'), str) or meta['source_id'] not in SOURCES:
        return None
    if not _sha(image_sha):
        _fail('invalid_project_image_sha')
    source = meta['source_id']
    proof = meta.get('collection_evidence')
    if proof is not None and not isinstance(proof, dict):
        _fail('invalid_project_evidence')
    proof = proof or {}
    try:
        if len(json.dumps(proof, ensure_ascii=True)) > 12000:
            _fail('invalid_project_evidence')
    except (TypeError, ValueError):
        _fail('invalid_project_evidence')
    identity = _identity(source, meta.get('source_url'))
    manifest = _manifest(meta.get('project_manifest'), historical=historical)
    if 'source_id' in proof and proof['source_id'] != source:
        _fail('project_evidence_conflict')
    if 'image_sha256' in proof and proof['image_sha256'] != image_sha:
        _fail('project_evidence_conflict')
    if identity is None:
        if any(proof.get(k) is not None for k in ('native_id', 'page_url', 'project_id')):
            _fail('project_evidence_conflict')
        return None
    source_url, native, expected_legacy = identity
    legacy = meta.get('project_id', '')
    if not isinstance(legacy, str) or len(legacy) > 256:
        _fail('invalid_project_legacy_id')
    if 'native_id' in proof and proof['native_id'] is not None and str(proof['native_id']) != native:
        _fail('project_evidence_conflict')
    if 'page_url' in proof:
        bound = _identity(source, proof['page_url'])
        if bound is None or bound[1] != native:
            _fail('project_evidence_conflict')
    if 'project_id' in proof and (proof['project_id'] != legacy or legacy != expected_legacy):
        _fail('project_evidence_conflict')
    image_url = meta.get('source_image_url')
    if 'image_url_sha256' in proof:
        if not isinstance(image_url, str) or not image_url or proof['image_url_sha256'] != hashlib.sha256(image_url.encode()).hexdigest():
            _fail('project_evidence_conflict')
    required = {'source_id', 'native_id', 'project_id', 'page_url', 'image_sha256', 'image_url_sha256'}
    verified = required <= proof.keys() and proof.get('native_id') is not None and isinstance(proof.get('basis'), str) and proof['basis'] in {'project-detail', 'project-cover'}
    safe_proof = {'source_id': source, 'native_id': native, 'image_sha256': image_sha,
                  'binding': 'collector_evidence' if verified else 'url_only',
                  'basis': proof.get('basis') if isinstance(proof.get('basis'), str) and proof['basis'] in _EVIDENCE_BASES else 'unknown'}
    # Unknown legacy collector labels are not copied into new relational data.
    if proof.get('collector_version') == 'leased-sources-v1':
        safe_proof['collector_version'] = 'leased-sources-v1'
    result = {'schema_version': 1, 'source_id': source, 'native_project_id': native,
              'legacy_project_id': legacy, 'item_kind': _KINDS[source],
              'identity_status': 'verified' if verified else 'provisional',
              'source_url': source_url, 'evidence': safe_proof, 'manifest': manifest}
    result['observation_key'] = _digest({k: v for k, v in result.items() if k != 'legacy_project_id'})
    return result
