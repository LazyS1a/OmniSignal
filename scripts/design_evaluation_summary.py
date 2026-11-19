"""Summarize fixed offline design evaluation; no model, DB or receiver requests."""
import argparse
import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from omnisignal.workbench.analysis_quality import _taxonomy, validate_scorecard

QUESTION_IDS={f'Q{i:02}' for i in range(1,11)}
DIMENSIONS=('classification','evidence','usefulness','project_completeness','retrieval_usability')


def load_json(path,limit=2_000_000):
    path=Path(path)
    if path.stat().st_size>limit:raise ValueError('input_too_large')
    return json.loads(path.read_text(encoding='utf-8-sig'))


def summarize(dataset_path,score_path):
    dataset_path=Path(dataset_path).resolve();root=dataset_path.parent
    dataset=load_json(dataset_path);scores=load_json(score_path)
    if dataset.get('schema_version')!='design-evaluation-fixture-1' or dataset.get('mode') not in {'synthetic_offline','retained_evidence'}:
        raise ValueError('invalid_dataset')
    cases=dataset.get('cases')
    if not isinstance(cases,list) or len(cases)!=10 or {c.get('question_id') for c in cases}!=QUESTION_IDS:
        raise ValueError('invalid_fixed_questions')
    if scores.get('schema_version')!='design-evaluation-scores-1' or scores.get('dataset_sha256')!=hashlib.sha256(dataset_path.read_bytes()).hexdigest():
        raise ValueError('score_dataset_binding_mismatch')
    records=scores.get('records')
    if not isinstance(records,list) or len(records)!=10 or {r.get('question_id') for r in records}!=QUESTION_IDS:
        raise ValueError('invalid_score_questions')
    by_question={row['question_id']:row for row in cases}
    checked_images=0;shape_matches=0;field_counts={k:{} for k in ('industry','medium','task')}
    for case in cases:
        if case.get('synthetic') is not (dataset['mode']=='synthetic_offline'):raise ValueError('dataset_origin_mismatch')
        images=case.get('images')
        if not isinstance(images,list) or not images:raise ValueError('missing_fixture_image')
        for image in images:
            path=(root/image['file']).resolve()
            if not path.is_relative_to(root) or not path.is_file() or path.stat().st_size>10_000_000:
                raise ValueError('invalid_fixture_image_path')
            if hashlib.sha256(path.read_bytes()).hexdigest()!=image['sha256']:
                raise ValueError('fixture_image_binding_mismatch')
            checked_images+=1
        outcomes=_taxonomy({'taxonomy':case['taxonomy']})
        if outcomes==case.get('expected_shape'):shape_matches+=1
        for field,result in outcomes.items():field_counts[field][result]=field_counts[field].get(result,0)+1
    values={name:[] for name in DIMENSIONS};per_question=[];scored_records=0
    required={'question_id','scorecard','project_completeness_score','retrieval_usability_score','project_evidence','retrieval_evidence'}
    for record in records:
        if set(record)!=required:raise ValueError('invalid_score_record')
        case=by_question[record['question_id']];base=record['scorecard']
        base=validate_scorecard(base) if base is not None else None
        if base is not None:
            image=case['images'][0]
            binding={'question_id':case['question_id'],'job_id':case['job_id'],'asset_id':image['asset_id'],
                     'asset_revision':image['revision'],'image_sha256':image['sha256'],
                     'case_id':case['case_id'],'case_revision':case['case_revision']}
            if any(base[k]!=value for k,value in binding.items()):raise ValueError('scorecard_fixture_binding_mismatch')
        found={k:(base['scores'][k] if base else None) for k in ('classification','evidence','usefulness')}
        for dimension in ('project_completeness','retrieval_usability'):
            value=record[dimension+'_score'];evidence=record['project_evidence' if dimension=='project_completeness' else 'retrieval_evidence']
            if value is not None and (type(value) is not int or value not in (0,1,2)):raise ValueError('invalid_supplement_score')
            if not isinstance(evidence,list) or len(evidence)>20 or any(not isinstance(v,str) or not 0<len(v)<=1000 for v in evidence):raise ValueError('invalid_supplement_evidence')
            if value is not None and (base is None or not evidence):raise ValueError('supplement_score_requires_bound_review')
            found[dimension]=value
        for dimension,value in found.items():
            if value is not None:values[dimension].append(value)
        has_score=any(value is not None for value in found.values())
        scored_records+=int(has_score)
        per_question.append({'question_id':record['question_id'],'status':'provided_score_unverified' if has_score else 'unmeasured'})
    return {'schema_version':'design-evaluation-summary-1','mode':dataset['mode'],'questions_defined':10,
        'fixture_images_hash_checked':checked_images,'fixture_expected_outcomes_matched':shape_matches,
        'fixture_field_observations':field_counts,'questions':per_question,
        'provided_scored_records':scored_records if scored_records else None,
        'human_verified_review_count':None,'production_classification_accuracy':None,'live_deepflare_retrieval_verified':None,
        'dimensions':{name:{'provided_scores':len(v),'unmeasured':10-len(v),
            'mean_0_to_2':sum(v)/len(v) if v else None,'counts':{str(n):v.count(n) for n in range(3)}} for name,v in values.items()},
        'provider_calls':0,'business_writes':0,
        'limitations':['Synthetic fixtures exercise bindings/reporting only; retained evidence remains subject to original provenance and live binding checks.',
            'Provided scorecards are structurally checked, not authenticated human reviews; unknown stays null.',
            'Local image SHA/case revision checks do not prove current production membership, permissions or complete projects.',
            'Retrieval usability requires actual DeepFlare query, reference and image verification; no network was used.',
            'task is the actual schema field; task_tags in Q07 is an intentional negative fixture.']}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dataset',type=Path,required=True);parser.add_argument('--scores',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True);args=parser.parse_args()
    output=args.output.resolve()
    if output.suffix.lower()!='.json' or output in (args.dataset.resolve(),args.scores.resolve()):raise ValueError('invalid_output_path')
    result=summarize(args.dataset,args.scores)
    with output.open('x',encoding='utf-8') as stream:json.dump(result,stream,ensure_ascii=False,indent=2,allow_nan=False)
    print(json.dumps({'questions':10,'provided_scored_records':result['provided_scored_records']}))


if __name__=='__main__':
    try:main()
    except Exception as error:
        print(json.dumps({'status':'failed','error_type':type(error).__name__}))
        raise SystemExit(2)
