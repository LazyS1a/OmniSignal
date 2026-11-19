"""Opt-in routing and full-quota recovery use real scheduler ownership."""
import pytest
import hashlib

from omnisignal.workbench.collection import cloud_plan_v22_enabled
from omnisignal.workbench import cloud_plan_runner
from test_workbench_collection import setup, enable


@pytest.mark.parametrize('value,expected', [('',False),('bpando',True),
    ('bpando,potw',True),('bpando,behance',False),('*',False)])
def test_explicit_cloud_only_rollout(monkeypatch,value,expected):
    monkeypatch.setenv('OMNISIGNAL_WORKBENCH_CLOUD_PLAN_V22_SOURCES',value)
    assert cloud_plan_v22_enabled('bpando') is expected
    assert not cloud_plan_v22_enabled('behance')


def test_active_real_plan_reaches_recovery_even_at_full_quota(setup,monkeypatch):
    store,plan,network,worker,_=setup
    monkeypatch.setenv('OMNISIGNAL_WORKBENCH_CLOUD_PLAN_V22_SOURCES','bpando')
    monkeypatch.setenv('OMNISIGNAL_WORKBENCH_COLLECTION_DAILY_IMAGES','500')
    import omnisignal.workbench.collection as collection
    monkeypatch.setattr(collection,'progress',lambda s:{'remaining':0})
    monkeypatch.setattr(collection,'source_budget',lambda *a:{'allowed_remaining':0})
    calls=[]
    def runner(actual_store,actual_plan,run_id,*args,**kwargs):
        with actual_store.db() as db:
            row=db.execute('SELECT status FROM runs WHERE id=?',(run_id,)).fetchone()
            assert row['status']=='running'
        assert actual_plan['id']==plan['id']
        calls.append(run_id)
        return {'status':'stopped','reason':'quota, receipts reconciled','imported':0,
                'executor':'plan-v22'}
    monkeypatch.setattr(cloud_plan_runner,'run_cloud_plan',runner)
    assert worker.run(plan['id'],force=True) is None  # still paused
    enable(store,plan)
    result=worker.run(plan['id'],force=True)
    assert result['executor']=='plan-v22' and len(calls)==1
    with store.db() as db:
        assert db.execute('SELECT status FROM runs WHERE id=?',(calls[0],)).fetchone()['status']=='stopped'
    assert not network.calls


def test_automatic_sweep_recovers_pending_journal_after_fair_filter(setup,monkeypatch):
    store,plan,network,worker,_=setup
    monkeypatch.setenv('OMNISIGNAL_WORKBENCH_CLOUD_PLAN_V22_SOURCES','bpando')
    import omnisignal.workbench.collection as collection
    # Model the quota-filtered fair view; actual pending journal is persisted.
    monkeypatch.setattr(collection,'fair_due_plans',lambda *a:[])
    enable(store,plan)
    assert worker.sweep()==[]
    key='collector.plan-candidate.v1:'+hashlib.sha256(plan['id'].encode()).hexdigest()+':fixture'
    with store.db() as db:
        db.execute('INSERT INTO meta(key,value) VALUES(?,?)',(key,'{"state":"pending"}'))
    calls=[]
    def recover(actual_store,actual_plan,run_id,*args,**kwargs):
        calls.append(run_id)
        return {'status':'stopped','reason':'reconciled','imported':0,'executor':'plan-v22'}
    monkeypatch.setattr(cloud_plan_runner,'run_cloud_plan',recover)
    assert len(worker.sweep())==1 and len(calls)==1
    assert not network.calls
