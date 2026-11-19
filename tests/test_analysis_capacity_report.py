"""Synthetic SQLite observability: no provider, business writes or retries."""
import importlib.util
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest
from omnisignal.workbench.analysis_capacity import summarize

SCRIPT=Path(__file__).parents[1]/'scripts/analysis_capacity_report.py'
spec=importlib.util.spec_from_file_location('capacity_cli',SCRIPT)
cli=importlib.util.module_from_spec(spec);spec.loader.exec_module(cli)
START='2026-11-12T00:00:00Z';END='2026-11-12T02:00:00Z'
SECRET='PRIVATE_PROVIDER_TOKEN_AND_TEXT'


@pytest.fixture
def db(tmp_path):
    path=tmp_path/'test.sqlite3'
    with sqlite3.connect(path) as c:
        c.executescript('''CREATE TABLE analysis_jobs(id TEXT PRIMARY KEY,asset_id TEXT,status TEXT,created_at TEXT,finished_at TEXT,charged INTEGER,reason TEXT);
        CREATE TABLE analysis_usage(day TEXT PRIMARY KEY,used INTEGER);
        CREATE TABLE assets(id TEXT PRIMARY KEY,document TEXT);
        INSERT INTO analysis_usage VALUES('2026-11-12',7);''')
    return path


def job(db,key,status,created=START,finished=None,charged=1):
    with sqlite3.connect(db) as c:
        c.execute('INSERT INTO analysis_jobs VALUES(?,?,?,?,?,?,?)',(key,SECRET,status,created,finished,charged,SECRET))


def observe(db,**kwargs):
    with cli.open_readonly(db) as c:
        c.execute('BEGIN')
        return summarize(c,START,END,scope_id='synthetic-prod',observed_at=END,**kwargs)


def test_finished_flow_includes_old_created_completed_jobs(db):
    job(db,'old','completed',created='2026-11-11T23:00:00Z',finished='2026-11-12T01:30:00Z')
    job(db,'new','queued',charged=0)
    job(db,'end','completed',created=END,finished=END)
    result=observe(db,workers=2)
    assert result['flow']['arrivals_created_in_window']==1
    assert result['flow']['completed_finished_in_window']==1
    assert result['flow']['calendar_completion_rate_per_hour']==.5
    assert result['image_scenarios'][-1]['hours_at_observed_calendar_completion_rate']==2000
    assert result['workers_observed_by_caller']==2
    assert result['quota_observation']['ledger_used']==7
    assert result['quota_observation']['uncharged_active_reservations']==1
    assert result['cost_amount'] is None and result['automatic_actions']==[]


def test_remote_wait_not_claimed_as_queued_or_retryable(db):
    job(db,'remote','waiting_remote',created='2026-11-10T00:00:00Z')
    job(db,'interrupted','interrupted')
    result=observe(db)
    assert result['queue']['queued']['count']==0
    assert result['queue']['waiting_remote']['oldest_created_age_seconds']==50*3600
    assert result['advisory_alerts']==['remote_result_pending_do_not_resubmit']
    assert result['retained_job_states']['interrupted']==1
    assert result['flow']['calendar_completion_rate_per_hour']==0
    assert all(v['hours_at_observed_calendar_completion_rate'] is None for v in result['image_scenarios'])


def test_current_queue_age_warns_without_running_actions(db):
    job(db,'q','queued');job(db,'badtime','running',created='not-a-date')
    result=observe(db)
    assert result['queue']['queued']['oldest_created_age_seconds']==7200
    assert result['queue']['running']['oldest_created_age_seconds'] is None
    assert result['queue']['running']['unknown_age_count']==1
    assert set(result['advisory_alerts'])=={'queued_age_over_one_hour','queued_without_observed_completion_in_window'}
    assert result['trend']['sustained_growth_verified'] is None


