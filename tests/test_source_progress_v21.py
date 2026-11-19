"""V2.1 receipt-based progress; fixtures are not production acceptance."""
from copy import deepcopy
import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

spec=importlib.util.spec_from_file_location('progress_agent',Path(__file__).parents[1]/'scripts/workbench_source_agent.py')
agent=importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent)
URL='https://www.zcool.com.cn/work/ABC=.html'

class Client:
    def __init__(self,cursor=None,maximum=20,fail=None):
        self.cursor=deepcopy(cursor);self.maximum=maximum;self.fail=fail;self.uploads=[]
    def post(self,source,action,body):
        if action==self.fail:raise agent.AgentFailure('workbench_unreachable')
        if action=='claim':return dict(should_run=True,run_id='fixture',lease_token='fixture',max_images=self.maximum,cursor=self.cursor)
        if action=='heartbeat':return dict(remaining=500,should_continue=True)
        if action=='assets':
            self.uploads.append(body['source_image_url'])
            return {'id':'fixture','created':False,'collection_metrics':{'server_ingest_ms':2}}
        if action=='report':
            self.report=body;self.cursor=deepcopy(body['cursor']);return {}

class Reader:
    def __init__(self,items,fail=None):self.items=items;self.downloaded=[];self.fail=fail
    def projects(self,cursor):return [{'source_url':URL}]
    def project(self,entry):
        return dict(source_url=URL,project_id='fixture',native_id='ABC=',source_id='zcool',title='fixture',description='',images=[dict(url='https://img.zcool.cn/community/'+str(i)+'.png?saveexif',basis='project-detail') for i in self.items])
    def image(self,candidate):
        if candidate['url']==self.fail:raise agent.SourceFailure('request_failed')
        self.downloaded.append(candidate['url']);return b'fixture'
    def close(self):pass

def run(client,items,fail=None):
    reader=Reader(items,fail)
    result=agent.run_source(client,'zcool',reader_factory=lambda *a,**k:reader)
    return reader,result

def test_reordered_growing_project_only_downloads_unconfirmed_images_after_restart():
    first=Client(maximum=20)
    a,_=run(first,list(range(40)))
    second=Client(cursor=json.loads(json.dumps(first.cursor)))
    b,_=run(second,list(reversed(range(40)))+[40])
    assert len(a.downloaded)==len(b.downloaded)==20
    assert set(a.downloaded).isdisjoint(b.downloaded)
    third=Client(cursor=second.cursor)
    c,_=run(third,list(range(41)))
    assert len(c.downloaded)==1 and c.downloaded[0].endswith('/40.png?saveexif')
    fourth=Client(cursor=third.cursor)
    d,_=run(fourth,list(range(41)))
    assert d.downloaded==[]

def test_uncertain_upload_never_becomes_confirmed_and_failed_download_keeps_position():
    first=Client(maximum=1);run(first,[0,1,2])
    second=Client(cursor=first.cursor,fail='assets');run(second,[2,0,1])
    assert second.cursor['pending_confirmed']==first.cursor['pending_confirmed']
    assert second.cursor['cadence_v1']['backlog'] is False
    third=Client(cursor=second.cursor)
    reader,_=run(third,[2,0,1],fail='https://img.zcool.cn/community/2.png?saveexif')
    assert reader.downloaded==[] and third.cursor['pending_confirmed']==first.cursor['pending_confirmed']

def test_legacy_cursor_migrates_only_if_exact_fingerprint_matches():
    items=Reader([0,1,2]).project({})['images']
    legacy=dict(version=1,seen=[],pending_url=URL,pending_index=1,pending_images_hash=hashlib.sha256(json.dumps([i['url'] for i in items]).encode()).hexdigest())
    first=Client(cursor=legacy);reader,_=run(first,[0,1,2])
    assert len(reader.downloaded)==2
    changed=Client(cursor=legacy);reader,_=run(changed,[2,0,1])
    assert len(reader.downloaded)==3  # Never infer confirmed identities from an obsolete positional cursor.

def test_metrics_and_backlog_require_confirmed_progress():
    c=Client(maximum=1);_,result=run(c,[0,1])
    assert c.cursor['cadence_v1']==dict(backlog=True,discovery_exhausted=False)
    assert result['run_id']=='fixture'
    assert result['metrics']['server_ingest_seconds']==.002
    assert all(v>=0 for v in result['metrics'].values())

