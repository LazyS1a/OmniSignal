"""Real isolated SQLite/signatures, synthetic images; no paid model or deployment."""
import json
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time

import pytest
from omnisignal.knowledge.release import KnowledgeError, read_latest
from omnisignal.workbench import publishing
from omnisignal.workbench.publication_candidate import CandidateActivation
from omnisignal.workbench.store import Conflict, encode
from test_workbench_auto_editorial import ACTOR, asset, complete, setup
from test_workbench_publication_use import POLICY, enable


def ready(setup):
    store, analysis, auto, _, _ = setup
    item, _ = complete(store, analysis, auto, asset(store))
    auto.tick()
    enable(auto)
    return store, auto, item


def publish(store, auto, item):
    return publishing.publish_store_assets(store,[item['id']],ACTOR,automated_only=True,
            publication_policy=POLICY,policy_loader=auto.configuration)


def test_preparation_and_signature_allow_independent_sqlite_writer(setup, monkeypatch):
    store, auto, item = ready(setup)
    original = publishing.publish_assets
    def prepare(*args, **kwargs):
        result = original(*args, **kwargs)
        assert read_latest(store.root/'published') is None
        began=time.perf_counter()
        with sqlite3.connect(store.path,timeout=.05) as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute("INSERT INTO meta(key,value) VALUES('concurrent-writer','ok')")
        print('independent_sqlite_writer_ms=' + str(round((time.perf_counter()-began)*1000,3)))
        return result
    monkeypatch.setattr(publishing,'publish_assets',prepare)
    assert publish(store,auto,item)['receipt_status']=='unconfirmed'


@pytest.mark.parametrize('field',['description','permissions','reviewed_analysis'])
def test_same_revision_document_or_permission_change_rejects_candidate(setup,monkeypatch,field):
    store,auto,item=ready(setup)
    original=publishing.publish_assets
    def prepare(*args,**kwargs):
        result=original(*args,**kwargs)
        with store.db() as db:
            row=db.execute('SELECT document FROM assets WHERE id=?',(item['id'],)).fetchone()
            value=json.loads(row[0])
            if field=='permissions':value[field]['export']='denied'
            elif field=='reviewed_analysis':value[field]['summary']='changed'
            else:value[field]='changed after signature'
            db.execute('UPDATE assets SET document=? WHERE id=?',(encode(value),item['id']))
        return result
    monkeypatch.setattr(publishing,'publish_assets',prepare)
    with pytest.raises((Conflict,ValueError)):publish(store,auto,item)
    assert read_latest(store.root/'published') is None
    assert not list((store.root/'published'/'releases').glob('*/manifest.json'))


@pytest.mark.parametrize('field', ['description', 'future_extension'])
def test_historical_full_document_change_still_rejects_digest_bound_candidate(setup, monkeypatch, field):
    store, analysis, auto, _, _ = setup
    first, _ = complete(store, analysis, auto, asset(store, 1))
    second, _ = complete(store, analysis, auto, asset(store, 2))
    auto.tick(); enable(auto)
    prior = publish(store, auto, first)
    original = publishing.publish_assets
    def prepare(*args, **kwargs):
        result = original(*args, **kwargs)
        with store.db() as db:
            row = db.execute('SELECT document FROM assets WHERE id=?', (first['id'],)).fetchone()
            value = json.loads(row[0])
            value[field] = 'same revision changed' if field == 'description' else {'nested': ['new-field', {'flag': True}]}
            db.execute('UPDATE assets SET document=? WHERE id=?', (encode(value), first['id']))
        return result
    monkeypatch.setattr(publishing, 'publish_assets', prepare)
    with pytest.raises(Conflict, match='publication inputs changed|publication_use_grant_stale'):
        publish(store, auto, second)
    assert read_latest(store.root/'published')['release_id'] == prior['version']
    with store.db() as db:
        assert db.execute('SELECT count(*) FROM releases').fetchone()[0] == 1


def test_changed_policy_after_signing_rejects_before_activation(setup,monkeypatch):
    store,auto,item=ready(setup)
    original=publishing.publish_assets
    def prepare(*args,**kwargs):
        result=original(*args,**kwargs)
        auto._config={**auto._config,'auto_publish':False}
        return result
    monkeypatch.setattr(publishing,'publish_assets',prepare)
    with pytest.raises(Conflict,match='policy_changed'):publish(store,auto,item)
    assert read_latest(store.root/'published') is None


