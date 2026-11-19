"""Pilot lifecycle with real Store, signing, private child and immutable release."""
from copy import deepcopy
import json
import time
import pytest

from omnisignal.knowledge.release import verify_release
from omnisignal.knowledge.resource_control import ResourceBlocked
from omnisignal.workbench import publication_pilot as pilot, publication_process
from omnisignal.workbench.store import Conflict
from test_workbench_auto_editorial import CONFIG, asset, complete, setup
from test_workbench_publication_use import POLICY


@pytest.fixture
def ready(setup, monkeypatch):
    store, analysis, auto, provider, key = setup
    item, _ = complete(store, analysis, auto, asset(store))
    assert auto.tick()['reviewed'] == 1
    item = store.asset(item['id'])
    auto._config = {**deepcopy(CONFIG), 'auto_publish':False, 'publication_authorized':deepcopy(POLICY)}
    monkeypatch.setattr(pilot, 'select_publication_batch', lambda store,batch,policy,**kw:
                        (batch, {'status':'ready','receipt_status':'receiver_confirmed'}))
    return store, auto, item, provider, key


def run(ready, **overrides):
    store, auto, item, _, _ = ready
    args = dict(pilot_id='pilot-one',asset_ids=[item['id']],expected_revisions={item['id']:item['revision']},
                verified_actor='synthetic-admin',reason='authorized synthetic canary')
    args.update(overrides)
    return pilot.run_pilot(store,auto,**args)


def test_real_child_publish_replay_and_lost_status_reconciliation(ready):
    store, auto, item, provider, key = ready
    config = deepcopy(auto.configuration())
    with store.db() as db:
        quota = list(map(tuple,db.execute('SELECT * FROM analysis_usage')))
    result = run(ready)
    assert result['state'] == 'completed', result
    assert auto.configuration() == config and not publication_process.enabled()
    assert provider.calls == 1
    _, records = verify_release(store.root/'published'/'releases'/result['version'], {'synthetic-key':key.public_key()})
    assert records[0]['case']['case_id'] == item['id']
    assert run(ready)['version'] == result['version']
    with store.db() as db:
        assert list(map(tuple,db.execute('SELECT * FROM analysis_usage'))) == quota
        audits = list(map(tuple,db.execute("SELECT actor,action FROM audit WHERE action IN ('publication_pilot_intent','publish')")))
    assert audits == [('synthetic-admin','publication_pilot_intent'),('system:auto-editorial','publish')]
    path = pilot._directory(store,'pilot-one')/'status.json'
    state = pilot._read(path); state.update(state='running',version=None,reason='unknown')
    pilot._write(path,state)
    before = path.read_bytes()
    assert pilot.status(store,'pilot-one')['state'] == 'completed'
    assert path.read_bytes() == before  # GET reconciliation writes nothing
    with pytest.raises(Conflict, match='identity_conflict'):
        run(ready,reason='changed intent')


def test_preflight_refuses_partial_and_never_mutates_config(ready, monkeypatch):
    store,auto,_,provider,_=ready
    monkeypatch.setattr(pilot,'select_publication_batch',lambda *a,**k:([],{'status':'ready','receipt_status':'receiver_confirmed'}))
    monkeypatch.setattr(pilot,'publish_store_assets',lambda *a,**k:pytest.fail('must not publish'))
    assert run(ready)['state']=='failed'
    assert run(ready)['state']=='failed'
    assert auto.configuration()['auto_publish'] is False and provider.calls==1
    assert pilot.status(store,'pilot-one')['state']=='failed'


def test_unknown_does_not_reexecute_and_manifest_state_fails_closed(ready,monkeypatch):
    calls=[]
    def unknown(*a,**k): calls.append(1); raise RuntimeError('private raw exception')
    monkeypatch.setattr(pilot,'publish_store_assets',unknown)
    result=run(ready)
    assert result['state']=='running' and 'private' not in json.dumps(result)
    assert run(ready)['state']=='running' and calls==[1]
    directory=pilot._directory(ready[0],'pilot-one')
    (directory/'intent.json').write_text('{}')
    with pytest.raises(Conflict,match='unreadable'): run(ready)
    assert calls==[1]


