"""Bounded, read-only O2 container observer. JSON only; never dumps payloads/env."""
from __future__ import annotations
import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import time


def now():
    return datetime.now(timezone.utc).isoformat()


def pairs(path):
    return {p[0].rstrip(':'): int(p[1]) for line in path.read_text().splitlines()
            if len(p := line.split()) >= 2}


def process(proc, pid):
    root = proc / str(pid)
    # comm may contain spaces and parentheses. Fields after final ')' begin at #3.
    fields = (root / 'stat').read_text().rsplit(')', 1)[1].split()
    identity = (int(fields[1]), int(fields[19]))
    memory = {parts[0].rstrip(':'): int(parts[1]) for line in (root / 'smaps_rollup').read_text().splitlines() if (parts := line.split()) and parts[0] in ('Rss:', 'Pss:')}
    again = (root / 'stat').read_text().rsplit(')', 1)[1].split()
    if identity != (int(again[1]), int(again[19])):
        raise ValueError('process_replaced')
    return {'pid': pid, 'ppid': identity[0], 'starttime_ticks': identity[1],
            'rss_bytes': memory['Rss'] * 1024, 'pss_bytes': memory['Pss'] * 1024}


def resource_snapshot(cgroup, proc):
    result = {'observed_at': now(), 'monotonic_ns': time.monotonic_ns(), 'unknown': []}
    for name in ('memory.current', 'memory.peak', 'memory.max'):
        try:
            raw = (cgroup / name).read_text().strip()
            result[name] = raw if raw == 'max' else int(raw)
        except (OSError, ValueError):
            result[name] = None
            result['unknown'].append(name)
    for name in ('memory.events', 'memory.stat', 'cpu.stat'):
        try:
            value = pairs(cgroup / name)
            if name == 'memory.stat':
                value = {k: value.get(k) for k in ('anon', 'file', 'kernel')}
            result[name] = value
        except (OSError, ValueError):
            result[name] = None
            result['unknown'].append(name)
    try:
        quota, period = (cgroup / 'cpu.max').read_text().split()
        result['cpu.max'] = {'quota_us': None if quota == 'max' else int(quota), 'period_us': int(period)}
    except (OSError, ValueError):
        result['cpu.max'] = None
        result['unknown'].append('cpu.max')
    result['processes'] = []
    try:
        pids = sorted(set(map(int, (cgroup / 'cgroup.procs').read_text().split())))
        for pid in pids:
            try:
                result['processes'].append(process(proc, pid))
            except (OSError, ValueError, IndexError, KeyError):
                result['unknown'].append('process_unavailable:' + str(pid))
    except (OSError, ValueError):
        result['unknown'].append('cgroup.procs')
    return result


def cpu_delta(previous, current):
    try:
        elapsed = (current['monotonic_ns'] - previous['monotonic_ns']) / 1e9
        quota = current['cpu.max']
        if elapsed <= 0 or quota != previous['cpu.max'] or not quota['quota_us']:
            return {'known': False}
        capacity = quota['quota_us'] / quota['period_us']
        delta = {k: current['cpu.stat'][k] - previous['cpu.stat'][k]
                 for k in ('usage_usec', 'nr_throttled', 'throttled_usec')}
        if min(delta.values()) < 0:
            return {'known': False}
        return {'known': True, 'window_seconds': elapsed, 'effective_quota_cores': capacity,
                'quota_percent': delta['usage_usec'] / 1e6 / elapsed / capacity * 100, **delta}
    except (KeyError, TypeError, ZeroDivisionError):
        return {'known': False}


def ledger(database, journal):
    result = {'started_at': now(), 'unknown': []}
    try:
        with sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True, timeout=2) as db:
            db.execute('PRAGMA query_only=ON')
            deadline = time.monotonic() + 2
            db.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
            db.execute('BEGIN')
            for table in ('assets', 'analysis_jobs', 'releases'):
                result[table + '_count'] = db.execute('SELECT count(*) FROM ' + table).fetchone()[0]
            # Fixed enum buckets prevent arbitrary DB text appearing in output.
            result['task_counts'] = {state: db.execute('SELECT count(*) FROM analysis_jobs WHERE status=?', (state,)).fetchone()[0]
                for state in ('queued', 'running', 'waiting_remote', 'completed', 'failed', 'interrupted', 'cancelled')}
            result['task_other_count'] = result['analysis_jobs_count'] - sum(result['task_counts'].values())
            day = datetime.now(timezone.utc).date().isoformat()
            row = db.execute('SELECT used FROM analysis_usage WHERE day=?', (day,)).fetchone()
            result['quota'] = {'day_utc': day, 'used': row[0] if row else 0,
                'uncharged_active_reserved': db.execute("SELECT count(*) FROM analysis_jobs WHERE charged=0 AND status IN ('queued','running','waiting_remote')").fetchone()[0]}
    except (OSError, sqlite3.Error):
        result['unknown'].append('database_incomplete')
    counts = Counter()
    try:
        if not journal.is_dir():
            raise OSError()
        for index, path in enumerate(journal.glob('*.json')):
            if index >= 10000:
                result['unknown'].append('journal_scan_limit')
                break
            try:
                if path.is_symlink() or path.stat().st_size > 2 * 1024 * 1024:
                    raise ValueError()
                wrapper = json.loads(path.read_text(encoding='utf-8'))
                record = wrapper['record']
                checksum = hashlib.sha256(json.dumps(record, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()).hexdigest()
                if checksum != wrapper['sha256'] or record.get('job_id') != path.stem:
                    raise ValueError()
                phase = record['phase']
                counts[phase if phase in ('in_flight', 'ready', 'held') else 'invalid'] += 1
            except (OSError, ValueError, KeyError, TypeError):
                counts['unreadable_or_invalid'] += 1
        result['journal_counts'] = dict(counts)
    except OSError:
        result['unknown'].append('journal_unavailable')
    result['finished_at'] = now()
    result['atomic_across_db_and_journal'] = False
    return result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--cgroup', type=Path, default=Path('/sys/fs/cgroup'))
    p.add_argument('--proc', type=Path, default=Path('/proc'))
    p.add_argument('--database', type=Path)
    p.add_argument('--journal', type=Path)
    p.add_argument('--phase', required=True, choices=('before', 'during', 'after', 'cooldown'))
    p.add_argument('--samples', type=int, default=1)
    p.add_argument('--interval', type=float, default=1)
    args = p.parse_args()
    if not 1 <= args.samples <= 3600 or not 0.1 <= args.interval <= 60 or bool(args.database) != bool(args.journal):
        p.error('bounded samples/interval and paired database/journal required')
    previous = None
    for index in range(args.samples):
        sample = resource_snapshot(args.cgroup, args.proc)
        sample.update(schema_version='o2-observation-1', phase=args.phase, sample=index)
        sample['cpu_window'] = cpu_delta(previous, sample) if previous else {'known': False}
        # Ledger only at endpoints: no database load at every resource sample.
        if args.database and index in (0, args.samples - 1):
            sample['ledger'] = ledger(args.database, args.journal)
        print(json.dumps(sample, sort_keys=True), flush=True)
        previous = sample
        if index + 1 < args.samples:
            time.sleep(args.interval)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
