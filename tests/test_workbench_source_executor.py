import importlib.util
import json
from pathlib import Path

import httpx
import pytest

ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('leased_agent',ROOT/'scripts/workbench_source_agent.py')
agent=importlib.util.module_from_spec(spec);spec.loader.exec_module(agent)

PROJECT={'source_id':'behance','source_url':'https://www.behance.net/gallery/123/Example','native_id':'123',
         'project_id':'behance-'+__import__('hashlib').sha256(b'123').hexdigest()[:20],
         'title':'Fixture','description':'','images':[{'url':'https://mir-s3-cdn-cf.behance.net/project_modules/source/'+str(i)+'.png','basis':'project-detail'} for i in range(3)]}


class Reader:
    def __init__(self,source,before_request):self.before=before_request
    def projects(self,cursor):self.before();return [{'source_url':PROJECT['source_url']}]
    def project(self,entry):self.before();return PROJECT
    def image(self,candidate):self.before();return b'fixture-image'
    def close(self):pass


class Client:
    def __init__(self,maximum=20,cursor=None,fail=None):
        self.maximum=maximum;self.cursor=cursor;self.fail=fail;self.calls=[];self.uploads=[];self.report=None
    def post(self,source,action,body):
        self.calls.append(action)
        if action==self.fail:raise agent.AgentFailure('workbench_unreachable')
        if action=='claim':return {'should_run':True,'run_id':'run','lease_token':'lease','max_images':self.maximum,'cursor':self.cursor}
        if action=='heartbeat':return {'should_continue':True,'remaining':500}
        if action=='assets':
            self.uploads.append(body);return {'id':'asset','created':True}
        if action=='report':
            self.report=body;self.cursor=body['cursor'];return {'last_run':{'status':body['status'],'ingested':len(self.uploads),'duplicates':0}}


def test_evidence_and_bytes_are_transmitted_under_lease():
    client=Client();result=agent.run_source(client,'behance',reader_factory=Reader)
    assert result['report_confirmed'] and len(client.uploads)==3
    for body in client.uploads:
        assert body['run_id']=='run' and body['lease_token']=='lease'
        assert body['collection_evidence']['native_id']=='123'
        assert body['image_base64'] and body['collection_evidence']['image_sha256']
    assert len(client.report['cursor']['seen'])==1


def test_partial_project_resumes_without_losing_remaining_images():
    first=Client(maximum=1);agent.run_source(first,'behance',reader_factory=Reader)
    assert first.cursor['pending_index']==1
    second=Client(cursor=first.cursor);agent.run_source(second,'behance',reader_factory=Reader)
    assert len(second.uploads)==2
    assert second.uploads[0]['source_image_url']==PROJECT['images'][1]['url']
    assert 'pending_url' not in second.cursor


def test_import_network_uncertainty_does_not_advance_cursor():
    client=Client(fail='assets');result=agent.run_source(client,'behance',reader_factory=Reader)
    assert result['status']=='failed' and client.report['ingest_failed']==1
    assert client.cursor['pending_index']==0 and not client.cursor['seen']


def test_oversized_image_does_not_block_other_images_or_retry_forever():
    class SizedReader(Reader):
        def image(self,candidate):
            if candidate['url']==PROJECT['images'][0]['url']:
                raise agent.SourceFailure('response_too_large')
            return super().image(candidate)
    client=Client()
    result=agent.run_source(client,'behance',reader_factory=SizedReader)
    assert result['status']=='partial' and len(client.uploads)==2
    assert client.report['ingest_failed']==1
    assert client.report['error']=='response_too_large'
    second=Client(cursor=client.cursor)
    agent.run_source(second,'behance',reader_factory=SizedReader)
    assert not second.uploads


def test_report_http_failure_is_not_logged_as_success():
    client=Client(fail='report')
    with pytest.raises(agent.AgentFailure,match='workbench_unreachable'):
        agent.run_source(client,'behance',reader_factory=Reader)


