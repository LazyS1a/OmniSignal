"""Timed source opportunities share the real atomic ingestion ledger."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import pytest
from omnisignal.workbench import local_agent as agent
from omnisignal.workbench.acquisition import RESERVATION_ENV, SOURCE_QUOTA_ENV, progress, source_budget
from omnisignal.workbench.store import Conflict, Store
from test_workbench_local_agent_leases import enabled, image, payload, token

@pytest.fixture
def env(tmp_path,monkeypatch):
    monkeypatch.setenv('OMNISIGNAL_WORKBENCH_COLLECTION_DAILY_IMAGES','4')
    monkeypatch.delenv(SOURCE_QUOTA_ENV,raising=False)
    monkeypatch.setenv(RESERVATION_ENV,json.dumps({'shares':{'behance':1,'zcool':1,'bpando':1},'release_hour':12}))
    clock=[datetime(2026,11,10,3,59,tzinfo=timezone.utc).timestamp()]
    return Store(tmp_path,clock=lambda:clock[0]),clock

def test_concurrent_local_imports_leave_other_sources_room_then_release(env):
    store,clock=env;claim=enabled(store,'behance')
    def add(n):
        try:return agent.import_asset(store,'behance',payload(claim,'behance',n),image(n),'operator')['created']
        except Conflict as e:
            assert str(e)=='collection_quota_exhausted';return False
    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(add,range(1,9)))==2
    assert progress(store)['new_unique_images']==2
    agent.report(store,'behance',{**token(claim),'status':'ok'},'operator')
    state=agent.read(store,'behance')
    assert state['waiting_reason']=='source_share_reserved' and state['quota']['global_remaining']==2
    assert not agent.claim(store,'behance',{},'operator')['should_run']
    # HTTP/cloud source and local executor use the very same ledger check.
    store.import_asset({'title':'synthetic','source_url':'https://example.invalid/new','source_id':'bpando'},image(20),actor='collector')
    assert source_budget(store,'behance')['allowed_remaining']==0
    # At the exact Beijing cutoff all unused reservations release, no worker reset.
    clock[0]=datetime(2026,11,10,4,tzinfo=timezone.utc).timestamp()
    assert source_budget(store,'behance')['allowed_remaining']==1
    resumed=Store(store.root,clock=store.clock)
    assert source_budget(resumed,'behance')['allowed_remaining']==1
    claim=enabled(resumed,'behance')  # explicit run-now only in this fixture
    if not claim['should_run']:
        state=agent.read(resumed,'behance');agent.control(resumed,'behance',{'action':'run_now','expected_revision':state['revision']},'operator')
        claim=agent.claim(resumed,'behance',{},'operator')
    assert agent.import_asset(resumed,'behance',payload(claim,'behance',30),image(30),'operator')['created']
    assert progress(resumed)['new_unique_images']==4
    with pytest.raises(Conflict,match='collection_quota_exhausted'):
        agent.import_asset(resumed,'behance',payload(claim,'behance',31),image(31),'operator')
    clock[0]=datetime(2026,11,10,16,tzinfo=timezone.utc).timestamp()
    assert progress(resumed)['remaining']==4 and source_budget(resumed,'behance')['allowed_remaining']==2

def test_hard_caps_still_apply_and_global_exhaustion_is_not_reservation(env,monkeypatch):
    store,clock=env
    monkeypatch.setenv(SOURCE_QUOTA_ENV,json.dumps({'behance':1,'zcool':1,'bpando':2}))
    claim=enabled(store,'behance')
    agent.import_asset(store,'behance',payload(claim,'behance',1),image(1),'operator')
    agent.report(store,'behance',{**token(claim),'status':'ok'},'operator')
    assert agent.read(store,'behance')['waiting_reason']=='quota_exhausted'
    clock[0]+=3600
    assert source_budget(store,'behance')['allowed_remaining']==0

@pytest.mark.parametrize('policy',[
    '{}','{"shares":{"behance":3,"zcool":3},"release_hour":12}',
    '{"shares":{"behance":true},"release_hour":12}',
    '{"shares":{"behance":1,"behance":1},"release_hour":12}',
    '{"shares":{"behance":1},"release_hour":24}',
    '{"shares":{"behance":1},"release_hour":12,"extra":1}',
])
def test_bad_policy_fails_closed(env,monkeypatch,policy):
    store,_=env;monkeypatch.setenv(RESERVATION_ENV,policy)
    with pytest.raises(ValueError,match='invalid_collection_reservations'):source_budget(store,'behance')

def test_disabled_reservations_preserve_legacy_policy(env,monkeypatch):
    store,_=env;monkeypatch.delenv(RESERVATION_ENV)
    assert source_budget(store,'behance')['allowed_remaining']==4