def test_legacy_missing_finish_is_unknown_not_zero(tmp_path):
    path=tmp_path/'legacy.db'
    with sqlite3.connect(path) as c:
        c.execute('CREATE TABLE analysis_jobs(id TEXT,status TEXT,created_at TEXT)')
        c.execute('INSERT INTO analysis_jobs VALUES(?,?,?)',('a','completed',START))
    result=observe(path)
    assert result['flow']['completed_finished_in_window'] is None
    assert result['flow']['retained_completed_missing_finish']==1
    assert result['quota_observation']['uncharged_active_reservations'] is None
    assert result['asset_inventory']['total'] is None


def test_inventory_not_analyzed_is_not_permissions_or_new_queue(db):
    with sqlite3.connect(db) as c:
        for key,document in [('a',{'analysis_status':'not_analyzed','description':SECRET}),('b',{'analysis_status':SECRET}),('c',None)]:
            c.execute('INSERT INTO assets VALUES(?,?)',(key,json.dumps(document)))
    result=observe(db)
    assert result['asset_inventory']['total']==3
    assert result['asset_inventory']['analysis_states']=={'not_analyzed':1,'unknown':1}
    assert result['asset_inventory']['document_unreadable']==1
    assert result['asset_inventory']['eligible_for_analysis'] is None
    assert result['queue']['queued']['count']==0
    assert SECRET not in json.dumps(result)


def test_two_snapshots_report_growth_but_not_sustained_growth(db):
    previous=observe(db)
    previous['observed_at']='2026-11-12T01:00:00Z'
    job(db,'new','queued')
    result=observe(db,previous=previous)
    assert result['trend']['status']=='two_snapshot_observation'
    assert result['trend']['queued_delta']==1 and result['trend']['active_delta']==1
    assert result['trend']['sustained_growth_verified'] is None
    assert 'queued_increased_between_observations' in result['advisory_alerts']


@pytest.mark.parametrize('bad',[None, [], {'scope_fingerprint':'wrong'}, {'observed_at':END}, {'queue':{'queued':4}}])
def test_incompatible_previous_is_explicit(db,bad):
    if bad is None:bad={}
    result=observe(db,previous=bad)
    assert result['trend']['status']=='incompatible_baseline'


def test_request_ledger_day_is_utc_not_shanghai_collection_day(db):
    with cli.open_readonly(db) as c:
        result=summarize(c,'2026-11-12T23:30:00+08:00','2026-11-13T00:30:00+08:00',scope_id='test',observed_at='2026-11-13T00:30:00+08:00')
    assert result['quota_observation']['day']=='2026-11-12'
    assert result['quota_observation']['timezone']=='UTC'


@pytest.mark.parametrize('workers',[0,4,True])
def test_does_not_accept_four_worker_scenario(db,workers):
    with pytest.raises(ValueError):observe(db,workers=workers)


def test_cli_is_readonly_masks_secrets_and_does_not_overwrite(db,tmp_path):
    job(db,'private','queued');before=db.read_bytes();output=tmp_path/'report.json'
    command=[sys.executable,str(SCRIPT),'--db',str(db),'--start',START,'--end',END,'--scope-id','synthetic-prod','--observed-at',END,'--workers','2','--output',str(output)]
    result=subprocess.run(command,capture_output=True,text=True)
    assert result.returncode==0,result.stdout+result.stderr
    report=json.loads(output.read_text())
    assert report['fixed_evaluation']['human_scored_questions'] is None
    assert report['analysis_quality']['quality_v12']['human_quality']['classification_accuracy'] is None
    assert SECRET not in output.read_text() and db.read_bytes()==before
    assert subprocess.run(command,capture_output=True).returncode==2
    with cli.open_readonly(db) as c:
        with pytest.raises(sqlite3.OperationalError):c.execute('DELETE FROM analysis_jobs')


def test_historical_flow_window_does_not_backdate_current_queue_age(db):
    job(db,'q','queued',created='2026-11-12T03:00:00Z')
    with cli.open_readonly(db) as c:
        result=summarize(c,START,END,scope_id='test',observed_at='2026-11-12T04:00:00Z')
    assert result['queue']['queued']['oldest_created_age_seconds']==3600
    assert result['flow']['arrivals_created_in_window']==0
    assert result['observed_at']=='2026-11-12T04:00:00+00:00'
