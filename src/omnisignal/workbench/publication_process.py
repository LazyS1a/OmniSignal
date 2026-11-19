"""Opt-in private candidate builder; parent alone activates signed results.

The child owns the heavy-work lock even after parent death. No model credentials
are inherited. A failed private build can be recreated without paid requests;
live signatures/DB replay continue through the existing publication protocol.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar

from omnisignal.knowledge.release import _lock, KnowledgeError
from omnisignal.knowledge.resource_control import ResourceBlocked, resource_scope

ENV = 'OMNISIGNAL_PUBLICATION_PROCESS'
WAIT_SECONDS = 900
RETRY_SECONDS = 30
CHILD_TIMEOUT = 600
_outcome = ContextVar('publication_candidate_outcome', default=None)
_pilot = ContextVar('publication_pilot', default=None)
POLICY_ENV = ('OMNISIGNAL_SOURCE_COMMIT', 'OMNISIGNAL_KNOWLEDGE_DIR', 'OMNISIGNAL_KNOWLEDGE_SIGNING_KEY_FILE', 'OMNISIGNAL_KNOWLEDGE_KEY_ID',
              'OMNISIGNAL_SNAPSHOT_V3_ENABLED', 'OMNISIGNAL_SNAPSHOT_V3_MAX_IMAGE_BYTES',
              'OMNISIGNAL_SNAPSHOT_V3_MAX_RETAINED_BYTES', 'OMNISIGNAL_WORKBENCH_PUBLICATION_MAX_PACKAGE_MIB',
              'OMNISIGNAL_ISOLATED_PUBLICATION_DECODE',
              'OMNISIGNAL_DECODE_SUCCESS_CACHE', 'OMNISIGNAL_LOWCOPY_THUMBNAIL')


def _within(root, path):
    normalized = lambda p: os.path.normcase(str(p).removeprefix('\\\\?\\'))
    return normalized(root) in [normalized(p) for p in path.parents] and not path.is_symlink()


def _checked_path(value):
    """Check lexical components before resolve can hide a symlink/junction."""
    path = Path(value)
    if not path.is_absolute() or '..' in path.parts:
        raise KnowledgeError('publication_candidate_path_invalid')
    for component in (path, *path.parents):
        if component.is_symlink() or component.is_junction():
            raise KnowledgeError('publication_candidate_path_invalid')
    return path.resolve()


def _candidate_paths(store_root, shadow, recipient, knowledge_dir):
    """Only the configured recipient namespace may live outside the store."""
    root, candidate = _checked_path(store_root), _checked_path(shadow)
    if _within(root, candidate):
        return root, candidate  # Existing workbench-local publication layout.
    if not knowledge_dir:
        raise KnowledgeError('publication_process_external_root_unsupported')
    base = _checked_path(knowledge_dir)
    if recipient is not None:
        from omnisignal.knowledge.scope import recipient_key
        target = _checked_path(base / 'libraries' / recipient_key(recipient)[:24])
    else:
        target = base  # Existing unscoped feed has no libraries/ namespace.
    try:
        # candidate_root uses extended-length Windows paths for library fixtures.
        plain = lambda p: Path(str(p).removeprefix('\\\\?\\'))
        parts = plain(candidate).relative_to(plain(target)).parts
    except ValueError:
        parts = ()
    if (len(parts) != 4 or parts[:2] != ('.workbench', 'staging') or parts[3] != 'root'
            or not re.fullmatch(r'candidate-[A-Za-z0-9_-]+', parts[2]) or not candidate.is_dir()):
        raise KnowledgeError('publication_process_external_root_unsupported')
    return root, candidate


def _load_state(path, identity):
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
        if (not isinstance(value, dict) or value.get('id') != identity
                or value.get('state') not in ('running', 'waiting', 'prepared', 'activated', 'blocked')
                or any(type(value.get(k)) is not int or value[k] < 0
                       for k in ('created_at', 'deadline', 'attempts'))
                or (value.get('next_attempt_at') is not None and
                    (type(value['next_attempt_at']) is not int or value['next_attempt_at'] < 0))
                or (value.get('reason') is not None and
                    (not isinstance(value['reason'], str) or not 0 < len(value['reason']) <= 200))
                or (value['state'] == 'blocked' and not value.get('reason'))):
            raise ValueError('invalid state')
        return value
    except (OSError, ValueError, TypeError):
        raise ResourceBlocked('publication_status_unreadable') from None


def _atomic_json(path, value):
    temporary = path.with_suffix('.tmp')
    with temporary.open('w', encoding='utf-8') as stream:
        os.chmod(temporary, 0o600)
        json.dump(value, stream, ensure_ascii=False, allow_nan=False)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def enabled():
    return _pilot.get() is not None or os.getenv(ENV, 'false').lower() in ('true', '1')


def _pilot_identity(store_root, assets, recipient):
    rows = []
    for asset in assets:
        asset_id, revision, sha = asset['id'], asset['revision'], asset['sha256']
        if (not isinstance(asset_id, str) or not asset_id or type(revision) is not int
                or revision < 0 or not isinstance(sha, str) or len(sha) != 64
                or any(c not in '0123456789abcdef' for c in sha)):
            raise ValueError('invalid pilot asset')
        rows.append((asset_id, revision, sha))
    if not rows or len({row[0] for row in rows}) != len(rows):
        raise ValueError('invalid pilot selection')
    return (os.path.normcase(str(Path(store_root).resolve())), tuple(sorted(rows)),
            json.dumps(recipient, sort_keys=True, allow_nan=False))


@contextmanager
def pilot_scope(store_root, expected_assets, recipient=None):
    """Opt in one synchronous batch; never mutate process environment.

    Bind the root, exact asset IDs/revisions/content and recipient. The regular
    publisher still owns all use-policy, revision and activation checks.
    """
    identity = _pilot_identity(store_root, expected_assets, recipient)
    token = _pilot.set(identity)
    try:
        yield
    finally:
        _pilot.reset(token)


@contextmanager
def outcome_scope():
    """Best-effort parent outcome after the business transaction, never its owner."""
    parent = _outcome.get()
    value = {}
    token = _outcome.set(value)
    try:
        yield value
    finally:
        _outcome.reset(token)
        path = value.get('status_path')
        if path:
            try:
                state = _load_state(path, path.parent.name)
                if state['state'] == 'prepared':
                    result = value.get('result', {})
                    if result.get('status') == 'published':
                        state.update(state='activated', activated=True, reason=None, next_attempt_at=None)
                    else:
                        state.update(state='waiting', activated=False,
                                     reason='publication_activation_not_completed',
                                     next_attempt_at=int(time.time())+RETRY_SECONDS)
                    _atomic_json(path, state)
            except (OSError, ValueError, TypeError, ResourceBlocked):
                pass  # A committed release remains committed if telemetry fails.
        if parent is not None:
            parent.update(value)  # Exact caller-local child identity, never global state.


def _signing_identity():
    """Bind actual public key identity, never persist private key material."""
    from cryptography.hazmat.primitives import serialization
    public = _signing_public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return hashlib.sha256(public).hexdigest()


def _signing_public_key():
    """Retain only the public verifier outside this short-lived key read."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    try:
        path = Path(os.environ['OMNISIGNAL_KNOWLEDGE_SIGNING_KEY_FILE'])
        if not 0 < path.stat().st_size <= 16384:
            raise ValueError('invalid key size')
        key = serialization.load_pem_private_key(path.read_bytes(), password=None)
        if not isinstance(key, Ed25519PrivateKey):
            raise ValueError('invalid key type')
        return key.public_key()
    except (OSError, ValueError, TypeError, KeyError):
        raise KnowledgeError('publication_signing_identity_unavailable') from None


