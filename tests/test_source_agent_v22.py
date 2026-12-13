import importlib.util
from pathlib import Path
import json
import httpx
import pytest
from test_project_foundation_integration import env, metadata, image, BASE
from omnisignal.workbench.automatic_sources import SourceFailure
from omnisignal.workbench import local_agent

spec=importlib.util.spec_from_file_location('source_canary',Path(__file__).parents[1]/'scripts/workbench_source_agent.py')
agent=importlib.util.module_from_spec(spec);spec.loader.exec_module(agent)

class Client:
    def __init__(self,client):self.client=client
    def post(self,source,action,body):
        r=self.client.post(BASE+'/local-agent/'+source+'/'+action,json=body)
        if r.status_code not in (200,201):raise agent.AgentFailure('test_http_rejected')
        return r.json()

def enable(client):
    route=BASE+'/local-agent/behance'
    state=client.get(route).json()
    assert client.post(route+'/control',json={'enabled':True,'action':'run_now','expected_revision':state['revision']}).status_code==200

class Reader:
    project_count=2
    images_per_project=4
    instances=[]
    downloads=[]
    fail_image=None
    fail_discovery=False
    def __init__(self,source,before_request):
        self.before=before_request;self.request_count=0;self.timings={};self.projects_data=[]
        type(self).instances.append(self)
        for project_n in range(1,self.project_count+1):
            meta=metadata('behance',project_n)
            self.projects_data.append({'source_id':'behance','source_url':meta['source_url'],
                'project_id':meta['project_id'],'native_id':str(project_n),'title':'Synthetic','description':'',
                'images':[{'url':'https://mir-s3-cdn-cf.behance.net/test'+str(n)+'.png','basis':'project-detail'}
                          for n in range((project_n-1)*self.images_per_project+1,project_n*self.images_per_project+1)]})
    def touch(self):self.before();self.request_count+=1
    def projects(self,cursor):
        self.touch()
        if self.fail_discovery:raise SourceFailure('source_network_error')
        return self.projects_data
    def project(self,entry):self.touch();return entry
    def check(self,url):self.touch()
    def image(self,candidate):
        self.touch();n=int(candidate['url'].split('test')[1].split('.')[0]);type(self).downloads.append(n)
        if n==self.fail_image:raise SourceFailure('source_network_error')
        return image(n)
    def close(self):pass

@pytest.fixture(autouse=True)
def reset():
    Reader.instances=[];Reader.downloads=[];Reader.fail_image=None;Reader.fail_discovery=False
    Reader.project_count=2;Reader.images_per_project=4

def run(env,tmp_path,cap=5):
    return agent.run_source(Client(env[1]),'behance',mode='v22',spool_path=tmp_path/'spool',max_images=cap,reader_factory=Reader)

def test_real_executor_five_then_remaining_receipts_advance_cursor(env,tmp_path):
    app,client,clock=env;enable(client)
    first=run(env,tmp_path)
    assert first['status']=='ok' and len(first['receipts'])==5 and first['server_run']['ingested']==5
    state=local_agent.read(app.state.store,'behance')
    with app.state.store.db() as db:
        raw=json.loads(db.execute("SELECT value FROM meta WHERE key='local-agent.v1:behance'").fetchone()[0])
        assert raw['cursor']['pending_index']==1 and len(raw['cursor']['seen'])==1
        assert db.execute('SELECT count(*) FROM collection_task_receipts').fetchone()[0]==5
    enable(client);second=run(env,tmp_path,20)
    assert second['status']=='ok' and second['server_run']['ingested']==3
    assert Reader.downloads==list(range(1,9))
    assert len(Reader.instances)==2
    with app.state.store.db() as db:
        raw=json.loads(db.execute("SELECT value FROM meta WHERE key='local-agent.v1:behance'").fetchone()[0])
        assert len(raw['cursor']['seen'])==2 and 'pending_url' not in raw['cursor']
        assert db.execute('SELECT count(*) FROM assets').fetchone()[0]==8

def test_failed_image_does_not_mark_project_seen_or_repeat_automatically(env,tmp_path):
    app,client,clock=env;enable(client);Reader.fail_image=3
    first=run(env,tmp_path)
    assert first['status']=='blocked'
    before=list(Reader.downloads)
    enable(client);second=run(env,tmp_path)
    assert second['status']=='blocked' and Reader.downloads==before
    with app.state.store.db() as db:
        state=json.loads(db.execute("SELECT value FROM meta WHERE key='local-agent.v1:behance'").fetchone()[0])
        assert state['cursor']['seen']==[] and state['cursor']['pending_index']==2


