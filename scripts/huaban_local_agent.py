"""Dumb local executor for Huaban collection.

This machine is the only network location the site serves, but it holds NO
business switches. It polls the Omni control plane; all enable/interval/run-now
state lives on the server. Every decision is reported back.

No local task scheduler, no cadence, no enabled flag.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import time
import uuid

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
sys.path.insert(0, str(ROOT / 'scripts'))

import huaban_local_collect as collector  # noqa: E402

SOURCE = 'huaban'


def credentials():
    cred = Path.home() / '.omnisignal' / 'huaban-collector.env'
    values = {}
    for line in cred.read_text(encoding='utf-8-sig').splitlines():
        if '=' in line:
            key, value = line.split('=', 1)
            values[key.strip()] = value.strip()
    return values.get('OMNI_USER', ''), values.get('OMNI_PASSWORD', '')


def session(client: httpx.Client, base: str, user: str, password: str):
    response = client.post('/workbench/api/session', json={'username': user, 'password': password})
    response.raise_for_status()
    client.headers['x-csrf-token'] = response.json()['csrf_token']


def run_collection(args, user, password) -> dict:
    output = Path(args.output_root) / time.strftime('%Y%m%d-%H%M%S') / uuid.uuid4().hex[:8]
    argv = ['--limit', str(args.limit), '--output', str(output),
            '--base', args.base]
    if args.ingest:
        argv += ['--ingest']
    # The collector reads credentials from its environment; the agent owns them.
    os.environ['OMNI_USER'] = user
    os.environ['OMNI_PASSWORD'] = password
    started = time.monotonic()
    rc = collector.main(argv)
    duration = round(time.monotonic() - started, 1)
    report_path = output / 'report.json'
    result = json.loads(report_path.read_text(encoding='utf-8')) if report_path.is_file() else {}
    return {
        'run_id': output.name,
        'status': 'ok' if rc == 0 and result.get('status') == 'ok' else 'failed',
        'feed_pins': result.get('feed_pins', 0),
        'fresh_pins': result.get('fresh_pins', 0),
        'collected': result.get('collected', 0),
        'ingested': result.get('ingested', 0),
        'ingest_failed': result.get('ingest_failed', 0),
        'duration_seconds': duration,
        'finished_at': time.strftime('%Y-%m-%dT%H:%M:%S%z'),
        'error': result.get('error'),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base', default=os.getenv('OMNI_BASE', 'http://127.0.0.1:18503'))
    parser.add_argument('--limit', type=int, default=36)
    parser.add_argument('--output-root', default=str(ROOT / 'artifacts/private/huaban-agent-runs'))
    parser.add_argument('--ingest', action='store_true', default=True)
    parser.add_argument('--poll-interval', type=int, default=60,
                        help='Seconds between control-plane polls (dumb heartbeat only)')
    parser.add_argument('--once', action='store_true', help='One poll + optional run, then exit')
    args = parser.parse_args(argv)

    user, password = credentials()
    if not user or not password:
        print(json.dumps({'status': 'error', 'reason': 'missing_credentials'}))
        return 2

    base = args.base
    while True:
        try:
            with httpx.Client(base_url=base, timeout=30, headers={'Origin': base}) as client:
                session(client, base, user, password)
                decision = client.get(f'/workbench/api/local-agent/{SOURCE}/poll').json()
                if decision.get('should_run'):
                    report = run_collection(args, user, password)
                    client.post(f'/workbench/api/local-agent/{SOURCE}/report', json=report)
                    print(json.dumps({'ran': True, **report}, ensure_ascii=False), flush=True)
                else:
                    print(json.dumps({'ran': False, 'reason': decision.get('reason'),
                                      'retry_after_seconds': decision.get('retry_after_seconds')},
                                     ensure_ascii=False), flush=True)
        except Exception as exc:
            print(json.dumps({'status': 'error', 'reason': type(exc).__name__}, ensure_ascii=False),
                  flush=True)
        if args.once:
            return 0
        time.sleep(max(10, args.poll_interval))


if __name__ == '__main__':
    raise SystemExit(main())