def test_competing_publication_is_not_overwritten(setup,monkeypatch):
    store,auto,item=ready(setup)
    original=publishing.publish_assets
    competing={}
    def prepare(root,selected,actor,**kwargs):
        candidate=original(root,selected,actor,**kwargs)
        competing.update(original(store.root/'published',selected,actor,publication_id='competing-release'))
        return candidate
    monkeypatch.setattr(publishing,'publish_assets',prepare)
    with pytest.raises(KnowledgeError,match='baseline changed'):publish(store,auto,item)
    assert read_latest(store.root/'published')['release_id']=='competing-release'


def test_sqlite_contention_releases_locks_without_activating(setup,monkeypatch):
    store,auto,item=ready(setup)
    original=publishing.publish_assets
    held=sqlite3.connect(store.path,timeout=.05)
    def prepare(*args,**kwargs):
        candidate=original(*args,**kwargs)
        held.execute('BEGIN IMMEDIATE')
        return candidate
    monkeypatch.setattr(publishing,'publish_assets',prepare)
    try:
        with pytest.raises(Conflict,match='publication_busy_retry'):publish(store,auto,item)
        assert read_latest(store.root/'published') is None
    finally:held.rollback();held.close()
    monkeypatch.setattr(publishing,'publish_assets',original)
    assert publish(store,auto,item)['status']=='published'


def test_rollback_cas_does_not_replace_other_pointer(tmp_path):
    root=tmp_path/'live';shadow=tmp_path/'candidate';root.mkdir();shadow.mkdir()
    (shadow/'latest.json').write_bytes(b'candidate')
    activation=CandidateActivation(root,shadow,{})
    activation.activate()
    (root/'latest.json').write_bytes(b'other')
    activation.rollback_pointers()
    assert (root/'latest.json').read_bytes()==b'other'


def test_process_exit_after_activation_recovers_exact_signed_release(setup):
    store,auto,item=ready(setup)
    code='''
import json, os, sys
from omnisignal.workbench.store import Store
from omnisignal.workbench.publishing import publish_store_assets
store=Store(sys.argv[1]); original=store.audit
def audit(db,entity,actor,action,details=None):
 if action=='publish':os._exit(71)
 return original(db,entity,actor,action,details)
store.audit=audit
publish_store_assets(store,[sys.argv[2]],'system:auto-editorial',automated_only=True,publication_policy=json.loads(sys.argv[3]))
'''
    child=subprocess.run([sys.executable,'-c',code,str(store.root),item['id'],json.dumps(POLICY)],capture_output=True,timeout=30)
    assert child.returncode==71,child.stderr.decode(errors='replace')
    pointer=read_latest(store.root/'published')
    assert pointer is not None
    with store.db() as db:assert db.execute('SELECT COUNT(*) FROM releases').fetchone()[0]==0
    recovered=publish(store,auto,item)
    assert recovered['version']==pointer['release_id']
    assert read_latest(store.root/'published')==pointer
    assert publish(store,auto,item)['replayed']

def test_release_admission_serializes_builds_then_retries_without_lost_assets(setup,monkeypatch):
    store,analysis,auto,_,_=setup
    one,_=complete(store,analysis,auto,asset(store,1))
    two,_=complete(store,analysis,auto,asset(store,2))
    auto.tick();enable(auto)
    original=publishing.publish_assets
    first_ready=threading.Event(); second_ready=threading.Event(); release=threading.Event()
    arrivals=[]
    def prepare(*args,**kwargs):
        value=original(*args,**kwargs)
        arrivals.append(1)
        (first_ready if len(arrivals)==1 else second_ready).set()
        assert release.wait(10)
        return value
    monkeypatch.setattr(publishing,'publish_assets',prepare)
    results={}
    def work(item):
        try:results[item['id']]=publish(store,auto,item)
        except Exception as exc:results[item['id']]=exc
    a=threading.Thread(target=work,args=(one,));a.start();assert first_ready.wait(10)
    b=threading.Thread(target=work,args=(two,));b.start();b.join(5)
    assert not b.is_alive() and isinstance(results[two['id']], KnowledgeError)
    assert not second_ready.is_set()  # One release build; DB writers remain independent.
    release.set();a.join(10)
    assert not a.is_alive() and not b.is_alive()
    assert sum(isinstance(v,dict) for v in results.values())==1
    failed=next(item for item in (one,two) if isinstance(results[item['id']],Exception))
    monkeypatch.setattr(publishing,'publish_assets',original)
    publish(store,auto,failed)
    assert set(publishing.current_publication_cases(store.root/'published'))=={one['id'],two['id']}

