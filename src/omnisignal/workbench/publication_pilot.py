"""Durable exact-batch operator pilot; never enables automatic publication.

Caller must authenticate an administrator before passing verified_actor. No HTTP or
provider-analysis entrypoint exists here. Unknown attempts are queried, never replayed.
"""
from copy import deepcopy
from contextlib import contextmanager, ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import time

from omnisignal.knowledge.release import _lock, KnowledgeError
from omnisignal.knowledge.resource_control import ResourceBlocked
from . import publication_process
from .publication_use import validate_policy, library_recipient
from .library_publication import target_root
from .publishing import publish_store_assets, publication_snapshot_ids
from .receiver_budget import select_publication_batch, ReceiptUnavailable
from .store import require, Conflict


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def _directory(store, pilot_id):
    require(isinstance(pilot_id, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}', pilot_id), 'invalid_pilot_id')
    base = store.root / '.publication-pilots-v1'
    directory = base / pilot_id
    require(not base.is_symlink() and not directory.is_symlink(), 'invalid_pilot_path')
    return directory


def _read(path):
    require(not path.is_symlink() and path.is_file() and path.stat().st_size <= 64000, 'pilot_state_unreadable')
    try:
        wrapper = json.loads(path.read_text(encoding='utf-8'))
        value = wrapper['value']
        require(isinstance(value, dict) and wrapper['sha256'] == _digest(value), 'pilot_state_unreadable')
        return value
    except (OSError, ValueError, KeyError, TypeError):
        raise Conflict('pilot_state_unreadable') from None


def _lock_only(directory):
    """An admission attempt may create its lock before either durable record."""
    try:
        entries = list(directory.iterdir())
    except OSError:
        raise Conflict('pilot_state_unreadable') from None
    return (len(entries) == 1 and entries[0].name == '.publish.lock'
            and not entries[0].is_symlink() and entries[0].is_file())


@contextmanager
def _pilot_locks(store, directory):
    with ExitStack() as stack:
        try:
            stack.enter_context(_lock(directory))
            stack.enter_context(_lock(store.root / '.auto-editorial'))
        except KnowledgeError as exc:
            if str(exc) == 'publisher is locked':
                raise Conflict('publication_pilot_busy') from None
            raise
        # Only lock acquisition is translated; business errors retain their type.
        yield


def _write(path, value):
    require(not path.is_symlink() and not path.with_suffix('.tmp').is_symlink(), 'invalid_pilot_path')
    publication_process._atomic_json(path, {'value': value, 'sha256': _digest(value)})


def _public(intent, state):
    return {'pilot_id': intent['pilot_id'], 'manifest_sha256': _digest(intent['manifest']),
            'asset_count': len(intent['manifest']), **{key: state.get(key) for key in
            ('state', 'version', 'reason', 'next_attempt_at', 'created_at', 'updated_at', 'child_id')},
            'auto_publish_changed': False, 'model_calls': 0}


def _reconciled(store, intent):
    with store.db() as db:
        for version in intent['publication_ids']:
            row = db.execute('SELECT document FROM releases WHERE version=?', (version,)).fetchone()
            if row:
                receipt = json.loads(row[0])
                require(receipt.get('status') == 'published' and receipt.get('version') == version
                        and receipt.get('recipient') == intent['recipient'], 'pilot_release_identity_mismatch')
                return version
    return None


def status(store, pilot_id):
    """Read only; a committed release reconciles a lost response without re-signing."""
    directory = _directory(store, pilot_id)
    if not directory.exists() or _lock_only(directory):
        return {'pilot_id': pilot_id, 'state': 'not_found'}
    intent = _read(directory / 'intent.json')
    require(intent.get('pilot_id') == pilot_id, 'pilot_state_unreadable')
    state = _read(directory / 'status.json')
    require(state.get('state') in ('running', 'waiting', 'failed', 'completed'), 'pilot_state_unreadable')
    version = _reconciled(store, intent)
    if version:
        state = {**state, 'state': 'completed', 'version': version, 'reason': None, 'next_attempt_at': None}
    elif state['state'] == 'completed':
        raise Conflict('pilot_completed_release_missing')
    return _public(intent, state)


def run_pilot(store, editorial, pilot_id, asset_ids, expected_revisions, verified_actor, reason):
    require(isinstance(asset_ids, list) and 1 <= len(asset_ids) <= 5
            and all(isinstance(x, str) and 0 < len(x) <= 128 for x in asset_ids)
            and len(set(asset_ids)) == len(asset_ids), 'invalid_pilot_manifest')
    require(isinstance(expected_revisions, dict) and set(expected_revisions) == set(asset_ids)
            and all(type(v) is int and v >= 0 for v in expected_revisions.values()), 'invalid_pilot_revisions')
    require(isinstance(verified_actor, str) and 0 < len(verified_actor) <= 200
            and not verified_actor.startswith('system:')
            and isinstance(reason, str) and 0 < len(reason.strip()) <= 500, 'invalid_pilot_operator_intent')
    request = {'asset_ids': sorted(asset_ids), 'expected_revisions': expected_revisions,
               'verified_actor': verified_actor, 'reason': reason}
    directory = _directory(store, pilot_id)
    with _pilot_locks(store, directory):
        existing = (directory / 'intent.json').exists()
        if existing:
            intent = _read(directory / 'intent.json')
            require(intent.get('pilot_id') == pilot_id and intent.get('request') == request, 'pilot_identity_conflict')
            observed = status(store, pilot_id)
            if observed['state'] != 'waiting' or time.time() < (observed['next_attempt_at'] or float('inf')):
                return observed
            state = _read(directory / 'status.json')
        else:
            require(_lock_only(directory), 'pilot_state_unreadable')
            intent, state = None, None
        config = editorial.configuration()
        require(config and config['enabled'] is True and config['auto_publish'] is False, 'pilot_requires_automatic_publication_disabled')
        policy = validate_policy(config.get('publication_authorized'), source_ids=config['source_ids'])
        require(policy is not None, 'pilot_publication_policy_required')
        manifest = []
        for asset_id in sorted(asset_ids):
            asset = store.asset(asset_id)
            require(asset is not None and asset['revision'] == expected_revisions[asset_id]
                    and asset['source_id'] in config['source_ids'], 'pilot_asset_changed')
            manifest.append({key: asset[key] for key in ('id', 'revision', 'sha256')})
        # Also validate every SHA and exact process-scope identity before intent.
        recipient = library_recipient(policy)
        publication_process._pilot_identity(store.root, manifest, recipient)
        root = str(target_root(store, policy, editorial.publication_root).resolve())
        environment = _digest({**{key: os.getenv(key) for key in publication_process.POLICY_ENV},
                               'signing_public_identity': publication_process._signing_identity()})
        frozen = {'manifest': manifest, 'policy': policy, 'recipient': recipient,
                  'publication_root': root, 'environment_sha256': environment,
                  'source_ids': sorted(config['source_ids'])}
        if intent:
            require(all(intent.get(key) == value for key, value in frozen.items()), 'pilot_frozen_inputs_changed')
        else:
            now = int(time.time())
            intent = {'schema_version': 1, 'pilot_id': pilot_id, 'request': deepcopy(request), **frozen,
                      'publication_ids': publication_snapshot_ids(manifest, recipient), 'created_at': now}
            state = {'state': 'running', 'created_at': now, 'updated_at': now, 'next_attempt_at': None}
            _write(directory / 'intent.json', intent)
            _write(directory / 'status.json', state)
            try:
                with store.db() as db:
                    store.audit(db, pilot_id, verified_actor, 'publication_pilot_intent',
                                {'manifest_sha256': _digest(manifest), 'policy_sha256': _digest(policy),
                                 'asset_count': len(manifest), 'reason': reason})
            except Exception:
                state.update(state='failed', reason='pilot_intent_audit_failed')
                _write(directory / 'status.json', state)
                raise Conflict('pilot_intent_audit_failed') from None

        def policy_loader():
            current = editorial.configuration()
            require(current and current['enabled'] is True and current['auto_publish'] is False
                    and current.get('publication_authorized') == policy
                    and sorted(current['source_ids']) == intent['source_ids'], 'pilot_policy_changed')
            require(str(target_root(store, policy, editorial.publication_root).resolve()) == root, 'pilot_target_changed')
            return {**current, 'auto_publish': True}

        state.update(state='running', reason=None, next_attempt_at=None, updated_at=int(time.time()))
        _write(directory / 'status.json', state)
        outcome = {}
        try:
            policy_loader()
            selected, budget = select_publication_batch(store, manifest, policy, publication_root=editorial.publication_root)
            require(selected == manifest and budget.get('status') == 'ready'
                    and budget.get('receipt_status') == 'receiver_confirmed', 'pilot_receiver_full_batch_required')
            with publication_process.outcome_scope() as outcome, publication_process.pilot_scope(store.root, manifest, recipient):
                receipt = publish_store_assets(store, sorted(asset_ids), 'system:auto-editorial',
                    expected_revisions=expected_revisions, automated_only=True,
                    publication_root=editorial.publication_root, publication_policy=policy, policy_loader=policy_loader)
            require(receipt.get('status') == 'published' and receipt.get('version') in intent['publication_ids'], 'pilot_release_identity_mismatch')
            state.update(state='completed', version=receipt['version'], reason=None)
        except ResourceBlocked:
            child_path = outcome.get('status_path')
            if child_path:
                child = publication_process._load_state(child_path, child_path.parent.name)
                due = child.get('next_attempt_at')
                state.update(state='waiting' if child['state'] == 'waiting' and type(due) is int else 'failed',
                             next_attempt_at=due, child_id=child['id'], reason='publication_resource_deferred')
            else:
                state.update(state='failed', reason='publication_resource_state_unknown')
        except (Conflict, KnowledgeError, ReceiptUnavailable):
            state.update(state='failed', reason='publication_policy_capacity_or_validation_failed')
            child_path = outcome.get('status_path')
            if child_path:
                child = publication_process._load_state(child_path, child_path.parent.name)
                if child['state'] == 'waiting' and type(child.get('next_attempt_at')) is int:
                    state.update(state='waiting', reason='publication_activation_deferred',
                                 next_attempt_at=child['next_attempt_at'], child_id=child['id'])
        except Exception:
            # Do not turn a lost activation response into permission to rebuild.
            state.update(state='running', reason='publication_result_unknown_query_only')
        state['updated_at'] = int(time.time())
        _write(directory / 'status.json', state)
        return status(store, pilot_id)