@pytest.mark.parametrize("interruption", ["before_register", "after_commit", "wrong_identity"])
def test_registration_recovers_from_just_the_spool_on_next_source_lease(env, tmp_path, monkeypatch, interruption):
    import shutil
    from omnisignal.workbench.collector_pipeline import GatewayError, HTTPGateway
    from omnisignal.workbench.collector_spool import Spool
    app, client, _ = env
    disk = shutil.disk_usage(tmp_path)
    monkeypatch.setattr(shutil, "disk_usage", lambda _: disk._replace(free=10 * 1024**3))
    Reader.project_count = Reader.images_per_project = 1
    original = HTTPGateway.task
    def disrupt(gateway, source, action, args):
        if action != "register":
            return original(gateway, source, action, args)
        if interruption == "before_register":
            raise GatewayError("unreachable")
        result = original(gateway, source, action, args)
        if interruption == "after_commit":
            raise GatewayError("response_lost")
        return {**result, "identity_key": "wrong"}

    monkeypatch.setattr(HTTPGateway, "task", disrupt)
    enable(client)
    first = run(env, tmp_path, 5)
    assert first["report_confirmed"] and not first["receipts"] and not Reader.downloads
    spool = Spool(tmp_path / "spool")
    assert spool.counts() == {"registering": 1}
    with app.state.store.db() as db:
        assert db.execute("SELECT count(*) FROM collection_tasks").fetchone()[0] == (interruption != "before_register")
    monkeypatch.setattr(HTTPGateway, "task", original)
    Reader.fail_discovery = True
    enable(client)
    second = run(env, tmp_path, 5)
    assert len(second["receipts"]) == 1 and Reader.downloads == [1] and spool.counts() == {"done": 1}, (second, spool.counts())
    with app.state.store.db() as db:
        assert db.execute("SELECT count(*) FROM collection_task_events WHERE action='registered'").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM collection_task_receipts").fetchone()[0] == 1


def test_foreign_receipt_blocks_cursor_until_corrected(env, tmp_path, monkeypatch):
    from omnisignal.workbench.collector_pipeline import HTTPGateway
    app, client, _ = env
    read = HTTPGateway.outcome
    Reader.project_count = Reader.images_per_project = 1
    def crossed(self, source, key):
        result = read(self, source, key)
        if result['receipt']:
            result['receipt']['task_id'] = 'different-task'
        return result
    monkeypatch.setattr(HTTPGateway, 'outcome', crossed)
    enable(client)
    result = run(env, tmp_path)
    assert (result['status'], result['error'], result['receipts']) == ('blocked', 'receipt_mismatch', {})
    with app.state.store.db() as db:
        cursor = json.loads(db.execute("SELECT value FROM meta WHERE key='local-agent.v1:behance'").fetchone()[0])['cursor']
        assert not cursor['seen'] and not cursor['pending_confirmed'] and cursor['pending_index'] == 0
    monkeypatch.setattr(HTTPGateway, 'outcome', read)
    enable(client)
    recovered = run(env, tmp_path)
    assert recovered['status'] == 'ok' and len(recovered['receipts']) == 1
    assert Reader.downloads == [1]


@pytest.mark.parametrize('code,scope', [
    ('source_http_error','project'), ('image_http_403','image'), ('image_http_404','image'),
    ('access_denied','source'), ('source_access_or_validation_failure','source')])
def test_proven_preupload_failure_survives_restart_without_replaying(env,tmp_path,monkeypatch,code,scope):
    import sqlite3
    app, client, _ = env
    Reader.images_per_project = 1
    original = Reader.image
    def image_or_failure(reader,candidate):
        if candidate['url'].endswith('test1.png'):
            Reader.downloads.append(1)
            raise SourceFailure(code)
        return original(reader,candidate)
    monkeypatch.setattr(Reader,'image',image_or_failure)
    enable(client);run(env,tmp_path)
    enable(client);result=run(env,tmp_path)
    with sqlite3.connect(tmp_path/'spool'/'spool.sqlite3') as db:
        row=db.execute("select state,error,preupload_hold from jobs where error=?",(code,)).fetchone()
        assert row[:2]==('blocked',code)
        assert json.loads(row[2])['scope']==scope
    assert Reader.downloads.count(1)==1
    with app.state.store.db() as db:
        count=db.execute('select count(*) from collection_task_receipts').fetchone()[0]
        assert count==(0 if scope=='source' else 1)
    if scope=='source':
        assert result['error']=='preupload_hold_'+code and Reader.instances[-1].request_count==0