@pytest.mark.parametrize('hard_exit',[False,True])
def test_v3_activation_failure_replays_same_signature_and_retains_history(setup,monkeypatch,hard_exit):
    from omnisignal.knowledge import snapshot_v3 as v3
    from test_workbench_library_publication import enable_library, POLICY as library_policy
    store,auto,item=ready(setup)
    target=enable_library(store,auto)
    monkeypatch.setenv(v3.ENABLE_ENV,'true')
    def send():
        return publishing.publish_store_assets(store,[item['id']],ACTOR,automated_only=True,
            publication_policy=library_policy,policy_loader=auto.configuration)
    if hard_exit:
        code='''
import json, os, sys
from omnisignal.workbench.store import Store
from omnisignal.workbench.publishing import publish_store_assets
s=Store(sys.argv[1]); original=s.audit
def audit(db,entity,actor,action,details=None):
 if action=='publish':os._exit(72)
 return original(db,entity,actor,action,details)
s.audit=audit
publish_store_assets(s,[sys.argv[2]],'system:auto-editorial',automated_only=True,publication_policy=json.loads(sys.argv[3]))
'''
        child=subprocess.run([sys.executable,'-c',code,str(store.root),item['id'],json.dumps(library_policy)],capture_output=True,timeout=30)
        assert child.returncode==72,child.stderr.decode(errors='replace')
        assert v3.read_snapshot_latest(target) is not None
    else:
        original=store.audit
        def fail(db,entity,actor,action,details=None):
            if action=='publish':raise RuntimeError('synthetic commit aborted')
            return original(db,entity,actor,action,details)
        monkeypatch.setattr(store,'audit',fail)
        with pytest.raises(RuntimeError):send()
        assert v3.read_snapshot_latest(target) is None
        monkeypatch.setattr(store,'audit',original)
    release_id=next((v3.storage(target)/'releases').iterdir()).name
    with closing(sqlite3.connect(v3.storage(target)/'.history.sqlite')) as db:
        assert db.execute('SELECT release_id FROM applied').fetchone()[0]==release_id
    assert send()['version']==release_id
    assert send()['replayed']


def test_v3_candidate_reuses_validated_history_backup_without_replaying_old_images(setup,monkeypatch):
    from omnisignal.knowledge import snapshot_v3 as v3
    from test_workbench_library_publication import enable_library
    store,analysis,auto,_,_=setup
    monkeypatch.setenv(v3.ENABLE_ENV,'true')
    enable_library(store,auto)
    one,_=complete(store,analysis,auto,asset(store,1))
    assert auto.tick()['published']==1
    target=publishing.target_root(store,auto.configuration()['publication_authorized'])
    history=v3.storage(target)/'.history.sqlite'
    assert history.exists()
    original=v3._remember
    replayed=[]
    def remember(db,manifest,records,sha):
        replayed.append(manifest['release_id'])
        return original(db,manifest,records,sha)
    monkeypatch.setattr(v3,'_remember',remember)
    two,_=complete(store,analysis,auto,asset(store,2))
    result=auto.tick()
    assert result['published']==1
    assert replayed==[result['releases'][0]['version']]
    with closing(sqlite3.connect(history)) as db:assert db.execute('SELECT COUNT(*) FROM applied').fetchone()[0]==2

def test_inventory_prunes_private_staging_and_other_libraries_before_traversal(tmp_path,monkeypatch):
    from omnisignal.workbench.publication_candidate import _inventory
    root=tmp_path/'root';root.mkdir()
    for name in ('.workbench/staging/candidate','libraries/other','releases/one'):
        directory=root/name;directory.mkdir(parents=True)
        (directory/'file').write_bytes(b'fixture')
    original=os.scandir
    forbidden=[root/'.workbench',root/'libraries']
    def guarded(path):
        assert not any(Path(path)==p or p in Path(path).parents for p in forbidden)
        return original(path)
    monkeypatch.setattr(os,'scandir',guarded)
    assert set(_inventory(root))=={'releases/one/file'}

def test_capacity_configuration_changed_after_signing_rejects_activation(setup,monkeypatch):
    store,auto,item=ready(setup)
    original=publishing.publish_assets
    def prepare(*args,**kwargs):
        value=original(*args,**kwargs)
        monkeypatch.setattr(publishing,'publication_package_budget',lambda:1)
        return value
    monkeypatch.setattr(publishing,'publish_assets',prepare)
    with pytest.raises(Conflict,match='capacity policy changed'):publish(store,auto,item)
    assert read_latest(store.root/'published') is None
