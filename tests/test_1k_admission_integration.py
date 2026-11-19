"""Real HTTP/Store/task-kernel admission; synthetic images and isolated SQLite only."""
import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import json
import os
import threading

import pytest
from fastapi.testclient import TestClient

from omnisignal.workbench import auth, collection_tasks as tasks, quota_admission
from omnisignal.workbench.acquisition import progress
from omnisignal.workbench.app import create_app
from omnisignal.workbench.collection import project_id
from omnisignal.workbench.collector_pipeline import GatewayError
from omnisignal.workbench.plan_pipeline import PlanGateway, PlanExecutor
from omnisignal.workbench.store import Conflict
from test_workbench_local_agent_leases import payload, image


@pytest.fixture
def env(tmp_path,monkeypatch):
    # Prevent inherited workstation accounts/provider configuration entering tests.
    for name in list(os.environ):
        if name.startswith('OMNISIGNAL_'):
            monkeypatch.delenv(name,raising=False)
    users=tmp_path/'synthetic-users.json'
    users.write_text(json.dumps([{'username':'operator','role':'operator','password_hash':auth.password_hash('synthetic-password')}]))
    monkeypatch.setenv('OMNISIGNAL_WORKBENCH_USERS_FILE',str(users))
    monkeypatch.setenv('OMNISIGNAL_WORKBENCH_SECURE_COOKIE','false')
    monkeypatch.setenv('OMNISIGNAL_WORKBENCH_COLLECTION_DAILY_IMAGES','500')
    app=create_app(tmp_path/'store',start_worker=False)
    client=TestClient(app)
    login=client.post('/workbench/api/session',json={'username':'operator','password':'synthetic-password'})
    assert login.status_code==200
    client.headers['x-csrf-token']=login.json()['csrf_token']
    yield app.state.store,client
    client.close()


def plan(store,source='bpando'):
    p=store.create_plan({'name':'Synthetic plan','source_id':source,'request_limit':50},'operator')
    p=store.control_plan(p['id'],{'action':'resume','expected_revision':p['revision']},'operator')
    run=store.claim_plan(p['id'],force=True)
    return p,run,PlanGateway(store,p['id'],run,source)


def cloud_meta(source='bpando',suffix='one'):
    urls={'bpando':f'https://bpando.org/2026/11/13/{suffix}/','potw':f'https://packagingoftheworld.com/2026/11/{suffix}.html'}
    url=urls[source]
    return {'title':'Synthetic image','source_id':source,'source_url':url,
            'source_image_url':f'https://images.example.test/{suffix}.png','project_id':project_id(source,url)}


def register(gateway,meta,identity='image-1'):
    return gateway.task(meta['source_id'],'register',{'project_id':meta['project_id'],'image_identity':identity})


def claim(gateway,row):
    return gateway.task(gateway.owner['source_id'],'claim',{'task_id':row['id'],'expected_generation':row['generation']})


def stage(gateway,context,data):
    for state in ('downloading','validating','staged','uploading'):
        args={'context':context,'stage':state}
        if state=='staged':args.update(image_sha=hashlib.sha256(data).hexdigest(),byte_count=len(data))
        gateway.task(gateway.owner['source_id'],'checkpoint',args)


def external(client,source='huaban'):
    route='/workbench/api/local-agent/'+source
    state=client.get(route).json()
    assert client.post(route+'/control',json={'enabled':True,'expected_revision':state['revision']}).status_code==200
    lease=client.post(route+'/claim',json={}).json()
    assert lease['should_run']
    return route,lease,payload(lease,source)


def post_task(client,route,lease,action,args):
    return client.post(route+'/tasks/'+action,json={k:lease[k] for k in ('run_id','lease_token')}|{'args':args})


def seed_history(store,count):
    # Only retained baseline rows are synthetic; winner imports below use real
    # image decoding, Store transactions, audit and both original/task receipts.
    created=datetime.fromtimestamp(store.clock(),timezone.utc).isoformat()
    with store.db() as db:
        db.execute('BEGIN IMMEDIATE')
        for n in range(count):
            key='retained-'+str(n)
            d={'id':key,'sha256':hashlib.sha256(key.encode()).hexdigest(),'source_id':'potw'}
            db.execute("INSERT INTO assets VALUES(?,?,'pending',1,?)",(key,json.dumps(d),created))
            store.audit(db,key,'collector','import',{'source_id':'potw'})


