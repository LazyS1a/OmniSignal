"""Read-only current-state report for a fixed created_at analysis cohort.

No schema creation, model calls, retries, raw responses, asset text, or accounts.
"""
from __future__ import annotations
import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from omnisignal.workbench.analysis import failure_fields
from omnisignal.workbench.schema_diagnostics import safe_diagnostic
from omnisignal.workbench.analysis_quality import summarize

STATES=('queued','running','waiting_remote','completed','failed','interrupted','stale')
RUNTIME_FIELDS=('execution_seconds','provider_seconds','writer_wait_seconds','sqlite_begin_wait_seconds')
TOKEN_FIELDS=('prompt_tokens','completion_tokens','total_tokens')


def aware_time(value):
    parsed=datetime.fromisoformat(value.replace('Z','+00:00'))
    if parsed.tzinfo is None or parsed.utcoffset() is None:raise ValueError('timezone_required')
    return parsed.astimezone(timezone.utc)


def open_readonly(path):
    db=sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True)
    db.row_factory=sqlite3.Row
    db.execute('PRAGMA query_only=ON')
    return db


def finite_nonnegative(value):
    return type(value) in (int,float) and math.isfinite(value) and value>=0


def quantiles(values):
    ordered=sorted(values)
    return {'sample_count':len(ordered),'p50':ordered[math.ceil(.5*len(ordered))-1] if ordered else None,
            'p95':ordered[math.ceil(.95*len(ordered))-1] if ordered else None,'method':'nearest_rank'}


