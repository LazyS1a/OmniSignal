"""No network/provider spend: real SQLite transactions, faults and replay."""
from contextlib import contextmanager
from copy import deepcopy
import json
import sqlite3
import subprocess
import sys
import threading
import uuid
from pathlib import Path

import pytest

from omnisignal.knowledge.release import _lock
from omnisignal.workbench.analysis import AnalysisService
from omnisignal.workbench.analysis_journal import LEASE_SECONDS
from test_workbench_analysis import FakeProvider, SUGGESTION, prepared


def row(store, job_id):
    with store.db() as db:
        return dict(db.execute('SELECT * FROM analysis_jobs WHERE id=?', (job_id,)).fetchone())


def setup(prepared, callback=None):
    store, asset = prepared
    provider = FakeProvider(callback)
    service = AnalysisService(store, provider)
    job = service.enqueue(asset['id'], asset['revision'], 'fixture')
    return store, asset, provider, service, job


def short_connections(store, monkeypatch):
    @contextmanager
    def connection():
        db = sqlite3.connect(store.path, timeout=.04)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()
    monkeypatch.setattr(store, 'db', connection)


def test_model_has_no_write_transaction_and_claim_is_committed(prepared):
    store, asset = prepared
    def provider_callback(*_):
        with store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            assert db.execute("SELECT status FROM analysis_jobs").fetchone()[0] == 'running'
        return deepcopy(SUGGESTION)
    _, _, provider, service, job = setup(prepared, provider_callback)
    assert service.run_pending()['status'] == 'completed'
    assert provider.calls == 1 and row(store, job['id'])['charged'] == 1


def test_real_sqlite_busy_on_result_and_marker_then_replay(prepared, monkeypatch):
    store, asset, provider, service, job = setup(prepared)
    short_connections(store, monkeypatch)
    blocker = sqlite3.connect(store.path, timeout=.04)
    def response(*_):
        blocker.execute('BEGIN IMMEDIATE')
        return deepcopy(SUGGESTION)
    provider.callback = response
    try:
        assert service.run_pending() is None
        staged = service.journal.read(job['id'])
        assert staged['phase'] == 'ready' and staged['outcome']['status'] == 'completed'
        diagnostic = staged['diagnostic']
        assert diagnostic['sqlite_name'] == 'SQLITE_BUSY'
        assert diagnostic['category'] == 'database_locked'
        assert diagnostic['stage'] == 'begin_immediate' and diagnostic['frames']
        # This reproduces why the old independent failure-marker transaction
        # also fails: a new connection does not remove another owner's lock.
        assert service._record_terminal_write_failure(row(store, job['id']), sqlite3.OperationalError('database is locked')) is None
        assert service.run_pending() is None and provider.calls == 1
    finally:
        blocker.rollback(); blocker.close()
    restored = AnalysisService(store, provider)
    assert restored.recover_pending()[0]['status'] == 'completed'
    assert restored.recover_pending() == (None, False)
    assert provider.calls == 1 and row(store, job['id'])['charged'] == 1
    with store.db() as db:
        assert db.execute("SELECT count(*) FROM audit WHERE action='analysis_completed'").fetchone()[0] == 1


