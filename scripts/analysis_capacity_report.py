"""Offline/read-only quality and queue capacity report; never invokes providers."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'src'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from omnisignal.workbench.analysis_capacity import summarize
from analysis_quality_report import open_readonly, report as quality_report


def report(path, start, end, *, scope_id, observed_at, previous=None, workers=None):
    # Separate snapshots are explicit; use an immutable backup for exact joining.
    with closing(open_readonly(path)) as db:
        db.execute('BEGIN')
        capacity = summarize(db, start, end, scope_id=scope_id, observed_at=observed_at, previous=previous, workers=workers)
    quality = quality_report(path, start, end)
    return {'schema_version': 'analysis-1k-observation-1', 'generated_at': datetime.now(timezone.utc).isoformat(),
            'read_only': True, 'capacity': capacity, 'analysis_quality': quality,
            'fixed_evaluation': {'questions_defined': 10, 'human_scored_questions': None,
                                 'classification_accuracy': None, 'source_evidence_accuracy': None,
                                 'status': 'requires_human_scorecards'},
            'join_semantics': 'Two read transactions; use one immutable backup for a consistent combined report.'}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, required=True)
    parser.add_argument('--start', required=True); parser.add_argument('--end', required=True)
    parser.add_argument('--scope-id', required=True); parser.add_argument('--observed-at', required=True); parser.add_argument('--workers', type=int, choices=(1,2))
    parser.add_argument('--previous', type=Path); parser.add_argument('--output', type=Path, required=True)
    args=parser.parse_args()
    output=args.output.resolve(); database=args.db.resolve()
    if output.suffix.lower()!='.json' or output==database or str(output) in (str(database)+'-wal',str(database)+'-shm'):
        raise ValueError('invalid_output_path')
    previous=None
    if args.previous:
        value=json.loads(args.previous.read_text(encoding='utf-8'))
        previous=value.get('capacity', value) if isinstance(value,dict) else value
    result=report(database,args.start,args.end,scope_id=args.scope_id,observed_at=args.observed_at,previous=previous,workers=args.workers)
    with output.open('x',encoding='utf-8') as stream:
        json.dump(result,stream,ensure_ascii=False,indent=2,allow_nan=False)
    print(json.dumps({'status':'written','queue':result['capacity']['queue']['queued']['count']}))


if __name__=='__main__':
    try: main()
    except Exception as error:
        print(json.dumps({'status':'failed','error_type':type(error).__name__}))
        raise SystemExit(2)