def test_paused_lease_makes_no_download_or_upload():
    client=Client(fail='heartbeat');result=agent.run_source(client,'behance',reader_factory=Reader)
    assert result['status']=='failed' and not client.uploads


def test_reader_configuration_failure_is_reported_and_lease_finishes():
    def invalid_reader(*a,**k):raise agent.SourceFailure('source_proxy_config_invalid')
    client=Client()
    result=agent.run_source(client,'behance',reader_factory=invalid_reader)
    assert result['report_confirmed'] and result['error']=='source_proxy_config_invalid'
    assert client.report['status']=='failed' and not client.uploads


def test_server_seen_projects_do_not_download_again():
    first=Client();agent.run_source(first,'behance',reader_factory=Reader)
    second=Client(cursor=first.cursor);agent.run_source(second,'behance',reader_factory=Reader)
    assert not second.uploads and second.report['fresh_pins']==0


def test_old_huaban_preview_does_not_suppress_detail_upgrade():
    old_key=__import__('hashlib').sha256(PROJECT['source_url'].encode()).hexdigest()[:24]
    first=Client(cursor={'version':1,'seen':[old_key]})
    agent.run_source(first,'huaban',reader_factory=Reader)
    assert len(first.uploads)==3 and old_key in first.cursor['seen']
    second=Client(cursor=first.cursor)
    agent.run_source(second,'huaban',reader_factory=Reader)
    assert not second.uploads and second.report['fresh_pins']==0


@pytest.mark.parametrize('base',['http://public.example','https://user:password@example.com','https://example.com?token=secret'])
def test_insecure_or_credential_bearing_origin_rejected(base,tmp_path):
    with pytest.raises(agent.AgentFailure,match='invalid_workbench_origin'):agent.WorkbenchClient(base,tmp_path/'x')


def test_normal_session_and_report_status_are_checked(tmp_path):
    config=tmp_path/'login.env';config.write_text('OMNI_USER=fixture\nOMNI_PASSWORD=fixture-secret\n',encoding='utf-8-sig')
    def handler(request):
        if request.url.path.endswith('/session'):
            return httpx.Response(200,json={'csrf_token':'fixture-csrf'})
        return httpx.Response(409,json={'detail':'private server message'})
    c=agent.WorkbenchClient('https://example.com',config,transport=httpx.MockTransport(handler));c.login()
    with pytest.raises(agent.AgentFailure,match='lease_or_budget_rejected'):c.post('behance','report',{})
    c.close()


@pytest.mark.parametrize('action',['heartbeat','report'])
def test_explicit_busy_lease_maintenance_retries_same_body(tmp_path,monkeypatch,action):
    calls=[];sleeps=[]
    def handler(request):
        calls.append(request.content)
        return httpx.Response(503 if len(calls)<3 else 200,json={'ok':True})
    monkeypatch.setattr(agent.time,'sleep',sleeps.append)
    c=agent.WorkbenchClient('https://example.com',tmp_path/'unused',transport=httpx.MockTransport(handler))
    assert c.post('behance',action,{'run_id':'same','lease_token':'fixture'})=={'ok':True}
    assert len(calls)==3 and len(set(calls))==1 and sleeps==[2,4]
    c.client.close()


@pytest.mark.parametrize('action',['claim','assets'])
def test_busy_claim_or_import_is_not_replayed(tmp_path,monkeypatch,action):
    calls=[]
    def handler(request):calls.append(request);return httpx.Response(503,json={})
    c=agent.WorkbenchClient('https://example.com',tmp_path/'unused',transport=httpx.MockTransport(handler))
    with pytest.raises(agent.AgentFailure,match='workbench_http_503'):c.post('behance',action,{})
    assert len(calls)==1
    c.client.close()