def test_real_publication_preparation_allows_analysis_commit_without_replay(prepared, monkeypatch):
    from omnisignal.workbench import publishing
    store, asset, provider, service, job = setup(prepared)
    # Distinct bytes prevent content dedup from returning the analyzed asset.
    import io
    from PIL import Image
    output = io.BytesIO()
    Image.new('RGB', (100, 80), (13, 29, 77)).save(output, 'PNG')
    pub = store.import_asset({'title':'publish fixture', 'source_url':'https://example.invalid/other'},
                             output.getvalue())
    assert pub['id'] != asset['id']
    root = store.root / 'synthetic-publication'
    monkeypatch.setattr(publishing, 'target_root', lambda *_: root)
    monkeypatch.setattr(publishing, 'base_root', lambda *_: root)
    monkeypatch.setattr(publishing, 'publication_targets', lambda *_: [])
    monkeypatch.setattr(publishing, 'current_publication_cases', lambda *_: {})
    monkeypatch.setattr(publishing, 'delivery_projection', lambda store, db, asset, **kw: deepcopy(asset))
    entered, release = threading.Event(), threading.Event()
    errors = []
    def package(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return {'version':'fixture-publication'}
    monkeypatch.setattr(publishing, 'publish_assets', package)
    def publish():
        try:
            publishing.publish_store_assets(store, [pub['id']], 'fixture')
        except Exception as e:
            errors.append(e)
    thread = threading.Thread(target=publish)
    short_connections(store, monkeypatch)
    def response(*_):
        thread.start(); assert entered.wait(5)
        return deepcopy(SUGGESTION)
    provider.callback = response
    try:
        assert service.run_pending()['status'] == 'completed'
        assert row(store, job['id'])['status'] == 'completed'
        assert not release.is_set()  # package I/O is still deliberately blocked
    finally:
        release.set(); thread.join(5)
    assert not thread.is_alive() and not errors
    assert service.recover_pending() == (None, False)
    assert provider.calls == 1


def test_committed_result_with_lost_ack_is_reconciled_once(prepared, monkeypatch):
    store, asset, provider, service, job = setup(prepared)
    original = store.db
    armed = [False]
    finish = service._finish
    def mark(*a, **kw):
        finish(*a, **kw); armed[0] = True
    monkeypatch.setattr(service, '_finish', mark)
    @contextmanager
    def lost_ack():
        with original() as db:
            yield db
        if armed[0]:
            armed[0] = False
            raise sqlite3.OperationalError('synthetic acknowledgement lost')
    monkeypatch.setattr(store, 'db', lost_ack)
    assert service.run_pending() is None
    assert row(store, job['id'])['status'] == 'completed'
    monkeypatch.setattr(store, 'db', original)
    assert service.recover_pending()[0]['status'] == 'completed'
    assert service.recover_pending() == (None, False) and provider.calls == 1
    with store.db() as db:
        assert db.execute("SELECT count(*) FROM audit WHERE action='analysis_completed'").fetchone()[0] == 1


class Crash(BaseException):
    pass


def test_crash_expiry_never_resubmits_unknown_request(prepared):
    clock = [1000.]
    store, asset = prepared; store.clock = lambda: clock[0]
    def crash(*_): raise Crash()
    _, _, provider, service, job = setup(prepared, crash)
    with pytest.raises(Crash): service.run_pending()
    assert service.recover_pending() == (None, True)
    clock[0] += LEASE_SECONDS + 1
    recovered = AnalysisService(store, provider)
    assert recovered.recover_pending()[0]['status'] == 'interrupted'
    assert recovered.run_pending() is None and provider.calls == 1


def test_expired_timestamp_cannot_steal_live_owner(prepared):
    store, asset, provider, service, job = setup(prepared)
    with _lock(store.root / '.analysis-worker'):
        assert service.recover_pending() == (None, True)
        assert service.run_pending() is None
    assert provider.calls == 0


def test_concurrent_claim_has_only_one_model_call(prepared):
    store, asset, provider, service, job = setup(prepared)
    clock = [1000.]
    store.clock = lambda: clock[0]
    service.journal.clock = store.clock
    entered, release = threading.Event(), threading.Event()
    def response(*_):
        entered.set(); assert release.wait(5); return deepcopy(SUGGESTION)
    provider.callback = response
    results=[]
    worker=threading.Thread(target=lambda:results.append(service.run_pending()))
    worker.start(); assert entered.wait(5)
    try:
        clock[0] += LEASE_SECONDS + 1
        other=AnalysisService(store, provider)
        assert other.run_pending() is None
        assert other.recover_pending() == (None, True)
    finally:
        release.set(); worker.join(5)
    assert results[0]['status']=='completed' and provider.calls==1


def test_staging_unavailable_before_request_rolls_back_charge(prepared, monkeypatch):
    store, asset, provider, service, job = setup(prepared)
    def fail(*_):raise OSError('fixture disk unavailable')
    monkeypatch.setattr(service.journal, 'write', fail)
    with pytest.raises(OSError): service.run_pending()
    assert row(store, job['id'])['status']=='queued'
    assert row(store, job['id'])['charged']==0 and provider.calls==0


def test_ready_write_failure_and_failed_marker_keep_unknown_attempt(prepared, monkeypatch):
    store, asset, provider, service, job=setup(prepared)
    def fail(*_):raise OSError('fixture full disk')
    monkeypatch.setattr(service.journal, 'ready', fail)
    monkeypatch.setattr(service, '_finish', fail)
    assert service.run_pending() is None
    assert service.journal.read(job['id'])['phase']=='in_flight'
    assert service.run_pending() is None and provider.calls==1


def staged(prepared, monkeypatch):
    result=setup(prepared)
    service=result[3]
    original=service._finish
    def fail(*_):raise sqlite3.OperationalError('database is locked')
    monkeypatch.setattr(service,'_finish',fail)
    assert service.run_pending() is None
    monkeypatch.setattr(service,'_finish',original)
    return result


def test_corrupt_journal_blocks_without_replaying_model(prepared, monkeypatch):
    store,asset,provider,service,job=staged(prepared,monkeypatch)
    path=service.journal.path(job['id']);data=json.loads(path.read_text(encoding='utf-8'))
    data['record']['outcome']['reason']='modified'
    path.write_text(json.dumps(data),encoding='utf-8')
    assert service.recover_pending()==(None,True)
    assert service.run_pending() is None and provider.calls==1


def test_old_attempt_cannot_overwrite_new_journal(prepared, monkeypatch):
    store,asset,provider,service,job=staged(prepared,monkeypatch)
    old=service.journal.read(job['id']);fresh={**old,'token':uuid.uuid4().hex}
    service.journal.write(fresh)
    assert service._persist_journal(old) is None
    assert service.journal.read(job['id'])['token']==fresh['token']
    assert service.recover_pending()[0]['status']=='completed' and provider.calls==1


def test_existing_terminal_decision_wins_paid_result_is_held(prepared, monkeypatch):
    store,asset,provider,service,job=staged(prepared,monkeypatch)
    with store.db() as db:
        service._finish(db,row(store,job['id']),'interrupted','explicit fixture decision')
    assert service.recover_pending()[0]['status']=='interrupted'
    assert service.journal.read(job['id'])['phase']=='held'
    assert service.journal.read(job['id'])['outcome']['status']=='completed'
    assert service.run_pending() is None and provider.calls==1


def test_recovery_does_not_require_provider_configuration(prepared, monkeypatch):
    store,asset,provider,service,job=staged(prepared,monkeypatch)
    service.provider=None
    assert service.run_pending()['status']=='completed'
    assert provider.calls==1


def test_history_interrupted_without_journal_is_never_retried(prepared):
    store,asset,provider,service,job=setup(prepared)
    with store.db() as db:
        db.execute("UPDATE analysis_jobs SET status='interrupted',charged=1 WHERE id=?",(job['id'],))
    assert service.recover_pending()==(None,False)
    assert service.run_pending() is None and provider.calls==0


@pytest.mark.parametrize('status', ['failed', 'waiting_remote'])
def test_non_success_commit_with_lost_ack_is_idempotent(prepared, monkeypatch, status):
    from omnisignal.workbench.analysis import AnalysisFailure
    from omnisignal.workbench.nova_analysis import NovaPending
    store,asset,provider,service,job=setup(prepared)
    def response(*_):
        if status == 'waiting_remote':
            raise NovaPending()
        raise AnalysisFailure('upstream_timeout')
    provider.callback=response
    original=store.db
    armed=[False]
    finish=service._finish
    def mark(*a,**kw):
        finish(*a,**kw);armed[0]=True
    monkeypatch.setattr(service,'_finish',mark)
    @contextmanager
    def lost_ack():
        with original() as db:
            yield db
        if armed[0]:
            armed[0]=False
            raise sqlite3.OperationalError('synthetic acknowledgement lost')
    monkeypatch.setattr(store,'db',lost_ack)
    assert service.run_pending() is None
    assert row(store,job['id'])['status']==status
    monkeypatch.setattr(store,'db',original)
    assert service.recover_pending()[0]['status']==status
    assert service.recover_pending()==(None,False)
    with store.db() as db:
        assert db.execute('SELECT count(*) FROM audit WHERE action=?',('analysis_'+status,)).fetchone()[0]==1
    assert provider.calls==1


def test_details_result_asset_and_audit_are_atomic(prepared, monkeypatch):
    from test_workbench_design_skills import SkillsProvider
    store,asset=prepared
    provider=SkillsProvider()
    service=AnalysisService(store,provider)
    job=service.enqueue(asset['id'],asset['revision'],'fixture')
    finish=service._finish
    def fail_after_all_writes(*a,**kw):
        finish(*a,**kw)
        raise sqlite3.OperationalError('synthetic failure before commit')
    monkeypatch.setattr(service,'_finish',fail_after_all_writes)
    assert service.run_pending() is None
    with store.db() as db:
        assert db.execute('SELECT count(*) FROM analysis_details').fetchone()[0]==0
        assert db.execute("SELECT count(*) FROM audit WHERE action='analysis_completed'").fetchone()[0]==0
    assert row(store,job['id'])['status']=='running'
    assert row(store,job['id'])['details_sha256'] is None
    assert store.asset(asset['id'])['analysis_status']=='analyzing'
    monkeypatch.setattr(service,'_finish',finish)
    assert service.recover_pending()[0]['status']=='completed'
    with store.db() as db:
        assert db.execute('SELECT count(*) FROM analysis_details').fetchone()[0]==1
        assert db.execute("SELECT count(*) FROM audit WHERE action='analysis_completed'").fetchone()[0]==1
    assert service.run_pending() is None and provider.calls==1


def test_preexisting_identical_details_can_be_reconciled(prepared, monkeypatch):
    from test_workbench_design_skills import SkillsProvider
    from omnisignal.workbench.store import encode
    store,asset=prepared
    provider=SkillsProvider();service=AnalysisService(store,provider)
    job=service.enqueue(asset['id'],asset['revision'],'fixture')
    finish=service._finish
    def fail(*_):raise sqlite3.OperationalError('database is locked')
    monkeypatch.setattr(service,'_finish',fail)
    assert service.run_pending() is None
    details=service.journal.read(job['id'])['outcome']['details']
    # Simulate a historical/manual partial record, not a valid new commit.
    with store.db() as db:
        db.execute('INSERT INTO analysis_details(job_id,document) VALUES(?,?)',(job['id'],encode(details)))
    monkeypatch.setattr(service,'_finish',finish)
    assert service.recover_pending()[0]['status']=='completed'
    with store.db() as db:
        assert db.execute('SELECT count(*) FROM analysis_details').fetchone()[0]==1
    assert provider.calls==1


def test_safe_database_diagnostic_omits_exception_text(caplog, monkeypatch):
    from omnisignal.workbench.analysis import LOGGER, _terminal_error
    monkeypatch.setattr(LOGGER,'disabled',False)
    try:
        raise sqlite3.OperationalError('database is locked private-model-response synthetic-secret')
    except sqlite3.OperationalError as error:
        _terminal_error('terminal_write_failed',error,'begin_immediate')
    assert 'database_locked' in caplog.text and 'begin_immediate' in caplog.text
    assert 'test_analysis_reliability_p0.py' in caplog.text
    assert 'private-model-response' not in caplog.text and 'synthetic-secret' not in caplog.text


@pytest.mark.parametrize('crash_point', ['in_request', 'ready', 'after_commit'])
def test_process_exit_and_restart_reconciles_without_provider_replay(prepared, crash_point):
    store,asset,provider,service,job=setup(prepared)
    code = '''
import os, sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from omnisignal.workbench.store import Store
from omnisignal.workbench.analysis import AnalysisService
from test_workbench_analysis import FakeProvider
store=Store(Path(sys.argv[2]))
provider=FakeProvider()
service=AnalysisService(store,provider)
def crash(*args):
    (store.root/'provider-call-count.txt').write_text(str(provider.calls))
    os._exit(73)
if sys.argv[3]=='in_request':
    provider.callback=crash
elif sys.argv[3]=='ready':
    ready=service.journal.ready
    def write_then_crash(*args):
        ready(*args)
        crash()
    service.journal.ready=write_then_crash
else:
    service.journal.remove=crash
service.run_pending()
'''
    process=subprocess.run([sys.executable,'-c',code,str(Path(__file__).parent),str(store.root),crash_point],
                           capture_output=True,timeout=20)
    assert process.returncode==73,process.stderr.decode('utf-8',errors='replace')
    assert (store.root/'provider-call-count.txt').read_text()=='1'
    restored=AnalysisService(store,provider)
    if crash_point=='in_request':
        assert restored.recover_pending()==(None,True)
        restored.store.clock=lambda: service.journal.read(job['id'])['expires_at']+1
    assert restored.recover_pending()[0]['status']==('interrupted' if crash_point=='in_request' else 'completed')
    assert restored.recover_pending()==(None,False)
    assert restored.run_pending() is None and provider.calls==0
