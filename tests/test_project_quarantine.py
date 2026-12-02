"""Synthetic SQLite/HTTP integration; no live-page or production claims."""
import hashlib
import json
from types import SimpleNamespace
import pytest
from test_project_foundation_integration import env, BASE, image
from test_source_agent_v22 import agent, Client
from omnisignal.workbench.automatic_sources import PublicReader, SourceFailure, parse_zcool
from omnisignal.workbench.collector_spool import Spool
from omnisignal.workbench.project_quarantine import ProjectQuarantine, valid_proof, RECHECK_SECONDS

BAD='https://www.zcool.com.cn/work/Zbad1.html'
GOOD='https://www.zcool.com.cn/work/Zgood2.html'
HOME='https://www.zcool.com.cn/'

def proof(url=BAD):
    return dict(kind='zcool_project_to_home',source_url=url,final_url=HOME,status=200,
                canonical_home=True,og_home=True,body_sha256='a'*64)

def enable(client):
    route=BASE+'/local-agent/zcool';state=client.get(route).json()
    r=client.post(route+'/control',json={'enabled':True,'action':'run_now','expected_revision':state['revision']})
    assert r.status_code==200,r.text

class Reader:
    entries=[BAD,GOOD];code='identity_conflict';qualified=True;recover=False;calls=[];fail_image=False
    def __init__(self,source,before_request):self.before=before_request;self.request_count=0;self.timings={}
    def touch(self):self.before();self.request_count+=1
    def projects(self,cursor):self.touch();return [{'source_url':u} for u in self.entries]
    def project(self,entry):
        self.touch();u=entry['source_url'];type(self).calls.append(u)
        if u==BAD and not self.recover:
            e=SourceFailure(self.code)
            if self.qualified:e.project_proof=proof()
            raise e
        n=1 if u==BAD else (2 if u==GOOD else 3)
        return parse_zcool('<html><head><title>fixture</title><link rel="canonical" href="'+u+'">'
            '<meta property="og:url" content="'+u+'"></head><body><h1>fixture</h1>'
            '<img data-src="https://img.zcool.cn/fixture'+str(n)+'.png?saveexif"></body></html>',u)
    def check(self,url):self.touch()
    def image(self,candidate):
        self.touch()
        if self.fail_image:raise SourceFailure('source_network_error')
        return image(int(candidate['url'].split('fixture')[1].split('.')[0]))
    def close(self):pass

@pytest.fixture(autouse=True)
def reset():
    Reader.entries=[BAD,GOOD];Reader.code='identity_conflict';Reader.qualified=True
    Reader.recover=False;Reader.calls=[];Reader.fail_image=False

def run(env,tmp):
    enable(env[1])
    return agent.run_source(Client(env[1]),'zcool',mode='v22',spool_path=tmp/'spool',max_images=5,reader_factory=Reader)

def state(env):
    with env[0].state.store.db() as db:
        return json.loads(db.execute("SELECT value FROM meta WHERE key='local-agent.v1:zcool'").fetchone()[0])


def test_denied_project_isolated_without_touching_unstarted_siblings(env,tmp_path):
    downloads=[]
    class DeniedReader(Reader):
        def project(self,entry):
            self.touch()
            url=entry['source_url']
            names=('bad0','bad1','bad2') if url==BAD else ('good1',)
            images=''.join(f'<img data-src="https://img.zcool.cn/community/{name}.png?saveexif">' for name in names)
            return parse_zcool(f'<html><head><title>fixture</title><link rel="canonical" href="{url}">'
                               f'<meta property="og:url" content="{url}"></head><body>{images}</body></html>',url)
        def image(self,candidate):
            self.touch()
            downloads.append(candidate['url'])
            if '/bad' in candidate['url']:
                raise SourceFailure('access_denied')
            return image(9)
    def collect(**kwargs):
        enable(env[1])
        return agent.run_source(Client(env[1]),'zcool',mode='v22',spool_path=tmp_path/'spool',
                                max_images=5,reader_factory=DeniedReader,**kwargs)
    first=collect()
    assert first['error']=='preupload_hold_access_denied'
    assert len(downloads)==1
    denied_id=next(iter(first['preupload_holds']))
    result=collect(skip_denied_project=denied_id)
    assert result['status']=='ok' and result['server_run']['ingested']==1
    assert len(downloads)==2 and '/good1.png' in downloads[-1]
    assert result['spool_states']=={'blocked':1,'pending':2,'done':1}
    assert collect()['status']=='ok' and len(downloads)==2
    with env[0].state.store.db() as db:
        assert db.execute("select count(*) from collection_tasks where status='ready' and generation=0").fetchone()[0]==2

