"""Independent concurrency review. Synthetic providers; never production calls."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import io
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import pytest
from PIL import Image

from omnisignal.workbench.analysis import AnalysisService
from omnisignal.workbench.store import Store
from test_workbench_analysis import SUGGESTION


class Calls:
    def __init__(self, hold=False):
        self.lock = threading.Lock()
        self.calls = []
        self.instances = []
        self.active = 0
        self.peak = 0
        self.two = threading.Event()
        self.one = threading.Event()
        self.release = threading.Event()
        if not hold:
            self.release.set()


class IsolatedProvider:
    cache_identity = "independent-concurrency-fixture"
    model_version = "fixture-template"

    def __init__(self, calls):
        self.calls = calls
        self.last_usage = None

    def fork_for_worker(self):
        return IsolatedProvider(self.calls)

    def analyze(self, asset, image):
        self.model_version = "fixture-" + asset["id"]
        self.last_usage = {"fixture_asset": asset["id"]}
        with self.calls.lock:
            self.calls.instances.append(self)
            self.calls.calls.append(asset["id"])
            self.calls.active += 1
            self.calls.peak = max(self.calls.peak, self.calls.active)
            self.calls.one.set()
            if self.calls.active == 2:
                self.calls.two.set()
        try:
            assert self.calls.release.wait(8), "fixture release timed out"
            return deepcopy(SUGGESTION)
        finally:
            with self.calls.lock:
                self.calls.active -= 1


@pytest.fixture
def prepared(tmp_path, monkeypatch):
    monkeypatch.setenv("OMNISIGNAL_WORKBENCH_MODEL_DAILY_REQUEST_LIMIT", "10")
    monkeypatch.setenv("OMNISIGNAL_WORKBENCH_ANALYSIS_WORKERS", "2")
    monkeypatch.delenv("OMNISIGNAL_WORKBENCH_ANALYSIS_BACKEND", raising=False)
    store = Store(tmp_path / "data")
    assets = []
    for n in range(3):
        buf = io.BytesIO()
        Image.new("RGB", (80, 80), (n * 70, 33, 55)).save(buf, "PNG")
        asset = store.import_asset({"title": "Fixture", "source_url": "https://example.invalid/fixture"}, buf.getvalue())
        assets.append(store.review(asset["id"], {"expected_revision": 1,
            "permissions": {"analysis": "allowed", "display": "unknown", "export": "unknown"},
            "permission_note": "Synthetic local concurrency test"}, "test", "admin"))
    return store, assets


def queue(service, assets):
    return [service.enqueue(a["id"], a["revision"], "test") for a in assets]


def execute(service):
    # A nonblocking scheduler collision is normal; retry only the local poll.
    for _ in range(100):
        result = service.run_pending()
        if result is not None:
            return result
        time.sleep(.01)
    return None


def test_two_real_calls_overlap_and_provider_mutable_fields_are_isolated(prepared):
    store, assets = prepared
    calls = Calls(hold=True)
    service = AnalysisService(store, IsolatedProvider(calls), worker_count=2)
    jobs = queue(service, assets[:2])
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(execute, service) for _ in range(2)]
        try:
            assert calls.two.wait(5), "two model calls did not overlap"
            assert calls.peak == 2
        finally:
            calls.release.set()
        results = [f.result(timeout=10) for f in futures]
    assert {r["id"] for r in results} == {j["id"] for j in jobs}
    assert len(set(calls.calls)) == len(calls.calls) == 2
    assert len({id(p) for p in calls.instances}) == 2
    for result in results:
        assert result["status"] == "completed"
        assert result["suggestion"]["model_version"] == "fixture-" + result["asset_id"]
    assert service.configuration()["used"] == 2


def test_two_service_instances_cannot_execute_same_job_twice(prepared):
    store, assets = prepared
    calls = Calls(hold=True)
    services = [AnalysisService(store, IsolatedProvider(calls), worker_count=2) for _ in range(2)]
    queue(services[0], assets[:2])
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(execute, services[n % 2]) for n in range(4)]
        try:
            assert calls.two.wait(5)
        finally:
            calls.release.set()
        [f.result(timeout=10) for f in futures]
    assert sorted(calls.calls) == sorted(a["id"] for a in assets[:2])
    assert calls.peak == 2
    assert services[0].configuration()["used"] == 2


def test_shared_daily_quota_limits_two_claimers(prepared, monkeypatch):
    store, assets = prepared
    calls = Calls()
    service = AnalysisService(store, IsolatedProvider(calls), worker_count=2)
    queue(service, assets[:2])
    monkeypatch.setenv("OMNISIGNAL_WORKBENCH_MODEL_DAILY_REQUEST_LIMIT", "1")
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: execute(service), range(2)))
    assert len(calls.calls) == 1
    assert service.configuration()["used"] == 1
    assert sorted(r["status"] for r in results) == ["completed", "failed"]


def test_staged_outcome_recovers_without_new_request_or_charge(prepared, monkeypatch):
    store, assets = prepared
    calls = Calls()
    service = AnalysisService(store, IsolatedProvider(calls), worker_count=2)
    job = queue(service, assets[:1])[0]
    original = service._persist_journal
    monkeypatch.setattr(service, "_persist_journal", lambda record: None)
    assert service.run_pending() is None
    assert service.journal.read(job["id"])["phase"] == "ready"
    monkeypatch.setattr(service, "_persist_journal", original)
    restarted = AnalysisService(store, IsolatedProvider(calls), worker_count=2)
    execute(restarted)
    assert restarted.jobs()[0]["status"] == "completed"
    assert len(calls.calls) == restarted.configuration()["used"] == 1


def test_live_owner_wins_even_after_journal_expiry(prepared):
    store, assets = prepared
    calls = Calls(hold=True)
    service = AnalysisService(store, IsolatedProvider(calls), worker_count=2)
    job = queue(service, assets[:1])[0]
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(execute, service)
        try:
            assert calls.one.wait(5)
            record = service.journal.read(job["id"])
            service.journal.write({**record, "expires_at": 1})
            other = AnalysisService(store, IsolatedProvider(calls), worker_count=2)
            other.recover_pending()
            assert other.jobs()[0]["status"] == "running"
            assert other.run_pending() is None
        finally:
            calls.release.set()
        assert future.result(timeout=10)["status"] == "completed"
    assert len(calls.calls) == 1


def test_one_corrupt_journal_does_not_replay_or_block_unrelated_job(prepared):
    store, assets = prepared
    calls = Calls()
    service = AnalysisService(store, IsolatedProvider(calls), worker_count=2)
    jobs = queue(service, assets[:2])
    with store.db() as db:
        db.execute("UPDATE analysis_jobs SET status='running',charged=1 WHERE id=?", (jobs[0]["id"],))
    service.journal.path(jobs[0]["id"]).write_text("{broken", encoding="utf-8")
    result = execute(service)
    assert result is not None and result["id"] == jobs[1]["id"]
    assert calls.calls == [assets[1]["id"]]
    assert service.journal.path(jobs[0]["id"]).exists()


def test_historical_interrupted_is_never_automatically_requeued(prepared):
    store, assets = prepared
    calls = Calls()
    service = AnalysisService(store, IsolatedProvider(calls), worker_count=2)
    jobs = queue(service, assets[:2])
    with store.db() as db:
        db.execute("UPDATE analysis_jobs SET status='interrupted',charged=1 WHERE id=?", (jobs[0]["id"],))
    assert execute(service)["id"] == jobs[1]["id"]
    assert calls.calls == [assets[1]["id"]]


def test_two_unresolved_journals_stop_new_paid_admission(prepared):
    store, assets = prepared
    calls = Calls()
    service = AnalysisService(store, IsolatedProvider(calls), worker_count=2)
    jobs = queue(service, assets)
    with store.db() as db:
        for job in jobs[:2]:
            db.execute("UPDATE analysis_jobs SET status='running',charged=1 WHERE id=?", (job["id"],))
            service.journal.path(job["id"]).write_text("{broken", encoding="utf-8")
    assert service.run_pending() is None
    assert calls.calls == []
    assert next(j for j in service.jobs() if j["id"] == jobs[2]["id"])["status"] == "queued"


def test_uncommittable_ready_result_stops_new_paid_calls_until_recovered(prepared, monkeypatch):
    store, assets = prepared
    calls = Calls()
    service = AnalysisService(store, IsolatedProvider(calls), worker_count=2)
    jobs = queue(service, assets[:2])
    original = service._persist_journal
    monkeypatch.setattr(service, "_persist_journal", lambda record: None)
    assert service.run_pending() is None
    assert len(calls.calls) == 1
    assert service.run_pending() is None
    assert len(calls.calls) == 1, "uncommittable outcome admitted another paid request"
    monkeypatch.setattr(service, "_persist_journal", original)
    assert execute(service)["status"] == "completed"
    assert execute(service)["status"] == "completed"
    assert len(calls.calls) == 2
    assert service.configuration()["used"] == 2


def test_start_stop_waits_for_both_active_requests(prepared):
    store, assets = prepared
    calls = Calls(hold=True)
    service = AnalysisService(store, IsolatedProvider(calls), worker_count=2)
    queue(service, assets[:2])
    service.start()
    stopper = None
    try:
        assert calls.two.wait(7), "start did not run two providers"
        assert len(service._threads) == 2
        service.start()
        assert len(service._threads) == 2
        stopper = threading.Thread(target=service.stop)
        stopper.start()
        stopper.join(.1)
        assert stopper.is_alive(), "stop returned with active model requests"
    finally:
        calls.release.set()
        service.stop()
        if stopper:
            stopper.join(10)
    assert not any(t.is_alive() for t in service._threads)
    assert all(j["status"] == "completed" for j in service.jobs())


def test_provider_failure_is_local_and_result_commits_are_serialized(prepared, monkeypatch):
    store, assets = prepared
    calls = Calls(hold=True)
    class OneFailure(IsolatedProvider):
        def fork_for_worker(self):
            return OneFailure(self.calls)

        def analyze(self, asset, image):
            output = super().analyze(asset, image)
            if asset["id"] == assets[0]["id"]:
                raise RuntimeError("fixture-provider-failure")
            return output
    service = AnalysisService(store, OneFailure(calls), worker_count=2)
    queue(service, assets[:2])
    original = service._persist_journal_locked
    writers = {"active": 0, "peak": 0}
    lock = threading.Lock()
    def observed(record):
        with lock:
            writers["active"] += 1
            writers["peak"] = max(writers["peak"], writers["active"])
        try:
            time.sleep(.05)
            return original(record)
        finally:
            with lock:
                writers["active"] -= 1
    monkeypatch.setattr(service, "_persist_journal_locked", observed)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(execute, service) for _ in range(2)]
        try:
            assert calls.two.wait(5)
        finally:
            calls.release.set()
        results = [future.result(timeout=10) for future in futures]
    assert sorted(r["status"] for r in results) == ["completed", "failed"]
    assert writers["peak"] == 1
    assert service.configuration()["used"] == 2
    assert service.run_pending() is None and len(calls.calls) == 2


def test_journal_io_failure_stops_new_calls_without_replay(prepared, monkeypatch):
    store, assets = prepared
    calls = Calls()
    service = AnalysisService(store, IsolatedProvider(calls), worker_count=2)
    queue(service, assets[:2])
    original_persist = service._persist_journal
    monkeypatch.setattr(service, "_persist_journal", lambda record: None)
    service.run_pending()
    monkeypatch.setattr(service, "_persist_journal", original_persist)
    original_read = service.journal.read
    def io_failure(job_id):
        raise PermissionError("fixture-private-path-must-not-be-logged")
    monkeypatch.setattr(service.journal, "read", io_failure)
    assert service.run_pending() is None
    assert len(calls.calls) == 1
    monkeypatch.setattr(service.journal, "read", original_read)
    assert execute(service)["status"] == "completed"
    assert execute(service)["status"] == "completed"
    assert len(calls.calls) == 2


def test_single_worker_recovery_cannot_steal_expired_active_dual_owner(prepared):
    store, assets = prepared
    calls = Calls(hold=True)
    service = AnalysisService(store, IsolatedProvider(calls), worker_count=2)
    job = queue(service, assets[:1])[0]
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(execute, service)
        try:
            assert calls.one.wait(5)
            record = service.journal.read(job["id"])
            service.journal.write({**record, "expires_at": 1})
            single = AnalysisService(store, IsolatedProvider(calls), worker_count=1)
            single.recover_pending()
            assert single.jobs()[0]["status"] == "running"
            assert single.run_pending() is None
        finally:
            calls.release.set()
        assert future.result(timeout=10)["status"] == "completed"
    assert len(calls.calls) == 1


def test_three_processes_obey_two_slots_and_shared_quota(prepared, monkeypatch, tmp_path):
    store, assets = prepared
    service = AnalysisService(store, IsolatedProvider(Calls()), worker_count=2)
    queue(service, assets)
    monkeypatch.setenv("OMNISIGNAL_WORKBENCH_MODEL_DAILY_REQUEST_LIMIT", "2")
    markers = tmp_path / "markers"
    markers.mkdir()
    script = r'''
from pathlib import Path
import os, sys, time
from copy import deepcopy
from omnisignal.workbench.analysis import AnalysisService
from omnisignal.workbench.store import Store
from test_workbench_analysis import SUGGESTION
root, marks = Path(sys.argv[1]), Path(sys.argv[2])
class Provider:
    cache_identity = 'independent-concurrency-fixture'
    model_version = 'fixture-template'
    def fork_for_worker(self): return Provider()
    def analyze(self, asset, image):
        (marks / (str(os.getpid()) + '.started')).write_text(asset['id'])
        deadline = time.monotonic() + 90
        while not (marks / 'release').exists():
            if time.monotonic() > deadline: raise RuntimeError('fixture timeout')
            time.sleep(.02)
        return deepcopy(SUGGESTION)
s = AnalysisService(Store(root), Provider(), worker_count=2)
deadline = time.monotonic() + 100
while time.monotonic() < deadline:
    result = s.run_pending()
    if result is not None:
        (marks / (str(os.getpid()) + '.done')).write_text(result['status'])
        break
    time.sleep(.03)
else: raise RuntimeError('no task completed')
'''
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(Path(__file__).resolve().parent), env.get("PYTHONPATH", "")])
    processes = [subprocess.Popen([sys.executable, "-c", script, str(store.root), str(markers)],
                   env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(3)]
    try:
        deadline = time.monotonic() + 45
        while len(list(markers.glob("*.started"))) < 2 and time.monotonic() < deadline:
            time.sleep(.03)
        if len(list(markers.glob("*.started"))) != 2:
            diagnostics = []
            for process in processes:
                code = process.poll()
                stdout, stderr = process.communicate(timeout=1) if code is not None else ("", "still running")
                diagnostics.append({"exit": code, "stdout": stdout[-2000:], "stderr": stderr[-4000:]})
            pytest.fail("Expected two overlapping child providers: " + repr(diagnostics))
        time.sleep(.15)
        assert len(list(markers.glob("*.started"))) == 2
        (markers / "release").touch()
        for process in processes:
            stdout, stderr = process.communicate(timeout=30)
            assert process.returncode == 0, (stdout, stderr)
        assert len(list(markers.glob("*.started"))) == 2
        assert len({p.read_text() for p in markers.glob("*.started")}) == 2
        assert sorted(p.read_text() for p in markers.glob("*.done")) == ["completed", "completed", "failed"]
        assert service.configuration()["used"] == 2
    finally:
        (markers / "release").touch()
        for process in processes:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=5)
