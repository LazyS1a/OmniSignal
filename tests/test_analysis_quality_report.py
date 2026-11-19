"""Synthetic SQLite only: report must never emit source/model/account text."""
import importlib.util
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest
from omnisignal.workbench.analysis import FAILURE_REASONS

SCRIPT=Path(__file__).parents[1]/'scripts/analysis_quality_report.py'
spec=importlib.util.spec_from_file_location('quality_report',SCRIPT)
module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
START='2026-11-11T08:00:00+08:00';END='2026-11-11T09:00:00+08:00'
SECRET='PRIVATE_ACCOUNT_MODEL_BODY'

@pytest.fixture
def db(tmp_path):
    path=tmp_path/'business.sqlite3'
    with sqlite3.connect(path) as conn:
        conn.executescript('''CREATE TABLE analysis_jobs(id TEXT PRIMARY KEY, asset_id TEXT,status TEXT,reason TEXT,created_at TEXT,charged INTEGER,failure_diagnostic TEXT,actor TEXT,suggestion TEXT);
        CREATE TABLE audit(id INTEGER PRIMARY KEY,action TEXT,details TEXT);''')
    return path

def job(path,key,when=START,status='completed',reason=None,diagnostic=None):
    with sqlite3.connect(path) as conn:
        conn.execute('INSERT INTO analysis_jobs VALUES(?,?,?,?,?,?,?,?,?)',(key,'asset-'+key,status,reason,when,1,json.dumps(diagnostic) if diagnostic is not None else None,SECRET,SECRET))

def event(path,key,**extra):
    with sqlite3.connect(path) as conn:
        conn.execute('INSERT INTO audit(action,details) VALUES(?,?)',('analysis_runtime',json.dumps({'job_id':key,'request_mode':'submission_attempt',**extra})))

def test_equivalent_timezone_and_left_closed_right_open(db):
    job(db,'start','2026-11-11T00:00:00Z')
    job(db,'inside','2026-11-11T00:59:59Z')
    job(db,'end','2026-11-11T01:00:00Z')
    job(db,'before','2026-11-10T23:59:59Z')
    a=module.report(db,START,END);b=module.report(db,'2026-11-11T00:00:00+00:00','2026-11-11T01:00:00Z')
    assert a['cohort']['jobs']==b['cohort']['jobs']==2
    assert a['window']['hours']==1
    assert 'NOT historical' in a['snapshot_semantics']

@pytest.mark.parametrize('start,end',[(START,START),('2026-11-11T08:00:00',END),(END,START)])
def test_window_must_be_ordered_and_timezone_aware(db,start,end):
    with pytest.raises(ValueError):module.report(db,start,end)

def test_sqlite_is_read_only_and_missing_db_not_created(db,tmp_path):
    with module.open_readonly(db) as conn:
        with pytest.raises(sqlite3.OperationalError):conn.execute('DELETE FROM analysis_jobs')
    missing=tmp_path/'missing.db'
    with pytest.raises(sqlite3.OperationalError):module.report(missing,START,END)
    assert not missing.exists()

def test_unknown_diagnostics_statuses_and_raw_text_never_escape(db):
    job(db,'safe',status='failed',reason=FAILURE_REASONS['response_schema_invalid'],diagnostic={'code':'field_missing','path':'result.design'})
    job(db,'unsafe',status='failed',reason=FAILURE_REASONS['response_schema_invalid'],diagnostic={'code':SECRET,'path':SECRET})
    job(db,'legacy',status='interrupted',reason=SECRET)
    job(db,'status',status=SECRET)
    report=module.report(db,START,END)
    assert report['failures']=={'response_schema_invalid':2,'unknown':1}
    assert report['schema_diagnostics']['unknown_diagnostic_count']==1
    assert report['schema_diagnostics']['counts']==[{'code':'field_missing','path':'result.design','count':1}]
    assert report['cohort']['unknown_state_count']==1
    assert SECRET not in json.dumps(report)
    assert 'asset-safe' not in json.dumps(report)

