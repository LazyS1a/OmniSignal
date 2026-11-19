"""Separate store/knowledge volumes, real child signing, no network/providers."""
import json
import os
from pathlib import Path

import pytest

from omnisignal.knowledge.release import KnowledgeError, verify_release
from omnisignal.knowledge.scope import recipient_key
from omnisignal.workbench import publication_process as pp
from omnisignal.workbench.publishing import publish_store_assets
from test_publish_short_transactions import ready
from test_workbench_auto_editorial import setup as base_setup, ACTOR
from test_workbench_library_publication import POLICY, RECIPIENT, enable_library


def candidate(base, recipient=RECIPIENT):
    target = base if recipient is None else base/'libraries'/recipient_key(recipient)[:24]
    path = target/'.workbench'/'staging'/'candidate-fixture'/'root'
    path.mkdir(parents=True)
    return path


@pytest.mark.parametrize('change_after_child', [False, True])
def test_separate_configured_volume_real_child_signs_recipient_bound_library(tmp_path_factory, monkeypatch, change_after_child):
    fixture = base_setup.__wrapped__(tmp_path_factory.mktemp('ext'), monkeypatch)
    store, auto, item = ready(fixture)
    _, _, _, provider, key = fixture
    base = store.root.parent/'knowledge'
    monkeypatch.setenv('OMNISIGNAL_KNOWLEDGE_DIR', str(base))
    monkeypatch.setenv('OMNISIGNAL_DECODE_SUCCESS_CACHE', 'true')
    target = enable_library(store, auto)
    if change_after_child:
        original = pp.subprocess.run
        def run(*args, **kwargs):
            result = original(*args, **kwargs)
            monkeypatch.setenv('OMNISIGNAL_KNOWLEDGE_DIR', str(base.parent/'changed'))
            return result
        monkeypatch.setattr(pp.subprocess, 'run', run)
    before_calls = provider.calls
    with store.db() as db:
        jobs = list(map(tuple, db.execute('SELECT * FROM analysis_jobs')))
        selected = json.loads(db.execute('SELECT document FROM assets WHERE id=?', (item['id'],)).fetchone()[0])
    with pp.pilot_scope(store.root, [selected], RECIPIENT):
        if change_after_child:
            with pytest.raises(KnowledgeError, match='publication_knowledge_directory_changed'):
                publish_store_assets(store, [item['id']], ACTOR, automated_only=True,
                                     publication_policy=POLICY, policy_loader=auto.configuration)
            assert not (target/'latest.json').exists()
            assert pp.statuses(store.root)[0]['reason'] == 'publication_knowledge_directory_changed'
            assert provider.calls == before_calls
            return
        result = publish_store_assets(store, [item['id']], ACTOR, automated_only=True,
                                       publication_policy=POLICY, policy_loader=auto.configuration)
    assert result['status'] == 'published' and result['receipt_status'] == 'unconfirmed'
    manifest, records = verify_release(target/'releases'/result['version'], {'synthetic-key':key.public_key()})
    assert manifest['recipient'] == RECIPIENT and records[0]['case']['case_id'] == item['id']
    state = pp.statuses(store.root)[0]
    assert state['state'] == 'activated' and state['metrics']['pid'] != os.getpid()
    assert state['metrics']['decode_cache']['hits'] > 0
    request = json.loads(next((store.root/'.publication-process-v1').glob('*/*/request.json')).read_text(encoding='utf-8'))
    assert request['knowledge_dir'] == str(base) and request['recipient'] == RECIPIENT
    with store.db() as db:
        assert list(map(tuple, db.execute('SELECT * FROM analysis_jobs'))) == jobs
    assert provider.calls == before_calls


