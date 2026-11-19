"""No production/config writes: only synthetic preflight inputs."""
import importlib.util
import json
from pathlib import Path
import sqlite3
import pytest

SCRIPT=Path(__file__).parents[1]/'scripts/analysis_rollout_preflight.py'
spec=importlib.util.spec_from_file_location('rollout_preflight',SCRIPT)
module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)


@pytest.fixture
def setup(tmp_path):
    db=tmp_path/'snapshot.db'
    with sqlite3.connect(db) as c:
        c.executescript('CREATE TABLE analysis_jobs(status TEXT,charged INTEGER);CREATE TABLE analysis_usage(day TEXT,used INTEGER);')
        c.execute("INSERT INTO analysis_jobs VALUES('waiting_remote',1)")
    policy=tmp_path/'policy.json'
    policy.write_text(json.dumps({'start_date':'2026-10-27','end_date':'2026-12-31','timezone':'Asia/Shanghai','weekdays':[0,1,2,3,4,5,6],'hour':16,'minute':0,'target':500,'review_target_min':10,'review_target_max':20}))
    intents=tmp_path/'intents';intents.mkdir()
    return dict(database=db,policy_path=policy,intent_root=intents,now='2026-11-13T04:00:00Z',target=600,collection_target=500,request_limit='unlimited',workers=2,wave1_verified=True)


def test_next_stage_diff_is_readonly_and_preserves_remote(setup):
    before={p:p.read_bytes() for p in (setup['database'],setup['policy_path'])}
    result=module.report(**setup)
    assert result['status']=='ready_for_operator_apply'
    assert result['proposed_changes'][0]=={'field':'daily_pilot_policy.target','before':500,'after':600}
    assert result['proposed_changes'][1]['before']=='unlimited' and result['proposed_changes'][1]['after']==600
    assert result['request_ledger']['remaining_after_change']==600
    assert result['unresolved_remote_jobs_preserved']==1
    assert result['wave1_gate']['verified_by_this_script'] is False
    assert result['writes_performed']==result['provider_calls']==0
    assert all(p.read_bytes()==data for p,data in before.items())


@pytest.mark.parametrize('change,reason',[
    ({'wave1_verified':False},'wave1_evidence_required'),
    ({'now':'2026-11-13T08:00:00Z'},'today_schedule_boundary_reached'),
    ({'target':1000},'requires_exact_next_analysis_stage'),
    ({'workers':4},'observed_workers_not_two'),
    ({'collection_target':800},'collection_analysis_stage_mismatch'),
])
def test_rollout_gates_are_not_silently_bypassed(setup,change,reason):
    setup.update(change)
    result=module.report(**setup)
    assert result['status']=='blocked' and reason in result['blockers']


def test_frozen_today_intent_is_not_rewritten_even_if_empty(setup):
    intent=setup['intent_root']/'intent-2026-11-13.json'
    intent.write_text('{"phase":"empty","items":[]}')
    assert 'today_intent_frozen_do_not_modify' in module.report(**setup)['blockers']
    assert json.loads(intent.read_text())['items']==[]


def test_active_queue_and_ledger_guard(setup):
    with sqlite3.connect(setup['database']) as c:
        c.execute("INSERT INTO analysis_jobs VALUES('queued',0)")
        c.execute("INSERT INTO analysis_usage VALUES('2026-11-13',600)")
    result=module.report(**setup)
    assert result['request_ledger']['used']==600 and result['request_ledger']['uncharged_active_reserved']==1
    assert 'active_local_jobs_require_drain_before_restart' in result['blockers']
    assert 'existing_used_and_reserved_exceeds_new_cap' in result['blockers']


def test_previous_day_intent_does_not_block_current_day(setup):
    (setup['intent_root']/'intent-2026-11-12.json').write_text('{}')
    assert module.report(**setup)['status']=='ready_for_operator_apply'


def test_cli_cannot_create_a_fake_frozen_intent(setup):
    import subprocess
    import sys
    output=setup['intent_root']/'intent-2026-11-13.json'
    command=[sys.executable,str(SCRIPT),'--database',str(setup['database']),'--policy',str(setup['policy_path']),
             '--intent-root',str(setup['intent_root']),'--now',setup['now'],'--target','600','--collection-target','500',
             '--request-limit','unlimited','--workers','2','--output',str(output)]
    result=subprocess.run(command,capture_output=True,text=True)
    assert result.returncode==2 and not output.exists()
