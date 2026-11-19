"""Field diagnostics survive real journal replay without another provider call."""
from copy import deepcopy
import json
import sqlite3

import pytest

from omnisignal.workbench.analysis import AnalysisService
from test_workbench_analysis import prepared, FakeProvider, SUGGESTION


def provider_with_bad_kind(calls):
    def callback(asset, image):
        calls.append(asset['id'])
        value = deepcopy(SUGGESTION)
        value['kind'] = 'private-model-value-never-retained'
        return value
    provider = FakeProvider(callback)
    provider.fork_for_worker = lambda: FakeProvider(callback)
    return provider


@pytest.mark.parametrize('workers', [1, 2])
def test_diagnostic_replays_from_journal_without_paid_retry(prepared, workers, monkeypatch):
    store, asset = prepared
    calls = []
    service = AnalysisService(store, provider_with_bad_kind(calls), worker_count=workers)
    job = service.enqueue(asset['id'], asset['revision'], 'synthetic-admin')
    finish = service._finish
    def locked(*args, **kwargs):
        raise sqlite3.OperationalError('database is locked')
    monkeypatch.setattr(service, '_finish', locked)
    assert service.run_pending() is None
    record = service.journal.read(job['id'])
    assert record['phase'] == 'ready'
    expected = {'code': 'enum_invalid', 'path': 'result.kind'}
    assert record['outcome']['diagnostic'] == expected
    assert 'private-model-value' not in json.dumps(record)
    monkeypatch.setattr(service, '_finish', finish)
    result, blocked = service.recover_pending()
    assert result['status'] == 'failed' and not blocked
    assert result['failure_diagnostic'] == expected
    assert result['failure_code'] == 'response_schema_invalid'
    assert len(calls) == 1 and service.run_pending() is None
    assert not service.journal.pending()
    with store.db() as db:
        assert db.execute('SELECT sum(used) FROM analysis_usage').fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM audit WHERE action='analysis_failed'").fetchone()[0] == 1


def test_diagnostic_error_cannot_change_schema_failure_or_replay(prepared, monkeypatch):
    store, asset = prepared
    calls = []
    service = AnalysisService(store, provider_with_bad_kind(calls))
    service.enqueue(asset['id'], asset['revision'], 'synthetic-admin')
    def broken(*args, **kwargs):
        raise RuntimeError('private-internal-details')
    monkeypatch.setattr('omnisignal.workbench.analysis.legacy_result_diagnostic', broken)
    result = service.run_pending()
    assert result['status'] == 'failed'
    assert result['failure_diagnostic'] == {'code': 'kind_invalid', 'path': 'result.kind'}
    assert 'private-' not in json.dumps(result)
    assert service.run_pending() is None and len(calls) == 1
