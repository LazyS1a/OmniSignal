"""Emit a bounded read-only project validation report without server credentials."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from omnisignal.workbench.project_validation import read_report, validate_baseline


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database', required=True)
    parser.add_argument('--case-id', action='append', dest='case_ids')
    parser.add_argument('--limit', type=int, default=5)
    parser.add_argument('--baseline')
    parser.add_argument('--output')
    args = parser.parse_args(argv)
    try:
        baseline = None
        if args.baseline:
            path = Path(args.baseline)
            if path.stat().st_size > 2_000_000:
                raise ValueError('baseline_too_large')
            baseline = validate_baseline(json.loads(path.read_text(encoding='utf-8')))
        report = read_report(args.database, case_ids=args.case_ids, limit=args.limit, baseline=baseline)
        content = json.dumps(report, ensure_ascii=True, indent=2) + '\n'
        if args.output:
            # Exclusive creation prevents overwriting a database, baseline or prior evidence.
            with Path(args.output).open('x', encoding='utf-8') as stream:
                stream.write(content)
        else:
            print(content, end='')
        return 2 if report['status'] == 'blocked' else 0
    except Exception:
        # Do not echo paths, malformed JSON values, credentials or raw DB errors.
        print(json.dumps({'status': 'failed', 'error': 'project_validation_report_failed'}), file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