def statuses(store_root):
    """Read-only safe telemetry; no request documents or account configuration."""
    result = []
    paths = sorted((Path(store_root)/'.publication-process-v1').glob('*/status.json'),
                   key=lambda p: p.stat().st_mtime, reverse=True)[:100]
    fields = ('id', 'source_commit', 'state', 'reason', 'created_at', 'deadline', 'attempts', 'next_attempt_at', 'metrics', 'activated', 'allocator_reclaim')
    for path in paths:
        try:
            value = _load_state(path, path.parent.name)
            result.append({k: value.get(k) for k in fields})
        except (OSError, ValueError, TypeError, ResourceBlocked):
            result.append({'id': path.parent.name, 'state': 'blocked', 'reason': 'status_unreadable'})
    return result


def child_environment(policy=None):
    names = ('PATH', 'SYSTEMROOT', 'WINDIR', 'TEMP', 'TMP', 'LANG', 'PYTHONPATH') + POLICY_ENV
    env = {name: os.environ[name] for name in names if name in os.environ}
    if policy is not None:
        for name in POLICY_ENV:
            env.pop(name, None)
            if policy.get(name) is not None:
                env[name] = policy[name]
    # Use this interpreter's actual import roots, never provider settings.
    env['PYTHONPATH'] = os.pathsep.join(str(p) for p in sys.path if p)
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    return env


def _stream_sha(path, expected_size=None):
    from omnisignal.knowledge.release import _require
    path = _checked_path(path)
    _require(path.is_file(), 'candidate file missing')
    with path.open('rb') as stream:
        before = os.fstat(stream.fileno())
        _require(expected_size is None or before.st_size == expected_size, 'candidate size mismatch')
        sha = hashlib.file_digest(stream, 'sha256').hexdigest()
        after = os.fstat(stream.fileno())
    _require((before.st_size, before.st_mtime_ns, before.st_ino) ==
             (after.st_size, after.st_mtime_ns, after.st_ino), 'candidate changed while hashing')
    return sha


def _verify_bound_file(path, expected_sha, expected_size):
    """Stream a manifest-bound immutable file; never advise arbitrary hash reads."""
    from omnisignal.knowledge.release import _require
    from omnisignal.knowledge.cas_file_cache import verify_cas_file
    path = _checked_path(path)
    _require(path.is_file() and type(expected_size) is int and expected_size > 0
             and path.stat().st_size == expected_size, 'candidate size mismatch')
    verify_cas_file(path, expected_sha, max_bytes=expected_size)