@pytest.mark.parametrize('kind', ['foreign', 'other_recipient', 'no_recipient', 'wrong_staging', 'wrong_leaf', 'escape'])
def test_parent_and_child_reject_external_path_mismatch(tmp_path, monkeypatch, kind):
    store, base = tmp_path/'store', tmp_path/'knowledge'
    valid = candidate(base)
    shadow = valid
    recipient = RECIPIENT
    if kind == 'foreign':
        shadow = candidate(tmp_path/'unconfigured')
    elif kind == 'other_recipient':
        recipient = dict(RECIPIENT, library_id='another-library')
    elif kind == 'no_recipient':
        recipient = None
    elif kind == 'wrong_staging':
        shadow = valid.parents[2]/'other'/'candidate-fixture'/'root';shadow.mkdir(parents=True)
    elif kind == 'wrong_leaf':
        shadow = valid/'another';shadow.mkdir()
    else:
        shadow = valid/'..'/'root'
    monkeypatch.setenv('OMNISIGNAL_KNOWLEDGE_DIR', str(base))
    monkeypatch.setattr(pp.subprocess, 'run', lambda *a, **k: pytest.fail('invalid path must not spawn'))
    with pytest.raises(KnowledgeError, match='candidate_path_invalid|external_root_unsupported'):
        pp.build_candidate(store, shadow, [], 'test', 'version', recipient)
    attempt = store/'.publication-process-v1'/'fixture'/'nonce';attempt.mkdir(parents=True)
    (attempt/'request.json').write_text(json.dumps({'root':str(store),'shadow':str(shadow),
        'recipient':recipient,'nonce':'nonce','knowledge_dir':str(base),
        'source_commit':os.getenv('OMNISIGNAL_SOURCE_COMMIT')}))
    with pytest.raises(KnowledgeError, match='candidate_path_invalid|external_root_unsupported'):
        pp.child(attempt)


def test_configured_base_must_be_absolute_and_child_environment_is_frozen(tmp_path, monkeypatch):
    shadow = candidate(tmp_path/'knowledge')
    monkeypatch.setenv('OMNISIGNAL_KNOWLEDGE_DIR', 'knowledge')
    with pytest.raises(KnowledgeError, match='candidate_path_invalid'):
        pp._candidate_paths(tmp_path/'store', shadow, RECIPIENT, 'knowledge')
    policy = {name:os.environ.get(name) for name in pp.POLICY_ENV}
    policy['OMNISIGNAL_KNOWLEDGE_DIR'] = str(tmp_path/'knowledge')
    monkeypatch.setenv('OMNISIGNAL_KNOWLEDGE_DIR', str(tmp_path/'changed'))
    monkeypatch.setenv('MODEL_PROVIDER_SECRET', 'synthetic')
    child = pp.child_environment(policy)
    assert child['OMNISIGNAL_KNOWLEDGE_DIR'] == policy['OMNISIGNAL_KNOWLEDGE_DIR']
    assert 'MODEL_PROVIDER_SECRET' not in child


def test_child_rejects_changed_frozen_directory_before_publication(tmp_path, monkeypatch):
    store, base = tmp_path/'store', tmp_path/'knowledge'
    shadow = candidate(base)
    attempt=store/'.publication-process-v1'/'fixture'/'nonce';attempt.mkdir(parents=True)
    (attempt/'request.json').write_text(json.dumps({'root':str(store),'shadow':str(shadow),
        'recipient':RECIPIENT,'nonce':'nonce','knowledge_dir':str(base),
        'source_commit':os.getenv('OMNISIGNAL_SOURCE_COMMIT')}))
    monkeypatch.setenv('OMNISIGNAL_KNOWLEDGE_DIR', str(tmp_path/'changed'))
    with pytest.raises(ValueError, match='knowledge directory mismatch'):
        pp.child(attempt)


@pytest.mark.parametrize('link_at', ['base', 'ancestor', 'candidate'])
def test_symlink_is_rejected_before_resolve(tmp_path, link_at):
    base=tmp_path/'knowledge';shadow=candidate(base)
    if link_at == 'base':
        link=tmp_path/'alias';target=base
        configured=link;submitted=link/shadow.relative_to(base)
    elif link_at == 'ancestor':
        link=tmp_path/'parent-alias';target=tmp_path
        configured=link/'knowledge';submitted=link/shadow.relative_to(tmp_path)
    else:
        link=shadow.parent/'root-alias';target=shadow
        configured=base;submitted=link
    try:
        link.symlink_to(target,target_is_directory=True)
    except OSError:
        pytest.skip('symlink permission unavailable; Linux acceptance required')
    with pytest.raises(KnowledgeError,match='candidate_path_invalid'):
        pp._candidate_paths(tmp_path/'store',submitted,RECIPIENT,str(configured))