def test_large_history_compacts_without_dropping_active_receipts():
    cursor=dict(version=1,seen=['a'*24]*512,pending_url=URL,pending_confirmed=[hashlib.sha256(str(i).encode()).hexdigest() for i in range(100)])
    compact=agent.compact_cursor(cursor)
    assert len(json.dumps(compact).encode())<15000
    assert len(compact['pending_confirmed'])==100


def test_long_discovery_queue_cannot_displace_current_page_or_receipts():
    confirmations=[hashlib.sha256(str(i).encode()).hexdigest() for i in range(100)]
    current='https://huaban.com/boards/123/'
    cursor=dict(version=1,seen=['a'*24]*512,pending_url=URL,
                pending_confirmed=confirmations,discovery_page=current,
                discovery_seen=['b'*24]*64,discovery_day='2026-11-10',
                discovery_pages=['https://huaban.com/boards/'+str(i)+'/?x='+'q'*950 for i in range(8)])
    compact=agent.compact_cursor(cursor)
    assert len(json.dumps(compact).encode())<15000
    assert compact['pending_confirmed']==confirmations
    assert compact['discovery_page']==current

@pytest.mark.parametrize('bad',[['x'],['a'*64]*101,'abc'])
def test_invalid_confirmed_cursor_rejected(bad):
    with pytest.raises(agent.AgentFailure):agent.cursor_state(dict(version=1,seen=[],pending_confirmed=bad))


def test_temporarily_absent_candidates_keep_confirmed_receipts():
    first=Client(maximum=1);run(first,[0,1,2])
    second=Client(cursor=first.cursor,maximum=1);run(second,[1,2])
    assert len(second.cursor['pending_confirmed'])==2
    third=Client(cursor=second.cursor);reader,_=run(third,[0,1,2])
    assert len(reader.downloaded)==1 and reader.downloaded[0].endswith('/2.png?saveexif')


def test_confirmation_capacity_stops_without_evicting_receipts():
    confirmed=[hashlib.sha256(str(i).encode()).hexdigest() for i in range(100)]
    c=Client(cursor=dict(version=1,seen=[],pending_url=URL,pending_confirmed=confirmed))
    reader,result=run(c,[0])
    assert not reader.downloaded
    assert result['error']=='project_progress_capacity_exceeded'
    assert len(c.cursor['pending_confirmed'])==100


def signed_url(k='a'*32,t='69000000',process='resize,w_1600',extra=''):
    return 'https://img.zcool.cn/community/fixture.png?x-oss-process='+process+'&k='+k+'&t='+t+extra


def test_observed_zcool_signature_rotation_changes_download_url_not_progress_identity():
    a=signed_url();b=signed_url('b'*32,'69000010')
    assert a!=b
    assert agent.image_progress_identity('zcool',URL,a)==agent.image_progress_identity('zcool',URL,b)
    assert agent.image_progress_identity('zcool',URL,a)!=agent.image_progress_identity('zcool',URL,signed_url(process='resize,w_800'))
    assert agent.image_progress_identity('zcool',URL,a)!=agent.image_progress_identity('zcool',URL,signed_url(extra='&unknown=1'))


@pytest.mark.parametrize('transform',[
    lambda u:u+'&k='+'c'*32,
    lambda u:u+'&t=69000020',
    lambda u:u.replace('img.zcool.cn','other.zcool.cn'),
    lambda u:u.replace('/community/','/unknown/'),
    lambda u:u.replace('https://','http://'),
    lambda u:u.replace('k='+'a'*32,'k=malformed'),
])
def test_unverified_signature_shapes_keep_exact_url_identity(transform):
    a=transform(signed_url());b=a.replace('69000000','69000010')
    assert agent.image_progress_identity('zcool',URL,a)!=agent.image_progress_identity('zcool',URL,b)


def test_signature_rotation_and_reordering_preserve_confirmed_progress():
    class SignedReader(Reader):
        def project(self,entry):
            p=super().project(entry)
            for image in p['images']:
                image['url']+='&k='+self.signature+'&t='+self.expiry
            return p
    first=Client(maximum=1);a=SignedReader([0,1,2]);a.signature='a'*32;a.expiry='69000000'
    agent.run_source(first,'zcool',reader_factory=lambda *x,**y:a)
    second=Client(cursor=first.cursor);b=SignedReader([2,0,1]);b.signature='b'*32;b.expiry='69000010'
    agent.run_source(second,'zcool',reader_factory=lambda *x,**y:b)
    assert len(b.downloaded)==2
    assert all('&k='+'b'*32 in u for u in b.downloaded)
    assert not any('/0.png?' in u for u in b.downloaded)