def test_actual_tokens_partial_coverage_runtime_quantiles_and_unknown_cost(db):
    job(db,'a');job(db,'b',status='waiting_remote')
    event(db,'a',execution_seconds=4,provider_seconds=3,provider_usage={'prompt_tokens':10,'total_tokens':15,'private':SECRET},account=SECRET)
    event(db,'b',execution_seconds=-1,provider_seconds=1,request_mode='reconcile')
    report=module.report(db,START,END)
    assert report['provider_usage']['coverage']==.5
    assert report['provider_usage']['fields']['total_tokens']['sum_observed']==15
    assert report['provider_usage']['fields']['completion_tokens']['sum_observed'] is None
    assert report['provider_usage']['cost_amount'] is None
    assert report['runtime']['fields']['execution_seconds']['sample_count']==1
    assert report['runtime']['fields']['provider_seconds']['p50']==1
    assert report['runtime']['fields']['provider_seconds']['p95']==3
    assert report['cohort']['current_right_censored']==1
    assert SECRET not in json.dumps(report)

def test_duplicate_runtime_submission_usage_not_double_counted(db):
    job(db,'a')
    for _ in range(2):event(db,'a',provider_usage={'total_tokens':100})
    usage=module.report(db,START,END)['provider_usage']
    assert usage['ambiguous_duplicate_submission_jobs']==1
    assert usage['fields']['total_tokens']['sum_observed'] is None

def test_no_rows_and_missing_business_evidence_remain_null(db):
    report=module.report(db,START,END)
    assert report['cohort']['jobs']==0
    assert report['cohort']['completed_fraction_current'] is None
    assert report['provider_usage']['coverage'] is None
    assert report['runtime']['fields']['provider_seconds']['p95'] is None
    assert all(v is None for k,v in report['value_metrics'].items() if k!='reason')

def test_legacy_schema_missing_diagnostic_and_audit_is_unknown(tmp_path):
    path=tmp_path/'legacy.sqlite3'
    with sqlite3.connect(path) as conn:
        conn.execute('CREATE TABLE analysis_jobs(id TEXT,asset_id TEXT,status TEXT,reason TEXT,created_at TEXT,charged INTEGER)')
        conn.execute('INSERT INTO analysis_jobs VALUES(?,?,?,?,?,?)',('a','a','failed',FAILURE_REASONS['response_schema_invalid'],START,1))
    report=module.report(path,START,END)
    assert report['schema_diagnostics']['field_available'] is False
    assert report['schema_diagnostics']['unknown_diagnostic_count']==1
    assert report['runtime']['jobs_with_audit']==0

def test_cli_creates_only_new_json_report_and_preserves_database(db,tmp_path):
    job(db,'a');before=db.read_bytes();out=tmp_path/'report.json'
    result=subprocess.run([sys.executable,str(SCRIPT),'--db',str(db),'--start',START,'--end',END,'--output',str(out)],capture_output=True,text=True)
    assert result.returncode==0,result.stderr
    assert json.loads(out.read_text())['cohort']['jobs']==1
    assert db.read_bytes()==before and SECRET not in out.read_text()
    again=subprocess.run([sys.executable,str(SCRIPT),'--db',str(db),'--start',START,'--end',END,'--output',str(out)],capture_output=True,text=True)
    assert again.returncode==2


# V1.2 uses production-shaped additive tables but only synthetic records.
def enrich(path):
    with sqlite3.connect(path) as conn:
        for name, kind in [('revision','INTEGER'),('asset_revision','INTEGER'),('input_binding','TEXT'),('provider','TEXT'),('details_sha256','TEXT')]:
            conn.execute(f'ALTER TABLE analysis_jobs ADD COLUMN {name} {kind}')
        conn.executescript('''CREATE TABLE assets(id TEXT PRIMARY KEY,document TEXT,status TEXT,revision INTEGER,created_at TEXT);
        CREATE TABLE analysis_details(job_id TEXT PRIMARY KEY,document TEXT);
        CREATE TABLE project_cases(id TEXT PRIMARY KEY,revision INTEGER);
        CREATE TABLE project_case_members(case_id TEXT,asset_id TEXT,image_sha TEXT);''')