@pytest.mark.parametrize('overwrite',[{'ever_upload_started':True},{'receipt':{}},
    {'generation':0},{'task_id':'other'},{'status':'reconciling'},{'ever_upload_started':None}])
def test_ambiguous_outcome_cannot_quarantine(tmp_path,overwrite):
    from omnisignal.workbench.collector_spool import Spool
    spool=Spool(tmp_path/'proof')
    spool.enqueue('id','zcool',{})
    spool.update('id',state='blocked',error='source_http_error')
    with spool.db() as db:
        row=dict(db.execute('select * from jobs').fetchone())
    proof=dict(task_id='id',generation=1,status='failed',ever_upload_started=False,receipt=None)
    assert spool.preupload_hold('zcool',row,{**proof,**overwrite}) is None


def test_operator_skip_survives_restart_only_at_same_generation(tmp_path):
    from omnisignal.workbench.collector_spool import Spool
    spool=Spool(tmp_path/'proof')
    spool.enqueue('id','zcool',{})
    spool.update('id',state='blocked',error='access_denied')
    def load(current):
        with current.db() as db:
            return dict(db.execute('select * from jobs').fetchone())
    proof=dict(task_id='id',generation=1,status='failed',ever_upload_started=False,receipt=None)
    original=load(spool)
    assert spool.preupload_hold('zcool',original,{**proof,'ever_upload_started':True},skip_denial_scope='image') is None
    assert spool.preupload_hold('zcool',original,proof)['scope']=='source'
    assert spool.preupload_hold('zcool',load(spool),proof,skip_denial_scope='image')['scope']=='image'
    restarted=Spool(tmp_path/'proof')
    row=load(restarted)
    assert row['state']=='blocked' and row['error']=='access_denied'
    assert restarted.preupload_hold('zcool',row,proof)['disposition']=='operator_skip_image'
    assert restarted.preupload_hold('zcool',row,{**proof,'generation':2})['scope']=='source'

def test_lost_report_recovers_durable_receipts_without_redownload(env,tmp_path,monkeypatch):
    app,client,clock=env;enable(client)
    original=Client.post
    def lose(self,source,action,body):
        if action=='report':raise agent.AgentFailure('report_response_unknown')
        return original(self,source,action,body)
    monkeypatch.setattr(Client,'post',lose)
    with pytest.raises(agent.AgentFailure) as failure:run(env,tmp_path)
    assert failure.value.result['report_confirmed'] is False
    assert len(failure.value.result['receipts'])==5
    assert 'lease_token' not in json.dumps(failure.value.result)
    assert len(Reader.downloads)==5
    monkeypatch.setattr(Client,'post',original);clock[0]+=601
    second=run(env,tmp_path)
    assert second['status']=='ok' and len(Reader.downloads)==5
    assert second['server_run']['ingested']==0

def test_cli_v22_never_implicitly_loops_or_uses_relative_spool():
    with pytest.raises(SystemExit):agent.main(['--mode','v22','--sources','behance','--spool','relative'])
    with pytest.raises(agent.AgentFailure):agent.run_source_v22(None,'behance',spool_path='relative')


def test_continuous_v22_requires_explicit_safe_mode(tmp_path):
    base=['--mode','v22','--sources','behance','--spool',str(tmp_path/'spool'),'--continuous-v22']
    for extra in (['--once'],['--retry-preupload','a'*32],['--mode','legacy'],['--sources','behance','huaban']):
        with pytest.raises(SystemExit):agent.main(base+extra)


def test_explicit_supervised_loop_preserves_poll_and_fresh_clients(tmp_path,monkeypatch,capsys):
    clients=[];calls=[];sleeps=[]
    class ManagedClient:
        def __init__(self,*args):self.closed=False;clients.append(self)
        def login(self):pass
        def close(self):self.closed=True
    def run(client,source,**kw):
        assert source=='behance' and kw['mode']=='v22' and kw['max_images']==20
        assert kw['retry_preupload'] is None and kw['spool_path']==tmp_path/'spool'
        assert client.control_revisions.get(source)==(17 if calls else None)
        client.control_revisions[source]=17
        calls.append(client);return {'status':'skipped','reason':'quota_exhausted'}
    def pause(seconds):
        sleeps.append(seconds)
        assert all(c.closed for c in clients)
        if len(sleeps)==2:raise KeyboardInterrupt
    monkeypatch.setattr(agent,'WorkbenchClient',ManagedClient)
    monkeypatch.setattr(agent,'run_source',run)
    monkeypatch.setattr(agent.time,'sleep',pause)
    with pytest.raises(KeyboardInterrupt):agent.main(['--mode','v22','--continuous-v22','--sources','behance','--spool',str(tmp_path/'spool'),'--max-images','20'])
    assert len(calls)==2 and clients[0] is not clients[1] and sleeps==[60,60]

