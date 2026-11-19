"""Read-only preflight for the next authorized analysis rollout; never applies it."""
import argparse
from contextlib import closing
from datetime import timedelta, timezone
import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
sys.path.insert(0,str(Path(__file__).resolve().parent))
from omnisignal.workbench.analysis_capacity import instant
from omnisignal.workbench.daily_pilot import _policy
from analysis_quality_report import open_readonly

STAGES=(500,600,800,1000)


def report(*, database, policy_path, intent_root, now, target, collection_target,
           request_limit, workers, wave1_verified=False):
    observed=instant(now)
    if observed is None or type(target) is not int or target not in STAGES or type(collection_target) is not int or collection_target not in STAGES:
        raise ValueError('invalid_rollout_inputs')
    raw=Path(policy_path).read_bytes()
    policy=_policy(json.loads(raw.decode('utf-8-sig')))
    local=observed.astimezone(timezone(timedelta(hours=8)))
    intent=Path(intent_root)/('intent-'+local.date().isoformat()+'.json')
    blockers=[]
    current=policy['target']
    if current not in STAGES or STAGES.index(target)!=STAGES.index(current)+1:
        blockers.append('requires_exact_next_analysis_stage')
    if collection_target not in (current,target):
        blockers.append('collection_analysis_stage_mismatch')
    if not wave1_verified:
        blockers.append('wave1_evidence_required')
    if target>600:
        blockers.append('previous_full_cst_day_capacity_gate_requires_separate_review')
    if intent.exists() or intent.is_symlink():
        blockers.append('today_intent_frozen_do_not_modify')
    if (local.hour,local.minute)>=(policy['hour'],policy['minute']):
        blockers.append('today_schedule_boundary_reached')
    if not policy['start_date']<=local.date().isoformat()<=policy['end_date'] or local.weekday() not in policy['weekdays']:
        blockers.append('today_not_in_policy_window')
    if type(workers) is not int or workers!=2:
        blockers.append('observed_workers_not_two')
    if request_limit!='unlimited' and (type(request_limit) is not int or not 0<=request_limit<=10000):
        raise ValueError('invalid_observed_request_limit')
    with closing(open_readonly(database)) as db:
        db.execute('BEGIN')
        counts=dict(db.execute('SELECT status,count(*) FROM analysis_jobs GROUP BY status'))
        reserved=db.execute("SELECT count(*) FROM analysis_jobs WHERE charged=0 AND status IN ('queued','running','waiting_remote')").fetchone()[0]
        row=db.execute('SELECT used FROM analysis_usage WHERE day=?',(observed.date().isoformat(),)).fetchone()
        used=row[0] if row else 0
    if type(used) is not int or used<0:
        raise ValueError('invalid_request_ledger')
    if counts.get('queued',0) or counts.get('running',0):
        blockers.append('active_local_jobs_require_drain_before_restart')
    if used+reserved>target:
        blockers.append('existing_used_and_reserved_exceeds_new_cap')
    return {'schema_version':'analysis-rollout-preflight-1','observed_at':observed.isoformat(),
        'status':'blocked' if blockers else 'ready_for_operator_apply','blockers':blockers,
        'policy_identity_sha256':hashlib.sha256(raw).hexdigest(),'cst_day':local.date().isoformat(),
        'today_intent_exists':intent.exists() or intent.is_symlink(),
        'proposed_changes':[{'field':'daily_pilot_policy.target','before':current,'after':target},
            {'field':'OMNISIGNAL_WORKBENCH_MODEL_DAILY_REQUEST_LIMIT','before':request_limit,'after':target}],
        'required_collection_target_same_release':target,'worker_count_preserved':2,
        'request_ledger':{'day':observed.date().isoformat(),'timezone':'UTC','used':used,'uncharged_active_reserved':reserved,
                          'remaining_after_change':max(0,target-used-reserved),'is_billing_total':False},
        'unresolved_remote_jobs_preserved':counts.get('waiting_remote',0),
        'wave1_gate':{'attested_by_caller':bool(wave1_verified),'verified_by_this_script':False},
        'writes_performed':0,'provider_calls':0,
        'limitations':['Not authorization, deployment or a completed capacity gate; Wave1 must be independently evidenced.',
            'Re-read policy hash, intent absence, clock boundary and active jobs immediately before operator applies change.',
            'Read-only preflight cannot prevent a scheduler race; the main cutover must coordinate the old scheduler.',
            'Never alter frozen items or retry historical failed/interrupted/waiting_remote tasks.',
            'Database observation may be a backup; limits/workers are explicit observed inputs, not guessed environment.']}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ('database','policy','intent-root','output'):
        parser.add_argument('--'+name,type=Path,required=True)
    parser.add_argument('--now',required=True);parser.add_argument('--target',type=int,choices=STAGES,required=True)
    parser.add_argument('--collection-target',type=int,choices=STAGES,required=True)
    parser.add_argument('--request-limit',required=True);parser.add_argument('--workers',type=int,required=True)
    parser.add_argument('--wave1-verified',action='store_true',help='Operator attestation only; independently retain actual Wave1 evidence.')
    args=parser.parse_args()
    output=args.output.resolve()
    if (output.suffix.lower()!='.json' or output in (args.database.resolve(),args.policy.resolve())
            or output.is_relative_to(args.intent_root.resolve())):
        raise ValueError('invalid_output_path')
    limit=args.request_limit if args.request_limit=='unlimited' else int(args.request_limit)
    data=report(database=args.database,policy_path=args.policy,intent_root=args.intent_root,now=args.now,target=args.target,
                collection_target=args.collection_target,request_limit=limit,workers=args.workers,wave1_verified=args.wave1_verified)
    with output.open('x',encoding='utf-8') as stream:json.dump(data,stream,ensure_ascii=False,indent=2,allow_nan=False)
    print(json.dumps({'status':data['status'],'writes_performed':0}))


if __name__=='__main__':
    try:main()
    except Exception as error:
        print(json.dumps({'status':'failed','error_type':type(error).__name__}))
        raise SystemExit(2)
