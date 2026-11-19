from datetime import datetime, timezone

from omnisignal.workbench.backlog import queue_age, snapshot
from omnisignal.workbench.store import Store
from omnisignal.workbench.analysis import AnalysisService


def test_queue_age_excludes_running_and_history_and_preserves_bad_timestamps():
    now = datetime(2026, 11, 13, 8, tzinfo=timezone.utc).timestamp()
    jobs = [dict(status='queued', created_at=value) for value in [
        '2026-11-13T16:00:00+08:00', '2026-11-13T07:00:00Z',
        '2026-11-12T08:00:00Z', '2026-11-11T08:00:00Z',
        'bad', None, '2026-11-13T07:00:00', '2026-11-14T08:00:00Z',
    ]]
    jobs += [dict(status=s, created_at='2020-01-01T00:00:00Z') for s in
             ('running', 'waiting_remote', 'interrupted', 'failed', 'completed')]
    value = queue_age(jobs, now)
    assert value['count'] == 8
    assert value['measured_count'] == 4
    assert value['invalid_timestamp_count'] == 3
    assert value['future_timestamp_count'] == 1
    assert value['oldest_seconds'] == value['p95_seconds'] == 172800
    assert value['median_seconds'] == 45000
    assert value['over_24h_count'] == 2


def test_queue_age_unknown_empty_and_only_invalid_are_distinct():
    assert queue_age(None, 100) is None
    empty = queue_age([], 100)
    assert empty['count'] == 0 and empty['oldest_seconds'] is None
    invalid = queue_age([{'status': 'queued', 'created_at': ''}], 100)
    assert invalid['count'] == 1 and invalid['oldest_seconds'] is None


def test_snapshot_queue_age_readonly_and_uses_observation_clock(tmp_path):
    store = Store(tmp_path)
    AnalysisService(store)
    store.clock = lambda: datetime(2026, 11, 13, 8, tzinfo=timezone.utc).timestamp()
    with store.db() as db:
        db.execute("""INSERT INTO analysis_jobs(id,asset_id,revision,cache_key,provider,actor,status,created_at)
            VALUES('job','asset',1,'cache','provider','actor','queued','2026-11-13T07:00:00Z')""")
    result = snapshot(store)
    assert result['analysis_queue_age']['oldest_seconds'] == 3600
    assert result['analysis_queue_age']['count'] == result['metrics']['analysis_waiting']['count'] == 1
    with store.db() as db:
        row = db.execute('SELECT status,charged,started_at FROM analysis_jobs').fetchone()
        assert tuple(row) == ('queued', 0, None)
