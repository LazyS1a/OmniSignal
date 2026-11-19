import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import pytest
from test_workbench_auto_editorial import setup
from test_publish_short_transactions import ready, publish
from omnisignal.knowledge.release import _lock, verify_release
from omnisignal.knowledge.resource_control import ResourceBlocked
from omnisignal.workbench import publication_process as pp


def test_pilot_scope_is_context_local_and_restores_after_error(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    monkeypatch.delenv(pp.ENV, raising=False)
    assets = [{'id': 'one', 'revision': 1, 'sha256': 'a'*64}]
    assert not pp.enabled()
    with pytest.raises(RuntimeError):
        with pp.pilot_scope(tmp_path, assets):
            assert pp.enabled()
            with ThreadPoolExecutor(1) as pool:
                assert pool.submit(pp.enabled).result() is False
            assert pp.ENV not in os.environ
            raise RuntimeError('fixture')
    assert not pp.enabled()


@pytest.mark.parametrize('change', ['id', 'revision', 'sha256', 'root', 'recipient', 'extra'])
def test_pilot_scope_rejects_mismatch_before_spawn(tmp_path, monkeypatch, change):
    assets = [{'id': 'one', 'revision': 1, 'sha256': 'a'*64}]
    selected = [dict(assets[0])]
    root, recipient = tmp_path, None
    if change in ('id', 'revision', 'sha256'):
        selected[0][change] = {'id': 'two', 'revision': 2, 'sha256': 'b'*64}[change]
    elif change == 'root':
        root = tmp_path/'other'
    elif change == 'recipient':
        recipient = {'id': 'other'}
    else:
        selected.append({'id': 'two', 'revision': 1, 'sha256': 'b'*64})
    monkeypatch.setattr(pp.subprocess, 'run', lambda *a, **k: pytest.fail('must not spawn'))
    with pp.pilot_scope(tmp_path, assets):
        with pytest.raises(Exception, match='publication_pilot_selection_mismatch'):
            pp.build_candidate(root, root/'shadow', selected, 'actor', 'version', recipient)


def test_pilot_scope_real_child_and_default_restored(setup, monkeypatch):
    store, auto, item = ready(setup)
    monkeypatch.delenv(pp.ENV, raising=False)
    monkeypatch.setenv('OMNISIGNAL_DECODE_SUCCESS_CACHE', 'true')
    with store.db() as db:
        selected = json.loads(db.execute('select document from assets where id=?', (item['id'],)).fetchone()[0])
    with pp.pilot_scope(store.root, [selected]):
        assert publish(store, auto, item)['status'] == 'published'
    assert not pp.enabled()
    status = json.loads(_state_file(store).read_text())
    assert status['state'] == 'activated'
    assert status['metrics']['decode_cache']['hits'] > 0


def test_child_inherits_only_explicit_optimization_flags(monkeypatch):
    monkeypatch.setenv('OMNISIGNAL_SOURCE_COMMIT', 'a'*40)
    monkeypatch.setenv('OMNISIGNAL_DECODE_SUCCESS_CACHE', 'true')
    monkeypatch.setenv('OMNISIGNAL_LOWCOPY_THUMBNAIL', 'false')
    monkeypatch.setenv('FAKE_PROVIDER_SECRET', 'fixture')
    env = pp.child_environment()
    assert env['OMNISIGNAL_DECODE_SUCCESS_CACHE'] == 'true'
    assert env['OMNISIGNAL_LOWCOPY_THUMBNAIL'] == 'false'
    assert env['OMNISIGNAL_SOURCE_COMMIT'] == 'a'*40
    assert 'FAKE_PROVIDER_SECRET' not in env and pp.ENV not in env


def test_new_code_has_independent_execution_identity_without_resetting_old_deadline(setup, monkeypatch):
    store, auto, item = ready(setup)
    monkeypatch.setenv(pp.ENV, 'true')
    monkeypatch.setenv('OMNISIGNAL_SOURCE_COMMIT', 'a'*40)
    with _lock(store.root/'.publication-process-v1'/'child-owner'):
        with pytest.raises(ResourceBlocked, match='child_busy'):
            publish(store, auto, item)
    old_path = _state_file(store)
    old = json.loads(old_path.read_text())
    with monkeypatch.context() as patch:
        patch.setattr(pp.time, 'time', lambda: old['deadline'])
        with pytest.raises(ResourceBlocked, match='publication_wait_deadline'):
            publish(store, auto, item)
    expired = old_path.read_bytes()
    with pytest.raises(ResourceBlocked, match='publication_wait_deadline'):
        publish(store, auto, item)
    assert old_path.read_bytes() == expired
    assert len(pp.statuses(store.root)) == 1
    monkeypatch.setenv('OMNISIGNAL_SOURCE_COMMIT', 'b'*40)
    with _lock(store.root/'.publication-process-v1'/'child-owner'):
        with pytest.raises(ResourceBlocked, match='child_busy'):
            publish(store, auto, item)
    states = pp.statuses(store.root)
    assert len(states) == 2 and {s['source_commit'] for s in states} == {'a'*40, 'b'*40}
    assert old_path.read_bytes() == expired  # No rewriting the expired revision's evidence.
    requests = [json.loads(p.read_text(encoding='utf-8')) for p in (store.root/'.publication-process-v1').glob('*/*/request.json')]
    assert len({r['publication_id'] for r in requests}) == 1
    results = [json.loads(p.read_text()) for p in (store.root/'.publication-process-v1').glob('*/*/result.json')]
    assert {r['metrics']['source_commit'] for r in results} == {'a'*40, 'b'*40}
    fresh = next(s for s in states if s['source_commit'] == 'b'*40)
    with pytest.raises(ResourceBlocked, match='publication_retry_not_due'):
        publish(store, auto, item)
    assert next(s for s in pp.statuses(store.root) if s['id'] == fresh['id'])['deadline'] == fresh['deadline']


def _state_file(store):
    return next((store.root/'.publication-process-v1').glob('*/status.json'))


def _retry_now(store):
    path = _state_file(store)
    value = json.loads(path.read_text())
    value['next_attempt_at'] = 0
    path.write_text(json.dumps(value))


def _wait(predicate, seconds=15):
    deadline = time.monotonic()+seconds
    while time.monotonic()<deadline:
        if predicate():
            return
        time.sleep(.05)
    raise AssertionError('test subprocess did not reach barrier')


def _barrier_wrapper(tmp_path):
    wrapper = tmp_path/'private_builder_fixture.py'
    wrapper.write_text('''import os,sys,time
from pathlib import Path
from omnisignal.workbench import publishing,publication_process as pp
original=publishing.publish_assets
def held(*a,**kw):
 marker=Path(__file__).with_suffix('.entered')
 marker.write_text(str(os.getpid()))
 release=Path(__file__).with_suffix('.release')
 until=time.monotonic()+60
 while not release.exists():
  if time.monotonic()>until:raise RuntimeError('bounded fixture timeout')
  time.sleep(.05)
 return original(*a,**kw)
publishing.publish_assets=held
raise SystemExit(pp.child(sys.argv[1]))
''', encoding='utf-8')
    return wrapper


@pytest.mark.parametrize('corrupt', ['[]', '{', '{"id":"wrong"}'])
def test_corrupt_state_fails_closed(setup, monkeypatch, corrupt):
    store, auto, item = ready(setup)
    monkeypatch.setenv(pp.ENV, 'true')
    with _lock(store.root/'.publication-process-v1'/'child-owner'):
        with pytest.raises(ResourceBlocked):publish(store, auto, item)
    path = _state_file(store)
    path.write_text(corrupt)
    with pytest.raises(ResourceBlocked, match='publication_status_unreadable'):
        publish(store, auto, item)
    assert path.read_text() == corrupt
    assert pp.statuses(store.root)[0]['reason'] == 'status_unreadable'


def test_blocked_reason_preserved_and_policy_change_new_identity(setup, monkeypatch):
    store, auto, item = ready(setup)
    monkeypatch.setenv(pp.ENV, 'true')
    with _lock(store.root/'.publication-process-v1'/'child-owner'):
        with pytest.raises(ResourceBlocked):publish(store, auto, item)
    path = _state_file(store)
    value = json.loads(path.read_text()); value.update(state='blocked',reason='publication_candidate_invalid')
    path.write_text(json.dumps(value))
    with pytest.raises(ResourceBlocked, match='publication_candidate_invalid'):
        publish(store, auto, item)
    assert json.loads(path.read_text())['reason']=='publication_candidate_invalid'
    monkeypatch.setenv('OMNISIGNAL_WORKBENCH_PUBLICATION_MAX_PACKAGE_MIB','127')
    assert publish(store, auto, item)['status']=='published'
    assert len(pp.statuses(store.root))==2


def test_external_candidate_rejected_before_spawn(tmp_path, monkeypatch):
    def unexpected(*args, **kwargs):raise AssertionError('must not spawn')
    monkeypatch.setattr(pp.subprocess,'run',unexpected)
    with pytest.raises(Exception, match='external_root_unsupported'):
        pp.build_candidate(tmp_path/'store',tmp_path/'elsewhere',[],'test','id',None)


@pytest.mark.parametrize('stage', ['inventory', 'history', 'pointer'])
def test_prechild_validation_failure_is_blocked_without_spawn(setup, monkeypatch, stage):
    from omnisignal.knowledge.release import KnowledgeError
    from omnisignal.workbench import publication_candidate
    store, auto, item = ready(setup)
    shadow = store.root / 'candidate'
    shadow.mkdir()
    failure = KnowledgeError('synthetic invalid baseline')
    def reject(*args, **kwargs):
        raise failure
    if stage == 'inventory':
        monkeypatch.setattr(publication_candidate, '_inventory', reject)
    elif stage == 'history':
        monkeypatch.setattr(pp, '_frozen_record_hashes', reject)
    else:
        monkeypatch.setattr(pp, '_pointer_bytes', reject)
    monkeypatch.setattr(pp.subprocess, 'run', lambda *a, **k: pytest.fail('must not spawn'))
    with pytest.raises(KnowledgeError) as caught:
        pp.build_candidate(store.root, shadow, [], 'test', 'fixture', None)
    assert caught.value is failure
    path = _state_file(store)
    before = path.read_bytes()
    state = json.loads(before)
    assert state['state'] == 'blocked'
    assert state['reason'] == 'publication_prechild_validation_failed'
    assert state['child_started'] is False
    assert state['next_attempt_at'] is None
    assert not list(path.parent.glob('*/result.json'))
    with pytest.raises(ResourceBlocked, match='publication_prechild_validation_failed'):
        pp.build_candidate(store.root, shadow, [], 'test', 'fixture', None)
    assert path.read_bytes() == before


def test_same_path_signing_key_rotation_during_child_rejects_activation(setup, monkeypatch):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    store,auto,item=ready(setup)
    monkeypatch.setenv(pp.ENV,'true')
    original=pp.subprocess.run
    def rotate(*args,**kwargs):
        result=original(*args,**kwargs)
        key=Ed25519PrivateKey.generate()
        Path(os.environ['OMNISIGNAL_KNOWLEDGE_SIGNING_KEY_FILE']).write_bytes(key.private_bytes(
            serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()))
        return result
    monkeypatch.setattr(pp.subprocess,'run',rotate)
    with pytest.raises(Exception,match='publication_signing_identity_changed'):publish(store,auto,item)
    assert not (store.root/'published'/'latest.json').exists()


def test_child_invalid_content_stays_blocked_on_followup(setup, monkeypatch):
    store,auto,item=ready(setup)
    monkeypatch.setenv(pp.ENV,'true')
    def invalid(args,**kwargs):
        attempt=Path(args[-1])
        (attempt/'result.json').write_text(json.dumps({'nonce':attempt.name,'status':'invalid'}))
        return subprocess.CompletedProcess(args,0)
    monkeypatch.setattr(pp.subprocess,'run',invalid)
    with pytest.raises(Exception,match='publication_candidate_invalid'):publish(store,auto,item)
    assert json.loads(_state_file(store).read_text())['state']=='blocked'
    with pytest.raises(ResourceBlocked,match='publication_candidate_invalid'):publish(store,auto,item)


@pytest.mark.skipif(os.name != 'posix', reason='POSIX process death/lock acceptance; Linux runner required')
def test_real_child_timeout_releases_heavy_lock_and_recovers(setup, monkeypatch, tmp_path):
    store,auto,item=ready(setup)
    wrapper=_barrier_wrapper(tmp_path)
    monkeypatch.setenv(pp.ENV,'true')
    original=pp.subprocess.run
    def actual_timeout(args,**kwargs):
        kwargs['timeout']=5
        return original([sys.executable,str(wrapper),args[-1]],**kwargs)
    monkeypatch.setattr(pp.subprocess,'run',actual_timeout)
    with pytest.raises(ResourceBlocked,match='child_timeout'):publish(store,auto,item)
    assert wrapper.with_suffix('.entered').exists()
    with _lock(store.root/'.publication-process-v1'/'child-owner'):pass
    _retry_now(store)
    monkeypatch.setattr(pp.subprocess,'run',original)
    assert publish(store,auto,item)['status']=='published'
    with store.db() as db:assert db.execute('select count(*) from releases').fetchone()[0]==1


@pytest.mark.skipif(os.name != 'posix', reason='POSIX parent death acceptance; Linux runner required')
def test_real_parent_death_child_lock_survives_then_single_activation(setup, monkeypatch, tmp_path):
    store,auto,item=ready(setup)
    wrapper=_barrier_wrapper(tmp_path)
    parent_script=tmp_path/'parent_fixture.py'
    parent_script.write_text('''import sys,subprocess
from omnisignal.workbench.store import Store
from omnisignal.workbench.auto_editorial import AutoEditorial
from omnisignal.workbench import publication_process as pp
from test_workbench_auto_editorial import CONFIG
from test_workbench_publication_use import enable
from test_publish_short_transactions import publish
original=subprocess.run
def wrapped(args,**kwargs):return original([sys.executable,sys.argv[3],args[-1]],**kwargs)
pp.subprocess.run=wrapped
store=Store(sys.argv[1]);auto=AutoEditorial(store,config=CONFIG);enable(auto)
publish(store,auto,store.asset(sys.argv[2]))
''',encoding='utf-8')
    monkeypatch.setenv(pp.ENV,'true')
    env=pp.child_environment();env[pp.ENV]='true'
    parent=subprocess.Popen([sys.executable,str(parent_script),str(store.root),item['id'],str(wrapper)],env=env,
                            stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    child_pid=None
    try:
        _wait(lambda:wrapper.with_suffix('.entered').exists())
        child_pid=int(wrapper.with_suffix('.entered').read_text())
        parent.kill();parent.wait(timeout=5)
        with pytest.raises(ResourceBlocked,match='publication_child_busy'):publish(store,auto,item)
        assert not (store.root/'published'/'latest.json').exists()
        wrapper.with_suffix('.release').touch()
        def unlocked():
            try:
                with _lock(store.root/'.publication-process-v1'/'child-owner'):return True
            except Exception:return False
        _wait(unlocked)
        _retry_now(store)
        assert publish(store,auto,item)['status']=='published'
        with store.db() as db:assert db.execute('select count(*) from releases').fetchone()[0]==1
    finally:
        if parent.poll() is None:parent.kill();parent.wait(timeout=5)
        if child_pid:
            try:os.kill(child_pid,signal.SIGTERM)
            except ProcessLookupError:pass


def test_default_off_and_no_model_credentials(monkeypatch):
    monkeypatch.delenv(pp.ENV, raising=False)
    monkeypatch.setenv('MODEL_API_KEY', 'never-inherit')
    monkeypatch.setenv('OMNISIGNAL_SNAPSHOT_V3_ENABLED', 'true')
    assert not pp.enabled()
    assert 'MODEL_API_KEY' not in pp.child_environment()
    assert pp.child_environment()['OMNISIGNAL_SNAPSHOT_V3_ENABLED'] == 'true'


def test_real_child_signs_parent_activates_and_replays(setup, monkeypatch):
    store, auto, item = ready(setup)
    monkeypatch.setenv(pp.ENV, 'true')
    result = publish(store, auto, item)
    verify_release(store.root/'published'/'releases'/result['version'], {'synthetic-key': setup[-1].public_key()})
    assert publish(store, auto, item)['replayed']
    states = list((store.root/'.publication-process-v1').glob('*/status.json'))
    assert len(states) == 1
    assert json.loads(states[0].read_text())['state'] == 'activated'
    assert json.loads(states[0].read_text())['activated'] is True


def test_child_owned_lock_defers_second_builder(setup, monkeypatch):
    store, auto, item = ready(setup)
    monkeypatch.setenv(pp.ENV, 'true')
    with _lock(store.root/'.publication-process-v1'/'child-owner'):
        with pytest.raises(ResourceBlocked, match='publication_child_busy'):
            publish(store, auto, item)
    state = json.loads(next((store.root/'.publication-process-v1').glob('*/status.json')).read_text())
    assert state['state'] == 'waiting'
    assert state['next_attempt_at'] > time.time()
    from omnisignal.workbench import allocator_reclaim
    def unexpected():raise AssertionError('not-due retry must not reclaim allocator pages')
    monkeypatch.setattr(allocator_reclaim,'release_idle_pages',unexpected)
    with pytest.raises(ResourceBlocked, match='retry_not_due'):
        publish(store, auto, item)


def test_timeout_has_persistent_deadline_and_no_publication(setup, monkeypatch):
    store, auto, item = ready(setup)
    monkeypatch.setenv(pp.ENV, 'true')
    def timeout(*a, **kw):
        raise subprocess.TimeoutExpired('private-child', 120)
    monkeypatch.setattr(pp.subprocess, 'run', timeout)
    with pytest.raises(ResourceBlocked, match='child_timeout'):
        publish(store, auto, item)
    path = next((store.root/'.publication-process-v1').glob('*/status.json'))
    state = json.loads(path.read_text())
    state['deadline'] = 0
    path.write_text(json.dumps(state))
    with pytest.raises(ResourceBlocked, match='wait_deadline'):
        publish(store, auto, item)
    assert json.loads(path.read_text())['state'] == 'blocked'
    assert not (store.root/'published'/'latest.json').exists()


def test_retry_timeout_cannot_extend_original_deadline(setup, monkeypatch):
    store, auto, item = ready(setup)
    monkeypatch.setenv(pp.ENV, 'true')
    observed = []
    def timeout(*args, **kwargs):
        observed.append(kwargs['timeout'])
        raise subprocess.TimeoutExpired('private-child', kwargs['timeout'])
    monkeypatch.setattr(pp.subprocess, 'run', timeout)
    with pytest.raises(ResourceBlocked):
        publish(store, auto, item)
    assert observed == [600]
    path = next((store.root/'.publication-process-v1').glob('*/status.json'))
    state = json.loads(path.read_text())
    state.update(deadline=int(time.time())+20, next_attempt_at=0)
    path.write_text(json.dumps(state))
    with pytest.raises(ResourceBlocked):
        publish(store, auto, item)
    assert 0 < observed[-1] <= 20
    assert json.loads(path.read_text())['deadline'] == state['deadline']


def test_child_result_written_but_parent_ack_lost_rebuilds_without_double_commit(setup, monkeypatch):
    store, auto, item = ready(setup)
    monkeypatch.setenv(pp.ENV, 'true')
    original = pp.subprocess.run
    def lost(*args, **kwargs):
        result = original(*args, **kwargs)
        assert result.returncode == 0
        raise OSError('simulated acknowledgement loss')
    monkeypatch.setattr(pp.subprocess, 'run', lost)
    with pytest.raises(ResourceBlocked):
        publish(store, auto, item)
    assert not (store.root/'published'/'latest.json').exists()
    path = next((store.root/'.publication-process-v1').glob('*/status.json'))
    state = json.loads(path.read_text())
    state['next_attempt_at'] = 0
    path.write_text(json.dumps(state))
    monkeypatch.setattr(pp.subprocess, 'run', original)
    assert publish(store, auto, item)['status'] == 'published'
    with store.db() as db:
        assert db.execute('select count(*) from releases').fetchone()[0] == 1
    assert publish(store, auto, item)['replayed']


def test_parent_policy_change_after_child_prevents_activation(setup, monkeypatch):
    store, auto, item = ready(setup)
    monkeypatch.setenv(pp.ENV, 'true')
    original = pp.build_candidate
    def change(*args, **kwargs):
        result = original(*args, **kwargs)
        auto._config = {**auto._config, 'auto_publish': False}
        return result
    monkeypatch.setattr(pp, 'build_candidate', change)
    with pytest.raises(Exception, match='publication_policy_changed'):
        publish(store, auto, item)
    assert not (store.root/'published'/'latest.json').exists()
    state=json.loads(_state_file(store).read_text())
    assert state['state']=='waiting' and state['activated'] is False
    assert state['reason']=='publication_activation_not_completed'


def test_nested_decoder_rejected_before_child_start(setup, monkeypatch):
    store,auto,item=ready(setup)
    monkeypatch.setenv(pp.ENV,'true')
    monkeypatch.setenv('OMNISIGNAL_ISOLATED_PUBLICATION_DECODE','true')
    def unexpected(*args,**kwargs):raise AssertionError('must reject before spawn')
    monkeypatch.setattr(pp.subprocess,'run',unexpected)
    with pytest.raises(Exception,match='publication_nested_decoder_unsupported'):
        publish(store,auto,item)


def test_actor_change_does_not_restart_wait_deadline(setup, monkeypatch):
    store,auto,item=ready(setup)
    monkeypatch.setenv(pp.ENV,'true')
    original=pp.build_candidate
    calls=[]
    def build(*args,**kwargs):
        selected=list(args)
        selected[3]='second-operator' if calls else 'first-operator'
        calls.append(True)
        return original(*selected,**kwargs)
    monkeypatch.setattr(pp,'build_candidate',build)
    with _lock(store.root/'.publication-process-v1'/'child-owner'):
        with pytest.raises(ResourceBlocked,match='child_busy'):publish(store,auto,item)
        first=json.loads(_state_file(store).read_text())
        with pytest.raises(ResourceBlocked,match='retry_not_due'):publish(store,auto,item)
    assert len(pp.statuses(store.root))==1
    assert json.loads(_state_file(store).read_text())['deadline']==first['deadline']


@pytest.mark.parametrize(('message','status','reason'),[
    ('publisher is locked','deferred','publication_child_busy'),
    ('image validation resource_blocked','deferred','image_validation_resource_blocked'),
    ('invalid clock field','invalid','publication_candidate_invalid')])
def test_precise_child_error_classification(tmp_path, monkeypatch, message,status,reason):
    from omnisignal.workbench import publishing
    from omnisignal.knowledge.release import KnowledgeError
    directory=tmp_path/'.publication-process-v1'/'fixture'/'nonce'
    directory.mkdir(parents=True)
    shadow=tmp_path/'candidate';shadow.mkdir()
    (directory/'request.json').write_text(json.dumps({'root':str(tmp_path),'shadow':str(shadow),
        'nonce':'nonce','selected':[],'actor':'test','publication_id':'fixture','recipient':None,
        'knowledge_dir':os.getenv('OMNISIGNAL_KNOWLEDGE_DIR'),
        'source_commit':os.getenv('OMNISIGNAL_SOURCE_COMMIT')}))
    (directory.parent/'status.json').write_text(json.dumps({'id':'fixture','state':'running',
        'attempt':'nonce','created_at':int(time.time()),'deadline':int(time.time())+900,'attempts':1}))
    def fail(*args,**kwargs):raise KnowledgeError(message)
    monkeypatch.setattr(publishing,'publish_assets',fail)
    assert pp.child(directory)==0
    response=json.loads((directory/'result.json').read_text())
    assert response['status']==status and response['reason']==reason


def test_child_rejects_source_commit_mismatch_before_publication(tmp_path, monkeypatch):
    from omnisignal.workbench import publishing
    directory=tmp_path/'.publication-process-v1'/'fixture'/'nonce'
    directory.mkdir(parents=True)
    shadow=tmp_path/'candidate';shadow.mkdir()
    monkeypatch.setenv('OMNISIGNAL_SOURCE_COMMIT', 'b'*40)
    (directory/'request.json').write_text(json.dumps({'root':str(tmp_path),'shadow':str(shadow),
        'nonce':'nonce','selected':[],'actor':'test','publication_id':'fixture','recipient':None,
        'knowledge_dir':os.getenv('OMNISIGNAL_KNOWLEDGE_DIR'), 'source_commit':'a'*40}))
    monkeypatch.setattr(publishing, 'publish_assets', lambda *a, **k: pytest.fail('must not publish'))
    with pytest.raises(ValueError, match='publication source commit mismatch'):
        pp.child(directory)
    assert not (directory/'result.json').exists()


def test_telemetry_failure_does_not_undo_business_commit(setup, monkeypatch):
    store,auto,item=ready(setup)
    monkeypatch.setenv(pp.ENV,'true')
    original=pp._atomic_json
    def fail_telemetry(path,value):
        if value.get('state')=='activated':raise OSError('synthetic telemetry error')
        return original(path,value)
    monkeypatch.setattr(pp,'_atomic_json',fail_telemetry)
    assert publish(store,auto,item)['status']=='published'
    with store.db() as db:assert db.execute('select count(*) from releases').fetchone()[0]==1


def test_activation_busy_retains_deadline_and_can_retry(setup, monkeypatch):
    from omnisignal.workbench.publication_candidate import CandidateActivation
    from omnisignal.workbench.store import Conflict
    store,auto,item=ready(setup)
    monkeypatch.setenv(pp.ENV,'true')
    original=CandidateActivation.validate
    def busy(self):raise Conflict('publication_busy_retry')
    monkeypatch.setattr(CandidateActivation,'validate',busy)
    with pytest.raises(Conflict,match='publication_busy_retry'):publish(store,auto,item)
    state=json.loads(_state_file(store).read_text())
    assert state['state']=='waiting' and state['activated'] is False
    deadline=state['deadline']
    _retry_now(store)
    monkeypatch.setattr(CandidateActivation,'validate',original)
    assert publish(store,auto,item)['status']=='published'
    assert json.loads(_state_file(store).read_text())['deadline']==deadline
