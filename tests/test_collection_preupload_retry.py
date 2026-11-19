import json
import pytest
from test_project_foundation_integration import env,start,task_call,metadata,image
from omnisignal.workbench.collector_pipeline import CollectorPipeline,HTTPGateway
from omnisignal.workbench.collector_spool import Spool

def failure(client,lease,stage='downloading'):
    registered=task_call(client,lease,'register',{'project_id':metadata()['project_id'],'image_identity':'retry-case'}).json()
    context=task_call(client,lease,'claim',{'task_id':registered['id'],'expected_generation':0}).json()
    assert task_call(client,lease,'checkpoint',{'context':context,'stage':'downloading'}).status_code==200
    if stage=='failed':
        assert task_call(client,lease,'checkpoint',{'context':context,'stage':'failed'}).status_code==200
    return registered['id'],context

def test_explicit_retry_reclaims_once_keeps_failure_and_commits_one_receipt(env,tmp_path):
    app,client,_=env;lease=start(client);task,old=failure(client,lease,'failed')
    r=task_call(client,lease,'retry_preupload',{'task_id':task,'expected_generation':1})
    assert r.status_code==200 and r.json()['status']=='ready' and r.json()['generation']==2
    assert task_call(client,lease,'retry_preupload',{'task_id':task,'expected_generation':2}).status_code==200
    assert task_call(client,lease,'checkpoint',{'context':old,'stage':'validating'}).status_code==409
    gateway=HTTPGateway(client,lambda source:{k:lease[k] for k in ('run_id','lease_token')})
    spool=Spool(tmp_path/'spool',min_free=0)
    meta=metadata();meta['collection_evidence'].pop('image_sha256')
    pipe=CollectorPipeline(spool,gateway,lambda c:iter([image(1)]))
    assert pipe.enqueue('behance',meta=meta,image_identity='retry-case')==task
    assert pipe.run_once()['states']=={'done':1}
    with app.state.store.db() as db:
        assert db.execute("SELECT count(*) FROM collection_task_events WHERE task_id=? AND action='failed'",(task,)).fetchone()[0]==1
        assert db.execute("SELECT count(*) FROM collection_task_events WHERE task_id=? AND action='preupload_retry_authorized'",(task,)).fetchone()[0]==1
        assert db.execute('SELECT count(*) FROM collection_task_receipts WHERE task_id=?',(task,)).fetchone()[0]==1
        assert db.execute('SELECT attempt FROM collection_tasks WHERE id=?',(task,)).fetchone()[0]==2
        assert db.execute('SELECT count(*) FROM analysis_jobs').fetchone()[0]==0
    assert task_call(client,lease,'retry_preupload',{'task_id':task,'expected_generation':3}).status_code==409

def test_retry_rejects_nonfailed_and_wrong_source(env):
    _,client,_=env;lease=start(client);task,_=failure(client,lease)
    assert task_call(client,lease,'retry_preupload',{'task_id':task,'expected_generation':1}).status_code==409
    other=start(client,'huaban')
    assert task_call(client,other,'retry_preupload',{'task_id':task,'expected_generation':1},source='huaban').status_code==409

def test_retry_rejects_any_historical_upload_even_if_failed_now(env):
    app,client,clock=env;lease=start(client);task,_=failure(client,lease,'failed')
    with app.state.store.db() as db:
        db.execute("INSERT INTO collection_task_events(task_id,generation,action,at,run_id,actor) VALUES(?,1,'uploading',?,?,?)",(task,clock[0],lease['run_id'],'operator'))
    assert task_call(client,lease,'retry_preupload',{'task_id':task,'expected_generation':1}).status_code==409

def test_retry_requires_current_lease_and_generation(env):
    _,client,_=env;lease=start(client);task,_=failure(client,lease,'failed')
    assert task_call(client,lease,'retry_preupload',{'task_id':task,'expected_generation':0}).status_code==409
    assert task_call(client,{**lease,'lease_token':'invalid'},'retry_preupload',{'task_id':task,'expected_generation':1}).status_code==409