def test_busy_maintenance_stops_after_three_rejections(tmp_path,monkeypatch):
    calls=[]
    def handler(request):calls.append(request);return httpx.Response(503,json={})
    monkeypatch.setattr(agent.time,'sleep',lambda _:None)
    c=agent.WorkbenchClient('https://example.com',tmp_path/'unused',transport=httpx.MockTransport(handler))
    with pytest.raises(agent.AgentFailure,match='workbench_http_503'):c.post('behance','heartbeat',{})
    assert len(calls)==3
    c.client.close()


@pytest.mark.parametrize('status',[401,403,409,429])
def test_maintenance_authorization_and_lease_rejections_do_not_retry(tmp_path,status):
    calls=[]
    def handler(request):calls.append(request);return httpx.Response(status,json={})
    c=agent.WorkbenchClient('https://example.com',tmp_path/'unused',transport=httpx.MockTransport(handler))
    with pytest.raises(agent.AgentFailure):c.post('behance','heartbeat',{})
    assert len(calls)==1
    c.client.close()


def test_long_running_cursor_retains_pending_position_within_server_limit():
    cursor={'version':1,'seen':[str(i).zfill(24) for i in range(512)],
            'pending_url':'https://www.behance.net/gallery/123/'+('x'*1000),
            'pending_index':17,'pending_images_hash':'a'*64,
            'failures':{str(i).zfill(64):3 for i in range(32)}}
    compact=agent.compact_cursor(cursor)
    assert len(json.dumps(compact).encode())<=14500
    assert compact['pending_index']==17 and compact['pending_url']==cursor['pending_url']
    assert len(compact['seen'])<512


def test_executor_full_flow_against_real_workbench_api(tmp_path,monkeypatch):
    import io
    from PIL import Image
    from fastapi.testclient import TestClient
    from omnisignal.workbench import auth
    from omnisignal.workbench.app import create_app
    users=tmp_path/'users.json'
    users.write_text(json.dumps([{'username':'op','role':'operator','password_hash':auth.password_hash('fixture')}]))
    monkeypatch.setenv('OMNISIGNAL_WORKBENCH_USERS_FILE',str(users))
    monkeypatch.setenv('OMNISIGNAL_WORKBENCH_WORKER','false')
    monkeypatch.setenv('OMNISIGNAL_WORKBENCH_SECURE_COOKIE','false')
    monkeypatch.setenv('OMNISIGNAL_WORKBENCH_COLLECTION_DAILY_IMAGES','500')
    monkeypatch.delenv('OMNISIGNAL_WORKBENCH_AUTO_EDITORIAL_CONFIG',raising=False)
    monkeypatch.delenv('OMNISIGNAL_WORKBENCH_DAILY_PILOT_CONFIG',raising=False)
    raw=TestClient(create_app(tmp_path/'data'))
    login=raw.post('/workbench/api/session',json={'username':'op','password':'fixture'})
    raw.headers['x-csrf-token']=login.json()['csrf_token']
    state=raw.get('/workbench/api/local-agent/behance').json()
    assert raw.post('/workbench/api/local-agent/behance/control',json={'enabled':True,'expected_revision':state['revision']}).status_code==200
    class Actual:
        def post(self,source,action,body):
            response=raw.post('/workbench/api/local-agent/'+source+'/'+action,json=body)
            assert response.status_code in (200,201), response.text
            return response.json()
    class ActualReader(Reader):
        def image(self,candidate):
            self.before()
            buffer=io.BytesIO();Image.new('RGB',(64,64),'blue').save(buffer,format='PNG')
            return buffer.getvalue()
    result=agent.run_source(Actual(),'behance',reader_factory=ActualReader)
    assert result['status']=='ok' and result['report_confirmed'], result
    assert result['server_run']['ingested']==1
    # Same-run byte replays are idempotent requests, not three unique imports.
    assert result['server_run']['duplicates']==0
    assert result['collected']==3
    progress=raw.get('/workbench/api/automation').json()['collection']
    assert progress['new_unique_images']==1 and progress['by_source']['behance']==1