def test_bad_first_project_is_not_success_good_project_imports_and_restart_skips(env,tmp_path):
    result=run(env,tmp_path)
    assert result['status']=='ok',result
    assert result['server_run']['ingested']==1 and len(result['receipts'])==1
    assert result['project_blocks'][0]['status']=='BLOCKED'
    s=state(env)['cursor']
    assert s['seen']==[hashlib.sha256(GOOD.encode()).hexdigest()[:24]] and s['anchor']==GOOD
    Reader.calls=[]
    second=run(env,tmp_path)
    assert second['status']=='ok' and Reader.calls==[] and not second['receipts']
    with env[0].state.store.db() as db:
        assert db.execute('SELECT count(*) FROM assets').fetchone()[0]==1
        assert db.execute('SELECT count(*) FROM collection_task_receipts').fetchone()[0]==1

@pytest.mark.parametrize('code,qualified', [('identity_conflict',False),('challenge',True),('access_denied',True),('robots_denied',True)])
def test_generic_identity_or_access_failure_never_isolated(env,tmp_path,code,qualified):
    Reader.code=code;Reader.qualified=qualified
    r=run(env,tmp_path)
    assert r['status']=='blocked' and r['error']==code and not r['receipts'] and not r['project_blocks']
    assert Reader.calls==[BAD] and state(env)['cursor']['seen']==[]

def test_no_successful_control_keeps_failure_and_cursor(env,tmp_path):
    Reader.entries=[BAD]
    r=run(env,tmp_path)
    assert r['status']=='blocked' and not r['project_blocks']
    assert state(env)['cursor']['seen']==[]

def test_due_recheck_is_bounded_and_recovers_only_original_valid_identity(env,tmp_path):
    run(env,tmp_path)
    spool=Spool(tmp_path/'spool')
    with spool.db() as db:db.execute('UPDATE project_blocks SET recheck_after=0')
    Reader.recover=True;Reader.entries=[GOOD];Reader.calls=[]
    r=run(env,tmp_path)
    assert r['status']=='ok' and r['server_run']['ingested']==1,r
    assert Reader.calls==[BAD] and r['project_blocks'][0]['status']=='RESOLVED'
    assert len(state(env)['cursor']['seen'])==2

def test_unknown_image_recovery_still_precedes_new_discovery(env,tmp_path):
    Reader.entries=[GOOD];Reader.fail_image=True
    first=run(env,tmp_path)
    assert first['status']=='blocked'
    Reader.entries=[BAD,GOOD];Reader.calls=[]
    second=run(env,tmp_path)
    assert second['status']=='blocked' and not Reader.calls and not second['project_blocks']

def test_due_reserves_one_attempt_even_without_control_or_after_crash(tmp_path):
    clock=[100.0];q=ProjectQuarantine(Spool(tmp_path/'spool'),now=lambda:clock[0])
    q.block(BAD,proof(),GOOD)
    assert not q.due()
    clock[0]+=RECHECK_SECONDS+1
    assert q.due()==[{'source_url':BAD}]
    assert not q.due() and not q.blocked(BAD) and q.waiting_failure()=='identity_conflict'
    assert ProjectQuarantine(Spool(tmp_path/'spool'),now=lambda:clock[0]).due()==[]

def test_multiple_blocks_recheck_only_one_and_reject_self_control(tmp_path):
    clock=[100.0];q=ProjectQuarantine(Spool(tmp_path/'spool'),now=lambda:clock[0])
    with pytest.raises(ValueError):q.block(BAD,proof(),BAD)
    for url in (BAD,'https://www.zcool.com.cn/work/Zbad2.html'):
        q.block(url,proof(url),GOOD)
    clock[0]+=RECHECK_SECONDS+1
    assert len(q.due())==1

