"""Child-only admission waiting never holds a slot or replays decode bodies."""
from contextlib import contextmanager
import pytest
from omnisignal.knowledge import resource_control as rc
from omnisignal.workbench import allocator_reclaim as reclaim

@pytest.fixture
def clock(monkeypatch):
    now=[100.0]
    monkeypatch.setattr(rc.time,'time',lambda:now[0]+1000)
    monkeypatch.setattr(rc.time,'monotonic',lambda:now[0])
    monkeypatch.setattr(rc.time,'sleep',lambda delay:now.__setitem__(0,now[0]+delay))
    monkeypatch.setattr(rc.shutil,'disk_usage',lambda _:type('Disk',(),{'free':2048*rc.MIB})())
    return now

def memory(available):
    return 768*rc.MIB,768*rc.MIB-available,available,'fixture'

def scope(root,metrics,**kwargs):
    return rc.resource_scope(root,on_memory_pressure=kwargs.pop('callback',lambda:None),
        admission_deadline=kwargs.pop('wall',1140),admission_attempt_deadline=kwargs.pop('attempt',140),
        admission_wait_metrics=metrics,**kwargs)

def test_budget_wait_releases_slot_for_small_image_then_recovers(tmp_path,monkeypatch,clock):
    available=[300*rc.MIB];metrics={};small=[]
    monkeypatch.setattr(rc,'_memory',lambda:memory(available[0]))
    def sleep(delay):
        # Different stage must retain default immediate admission and share lock.
        with rc.image_slot(tmp_path,'storage',required_bytes=64*rc.MIB):small.append(True)
        clock[0]+=delay;available[0]=700*rc.MIB
    monkeypatch.setattr(rc.time,'sleep',sleep)
    with scope(tmp_path,metrics):
        with rc.image_slot(tmp_path,'release',required_bytes=500*rc.MIB):pass
    assert small==[True]
    assert metrics=={'wait_count':1,'wait_seconds':1.0,'last_reason':'task_memory_budget','deadline_exhausted':False}

def test_slot_busy_is_retried_before_yield_only(tmp_path,monkeypatch,clock):
    actual=rc._image_slot_once;calls=[];metrics={}
    monkeypatch.setattr(rc,'_memory',lambda:memory(700*rc.MIB))
    @contextmanager
    def busy(*args,**kwargs):
        calls.append(True)
        if len(calls)==1:raise rc.ResourceBlocked('decode_slot_busy')
        with actual(*args,**kwargs):yield
    monkeypatch.setattr(rc,'_image_slot_once',busy)
    with scope(tmp_path,metrics):
        with rc.image_slot(tmp_path,'release'):pass
    assert len(calls)==2 and metrics['wait_count']==1
    assert metrics['wait_seconds']==pytest.approx(.1)

@pytest.mark.parametrize('reason',['task_memory_budget','decode_slot_busy'])
def test_body_exception_never_replays_or_sleeps(tmp_path,monkeypatch,clock,reason):
    monkeypatch.setattr(rc,'_memory',lambda:memory(700*rc.MIB));metrics={};bodies=[]
    with scope(tmp_path,metrics),pytest.raises(rc.ResourceBlocked,match=reason):
        with rc.image_slot(tmp_path,'release'):
            bodies.append(True);raise rc.ResourceBlocked(reason)
    assert bodies==[True] and metrics['wait_count']==0
    with rc.image_slot(tmp_path,'storage'):pass

@pytest.mark.parametrize('wall,attempt',[(1102,140),(1140,102)])
def test_either_original_or_attempt_deadline_bounds_wait(tmp_path,monkeypatch,clock,wall,attempt):
    monkeypatch.setattr(rc,'_memory',lambda:memory(300*rc.MIB));metrics={}
    with scope(tmp_path,metrics,wall=wall,attempt=attempt),pytest.raises(rc.ResourceBlocked,match='publication_admission_deadline') as e:
        with rc.image_slot(tmp_path,'release',required_bytes=500*rc.MIB):pytest.fail('not admitted')
    assert clock[0]==102 and metrics['deadline_exhausted'] and metrics['wait_count']==2
    assert e.value.observation['required_bytes']==500*rc.MIB