def _expected_selected_case(asset, relative):
    """Independent metadata projection; never opens/decodes an image."""
    from .review import DESIGN_FIELDS, fresh_review
    from .taxonomy import fresh_taxonomy
    from omnisignal.knowledge.release import _require
    taxonomy, reviewed = fresh_taxonomy(asset), fresh_review(asset)
    _require(taxonomy is not None, 'selected taxonomy missing')
    permissions = {name: asset.get('permissions', {}).get(name, 'unknown')
                   for name in ('display', 'analysis', 'export')}
    width, height = asset['width'], asset['height']
    kind = asset.get('kind', 'advertisement')
    case = {'case_id': asset['id'], 'revision': asset['revision'], 'title': asset['title'],
            'summary_zh': ('人工审核收录的设计参考：' if kind == 'reference' else '人工审核收录的广告素材：') + asset['title'],
            'brand_or_team': asset.get('brand') or '未标注', 'review_status': 'approved',
            'display_permission': 'allowed', 'permissions': permissions,
            'analysis_version': 'manual-ad-review-1', 'model_version': 'none', 'tags': taxonomy['tags'],
            'sources': [{'source_id': 'source-1', 'url': asset['source_url'],
                         'display_permission': 'allowed', 'permissions': permissions}],
            'images': [{'image_id': 'image-1', 'source_id': 'source-1', 'path': relative,
                        'display_permission': 'allowed', 'permissions': permissions,
                        'source_url': asset.get('source_image_url'), 'width': width, 'height': height}],
            'claims': [{'claim_id': 'dimensions', 'kind': 'visual_observation',
                        'text': f'图片尺寸为 {width} × {height} 像素。', 'source_ids': [], 'image_ids': ['image-1']}],
            'editorial': {'provenance': 'operator_supplied_not_model_verified',
                          'project_id': asset.get('project_id'), 'material_kind': kind,
                          'marketing_purposes': sorted(set(asset['purposes'])), 'taxonomy_reviewed': True,
                          'reviewed_taxonomy': taxonomy,
                          **{name: asset.get(name) or '' for name in ('description', 'ocr_text', 'reason')}}}
    if reviewed is not None:
        case.update(summary_zh=reviewed['summary_zh'], model_version=reviewed['model_version'],
                    analysis_version=('assistant-design-review-1' if reviewed['provenance'] == 'assistant_editorial_review'
                                      else 'automated-design-review-1' if reviewed['provenance'] == 'model_automated_review'
                                      else 'human-design-review-1'))
        case['claims'] = [{'claim_id': 'design-' + field, 'kind': reviewed['design'][field]['kind'],
                           'text': reviewed['design'][field]['text'], 'design_field': field,
                           'source_ids': [], 'image_ids': ['image-1']}
                          for field in DESIGN_FIELDS if reviewed['design'][field]['text'].strip()]
        case['editorial'].update(provenance=reviewed['provenance'], reviewed_analysis=reviewed)
        if reviewed['provenance'] == 'model_automated_review':
            case['editorial']['review_method'] = 'automated'
    if asset.get('publication_use_basis') is not None:
        case['editorial']['publication_use_basis'] = asset['publication_use_basis']
    return case


def _verify_legacy_candidate(shadow, publication_id, trusted_keys):
    """Protocol verification with streaming hashes, without pixel decoding."""
    from datetime import datetime
    from omnisignal.knowledge import release as protocol
    directory = protocol._file(shadow, 'releases/' + protocol._identifier(publication_id))
    manifest = protocol._load(protocol._file(directory, 'manifest.json'))
    protocol.verify_signature(manifest, trusted_keys)
    recipient = protocol._scope(manifest)
    protocol._identifier(manifest.get('release_id')); protocol._integer(manifest.get('sequence'))
    protocol._text(manifest.get('created_at'), 'created_at')
    stamp = datetime.fromisoformat(manifest['created_at'].replace('Z', '+00:00'))
    protocol._require(stamp.utcoffset() is not None and stamp.utcoffset().total_seconds() == 0, 'invalid timestamp')
    protocol._text(manifest.get('taxonomy_version'), 'taxonomy_version')
    parent = manifest.get('parent_release_id')
    protocol._require((manifest.get('kind') == 'full' and parent is None) or
                      (manifest.get('kind') == 'delta' and isinstance(parent, str) and bool(protocol.ID.fullmatch(parent))),
                      'invalid release kind or parent')
    files = manifest.get('files')
    protocol._require(isinstance(files, list) and 1 <= len(files) <= protocol.MAX_RECORDS*500+1, 'invalid inventory')
    names, total = {}, 0
    for entry in files:
        name, size = protocol._relative(entry['path']), entry['size']
        protocol._require(name == 'records.jsonl' or name.startswith('images/'), 'invalid namespace')
        protocol._require(name not in names and type(size) is int and size >= 0, 'invalid file')
        total += size
        protocol._require(total <= protocol.MAX_PACKAGE_BYTES, 'package size limit')
        if name.startswith('images/'):
            _verify_bound_file(protocol._file(directory, name), entry['sha256'], size)
        else:
            protocol._require(_stream_sha(protocol._file(directory, name), size) == entry['sha256'], 'candidate file hash mismatch')
        names[name] = entry['sha256']
    protocol._require('records.jsonl' in names, 'missing records')
    actual = set()
    for path in directory.rglob('*'):
        _checked_path(path)
        if path.is_file():
            actual.add(path.relative_to(directory).as_posix())
    protocol._require(actual == set(names) | {'manifest.json'}, 'unlisted release file')
    records, ids, refs = [], set(), set()
    with protocol._file(directory, 'records.jsonl').open('rb') as stream:
        while line := stream.readline(protocol.MAX_RECORD_BYTES+2):
            protocol._require(len(line) <= protocol.MAX_RECORD_BYTES+1, 'oversized record')
            record = protocol._decode(line)
            refs |= protocol._record(record)
            protocol._record_scope(record, recipient)
            protocol._require(record['case_id'] not in ids, 'duplicate case')
            if recipient is not None and record['op'] == 'upsert':
                case = record['case']
                protocol._require(names.get(case['images'][0]['path']) ==
                                  case['editorial']['publication_use_basis']['sha256'], 'library image mismatch')
            ids.add(record['case_id']); records.append(record)
            protocol._require(len(records) <= protocol.MAX_RECORDS, 'record limit')
    protocol._require(refs == set(names)-{'records.jsonl'}, 'object references mismatch')
    protocol._require(type(manifest.get('records_count')) is int and manifest['records_count'] == len(records), 'record count mismatch')
    return manifest, records, names