def test_policy_loader_rechecks_without_enabling_global_setting(ready,monkeypatch):
    store,auto,_,_,_=ready
    def changed(*args,**kwargs):
        assert kwargs['policy_loader']()['auto_publish'] is True
        assert auto.configuration()['auto_publish'] is False
        auto._config['enabled']=False
        kwargs['policy_loader']()
    monkeypatch.setattr(pilot,'publish_store_assets',changed)
    assert run(ready)['state']=='failed'
    assert auto.configuration()['auto_publish'] is False


def test_waiting_requires_exact_child_due_and_no_early_retry(ready,monkeypatch):
    calls=[]
    def deferred(*args,**kwargs):
        calls.append(1)
        path=ready[0].root/'.publication-process-v1'/('b'*64)/'status.json'
        path.parent.mkdir(parents=True,exist_ok=True)
        publication_process._atomic_json(path,{'id':'b'*64,'state':'waiting','created_at':int(time.time()),
            'deadline':int(time.time())+900,'attempts':1,'next_attempt_at':int(time.time())+30,'reason':'task_memory_budget'})
        publication_process._outcome.get()['status_path']=path
        raise ResourceBlocked('task_memory_budget')
    monkeypatch.setattr(pilot,'publish_store_assets',deferred)
    first=run(ready)
    assert first['state']=='waiting' and first['child_id']=='b'*64
    assert run(ready)['next_attempt_at']==first['next_attempt_at'] and calls==[1]
    state_path=pilot._directory(ready[0],'pilot-one')/'status.json'
    state=pilot._read(state_path);state['next_attempt_at']=int(time.time())-1;pilot._write(state_path,state)
    assert run(ready)['state']=='waiting' and len(calls)==2


def test_invalid_or_active_automatic_config_never_starts(ready,monkeypatch):
    monkeypatch.setattr(pilot,'publish_store_assets',lambda *a,**k:pytest.fail('must not publish'))
    with pytest.raises(Conflict): run(ready,asset_ids=['a']*6)
    ready[1]._config['auto_publish']=True
    with pytest.raises(Conflict,match='disabled'): run(ready)
    assert not (pilot._directory(ready[0],'pilot-one')/'intent.json').exists()


def test_nested_outcome_reports_exact_child_to_pilot(tmp_path):
    path=tmp_path/('c'*64)/'status.json';path.parent.mkdir()
    publication_process._atomic_json(path, {'id':'c'*64,'state':'waiting','created_at':1,'deadline':900,
        'attempts':1,'next_attempt_at':30,'reason':'task_memory_budget'})
    with publication_process.outcome_scope() as outer:
        with pytest.raises(ResourceBlocked):
            with publication_process.outcome_scope() as inner:
                inner['status_path']=path
                raise ResourceBlocked('task_memory_budget')
    assert outer['status_path']==path
    assert publication_process._outcome.get() is None


def test_real_activation_deferral_keeps_child_deadline_and_exact_retry(ready,monkeypatch):
    from omnisignal.workbench.publication_candidate import CandidateActivation
    original=CandidateActivation.validate
    def busy(self): raise Conflict('publication_busy_retry')
    monkeypatch.setattr(CandidateActivation,'validate',busy)
    first=run(ready)
    assert first['state']=='waiting' and first['next_attempt_at']
    child_path=ready[0].root/'.publication-process-v1'/first['child_id']/'status.json'
    child=json.loads(child_path.read_text())
    deadline=child['deadline']
    child['next_attempt_at']=int(time.time())-1
    publication_process._atomic_json(child_path,child)
    state_path=pilot._directory(ready[0],'pilot-one')/'status.json'
    state=pilot._read(state_path);state['next_attempt_at']=int(time.time())-1;pilot._write(state_path,state)
    monkeypatch.setattr(CandidateActivation,'validate',original)
    second=run(ready)
    assert second['state']=='completed'
    assert json.loads(child_path.read_text())['deadline']==deadline
    assert ready[3].calls==1