def test_native_trim_cooldown_is_honored_until_second_attempt(tmp_path,monkeypatch,clock):
    available=[300*rc.MIB];trims=[];metrics={}
    monkeypatch.setattr(rc,'_memory',lambda:memory(available[0]))
    monkeypatch.setattr(reclaim,'_clock',lambda:clock[0])
    monkeypatch.setattr(reclaim,'_last_attempt',94.0)
    monkeypatch.setattr(reclaim,'_observation',lambda:{})
    def trim():trims.append(clock[0]);available[0]=700*rc.MIB;return 'released',1
    monkeypatch.setattr(reclaim,'_trim',trim)
    with scope(tmp_path,metrics,callback=reclaim.release_idle_pages):
        with rc.image_slot(tmp_path,'release',required_bytes=500*rc.MIB):pass
    assert trims==[124] and metrics['wait_seconds']==24
    assert reclaim.COOLDOWN_SECONDS==30

@pytest.mark.parametrize('guard,reason',[
    ('unknown','memory_observation_unknown'),('disk','disk_headroom_low'),
    ('corrupt','protection_state_unreadable'),('latch','resource_recovery_cooldown')])
def test_other_guards_fail_without_wait_or_reclaim(tmp_path,monkeypatch,clock,guard,reason):
    monkeypatch.setattr(rc,'_memory',lambda:memory(700*rc.MIB));metrics={}
    if guard=='unknown':monkeypatch.setattr(rc,'_memory',lambda:(None,None,None,'unknown'))
    if guard=='disk':monkeypatch.setattr(rc.shutil,'disk_usage',lambda _:type('Disk',(),{'free':1})())
    if guard in ('corrupt','latch'):
        path=rc._state_path(tmp_path);path.parent.mkdir(parents=True)
        if guard=='corrupt':path.write_text('broken')
        else:rc._write_state(tmp_path,{'reason':'memory_headroom_low','blocked_at':1,'healthy_since':None})
    with scope(tmp_path,metrics,callback=lambda:pytest.fail('unexpected reclaim')),pytest.raises(rc.ResourceBlocked,match=reason):
        with rc.image_slot(tmp_path,'release',required_bytes=500*rc.MIB):pass
    assert metrics['wait_count']==0 and clock[0]==100

def test_scope_is_opt_in_and_restored_across_nested_and_other_root(tmp_path,monkeypatch,clock):
    monkeypatch.setattr(rc,'_memory',lambda:memory(300*rc.MIB));metrics={}
    def blocked(root,stage='release'):
        with pytest.raises(rc.ResourceBlocked,match='task_memory_budget'):
            with rc.image_slot(root,stage,required_bytes=500*rc.MIB):pass
    blocked(tmp_path)
    with scope(tmp_path,metrics):
        blocked(tmp_path,'analysis');blocked(tmp_path/'other')
        with rc.resource_scope(tmp_path):blocked(tmp_path)
    blocked(tmp_path)
    assert clock[0]==100 and metrics['wait_count']==0

def test_slow_admission_cannot_begin_decode_after_deadline(tmp_path,monkeypatch,clock):
    available=[300*rc.MIB];metrics={}
    monkeypatch.setattr(rc,'_memory',lambda:memory(available[0]))
    def callback():clock[0]=150;available[0]=700*rc.MIB
    with scope(tmp_path,metrics,callback=callback),pytest.raises(rc.ResourceBlocked,match='publication_admission_deadline'):
        with rc.image_slot(tmp_path,'release',required_bytes=500*rc.MIB):pytest.fail('expired')
    with rc.image_slot(tmp_path,'storage'):pass

@pytest.mark.parametrize('wall,attempt',[(None,140),(1140,None),(float('nan'),140),(1140,float('inf'))])
def test_invalid_deadlines_fail_closed(tmp_path,wall,attempt):
    with pytest.raises(rc.ResourceBlocked,match='invalid_admission_deadline'):
        with scope(tmp_path,{},wall=wall,attempt=attempt):pass

@pytest.mark.parametrize('evidence',[None,{}, {'reservation_bytes':500*rc.MIB,'memory_available_bytes':float('nan')}])
def test_unproven_budget_reason_from_callback_never_waits(tmp_path,monkeypatch,clock,evidence):
    monkeypatch.setattr(rc,'_memory',lambda:memory(300*rc.MIB));metrics={}
    def callback():raise rc.ResourceBlocked('task_memory_budget',observation=evidence)
    with scope(tmp_path,metrics,callback=callback),pytest.raises(rc.ResourceBlocked,match='task_memory_budget'):
        with rc.image_slot(tmp_path,'release',required_bytes=500*rc.MIB):pass
    assert clock[0]==100 and metrics['wait_count']==0