def report(db_path,start,end):
    begin,finish=aware_time(start),aware_time(end)
    if finish<=begin:raise ValueError('invalid_window')
    statuses=Counter();failures=Counter();diagnostics=Counter();unknown_diagnostics=0
    runtimes={name:[] for name in RUNTIME_FIELDS};tokens={name:[] for name in TOKEN_FIELDS}
    runtime_jobs=set();usage_jobs=set();ambiguous_usage=0;charged=0
    with closing(open_readonly(db_path)) as db:
        db.execute('BEGIN')
        columns={r['name'] for r in db.execute('PRAGMA table_info(analysis_jobs)')}
        if not {'id','asset_id','status','reason','created_at','charged'}<=columns:raise ValueError('jobs_schema_unavailable')
        diagnostic='failure_diagnostic' if 'failure_diagnostic' in columns else 'NULL AS failure_diagnostic'
        rows=db.execute('SELECT id,asset_id,status,reason,charged,'+diagnostic+' FROM analysis_jobs WHERE julianday(created_at)>=julianday(?) AND julianday(created_at)<julianday(?)',(begin.isoformat(),finish.isoformat())).fetchall()
        ids={r['id'] for r in rows}
        for row in rows:
            state=row['status'] if row['status'] in STATES else 'unknown'
            statuses[state]+=1;charged+=int(row['charged']==1)
            if state in ('failed','interrupted'):
                code,_=failure_fields(row['reason'])
                failures[code or 'unknown']+=1
                if code=='response_schema_invalid':
                    safe=safe_diagnostic(row['failure_diagnostic'])
                    if safe:diagnostics[(safe['code'],safe['path'])]+=1
                    else:unknown_diagnostics+=1
        has_audit=bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='audit'").fetchone())
        per_job={key:[] for key in ids}
        if has_audit:
            # Join the same fixed cohort; no unbounded audit scan or raw output.
            events=db.execute("""SELECT a.details FROM audit a JOIN analysis_jobs j
                ON j.id=json_extract(CASE WHEN json_valid(a.details) THEN a.details ELSE '{}' END,'$.job_id')
                WHERE a.action='analysis_runtime' AND julianday(j.created_at)>=julianday(?) AND julianday(j.created_at)<julianday(?)""",(begin.isoformat(),finish.isoformat()))
            for event in events:
                try:value=json.loads(event['details'])
                except (ValueError,TypeError):continue
                if not isinstance(value,dict) or value.get('job_id') not in ids:continue
                key=value['job_id'];runtime_jobs.add(key)
                for name in RUNTIME_FIELDS:
                    if finite_nonnegative(value.get(name)):runtimes[name].append(value[name])
                if value.get('request_mode')=='submission_attempt':per_job[key].append(value)
        for key,events in per_job.items():
            if len(events)>1:
                ambiguous_usage+=1;continue  # Never double-count unresolved duplicate runtime events.
            if not events:continue
            usage=events[0].get('provider_usage')
            if not isinstance(usage,dict):continue
            observed=False
            for name in TOKEN_FIELDS:
                v=usage.get(name)
                if type(v) is int and 0<=v<=100_000_000:tokens[name].append(v);observed=True
            if observed:usage_jobs.add(key)
        quality_v12=summarize(db,begin.isoformat(),finish.isoformat())
        generated=datetime.now(timezone.utc).isoformat()
    count=len(rows);hours=(finish-begin).total_seconds()/3600
    censored=sum(statuses[s] for s in ('queued','running','waiting_remote'))
    return {'schema_version':1,'generated_at':generated,'quality_v12':quality_v12,
        'window':{'start':begin.isoformat(),'end':finish.isoformat(),'hours':hours,'boundary':'[start,end)','cohort_timestamp':'analysis_jobs.created_at'},
        'snapshot_semantics':'Current terminal/nonterminal state of created_at cohort at read time; NOT historical state reconstructed as of end.',
        'cohort':{'jobs':count,'distinct_asset_ids':len({r['asset_id'] for r in rows}),'independent_images':None,'project_cases':None,
                  'statuses':{s:statuses[s] for s in (*STATES,'unknown')},'current_right_censored':censored,'unknown_state_count':statuses['unknown'],
                  'charged_attempts':charged,'completed_fraction_current':statuses['completed']/count if count else None},
        'failures':dict(sorted(failures.items())),
        'schema_diagnostics':{'counts':[{'code':c,'path':p,'count':n} for (c,p),n in sorted(diagnostics.items())],
                              'unknown_diagnostic_count':unknown_diagnostics,'field_available': 'failure_diagnostic' in columns},
        'runtime':{'jobs_with_audit':len(runtime_jobs),'coverage':len(runtime_jobs)/count if count else None,
                   'fields':{name:quantiles(values) for name,values in runtimes.items()},
                   'basis':'Observed runtime audit events; stages overlap and must not be summed; no runtime evidence is inferred from completed status.'},
        'provider_usage':{'jobs_with_any_actual_tokens':len(usage_jobs),'coverage':len(usage_jobs)/count if count else None,
                          'unknown_jobs':count-len(usage_jobs),'ambiguous_duplicate_submission_jobs':ambiguous_usage,
                          'fields':{name:{'sum_observed':sum(values) if values else None,'observed_jobs':len(values),'coverage':len(values)/count if count else None} for name,values in tokens.items()},
                          'cost_amount':None,'cost_per_effective_case':None,'currency':None,'cost_status':'unknown'},
        'value_metrics':{'producer_effective_project_cases_per_hour':None,'consumer_effective_project_cases_per_hour':None,
                         'human_reviewed':None,'human_review_rate':None,'downstream_received':None,'downstream_usable_rate':None,
                         'reason':'Missing project grouping, first-effective timestamps, human-review and receiver/search evidence; local publication deliveries are not receiver confirmation.'}}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db',type=Path,required=True);parser.add_argument('--start',required=True);parser.add_argument('--end',required=True);parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    # JSON artifact only; never overwrite DB or an SQLite sidecar via --output.
    output=args.output.resolve();database=args.db.resolve()
    if output.suffix.lower()!='.json' or output==database or str(output) in (str(database)+'-wal',str(database)+'-shm'):
        raise ValueError('invalid_output_path')
    data=report(database,args.start,args.end)
    with output.open('x',encoding='utf-8') as stream:json.dump(data,stream,ensure_ascii=False,indent=2,allow_nan=False)
    print(json.dumps({'status':'written','cohort_jobs':data['cohort']['jobs']}))


if __name__=='__main__':
    try:main()
    except Exception as error:
        print(json.dumps({'status':'failed','error_type':type(error).__name__}))
        raise SystemExit(2)
