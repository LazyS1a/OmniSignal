"""Read-only signature/inventory and receiver identity checks; no image decoding."""
import argparse
import hashlib
import json
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))


def check_release(directory, trusted_keys):
    from omnisignal.knowledge.release import verify_signature
    raw = (directory / 'manifest.json').read_bytes()
    manifest = json.loads(raw)
    verify_signature(manifest, trusted_keys)
    seen = set()
    for entry in manifest['files']:
        name = entry['path']
        path = directory / name
        if (not isinstance(name, str) or '\\' in name or Path(name).is_absolute()
                or '..' in Path(name).parts or name in seen
                or not (name == 'records.jsonl' or name.startswith('images/'))
                or path.is_symlink() or directory.resolve() not in path.resolve().parents):
            raise ValueError('unsafe_inventory')
        seen.add(name)
        digest = hashlib.sha256()
        size = 0
        with path.open('rb') as stream:
            while block := stream.read(1024 * 1024):
                size += len(block)
                digest.update(block)
        if size != entry['size'] or digest.hexdigest() != entry['sha256']:
            raise ValueError('inventory_mismatch')
    actual = set()
    for path in directory.rglob('*'):
        if path.is_symlink():
            raise ValueError('symlink_inventory')
        if path.is_file():
            actual.add(path.relative_to(directory).as_posix())
    if 'records.jsonl' not in seen or actual != seen | {'manifest.json'}:
        raise ValueError('inventory_mismatch')
    return {'signature_verified': True, 'inventory_verified': True,
            'release_id': manifest['release_id'], 'sequence': manifest['sequence'],
            'manifest_sha256': hashlib.sha256(raw).hexdigest(), 'file_count': len(seen),
            'full_record_schema_and_image_decode_verified': False}


def compare_receiver(release, receiver):
    # Must be extracted from actual receiver state by authorized operator.
    # Never treat Omni receipt_status=unconfirmed or an HTTP 200 as reception.
    required = ('release_id', 'sequence', 'manifest_sha256')
    checks = {key: None if receiver.get(key) is None else receiver[key] == release[key] for key in required}
    status = receiver.get('task_status')
    checks['task_succeeded'] = None if status is None else status == 'SUCCEEDED'
    return {'checks': checks, 'receiver_identity_verified': all(v is True for v in checks.values()),
            'provenance_verified_by_helper': False,
            'business_acceptance': 'requires_target_case_visibility_and_usability_review'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--release-dir', type=Path, required=True)
    parser.add_argument('--public-key-pem', type=Path, required=True)
    parser.add_argument('--key-id', required=True)
    parser.add_argument('--receiver-evidence', type=Path)
    args = parser.parse_args()
    try:
        from cryptography.hazmat.primitives.serialization import load_pem_public_key
        result = check_release(args.release_dir, {args.key_id: load_pem_public_key(args.public_key_pem.read_bytes())})
        if args.receiver_evidence:
            result['receiver'] = compare_receiver(result, json.loads(args.receiver_evidence.read_text(encoding='utf-8-sig')))
        print(json.dumps(result))
        return 0 if not args.receiver_evidence or result['receiver']['receiver_identity_verified'] else 1
    except Exception:
        print(json.dumps({'verified': False, 'error': 'release_or_evidence_verification_failed'}))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())


def poll_receiver(client, path, task_id, *, attempts=36, interval=5, sleep=None):
    """GET only using an already authenticated pilot_readiness.Client.

    A different latest task is not evidence for this task. Never POST/retry here.
    """
    import time
    if not 1 <= attempts <= 120 or not 0.1 <= interval <= 10:
        raise ValueError('poll_bounds_invalid')
    sleep = sleep or time.sleep
    for index in range(attempts):
        response = client.request(path)
        task = response.get('task')
        if not isinstance(task, dict) or task.get('id') != task_id:
            return {'known': False, 'reason': 'target_task_not_visible', 'polls': index + 1}
        status = task.get('status')
        if status in ('SUCCEEDED', 'FAILED', 'CANCELED', 'CANCELLED'):
            return {'known': True, 'task_status': status, 'polls': index + 1}
        if status not in ('PENDING', 'RUNNING'):
            return {'known': False, 'reason': 'unknown_task_state', 'polls': index + 1}
        if index + 1 < attempts:
            sleep(interval)
    return {'known': False, 'reason': 'poll_budget_exhausted_preserve_task', 'polls': attempts}


if __name__ == '__main__':
    raise SystemExit(main())
