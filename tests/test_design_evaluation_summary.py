import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import pytest

ROOT=Path(__file__).parents[1]
SCRIPT=ROOT/'scripts/design_evaluation_summary.py'
spec=importlib.util.spec_from_file_location('evaluation_summary',SCRIPT)
module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)


@pytest.fixture
def files(tmp_path):
    root=tmp_path/'dataset';shutil.copytree(ROOT/'tests/fixtures/design_evaluation_1k',root)
    scores=tmp_path/'scores.json';shutil.copyfile(ROOT/'docs/design-evaluation-1k-score-template.json',scores)
    return root/'cases.json',scores


def write_score(files,edit):
    dataset,scorefile=files;scores=json.loads(scorefile.read_text(encoding='utf-8'));case=json.loads(dataset.read_text(encoding='utf-8'))['cases'][0]
    record=scores['records'][0];image=case['images'][0]
    record['scorecard']={'question_id':case['question_id'],'job_id':case['job_id'],'asset_id':image['asset_id'],'asset_revision':1,
         'image_sha256':image['sha256'],'case_id':case['case_id'],'case_revision':1,'reviewer':'synthetic-reviewer',
         'reviewed_at':'2026-11-13T12:00:00+08:00','scores':{'classification':None,'evidence':None,'usefulness':None},'source_evidence':[],'notes':''}
    edit(record);scorefile.write_text(json.dumps(scores),encoding='utf-8');return scores


def test_ten_fixtures_match_expected_shapes_without_claiming_human_or_live_acceptance(files):
    data=module.summarize(*files)
    assert data['questions_defined']==data['fixture_expected_outcomes_matched']==10
    assert data['fixture_images_hash_checked']==12
    assert data['fixture_field_observations']['task']['missing']==1
    assert data['provided_scored_records'] is None
    assert data['human_verified_review_count'] is None and data['live_deepflare_retrieval_verified'] is None
    assert all(v['mean_0_to_2'] is None for v in data['dimensions'].values())
    assert data['provider_calls']==0


def test_bound_scored_record_is_observed_not_verified_human(files):
    def edit(r):
        r['scorecard']['scores']['classification']=1
        r['scorecard']['source_evidence']=['synthetic image region top-left']
        r['project_completeness_score']=0;r['project_evidence']=['synthetic missing third view']
    write_score(files,edit)
    data=module.summarize(*files)
    assert data['provided_scored_records']==1 and data['human_verified_review_count'] is None
    assert data['dimensions']['classification']['mean_0_to_2']==1
    assert data['dimensions']['project_completeness']['mean_0_to_2']==0
    assert data['dimensions']['retrieval_usability']['mean_0_to_2'] is None


@pytest.mark.parametrize('field,value',[('asset_revision',2),('case_revision',2),('case_id','other-case'),('job_id','other-job'),('image_sha256','a'*64)])
def test_scores_cannot_transfer_to_changed_or_cross_project_binding(files,field,value):
    write_score(files,lambda r:r['scorecard'].update({field:value}))
    with pytest.raises(ValueError,match='binding_mismatch'):module.summarize(*files)


def test_changed_image_is_not_silently_accepted(files):
    dataset,_=files;image=dataset.parent/'Q01.png';image.write_bytes(b'changed')
    with pytest.raises(ValueError,match='image_binding'):module.summarize(*files)


def test_supplement_score_requires_evidence(files):
    write_score(files,lambda r:r.update(retrieval_usability_score=2))
    with pytest.raises(ValueError,match='bound_review'):module.summarize(*files)


def test_cli_writes_only_new_summary_and_does_not_leak_score_text(files,tmp_path):
    write_score(files,lambda r:r['scorecard'].update(notes='PRIVATE_REVIEW_TEXT'))
    before=[p.read_bytes() for p in files];output=tmp_path/'summary.json'
    args=[sys.executable,str(SCRIPT),'--dataset',str(files[0]),'--scores',str(files[1]),'--output',str(output)]
    assert subprocess.run(args,capture_output=True).returncode==0
    assert 'PRIVATE_REVIEW_TEXT' not in output.read_text(encoding='utf-8')
    assert [p.read_bytes() for p in files]==before
    assert subprocess.run(args,capture_output=True).returncode==2