@pytest.mark.parametrize('target',[500,600,800,1000])
def test_http_and_default_plan_compete_for_last_slot_then_real_store_commits(env,monkeypatch,target):
    store,client=env
    monkeypatch.setenv('OMNISIGNAL_WORKBENCH_COLLECTION_DAILY_IMAGES',str(target))
    _,_,gateway=plan(store)
    meta=cloud_meta();cloud=register(gateway,meta)
    route,lease,body=external(client)
    remote=post_task(client,route,lease,'register',{'project_id':body['project_id'],'image_identity':'external-image'}).json()
    seed_history(store,target-1)
    barrier=threading.Barrier(2)
    def cloud_claim():
        barrier.wait()
        try:return claim(gateway,cloud)
        except GatewayError:return None
    def remote_claim():
        barrier.wait()
        r=post_task(client,route,lease,'claim',{'task_id':remote['id'],'expected_generation':remote['generation']})
        assert r.status_code in (200,409),r.text
        return r.json() if r.status_code==200 else None
    with ThreadPoolExecutor(max_workers=2) as pool:
        a=pool.submit(cloud_claim);b=pool.submit(remote_claim)
        contexts=[a.result(),b.result()]
    assert sum(x is not None for x in contexts)==1
    data=image(1)
    if contexts[0]:
        stage(gateway,contexts[0],data)
        saved=gateway.upload('bpando',meta,data,contexts[0])
    else:
        for state in ('downloading','validating','staged','uploading'):
            args={'context':contexts[1],'stage':state}
            if state=='staged':args.update(image_sha=hashlib.sha256(data).hexdigest(),byte_count=len(data))
            assert post_task(client,route,lease,'checkpoint',args).status_code==200
        response=client.post(route+'/assets',json=body|{'task_context':contexts[1],'image_base64':base64.b64encode(data).decode()})
        assert response.status_code==201,response.text
        saved=response.json()
    assert saved['created'] is True
    assert progress(store)['new_unique_images']==target
    with store.db() as db:
        assert db.execute('SELECT count(*) FROM collection_task_receipts').fetchone()[0]==1
        assert quota_admission.inflight(db,at=store.clock())['total']==0
        assert db.execute('SELECT count(*) FROM assets').fetchone()[0]==target


def test_default_plan_gateway_and_executor_cannot_bypass_admission_with_optional_hook(env,monkeypatch):
    store,_=env
    monkeypatch.setenv('OMNISIGNAL_WORKBENCH_COLLECTION_DAILY_IMAGES','1')
    p1,run1,g1=plan(store);p2,run2,_=plan(store,'potw')
    class NoNetwork:
        def get(self,*args,**kwargs):raise AssertionError('must not download')
    executor=PlanExecutor(store,p2['id'],run2,'potw',NoNetwork(),min_free=0,check_claim=lambda *args:None)
    r1=register(g1,cloud_meta());r2=register(executor.gateway,cloud_meta('potw'))
    claim(g1,r1)
    with pytest.raises(GatewayError):claim(executor.gateway,r2)
    with store.db() as db:
        assert quota_admission.inflight(db,at=store.clock())['total']==1
        assert tasks.get_task(db,r2['id'],executor.gateway.owner)['status']=='ready'


def test_http_bad_lease_and_plan_wrong_owner_are_rejected_before_admission(env,monkeypatch):
    store,client=env
    _,_,a=plan(store);_,_,b=plan(store)
    row=register(a,cloud_meta())
    route,lease,body=external(client)
    remote=post_task(client,route,lease,'register',{'project_id':body['project_id'],'image_identity':'external'}).json()
    called=[]
    def forbidden(*args):
        called.append(True)
        raise AssertionError('admission ran before owner validation')
    monkeypatch.setattr(quota_admission,'check_claim',forbidden)
    invalid=dict(lease);invalid['lease_token']='incorrect-token'
    assert post_task(client,route,invalid,'claim',{'task_id':remote['id'],'expected_generation':0}).status_code==409
    with pytest.raises(GatewayError):claim(b,row)
    assert not called
    with store.db() as db:
        assert db.execute("SELECT count(*) FROM collection_tasks WHERE status='ready'").fetchone()[0]==2