def test_second_failed_operator_retry_is_not_automatically_reopened(env):
    _,client,_=env;lease=start(client);task,_=failure(client,lease,'failed')
    assert task_call(client,lease,'retry_preupload',{'task_id':task,'expected_generation':1}).status_code==200
    ctx=task_call(client,lease,'claim',{'task_id':task,'expected_generation':2}).json()
    assert task_call(client,lease,'checkpoint',{'context':ctx,'stage':'failed'}).status_code==200
    assert task_call(client,lease,'retry_preupload',{'task_id':task,'expected_generation':3}).status_code==409

def test_source_executor_explicit_retry_completes_failed_spool_and_continues(env,tmp_path,monkeypatch):
    from test_source_agent_v22 import Reader,Client,agent,enable
    from omnisignal.workbench.automatic_sources import SourceFailure
    Reader.instances=[];Reader.downloads=[];Reader.fail_image=None;Reader.fail_discovery=False
    Reader.project_count=2;Reader.images_per_project=4
    original=Reader.image
    def invalid(self,candidate):
        if candidate['url'].endswith('test3.png'):raise SourceFailure('invalid_image')
        return original(self,candidate)
    monkeypatch.setattr(Reader,'image',invalid);enable(env[1])
    first=agent.run_source(Client(env[1]),'behance',mode='v22',spool_path=tmp_path/'spool',max_images=5,reader_factory=Reader)
    assert first['status']=='ok' and len(first['terminal_rejected'])==1
    spool=Spool(tmp_path/'spool')
    with spool.db() as db:
        row=db.execute("SELECT task_id,rejection,error FROM jobs WHERE state='rejected'").fetchone()
        task=row['task_id']
        assert row['rejection'] and row['error']=='invalid_image'
    monkeypatch.setattr(Reader,'image',original);enable(env[1])
    fixed=agent.run_source(Client(env[1]),'behance',mode='v22',spool_path=tmp_path/'spool',max_images=5,reader_factory=Reader,retry_preupload=task)
    assert fixed['status']=='ok' and fixed['server_run']['ingested']==4 and spool.counts()=={'done':8}
    with spool.db() as db:
        assert db.execute('SELECT rejection FROM jobs WHERE task_id=?',(task,)).fetchone()[0] is None
    with env[0].state.store.db() as db:
        assert db.execute("SELECT count(*) FROM collection_task_events WHERE task_id=? AND action='preupload_retry_authorized'",(task,)).fetchone()[0]==1


def test_rejected_is_not_automatically_retried_and_denied_retry_keeps_proof(env,tmp_path,monkeypatch):
    from test_source_agent_v22 import Reader,Client,agent,enable
    from omnisignal.workbench.automatic_sources import SourceFailure
    class RefusingReader(Reader):
        project_count=1
        images_per_project=1
        fail_discovery=False
        fail_image=None
        downloads=[]
        reject=True
        def image(self,candidate):
            type(self).downloads.append('attempt')
            if self.reject:raise SourceFailure('invalid_image')
            return image(50)
    def run(retry=None):
        enable(env[1])
        return agent.run_source(Client(env[1]),'behance',mode='v22',spool_path=tmp_path/'spool',
                                max_images=5,reader_factory=RefusingReader,retry_preupload=retry)
    first=run()
    assert first['spool_states']=={'rejected':1}
    spool=Spool(tmp_path/'spool')
    with spool.db() as db:
        record=dict(db.execute("SELECT * FROM jobs WHERE state='rejected'").fetchone())
    RefusingReader.reject=False
    ordinary=run()
    assert ordinary['spool_states']=={'rejected':1} and RefusingReader.downloads==['attempt']
    # An older upload in any generation vetoes even an explicit user request.
    with env[0].state.store.db() as db:
        task=db.execute('SELECT * FROM collection_tasks WHERE id=?',(record['task_id'],)).fetchone()
        db.execute("INSERT INTO collection_task_events(task_id,generation,action,at,run_id,actor) VALUES(?,0,'uploading',?,?,?)",
                   (record['task_id'],env[2][0],task['run_id'],task['actor']))
    denied=run(record['task_id'])
    assert denied['status']=='failed' and RefusingReader.downloads==['attempt']
    with spool.db() as db:
        after=dict(db.execute('SELECT * FROM jobs WHERE task_id=?',(record['task_id'],)).fetchone())
    assert after['state']=='rejected' and after['rejection']==record['rejection'] and after['error']==record['error']