def _object_header(path):
    """Bounded structural headers, no Pillow/native decoder or payload read.

    Pixel validity remains the child's job. Full object SHA is checked separately.
    Unknown formats/animation and inconsistent/truncated metadata fail closed.
    """
    from omnisignal.knowledge.release import _require
    with _checked_path(path).open('rb') as stream:
        size = os.fstat(stream.fileno()).st_size
        def read(count):
            _require(stream.tell()+count <= size, 'truncated candidate header')
            value = stream.read(count)
            _require(len(value) == count, 'truncated candidate header')
            return value
        def jump(position):
            _require(stream.tell() <= position <= size, 'invalid candidate segment')
            stream.seek(position)
        signature = read(12)
        dimensions = None
        if signature[:8] == b'\x89PNG\r\n\x1a\n':
            mime = 'image/png'
            stream.seek(8)
            for index in range(65536):
                length, kind = int.from_bytes(read(4), 'big'), read(4)
                end = stream.tell()+length+4
                _require(kind not in (b'acTL', b'fcTL', b'fdAT'), 'animated candidate image')
                if index == 0:
                    _require(kind == b'IHDR' and length == 13, 'invalid PNG header')
                    header = read(13)
                    dimensions = (int.from_bytes(header[:4], 'big'), int.from_bytes(header[4:8], 'big'))
                else:
                    _require(kind != b'IHDR', 'duplicate PNG header')
                jump(end)
                if kind == b'IEND':
                    # Match the existing decoder's accepted trailing-byte domain.
                    # Independent stream SHA still covers the complete file.
                    _require(length == 0, 'invalid PNG end')
                    break
            else:
                raise KnowledgeError('candidate header segment limit')
        elif signature[:2] == b'\xff\xd8':
            mime = 'image/jpeg'
            stream.seek(2)
            for _ in range(65536):
                _require(read(1) == b'\xff', 'invalid JPEG marker')
                marker = read(1)[0]
                # Bounded padding scan; no unbounded reads even for bad input.
                for _padding in range(256):
                    if marker != 255:
                        break
                    marker = read(1)[0]
                _require(marker not in (0, 255, 0xD8, 0xD9) and not 0xD0 <= marker <= 0xD7,
                         'invalid JPEG header marker')
                length = int.from_bytes(read(2), 'big')
                _require(length >= 2, 'invalid JPEG segment')
                end = stream.tell()+length-2
                if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    _require(dimensions is None and length >= 8, 'invalid JPEG frame')
                    header = read(6)
                    dimensions = (int.from_bytes(header[3:5], 'big'), int.from_bytes(header[1:3], 'big'))
                    _require(length == 8+3*header[5], 'invalid JPEG components')
                elif marker == 0xE2 and length >= 6:
                    _require(read(4) != b'MPF\x00', 'multi-picture candidate image')
                jump(end)
                if marker == 0xDA:
                    _require(dimensions is not None, 'JPEG dimensions missing')
                    break
            else:
                raise KnowledgeError('candidate header segment limit')
        elif signature[:4] == b'RIFF' and signature[8:] == b'WEBP':
            mime = 'image/webp'
            declared_end = int.from_bytes(signature[4:8], 'little')+8
            _require(12 <= declared_end <= size, 'invalid WebP container length')
            size = declared_end  # Parse only RIFF; full-file SHA includes its tail.
            canvas, frames = None, 0
            for _ in range(65536):
                if stream.tell() == size:
                    break
                kind, length = read(4), int.from_bytes(read(4), 'little')
                end = stream.tell()+length+(length & 1)
                _require(kind not in (b'ANIM', b'ANMF'), 'animated candidate image')
                if kind == b'VP8X':
                    _require(canvas is None and frames == 0 and length == 10, 'invalid extended WebP header')
                    header = read(10)
                    _require(not header[0] & 2, 'animated candidate image')
                    canvas = (int.from_bytes(header[4:7], 'little')+1, int.from_bytes(header[7:10], 'little')+1)
                elif kind == b'VP8 ':
                    _require(length >= 10, 'invalid WebP frame')
                    header = read(10)
                    _require(not header[0] & 1 and header[3:6] == b'\x9d\x01\x2a', 'invalid WebP frame header')
                    dimensions = (int.from_bytes(header[6:8], 'little') & 0x3fff,
                                  int.from_bytes(header[8:10], 'little') & 0x3fff)
                    frames += 1
                elif kind == b'VP8L':
                    _require(length >= 5, 'invalid lossless WebP frame')
                    header = read(5)
                    _require(header[0] == 0x2f and header[4] >> 5 == 0, 'invalid lossless WebP header')
                    bits = int.from_bytes(header[1:], 'little')
                    dimensions = ((bits & 0x3fff)+1, ((bits >> 14) & 0x3fff)+1)
                    frames += 1
                jump(end)
            else:
                raise KnowledgeError('candidate header segment limit')
            _require(frames == 1 and (canvas is None or canvas == dimensions), 'inconsistent WebP dimensions')
        else:
            raise KnowledgeError('unsupported candidate image')
        _require(dimensions is not None and min(dimensions) > 0 and dimensions[0]*dimensions[1] <= 40_000_000,
                 'candidate image pixel limit')
        return {'mime': mime, 'width': dimensions[0], 'height': dimensions[1]}