def test_same_sha_cross_source_preserves_projects_without_new_quota_at_full_cap(env,monkeypatch):
    store,_=env
    monkeypatch.setenv('OMNISIGNAL_WORKBENCH_COLLECTION_DAILY_IMAGES','2')
    _,_,a=plan(store);_,_,b=plan(store,'potw')
    ma,mb=cloud_meta(),cloud_meta('potw')
    ra,rb=register(a,ma),register(b,mb)
    ca,cb=claim(a,ra),claim(b,rb);data=image(2)
    stage(a,ca,data);stage(b,cb,data)
    first=a.upload('bpando',ma,data,ca)
    monkeypatch.setenv('OMNISIGNAL_WORKBENCH_COLLECTION_DAILY_IMAGES','1')
    second=b.upload('potw',mb,data,cb)
    assert first['created'] and not second['created'] and first['id']==second['id']
    assert progress(store)['new_unique_images']==1
    with store.db() as db:
        assert db.execute('SELECT count(*) FROM assets').fetchone()[0]==1
        assert db.execute('SELECT count(*) FROM project_cases').fetchone()[0]==2
        assert db.execute('SELECT count(*) FROM project_case_members').fetchone()[0]==2
        assert db.execute('SELECT sum(created),count(*) FROM collection_task_receipts').fetchone()[:]==(1,2)
        assert db.execute("SELECT count(*) FROM audit WHERE action='import'").fetchone()[0]==1


def test_real_store_transaction_rolls_back_asset_project_and_receipt_after_failure(env,monkeypatch):
    store,_=env
    _,_,gateway=plan(store);meta=cloud_meta();row=register(gateway,meta)
    context=claim(gateway,row);data=image(3);stage(gateway,context,data)
    original=tasks.commit_import
    def fail_after_receipt(*args,**kwargs):
        original(*args,**kwargs)
        raise Conflict('synthetic-failure-after-task-receipt')
    monkeypatch.setattr(tasks,'commit_import',fail_after_receipt)
    with pytest.raises(GatewayError,match='outcome_unknown'):
        gateway.upload('bpando',meta,data,context)
    with store.db() as db:
        assert db.execute('SELECT count(*) FROM assets').fetchone()[0]==0
        assert db.execute('SELECT count(*) FROM collection_task_receipts').fetchone()[0]==0
        assert db.execute('SELECT count(*) FROM project_case_members').fetchone()[0]==0
        assert db.execute("SELECT count(*) FROM audit WHERE action='import'").fetchone()[0]==0
        assert tasks.outcome(db,row['id'],gateway.owner)['status']=='uploading'
        assert quota_admission.inflight(db,at=store.clock())['unknown_uploads']==1
    assert progress(store)['new_unique_images']==0


def test_plan_cannot_impersonate_external_lease_in_real_store(env):
    store,client=env
    route,lease,body=external(client)
    remote=post_task(client,route,lease,'register',{'project_id':body['project_id'],'image_identity':'external'}).json()
    context=post_task(client,route,lease,'claim',{'task_id':remote['id'],'expected_generation':0}).json()
    p,run,_=plan(store)
    metadata={k:v for k,v in body.items() if k not in ('run_id','lease_token')}
    with pytest.raises(ValueError,match='unsupported_plan_source'):
        PlanGateway(store,p['id'],run,'huaban')
    with pytest.raises(Conflict,match='task_owner_source_mismatch'):
        store.import_asset(metadata,image(1),actor='collector',collection_task=context,collection_plan={'plan_id':p['id'],'run_id':run})
    with store.db() as db:
        assert db.execute('SELECT count(*) FROM assets').fetchone()[0]==0
        assert db.execute('SELECT count(*) FROM local_collection_imports').fetchone()[0]==0


def test_store_rejects_wrong_plan_task_owner_before_budget_exclusion(env,monkeypatch):
    store,_=env
    _,_,a=plan(store);p2,run2,_=plan(store)
    meta=cloud_meta();row=register(a,meta);context=claim(a,row);data=image(4);stage(a,context,data)
    touched=[]
    def forbidden(*args,**kwargs):
        touched.append(True)
        raise AssertionError('budget exclusion happened before owner validation')
    monkeypatch.setattr(quota_admission,'import_budget',forbidden)
    with pytest.raises(Conflict,match='task_owner_mismatch'):
        store.import_asset(meta,data,actor='collector',collection_task=context,
                           collection_plan={'plan_id':p2['id'],'run_id':run2})
    assert touched==[]
    with store.db() as db:
        assert db.execute('SELECT count(*) FROM assets').fetchone()[0]==0
        assert tasks.outcome(db,row['id'],a.owner)['status']=='uploading'


def test_external_http_task_endpoint_rejects_cloud_plan_source(env):
    store,client=env
    p,run,_=plan(store)
    result=client.post('/workbench/api/local-agent/bpando/tasks/register',json={
        'run_id':run,'lease_token':'not-a-source-lease','args':{'project_id':'synthetic','image_identity':'synthetic'}})
    assert result.status_code==404
    with store.db() as db:
        assert db.execute('SELECT count(*) FROM collection_tasks').fetchone()[0]==0