def bound_job(path, key, *, asset_id='asset-private', when=START, version='private-model-a', tags=None, revision=1):
    from omnisignal.workbench.design_skills import details_digest
    tags = tags if tags is not None else {'industry':['food-beverage'],'medium':['packaging'],'task':[]}
    asset={'id':asset_id,'revision':revision,'status':'pending','sha256':'a'*64}
    details={'job_id':key,'source':{'asset_id':asset_id,'revision':revision,'sha256':'a'*64,'input_binding':'private-input'},
             'schema_version':1,'skill_version':'skill-1','prompt_version':'prompt-1','validator_version':'check-1','model_version':version,'system_normalizations':[]}
    with sqlite3.connect(path) as conn:
        conn.execute('INSERT INTO analysis_jobs(id,asset_id,status,created_at,charged,suggestion,revision,input_binding,provider,details_sha256) VALUES(?,?,?,?,?,?,?,?,?,?)',
                     (key,asset_id,'completed',when,1,json.dumps({'model_version':version,'taxonomy':{'tags':tags}}),revision,'private-input',version,details_digest(details)))
        conn.execute('INSERT OR IGNORE INTO assets VALUES(?,?,?,?,?)',(asset_id,json.dumps(asset),'pending',revision,START))
        conn.execute('INSERT INTO analysis_details VALUES(?,?)',(key,json.dumps(details)))
    return details


def quality(path):
    return module.report(path,START,END)['quality_v12']


def test_v12_retained_input_identity_separates_retry_and_versions(db):
    enrich(db)
    bound_job(db,'old',when='2026-11-10T23:00:00Z')
    bound_job(db,'retry',version='private-model-b')
    bound_job(db,'new',asset_id='new-private')
    result=quality(db)
    assert result['jobs']==2
    assert result['retained_input_attempts']=={'repeat_input_attempt':1,'first_retained_input_attempt':1}
    assert result['first_input_attempt_assets_created_in_window']==1
    assert len(result['version_groups'])==len(result['natural_hour_groups'])==2
    assert all(v is None for v in result['human_quality'].values())
    serialized=json.dumps(result)
    for private in ('private-model-a','private-model-b','private-input','asset-private','new-private'):
        assert private not in serialized
    assert quality(db)['cohort_identity_fingerprint']==result['cohort_identity_fingerprint']


@pytest.mark.parametrize('tags,field,outcome',[
    ({'industry':['food-beverage'],'medium':['packaging'],'task':[]},'task','empty'),
    ({'task_tags':['campaign']},'task','missing'),
    ({'task':'campaign'},'task','type_error'),
    ({'task':[True]},'task','item_type_error'),
    ({'task':['private-invalid-label']},'task','enum_error'),
    ({'medium':['poster','poster']},'medium','duplicate_label'),
])
def test_v12_observed_fields_are_not_guessed_or_leaked(db,tags,field,outcome):
    enrich(db);bound_job(db,'task',tags=tags)
    result=quality(db)
    assert result['taxonomy']['fields'][field]=={outcome:1}
    assert 'private-invalid-label' not in json.dumps(result)
    assert 'task_tags' not in result['taxonomy']['fields']


def test_v12_failed_raw_response_not_inferred_from_retained_suggestion(db):
    enrich(db);bound_job(db,'failed')
    with sqlite3.connect(db) as conn:
        conn.execute('UPDATE analysis_jobs SET status=?,failure_diagnostic=?',('failed',json.dumps({'code':'field_missing','path':'result.taxonomy'})))
    result=quality(db)
    assert result['taxonomy']['completed_payloads_observed']==0
    assert result['taxonomy']['noncompleted_payloads_not_assessed']==1
    assert result['taxonomy']['fields']['industry']=={}
    assert result['binding']['jobs']=={'stale_or_invalid':1}


def test_v12_project_members_reuse_sha_and_current_revision(db):
    enrich(db);bound_job(db,'a')
    with sqlite3.connect(db) as conn:
        conn.execute('INSERT INTO project_cases VALUES(?,?)',('private-case',3))
        conn.execute('INSERT INTO project_case_members VALUES(?,?,?)',('private-case','asset-private','a'*64))
    result=quality(db)
    assert result['binding']['jobs']=={'current':1}
    assert result['binding']['current_project_member_bindings']==1
    assert result['binding']['independent_design_projects'] is None
    with sqlite3.connect(db) as conn:
        conn.execute('UPDATE project_case_members SET image_sha=?',('b'*64,))
    assert quality(db)['binding']['current_project_member_bindings']==0
    with sqlite3.connect(db) as conn:
        conn.execute('UPDATE assets SET revision=2')
    assert quality(db)['binding']['jobs']=={'stale_or_invalid':1}