def _pointer_bytes(shadow, name):
    from omnisignal.knowledge.release import _file, _require, MAX_RECORD_BYTES
    path = _file(shadow, name)
    if not path.exists():
        return None
    _require(path.is_file() and path.stat().st_size <= MAX_RECORD_BYTES, 'invalid candidate pointer')
    return path.read_bytes()


def _verify_candidate_changes(shadow, before, allowed, target_pointer, other_pointer, other_bytes):
    from .publication_candidate import _inventory
    from omnisignal.knowledge.release import _require
    after = _inventory(shadow)
    _require(set(before) <= set(after), 'candidate removed baseline content')
    _require(all(after[name] == metadata for name, metadata in before.items() if name != target_pointer),
             'candidate changed immutable baseline content')
    _require(set(after)-set(before) <= allowed, 'candidate contains unverified additions')
    _require(_pointer_bytes(shadow, other_pointer) == other_bytes, 'candidate changed other protocol pointer')


def _frozen_record_hashes(shadow):
    from .publishing import current_publication_cases
    from omnisignal.knowledge.release import canonical, digest, make_record
    return {case_id: digest(canonical(make_record(case)))
            for case_id, case in current_publication_cases(shadow).items()}


def _verify_candidate(shadow, selected, publication_id, recipient, result, key_id, public_key, policy,
                      baseline_records):
    from omnisignal.knowledge import release as protocol, snapshot_v3 as v3
    from omnisignal.knowledge.scope import envelope_recipient
    trusted = {key_id: public_key}
    use_v3 = (policy['OMNISIGNAL_SNAPSHOT_V3_ENABLED'] or 'false').strip().lower() in ('true', '1')
    if use_v3:
        pointer = v3.read_snapshot_latest(shadow)
        manifest = v3.read_manifest(shadow, publication_id, trusted)
        records, objects = v3.snapshot_inventory(shadow, manifest, verify_images=False)
        for sha, entry in objects.items():
            object_path = protocol._file(v3.storage(shadow), 'objects/' + sha)
            header = _object_header(object_path)
            protocol._require(all(header[field] == entry[field] for field in ('mime', 'width', 'height')),
                              'snapshot object header mismatch')
            # Header reads happen first so the final verified stream can advise
            # the entire immutable file, including header pages, on its own fd.
            _verify_bound_file(object_path, sha, entry['size'])
        hashes = {image['path']: image['path'].split('/')[-1].split('.')[0]
                  for record in records for image in record['case']['images']}
        manifest_path = protocol._file(v3.storage(shadow), 'releases/' + publication_id + '/manifest.json')
        allowed = {'v3/latest.json', 'v3/releases/' + publication_id + '/manifest.json'}
        allowed.update('v3/parts/' + part['sha256'] for part in manifest['parts'])
        allowed.update('v3/objects/' + sha for sha in objects)
    else:
        pointer = protocol.read_latest(shadow)
        manifest, records, hashes = _verify_legacy_candidate(shadow, publication_id, trusted)
        manifest_path = protocol._file(shadow, 'releases/' + publication_id + '/manifest.json')
        allowed = {'latest.json', 'releases/' + publication_id + '/manifest.json'}
        allowed.update('releases/' + publication_id + '/' + name for name in hashes)
    manifest_sha = _stream_sha(manifest_path)
    protocol._require(pointer is not None and pointer['release_id'] == publication_id
                      and pointer['sequence'] == manifest['sequence']
                      and pointer.get('manifest_sha256') == manifest_sha, 'candidate pointer mismatch')
    actual_recipient = manifest['recipient'] if use_v3 else envelope_recipient(manifest)
    protocol._require(manifest['release_id'] == publication_id and actual_recipient == recipient,
                      'candidate manifest identity mismatch')
    protocol._require(result.get('release_id') == publication_id and result.get('recipient') == recipient
                      and result.get('sequence') == manifest['sequence'] and result.get('key_id') == key_id
                      and result.get('status') == 'published' and result.get('receipt_status') == 'unconfirmed'
                      and result.get('kind') == manifest['kind']
                      and result.get('assets_count') == manifest['records_count']
                      and result.get('requested_assets_count') == len(selected)
                      and result.get('taxonomy_version') == manifest['taxonomy_version']
                      and result.get('manifest_sha256') == manifest_sha, 'candidate receipt mismatch')
    by_id = {record['case_id']: record for record in records}
    expected_records = []
    for asset in selected:
        record = by_id.get(asset['id'])
        protocol._require(record is not None and record['op'] == 'upsert', 'selected record missing')
        case = record['case']
        protocol._require(len(case['images']) == 1, 'selected image count mismatch')
        relative = case['images'][0]['path']
        protocol._require(hashes.get(relative) == asset['sha256'] and _stream_sha(asset['image_path']) == asset['sha256'],
                          'selected original hash mismatch')
        if use_v3:
            descriptor = objects[asset['sha256']]
            protocol._require(all(descriptor[field] == asset[field] for field in ('width', 'height')),
                              'selected original dimensions mismatch')
        expected = protocol.make_record(_expected_selected_case(asset, relative))
        protocol._require(record == expected,
                          'selected record content mismatch')
        expected_records.append(expected)
    if use_v3:
        protocol._require(manifest['request_hash'] == v3.request_hash(expected_records, recipient),
                          'candidate request hash mismatch')
        protocol._require(result.get('schema_version') == 3 and result.get('parts_count') == len(manifest['parts'])
                          and result.get('image_count') == manifest['image_count']
                          and result.get('image_bytes') == manifest['image_bytes'], 'snapshot receipt mismatch')
    expected_hashes = {record['case_id']: protocol.digest(protocol.canonical(record)) for record in expected_records}
    if use_v3 or manifest['kind'] == 'full':
        expected_hashes = {**baseline_records, **expected_hashes}
    actual_hashes = {record['case_id']: protocol.digest(protocol.canonical(record)) for record in records}
    protocol._require(actual_hashes == expected_hashes, 'candidate historical content mismatch')
    return allowed