def test_source_failure_before_discovery_preserves_safe_report(env,tmp_path):
    enable(env[1]);Reader.fail_discovery=True
    r=run(env,tmp_path)
    assert r['status']=='failed' and r['report_confirmed'] and not r['receipts']

def test_five_then_twenty_hard_admission_cap(env,tmp_path):
    Reader.project_count=3;Reader.images_per_project=10;enable(env[1])
    first=run(env,tmp_path)
    assert first['registered_or_recovered']==5 and first['server_run']['ingested']==5
    enable(env[1]);second=run(env,tmp_path,20)
    assert second['registered_or_recovered']==20 and second['server_run']['ingested']==20
    assert Reader.downloads==list(range(1,26))
    with env[0].state.store.db() as db:
        state=json.loads(db.execute("SELECT value FROM meta WHERE key='local-agent.v1:behance'").fetchone()[0])
        assert len(state['cursor']['seen'])==2 and state['cursor']['pending_index']==5

def test_committed_but_lost_upload_response_requires_receipt(env,tmp_path,monkeypatch):
    from omnisignal.workbench.collector_pipeline import HTTPGateway,GatewayError
    original=HTTPGateway.upload
    def lost(self,*args,**kwargs):
        original(self,*args,**kwargs)
        raise GatewayError('upload_outcome_unknown')
    monkeypatch.setattr(HTTPGateway,'upload',lost)
    enable(env[1]);result=run(env,tmp_path)
    assert result['status']=='ok' and len(result['receipts'])==5
    assert result['spool_states']=={'done':5} and len(Reader.downloads)==5

def test_unexpected_failure_reports_frames_without_private_exception_text(env,tmp_path,monkeypatch):
    def broken(self,cursor):raise KeyError('PRIVATE_RESPONSE_MUST_NOT_LEAK')
    monkeypatch.setattr(Reader,'projects',broken);enable(env[1])
    result=run(env,tmp_path)
    assert result['error']=='pipeline_executor_failed'
    assert result['diagnostic']['type']=='KeyError'
    assert result['diagnostic']['frames'][-1]['function']=='broken'
    assert 'PRIVATE_RESPONSE' not in json.dumps(result)
    assert result['server_run']['ingested']==0


def test_v22_admission_respects_server_remaining_quota(env,tmp_path,monkeypatch):
    original=Client.post
    def bounded(self,source,action,body):
        result=original(self,source,action,body)
        if action=='claim':result['remaining']=2
        return result
    monkeypatch.setattr(Client,'post',bounded);enable(env[1])
    result=run(env,tmp_path,20)
    assert result['status']=='ok' and result['registered_or_recovered']==2
    assert Reader.downloads==[1,2] and result['server_run']['ingested']==2

def test_control_client_never_inherits_source_or_system_proxy(tmp_path,monkeypatch):
    captured={}
    class TransportClient:
        def __init__(self,**kwargs):captured.update(kwargs)
    monkeypatch.setattr(agent.httpx,'Client',TransportClient)
    monkeypatch.setenv('HTTPS_PROXY','http://127.0.0.1:9')
    agent.WorkbenchClient('https://workbench.test',tmp_path/'normal-login.env')
    assert captured['trust_env'] is False
    assert captured['follow_redirects'] is False and 'proxy' not in captured
    assert 'verify' not in captured  # TLS certificate verification remains enabled.


def test_idle_ack_survives_new_clients_and_never_crosses_sources(tmp_path):
    revisions = {}
    requests = []
    class IdleClient:
        def __init__(self): self.control_revisions = revisions
        def post(self, source, action, body):
            requests.append((source, dict(body)))
            return {'should_run': False, 'reason': 'quota_exhausted',
                    'control_revision': {'behance': 7, 'huaban': 9}[source]}
    for source in ('behance', 'huaban', 'behance', 'huaban'):
        agent.run_source_v22(IdleClient(), source, spool_path=tmp_path/source)
    assert 'control_revision' not in requests[0][1]
    assert 'control_revision' not in requests[1][1]
    assert requests[2][1]['control_revision'] == 7
    assert requests[3][1]['control_revision'] == 9