def test_v12_projection_revision_and_sha_seal_are_checked(db):
    enrich(db);bound_job(db,'a')
    with sqlite3.connect(db) as conn:
        row=json.loads(conn.execute('SELECT document FROM assets').fetchone()[0]);row['revision']=2
        conn.execute('UPDATE assets SET revision=2,document=?',(json.dumps(row),))
        conn.execute('UPDATE analysis_jobs SET asset_revision=2')
    assert quality(db)['binding']['jobs']=={'current':1}
    with sqlite3.connect(db) as conn:
        row=json.loads(conn.execute('SELECT document FROM analysis_details').fetchone()[0]);row['prompt_version']='tampered'
        conn.execute('UPDATE analysis_details SET document=?',(json.dumps(row),))
    assert quality(db)['binding']['jobs']=={'stale_or_invalid':1}


def test_v12_missing_classification_normalization_is_visible(db):
    from omnisignal.workbench.design_skills import details_digest
    enrich(db);details=bound_job(db,'a',tags={'industry':[],'medium':[],'task':[]})
    details['system_normalizations']=['taxonomy_missing',SECRET]
    with sqlite3.connect(db) as conn:
        conn.execute('UPDATE analysis_details SET document=?',(json.dumps(details),))
        conn.execute('UPDATE analysis_jobs SET details_sha256=?',(details_digest(details),))
    result=quality(db)
    assert result['taxonomy']['recorded_system_normalizations']=={'taxonomy_missing':1}
    assert SECRET not in json.dumps(result)


def scorecard():
    return {'question_id':'Q01','job_id':'job-1','asset_id':'asset-1','asset_revision':1,'image_sha256':'a'*64,
            'case_id':None,'case_revision':None,'reviewer':'reviewer-code','reviewed_at':START,
            'scores':{'classification':None,'evidence':None,'usefulness':None},'source_evidence':[],'notes':''}


def test_v12_offline_scorecard_null_remains_unmeasured_and_copies():
    from omnisignal.workbench.analysis_quality import validate_scorecard
    original=scorecard();validated=validate_scorecard(original)
    assert all(v is None for v in validated['scores'].values())
    validated['notes']='changed';assert original['notes']==''
    original['scores']['classification']=2;original['source_evidence']=['image sha256 '+'a'*64+' region top-left; details observation o1']
    assert validate_scorecard(original)['scores']['classification']==2


@pytest.mark.parametrize('change',[
    {'asset_revision':True},{'image_sha256':'not-a-sha'},{'case_id':'case-1'},
    {'reviewed_at':'2026-11-11T08:00:00'}, {'question_id':'Q11'},
    {'scores':{'classification':True,'evidence':None,'usefulness':None}},
    {'scores':{'classification':2,'evidence':None,'usefulness':None}},
    {'source_evidence':['']}, {'api_key':'must-not-be-a-field'},
])
def test_v12_offline_scorecard_rejects_invalid_or_evidenceless_scores(change):
    from omnisignal.workbench.analysis_quality import validate_scorecard
    record=scorecard();record.update(change)
    with pytest.raises(ValueError):validate_scorecard(record)


def test_v12_empty_natural_cohort_cannot_claim_new_prompt_quality(db):
    enrich(db);bound_job(db,'prior',when='2026-11-10T23:00:00Z')
    result=quality(db)
    assert result['jobs']==0 and result['version_groups']==[] and result['natural_hour_groups']==[]
    assert result['first_input_attempt_assets_created_in_window']==0
    assert result['taxonomy']['completed_payloads_observed']==0
    assert all(value is None for value in result['human_quality'].values())


def test_v12_fixed_question_bank_contains_ten_unmeasured_tasks():
    path=SCRIPT.parents[1]/'docs/analysis-quality-v12-10questions.json'
    bank=json.loads(path.read_text(encoding='utf-8-sig'))
    assert bank['status']=='unmeasured'
    assert [q['id'] for q in bank['questions']]==[f'Q{i:02}' for i in range(1,11)]
    assert all(q['scores'] is None and len(q['expected_checks'])>=3 and q['sample_requirement'] for q in bank['questions'])