def build_candidate(store_root, shadow, selected, actor, publication_id, recipient):
    from omnisignal.knowledge import image_validation
    if _pilot.get() is not None:
        try:
            matches = _pilot.get() == _pilot_identity(store_root, selected, recipient)
        except (KeyError, TypeError, ValueError):
            matches = False
        if not matches:
            raise KnowledgeError('publication_pilot_selection_mismatch')
    if image_validation.enabled():
        raise KnowledgeError('publication_nested_decoder_unsupported')
    # selected binds SHA, revision and projected use basis; target binds recipient.
    policy = {name: os.environ.get(name) for name in POLICY_ENV}
    root, shadow = _candidate_paths(store_root, shadow, recipient, policy['OMNISIGNAL_KNOWLEDGE_DIR'])
    policy['signing_public_identity'] = _signing_identity()
    public_key = _signing_public_key()
    from cryptography.hazmat.primitives import serialization
    public_identity = hashlib.sha256(public_key.public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)).hexdigest()
    if public_identity != policy['signing_public_identity']:
        raise KnowledgeError('publication_signing_identity_changed')
    key_id = policy['OMNISIGNAL_KNOWLEDGE_KEY_ID'] or 'ed25519-' + public_identity[:16]
    frozen = json.dumps([selected, publication_id, recipient, policy], sort_keys=True, default=str)
    identity = hashlib.sha256(frozen.encode()).hexdigest()
    directory = root / '.publication-process-v1' / identity
    directory.mkdir(parents=True, exist_ok=True)
    status_path = directory / 'status.json'
    if _outcome.get() is not None:
        _outcome.get()['status_path'] = status_path
    now = int(time.time())
    state = _load_state(status_path, identity) if status_path.exists() else {
        'id': identity, 'source_commit': policy['OMNISIGNAL_SOURCE_COMMIT'],
        'created_at': now, 'deadline': now + WAIT_SECONDS, 'attempts': 0}
    if state.get('state') == 'blocked':
        raise ResourceBlocked(state['reason'])
    if now >= state['deadline']:
        state.update(state='blocked', reason='publication_wait_deadline', next_attempt_at=None)
        _atomic_json(status_path, state)
        raise ResourceBlocked('publication_wait_deadline')
    if state.get('next_attempt_at', 0) and now < state['next_attempt_at']:
        raise ResourceBlocked('publication_retry_not_due')
    nonce = uuid.uuid4().hex
    attempt = directory / nonce
    attempt.mkdir(mode=0o700)
    request = {'root': str(root), 'shadow': str(shadow), 'selected': selected, 'actor': actor,
               'publication_id': publication_id, 'recipient': recipient, 'nonce': nonce,
               'knowledge_dir': policy['OMNISIGNAL_KNOWLEDGE_DIR'],
               'source_commit': policy['OMNISIGNAL_SOURCE_COMMIT']}
    _atomic_json(attempt/'request.json', request)
    state.update(state='running', attempts=state['attempts']+1, attempt=nonce, next_attempt_at=None)
    _atomic_json(status_path, state)
    reason = None
    child_invoked = False
    try:
        from .publication_candidate import _inventory
        before = _inventory(shadow)
        # Retain only small digests; release full metadata before parent trim.
        baseline_records = _frozen_record_hashes(shadow)
        target_pointer = ('v3/latest.json' if (policy['OMNISIGNAL_SNAPSHOT_V3_ENABLED'] or 'false').strip().lower()
                          in ('true', '1') else 'latest.json')
        other_pointer = 'latest.json' if target_pointer == 'v3/latest.json' else 'v3/latest.json'
        other_bytes = _pointer_bytes(shadow, other_pointer)
        from .allocator_reclaim import release_idle_pages
        state['allocator_reclaim'] = release_idle_pages()
        _atomic_json(status_path, state)
        child_invoked = True  # From here on, do not infer that no child ran.
        process = subprocess.run([sys.executable, '-m', __name__, str(attempt)],
                                 env=child_environment(policy), stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 timeout=max(0.001, min(CHILD_TIMEOUT, state['deadline'] - time.time())))
        response = json.loads((attempt/'result.json').read_text(encoding='utf-8')) if (attempt/'result.json').exists() else {}
        if response.get('nonce') != nonce:
            reason = 'publication_child_result_missing'
        elif response.get('status') == 'ready' and process.returncode == 0:
            if os.environ.get('OMNISIGNAL_SOURCE_COMMIT') != policy['OMNISIGNAL_SOURCE_COMMIT']:
                state.update(state='blocked', reason='publication_source_commit_changed', next_attempt_at=None)
                _atomic_json(status_path, state)
                raise KnowledgeError('publication_source_commit_changed')
            if os.environ.get('OMNISIGNAL_KNOWLEDGE_DIR') != policy['OMNISIGNAL_KNOWLEDGE_DIR']:
                state.update(state='blocked', reason='publication_knowledge_directory_changed', next_attempt_at=None)
                _atomic_json(status_path, state)
                raise KnowledgeError('publication_knowledge_directory_changed')
            if _signing_identity() != policy['signing_public_identity']:
                state.update(state='blocked', reason='publication_signing_identity_changed', next_attempt_at=None)
                _atomic_json(status_path, state)
                raise KnowledgeError('publication_signing_identity_changed')
            result = response['result']
            if result.get('version') != publication_id:
                reason = 'publication_child_result_invalid'
            else:
                try:
                    from omnisignal.knowledge.cas_file_cache import cas_file_cache_scope
                    with cas_file_cache_scope() as parent_cache:
                        try:
                            allowed = _verify_candidate(shadow, selected, publication_id, recipient, result,
                                                        key_id, public_key, policy, baseline_records)
                            _verify_candidate_changes(shadow, before, allowed, target_pointer, other_pointer, other_bytes)
                        finally:
                            response.setdefault('metrics', {})['parent_file_cache_advice'] = dict(parent_cache)
                except (OSError, ValueError, TypeError, KeyError, AttributeError):
                    state.update(state='blocked', reason='publication_parent_verification_failed', next_attempt_at=None,
                                 metrics=response.get('metrics', {}))
                    _atomic_json(status_path, state)
                    raise KnowledgeError('publication_parent_verification_failed') from None
                state.update(state='prepared', activated=False, reason=None, next_attempt_at=None, metrics=response.get('metrics', {}))
                _atomic_json(status_path, state)
                return result
        elif response.get('status') == 'blocked' and response.get('reason') == 'publication_admission_deadline':
            state.update(state='blocked', reason='publication_admission_deadline', next_attempt_at=None,
                         metrics=response.get('metrics', {}))
            _atomic_json(status_path, state)
            raise ResourceBlocked('publication_admission_deadline')
        elif response.get('status') == 'invalid':
            state.update(state='blocked', reason='publication_candidate_invalid', next_attempt_at=None)
            _atomic_json(status_path, state)
            raise KnowledgeError('publication_candidate_invalid')
        else:
            reason = response.get('reason', 'publication_child_exit')
            state['metrics'] = response.get('metrics', {})
    except subprocess.TimeoutExpired:
        # subprocess.run kills and reaps this private builder; no model call is involved.
        reason = 'publication_child_timeout'
    except KnowledgeError:
        if not child_invoked:
            # Invalid baseline/request evidence is a terminal rejection, not an
            # executing child. Preserve the original exception for the caller;
            # expose only a fixed safe reason in persistent telemetry.
            state.update(state='blocked', reason='publication_prechild_validation_failed',
                         next_attempt_at=None, child_started=False)
            _atomic_json(status_path, state)
        raise  # Business/identity rejection must retain its BLOCKED state.
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        reason = 'publication_child_protocol_error'
    state.update(state='waiting', reason=reason, next_attempt_at=int(time.time())+RETRY_SECONDS)
    _atomic_json(status_path, state)
    raise ResourceBlocked(reason)