def test_failed_due_without_fresh_control_remains_blocked_but_does_not_spin(env,tmp_path):
    run(env,tmp_path)
    spool=Spool(tmp_path/'spool')
    with spool.db() as db:db.execute('UPDATE project_blocks SET recheck_after=0')
    Reader.entries=[];Reader.calls=[]
    r=run(env,tmp_path)
    assert r['status']=='blocked' and r['error']=='identity_conflict'
    assert Reader.calls==[BAD] and r['project_blocks'][0]['status']=='UNVERIFIED'
    Reader.calls=[]
    assert run(env,tmp_path)['status']=='blocked' and Reader.calls==[]

def test_quarantined_tail_advances_discovery_shard_without_success_then_recheck_stays_reachable(env,tmp_path):
    nov='https://www.zcool.com.cn/sitemap_works_2026_11.xml'
    octo='https://www.zcool.com.cn/sitemap_works_2026_10.xml'
    other='https://www.zcool.com.cn/work/Zother3.html'
    class ShardReader(Reader):
        def projects(self,cursor):
            self.touch()
            public=object.__new__(PublicReader);public.source='zcool'
            public.xml=lambda url: [nov,octo] if url.endswith('sitemap.xml') else ([GOOD,BAD] if url==nov else [other])
            return public._projects(cursor)
    def do_run():
        enable(env[1])
        return agent.run_source(Client(env[1]),'zcool',mode='v22',spool_path=tmp_path/'spool',max_images=5,reader_factory=ShardReader)
    first=do_run()
    assert first['server_run']['ingested']==1 and state(env)['cursor']['anchor']==BAD
    assert state(env)['cursor']['seen']==[hashlib.sha256(GOOD.encode()).hexdigest()[:24]]
    second=do_run()
    assert second['server_run']['ingested']==0 and state(env)['cursor']['shard']==octo
    third=do_run()
    assert third['server_run']['ingested']==1 and state(env)['cursor']['anchor']==other
    spool=Spool(tmp_path/'spool')
    with spool.db() as db:db.execute('UPDATE project_blocks SET recheck_after=0')
    ShardReader.recover=True
    fourth=do_run()
    assert fourth['server_run']['ingested']==1 and fourth['project_blocks'][0]['status']=='RESOLVED'
    assert state(env)['cursor']['anchor']==other

@pytest.mark.parametrize('code,qualified',[('challenge',True),('access_denied',True),('identity_conflict',False)])
def test_recheck_generic_failure_invalidates_old_skip_proof_across_runs(env,tmp_path,code,qualified):
    run(env,tmp_path)
    spool=Spool(tmp_path/'spool')
    with spool.db() as db:db.execute('UPDATE project_blocks SET recheck_after=0')
    Reader.entries=[GOOD];Reader.code=code;Reader.qualified=qualified;Reader.calls=[]
    first=run(env,tmp_path)
    assert first['error']==code and first['project_blocks'][0]['status']=='UNVERIFIED'
    Reader.calls=[]
    second=run(env,tmp_path)
    assert second['status']=='blocked' and second['error']==code and Reader.calls==[]
    assert not second['receipts']
    with spool.db() as db:db.execute('UPDATE project_blocks SET recheck_after=0')
    Reader.recover=True
    third=run(env,tmp_path)
    assert third['status']=='ok' and third['server_run']['ingested']==1
    assert third['project_blocks'][0]['status']=='RESOLVED'

@pytest.mark.parametrize('status,extra,canonical,qualified', [
    (200,'',HOME,True),(403,'',HOME,False),
    (200,'<h1>请完成安全验证</h1>',HOME,False),
    (200,'<input type="password">',HOME,False),
    (200,'',GOOD,False),
])
def test_moli_proof_is_only_exact_challenge_free_home_transition(monkeypatch,status,extra,canonical,qualified):
    html='<html><head><link rel="canonical" href="'+canonical+'"><meta property="og:url" content="'+HOME+'"></head><body>'+extra+'</body></html>'
    data={'status':status,'html':html,'final_url':HOME}
    monkeypatch.setattr('omnisignal.workbench.automatic_sources.subprocess.run',lambda *a,**k:SimpleNamespace(returncode=0,stdout=json.dumps(data).encode()))
    reader=PublicReader('zcool')
    try:
        with pytest.raises(SourceFailure,match='identity_conflict') as error:reader._moli(BAD)
        p=getattr(error.value,'project_proof',None)
        assert bool(p)==qualified
        if qualified:
            assert valid_proof(p,BAD) and 'html' not in p
    finally:reader.close()
