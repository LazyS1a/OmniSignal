"""Deadline propagation and terminal admission evidence, no network or paid calls."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_workbench_auto_editorial import setup
from test_publish_short_transactions import ready, publish
from omnisignal.workbench import publication_process as pp, publishing
from omnisignal.knowledge.resource_control import ResourceBlocked


@pytest.mark.parametrize('remaining,expected', [(900, 700), (20, 125)])
def test_child_passes_original_and_same_attempt_deadlines(tmp_path,monkeypatch,remaining,expected):
    attempt=tmp_path/'.publication-process-v1'/'fixture'/'nonce'
    attempt.mkdir(parents=True)
    shadow=tmp_path/'candidate';shadow.mkdir()
    request={'root':str(tmp_path),'shadow':str(shadow),'selected':[], 'actor':'fixture',
             'publication_id':'fixture','recipient':None,'nonce':'nonce',
             'knowledge_dir':os.getenv('OMNISIGNAL_KNOWLEDGE_DIR'),
             'source_commit':os.getenv('OMNISIGNAL_SOURCE_COMMIT')}
    (attempt/'request.json').write_text(json.dumps(request))
    (attempt.parent/'status.json').write_text(json.dumps({'id':'fixture','state':'running',
        'attempt':'nonce','created_at':1000,'deadline':1000+remaining,'attempts':1}))
    clock=[100.0]
    monkeypatch.setattr(pp.time,'monotonic',lambda:clock[0])
    monkeypatch.setattr(pp.time,'time',lambda:1000)
    original=pp._load_state
    def load(*a,**k):
        clock[0]=105.0  # Private request validation used five attempt seconds.
        return original(*a,**k)
    monkeypatch.setattr(pp,'_load_state',load)
    timers=[]
    class Timer:
        def __init__(self,seconds,callback):timers.append(seconds)
        def start(self):pass
        def cancel(self):pass
    monkeypatch.setattr(pp.threading,'Timer',Timer)
    observed=[]
    @contextmanager
    def scope(root,**kwargs):
        observed.append(kwargs)
        kwargs['admission_wait_metrics'].update(wait_count=2,last_reason='decode_slot_busy',wait_seconds=.2)
        yield
    monkeypatch.setattr(pp,'resource_scope',scope)
    calls=[]
    monkeypatch.setattr(publishing,'publish_assets',lambda *a,**k:calls.append(True) or {'version':'fixture'})
    assert pp.child(attempt)==0
    assert observed[0]['admission_deadline']==1000+remaining
    assert observed[0]['admission_attempt_deadline']==expected-1
    assert timers==[600,expected-105]
    result=json.loads((attempt/'result.json').read_text())
    assert result['metrics']['admission_wait']['wait_count']==2
    assert calls==[True]


def test_parent_persists_admission_deadline_as_terminal_no_retry(setup,monkeypatch):
    store,auto,item=ready(setup)
    monkeypatch.setenv(pp.ENV,'true')
    calls=[]
    def child(*args,**kwargs):
        attempt=Path(args[0][-1]);request=json.loads((attempt/'request.json').read_text(encoding='utf-8'))
        (attempt/'result.json').write_text(json.dumps({'nonce':request['nonce'],'status':'blocked',
            'reason':'publication_admission_deadline','metrics':{'admission_wait':{'wait_count':3,
            'deadline_exhausted':True,'last_reason':'task_memory_budget'}}}))
        calls.append(True)
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(pp.subprocess,'run',child)
    with pytest.raises(ResourceBlocked,match='publication_admission_deadline'):
        publish(store,auto,item)
    state=pp.statuses(store.root)[0]
    assert state['state']=='blocked' and state['next_attempt_at'] is None
    assert state['metrics']['admission_wait']['wait_count']==3
    with pytest.raises(ResourceBlocked,match='publication_admission_deadline'):
        publish(store,auto,item)
    assert calls==[True]