def child(attempt):
    began = time.monotonic()
    attempt_deadline = began + CHILD_TIMEOUT
    # Bound an orphan's entire lifetime, including validation of its private request.
    watchdog = threading.Timer(CHILD_TIMEOUT, lambda: os._exit(124))
    watchdog.daemon = True
    watchdog.start()
    try:
        attempt = _checked_path(attempt)
        request = json.loads((attempt/'request.json').read_text(encoding='utf-8'))
        if request.get('knowledge_dir') != os.environ.get('OMNISIGNAL_KNOWLEDGE_DIR'):
            raise ValueError('publication knowledge directory mismatch')
        if request.get('source_commit') != os.environ.get('OMNISIGNAL_SOURCE_COMMIT'):
            raise ValueError('publication source commit mismatch')
        root, shadow = _candidate_paths(request['root'], request['shadow'], request['recipient'],
                                        request.get('knowledge_dir'))
        if attempt.parent.parent != root/'.publication-process-v1' or attempt.name != request['nonce']:
            raise ValueError('invalid private attempt')
        state = _load_state(attempt.parent/'status.json', attempt.parent.name)
        if state.get('attempt') != request['nonce'] or state.get('state') != 'running':
            raise ValueError('inactive private attempt')
        remaining = state['deadline'] - time.time()
        if remaining <= 0:
            raise ValueError('private attempt deadline expired')
        watchdog.cancel()
        # Private-request validation consumes this same attempt, never a new 600s.
        attempt_deadline = min(attempt_deadline, time.monotonic() + remaining)
        watchdog = threading.Timer(max(0.001, attempt_deadline-time.monotonic()), lambda: os._exit(124))
        watchdog.daemon = True
        watchdog.start()
    except BaseException:
        watchdog.cancel()
        raise
    result = {'nonce': request['nonce']}
    reclaim_metrics = {'requests': 0, 'last': None}
    file_cache_metrics = {}
    admission_wait_metrics = {}
    prevalidation = None
    blocked_observation = None

    def reclaim_idle_pages():
        from .allocator_reclaim import release_idle_pages
        reclaim_metrics['requests'] += 1
        reclaim_metrics['last'] = release_idle_pages()

    try:
        from omnisignal.knowledge import image_validation
        if image_validation.enabled():
            raise KnowledgeError('publication_nested_decoder_unsupported')
        with _lock(root/'.publication-process-v1'/'child-owner'):
            from .publishing import publish_assets
            from omnisignal.knowledge.cas_file_cache import cas_file_cache_scope
            with resource_scope(root, on_memory_pressure=reclaim_idle_pages,
                                admission_deadline=state['deadline'],
                                # Reserve shutdown/receipt time inside, never beyond,
                                # the original hard watchdog deadline.
                                admission_attempt_deadline=attempt_deadline-1.0,
                                admission_wait_metrics=admission_wait_metrics), cas_file_cache_scope() as file_cache_metrics:
                from omnisignal.knowledge import snapshot_v3
                if snapshot_v3.enabled() and snapshot_v3.read_snapshot_latest(shadow) is not None:
                    from cryptography.hazmat.primitives import serialization
                    public_key = _signing_public_key()
                    public_identity = hashlib.sha256(public_key.public_bytes(
                        serialization.Encoding.Raw, serialization.PublicFormat.Raw)).hexdigest()
                    key_id = os.environ.get('OMNISIGNAL_KNOWLEDGE_KEY_ID') or 'ed25519-' + public_identity[:16]
                    prevalidation = snapshot_v3.prevalidate_snapshot_images(
                        shadow, {key_id: public_key}, request['recipient'])
                value = publish_assets(shadow, request['selected'], request['actor'],
                                       publication_id=request['publication_id'], recipient=request['recipient'])
            result.update(status='ready', result=value)
    except ResourceBlocked as exc:
        blocked_observation = exc.observation
        result.update(status='blocked' if exc.reason == 'publication_admission_deadline' else 'deferred',
                      reason=exc.reason)
    except KnowledgeError as exc:
        # Lock contention is retryable; invalid content/signing remains blocked.
        if str(exc) == 'publisher is locked':
            result.update(status='deferred', reason='publication_child_busy')
        elif str(exc) == 'image validation resource_blocked':
            result.update(status='deferred', reason='image_validation_resource_blocked')
        else:
            result.update(status='invalid', reason='publication_candidate_invalid')
    except Exception:
        result.update(status='deferred', reason='publication_child_exception')
    result['metrics'] = {'pid': os.getpid(), 'source_commit': os.environ.get('OMNISIGNAL_SOURCE_COMMIT'),
                         'allocator_reclaim': reclaim_metrics,
                         'admission_wait': admission_wait_metrics,
                         'file_cache_advice': file_cache_metrics,
                         'snapshot_prevalidation': prevalidation,
                         'resource_blocked_observation': blocked_observation,
                         'elapsed_ms': int((time.monotonic()-began)*1000)}
    try:
        from omnisignal.knowledge.decode_success_cache import cache_stats
        result['metrics']['decode_cache'] = cache_stats()
    except ImportError:
        pass  # Separate O2-B branch may not have been integrated yet.
    _atomic_json(attempt/'result.json', result)
    watchdog.cancel()
    return 0


if __name__ == '__main__':
    raise SystemExit(child(sys.argv[1]))
