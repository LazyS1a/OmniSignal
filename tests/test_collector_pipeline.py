"""Real authenticated HTTP + Store/task kernel; synthetic PNG download callbacks."""
from contextlib import contextmanager
import hashlib
import json
import threading
import time

import pytest

from omnisignal.workbench.collector_pipeline import CollectorPipeline, HTTPGateway, GatewayError, drain_source_candidates
from omnisignal.workbench.collector_spool import Spool, Backpressure, MAX_IMAGE
from omnisignal.workbench import project_cases, local_agent
from omnisignal.workbench.collection_tasks import ReceiptMismatch
from omnisignal.workbench.acquisition import progress
from test_project_foundation_integration import env, start, metadata, BASE, image


def setup(env, tmp_path, **limits):
    app, client, clock = env
    leases = {"behance": start(client)}
    gateway = HTTPGateway(client, lambda source: {k: leases[source][k] for k in ("run_id", "lease_token")})
    spool = Spool(tmp_path / "spool", min_free=0, **limits)
    calls = []
    def download(candidate):
        calls.append(candidate["image_identity"])
        yield image(1)
    return app, client, clock, leases, gateway, spool, calls, download


def add(pipeline, source="behance", n=1):
    meta = metadata(source, n)
    meta["collection_evidence"]["image_sha256"] = hashlib.sha256(image(1)).hexdigest()
    candidate = {"url": meta["source_image_url"], "basis": "project-detail"}
    if source == "huaban":
        candidate.update(declared_width=64, declared_height=64, declared_type="image/png")
    return pipeline.enqueue(source, meta=meta, image_identity="module:" + str(n), image_candidate=candidate)


def test_real_pipeline_atomic_receipts_relations_and_sha_quota(env, tmp_path):
    app, client, _, leases, gateway, spool, calls, download = setup(env, tmp_path)
    leases["huaban"] = start(client, "huaban")
    pipeline = CollectorPipeline(spool, gateway, download, downloads=2, uploads=2)
    a = add(pipeline)
    b = add(pipeline, "huaban")
    assert pipeline.run_once()["remaining"] == 0
    assert len(calls) == 2
    with app.state.store.db() as db:
        assert db.execute("SELECT count(*) FROM assets").fetchone()[0] == 1
        assert len(project_cases.list_cases(db)) == 2
        assert db.execute("SELECT count(*) FROM collection_task_receipts").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM local_collection_imports").fetchone()[0] == 2
    assert progress(app.state.store)["new_unique_images"] == 1
    assert gateway.outcome("behance", a)["receipt"] is not None
    assert gateway.outcome("huaban", b)["receipt"] is not None
    add(pipeline)
    pipeline.run_once()
    assert len(calls) == 2
    assert not list(spool.root.glob("*.blob"))
    raw = spool.path.read_bytes()
    assert leases["behance"]["lease_token"].encode() not in raw


def test_capacity_rejection_has_no_server_side_effect_and_keeps_legacy_task(env, tmp_path):
    app, _, _, _, gateway, spool, calls, download = setup(env, tmp_path, max_pending=1)
    meta = metadata("behance", 1)
    candidate = {"meta": meta, "image_identity": "module:1", "identity_version": "v1", "content_version": "unversioned",
                 "image_candidate": {"url": meta["source_image_url"], "basis": "project-detail"}}
    original = gateway.task("behance", "register", {"project_id": meta["project_id"], "image_identity": "module:1"})["id"]
    spool.enqueue(original, "behance", candidate)
    pipeline = CollectorPipeline(spool, gateway, download)
    assert add(pipeline) == original
    with pytest.raises(Backpressure, match="pending_limit"):
        add(pipeline, n=2)
    with app.state.store.db() as db:
        assert db.execute("SELECT count(*) FROM collection_tasks").fetchone()[0] == 1
    assert len(spool.rows()) == 1 and not calls


def test_registration_recovery_only_waits_but_reconciles_other_receipts(env, tmp_path, monkeypatch):
    app, _, _, _, gateway, spool, calls, download = setup(env, tmp_path)
    pipeline = CollectorPipeline(spool, gateway, download)
    task_id = add(pipeline)
    pipeline.run_once()
    spool.update(task_id, state="unknown")
    original = gateway.task
    def disconnected(*args):
        raise GatewayError("unreachable")
    monkeypatch.setattr(gateway, "task", disconnected)
    with pytest.raises(GatewayError):
        add(pipeline, n=2)
    monkeypatch.setattr(gateway, "task", original)
    restarted = CollectorPipeline(Spool(spool.root, min_free=0), gateway, download, allow_registration=False)
    assert restarted.run_once()["states"] == {"done": 1, "registering": 1}
    with app.state.store.db() as db:
        assert db.execute("SELECT count(*) FROM collection_tasks").fetchone()[0] == 1
    assert len(calls) == 1


def test_committed_response_lost_recovered_readonly_even_paused(env, tmp_path, monkeypatch):
    app, client, _, _, gateway, spool, calls, download = setup(env, tmp_path)
    pipeline = CollectorPipeline(spool, gateway, download)
    task_id = add(pipeline)
    original = gateway.upload
    count = []
    def lost(*args):
        count.append(1); original(*args)
        raise GatewayError("lost_response")
    monkeypatch.setattr(gateway, "upload", lost)
    pipeline.run_once()
    assert spool.rows()[0]["state"] == "unknown"
    state = client.get(BASE + "/local-agent/behance").json()
    client.post(BASE + "/local-agent/behance/control", json={"enabled": False, "expected_revision": state["revision"]})
    restarted = CollectorPipeline(Spool(spool.root, min_free=0), gateway, download)
    restarted.run_once()
    assert restarted.spool.rows() == [] and len(count) == 1 and len(calls) == 1
    assert gateway.outcome("behance", task_id)["status"] == "committed"


def test_reader_mismatch_before_first_download_blocks_later_ready_across_restart(env, tmp_path):
    app, _, _, _, gateway, spool, calls, download = setup(env, tmp_path)
    task_id = add(CollectorPipeline(spool, gateway, download))
    wrong = {**gateway.outcome("behance", task_id), "task_id": "another-task"}
    with pytest.raises(ReceiptMismatch, match="receipt_mismatch"):
        spool.confirm_import(spool.rows()[0], wrong)
    assert gateway.outcome("behance", task_id)["status"] == "ready"
    restarted = CollectorPipeline(Spool(spool.root, min_free=0), gateway, download)
    restarted.run_once()
    row, = restarted.spool.rows()
    assert (row["state"], row["error"]) == ("unknown", "receipt_mismatch")
    assert not calls and progress(app.state.store)["new_unique_images"] == 0
    assert gateway.outcome("behance", task_id)["generation"] == 0


def test_wrong_receipt_preserves_bytes_until_original_task_is_confirmed(env, tmp_path, monkeypatch):
    app, _, _, _, gateway, spool, downloads, download = setup(env, tmp_path)
    runner = CollectorPipeline(spool, gateway, download)
    task_id = add(runner)
    read, upload = gateway.outcome, gateway.upload
    uploads = []

    def crossed(source, key):
        result = read(source, key)
        if result["receipt"]:
            result["receipt"]["image_sha"] = "a" * 64
        return result

    def counted(*args):
        uploads.append(1)
        return upload(*args)

    monkeypatch.setattr(gateway, "outcome", crossed)
    monkeypatch.setattr(gateway, "upload", counted)
    runner.run_once()
    for _ in range(2):
        assert spool.counts() == {"unknown": 1}
        assert spool.cached(spool.rows()[0]) == image(1)
        CollectorPipeline(Spool(spool.root, min_free=0), gateway, download).run_once()
    assert read("behance", task_id)["status"] == "committed"
    actions = []
    original_task = gateway.task
    def record_action(source, action, args):
        actions.append(action)
        return original_task(source, action, args)
    monkeypatch.setattr(gateway, "task", record_action)
    monkeypatch.setattr(gateway, "outcome", lambda *_: {
        "task_id": task_id, "generation": 0, "status": "ready", "receipt": None})
    CollectorPipeline(spool, gateway, download).run_once()
    assert actions == [] and spool.cached(spool.rows()[0]) == image(1)
    monkeypatch.setattr(gateway, "outcome", read)
    CollectorPipeline(spool, gateway, download).run_once()
    assert spool.counts() == {"done": 1} and not spool.file(task_id).exists()
    assert len(uploads) == len(downloads) == progress(app.state.store)["new_unique_images"] == 1


def test_unknown_before_commit_reconciles_before_retry_reuses_spool(env, tmp_path, monkeypatch):
    _, _, _, _, gateway, spool, calls, download = setup(env, tmp_path)
    pipeline = CollectorPipeline(spool, gateway, download)
    task_id = add(pipeline)
    original = gateway.upload
    monkeypatch.setattr(gateway, "upload", lambda *args: (_ for _ in ()).throw(GatewayError("unknown")))
    pipeline.run_once()
    before = gateway.outcome("behance", task_id)
    assert before["status"] == "reconciling"
    monkeypatch.setattr(gateway, "upload", original)
    CollectorPipeline(Spool(spool.root, min_free=0), gateway, download).run_once()
    after = gateway.outcome("behance", task_id)
    assert after["status"] == "committed" and after["generation"] > before["generation"]
    assert len(calls) == 1


def test_nonterminal_reconcile_with_receipt_never_releases_bytes_or_reclaims(env, tmp_path, monkeypatch):
    _, _, _, _, gateway, spool, calls, download = setup(env, tmp_path)
    runner = CollectorPipeline(spool, gateway, download)
    task_id = add(runner)
    monkeypatch.setattr(gateway, "upload", lambda *_: (_ for _ in ()).throw(GatewayError("unknown")))
    runner.run_once()
    assert gateway.outcome("behance", task_id)["status"] == "reconciling"
    actions = []
    def invalid_reconcile(source, action, args):
        actions.append(action)
        assert action == "reconcile"
        return {"task_id": task_id, "status": "ready", "generation": 2, "receipt": {}}
    monkeypatch.setattr(gateway, "task", invalid_reconcile)
    for _ in range(2):
        CollectorPipeline(spool, gateway, download).run_once()
    assert actions == ["reconcile"] and len(calls) == 1
    row, = spool.rows()
    assert row["error"] == "receipt_mismatch" and spool.cached(row) == image(1)


def test_hard_crash_upload_waits_then_new_source_lease_fences_old_context(env, tmp_path, monkeypatch):
    app, client, clock, leases, gateway, spool, calls, download = setup(env, tmp_path)
    pipeline = CollectorPipeline(spool, gateway, download)
    task_id = add(pipeline)
    original = gateway.upload
    captured = []
    class Crash(BaseException):
        pass
    def crash(*args):
        captured.append(args[-1]); raise Crash()
    monkeypatch.setattr(gateway, "upload", crash)
    with pytest.raises(Crash):
        pipeline.run_once()
    assert gateway.outcome("behance", task_id)["status"] == "uploading"
    monkeypatch.setattr(gateway, "upload", original)
    CollectorPipeline(Spool(spool.root, min_free=0), gateway, download).run_once()
    assert gateway.outcome("behance", task_id)["status"] == "uploading"
    clock[0] += local_agent.LEASE_SECONDS + 1
    leases["behance"] = client.post(BASE + "/local-agent/behance/claim", json={}).json()
    assert leases["behance"]["should_run"]
    CollectorPipeline(Spool(spool.root, min_free=0), gateway, download).run_once()
    assert gateway.outcome("behance", task_id)["status"] == "committed"
    assert len(calls) == 1
    with pytest.raises(GatewayError):
        original("behance", metadata(), image(1), captured[0])
    assert progress(app.state.store)["new_unique_images"] == 1


def test_corrupt_cache_blocks_without_downloading_or_import(env, tmp_path):
    app, _, _, _, gateway, spool, calls, download = setup(env, tmp_path)
    pipeline = CollectorPipeline(spool, gateway, download)
    task_id = add(pipeline)
    spool.reserve(task_id); spool.write(task_id, [image(1)])
    spool.file(task_id).write_bytes(b"corruption")
    pipeline.run_once()
    assert calls == [] and progress(app.state.store)["new_unique_images"] == 0
    with spool.db() as db:
        assert db.execute("SELECT state FROM jobs").fetchone()[0] == "blocked"


def test_disk_backpressure_no_claim_download_then_resume(env, tmp_path, monkeypatch):
    _, _, _, _, gateway, spool, calls, download = setup(env, tmp_path)
    pipeline = CollectorPipeline(spool, gateway, download)
    task_id = add(pipeline)
    spool.min_free = 10**18
    assert pipeline.run_once()["wait_reason"] == "disk_backpressure"
    assert calls == [] and gateway.outcome("behance", task_id)["status"] == "ready"
    spool.min_free = 0
    assert pipeline.run_once()["wait_reason"] is None
    assert len(calls) == 1


def test_pause_blocks_new_work_and_preserves_registered_task(env, tmp_path):
    _, _, _, _, gateway, spool, calls, download = setup(env, tmp_path)
    pipeline = CollectorPipeline(spool, gateway, download)
    task_id = add(pipeline)
    pipeline.pause(); pipeline.run_once()
    assert calls == [] and gateway.outcome("behance", task_id)["status"] == "ready"
    CollectorPipeline(spool, gateway, download).run_once()
    assert len(calls) == 1


def test_source_round_robin_and_bounded_download_upload_overlap(env, tmp_path):
    _, client, _, leases, gateway, spool, _, _ = setup(env, tmp_path)
    leases["huaban"] = start(client, "huaban")
    order, overlap = [], []
    upload_started, second_download = threading.Event(), threading.Event()
    original = gateway.upload
    def upload(*args):
        upload_started.set()
        assert second_download.wait(3)
        return original(*args)
    gateway.upload = upload
    def download(candidate):
        order.append(candidate["meta"]["source_id"])
        if len(order) == 2:
            assert upload_started.wait(3)
            overlap.append(True); second_download.set()
        yield image(1)
    pipeline = CollectorPipeline(spool, gateway, download, downloads=1, uploads=1, queue_size=1)
    add(pipeline, "behance", 1); add(pipeline, "behance", 2); add(pipeline, "huaban", 1)
    pipeline.run_once()
    assert order == ["behance", "huaban", "behance"] and overlap == [True]


def test_oversized_and_partial_download_never_uploaded(env, tmp_path):
    app, _, _, _, gateway, spool, _, _ = setup(env, tmp_path)
    pipeline = CollectorPipeline(spool, gateway, lambda candidate: iter([b"x" * MAX_IMAGE, b"x"]))
    add(pipeline); pipeline.run_once()
    assert not list(spool.root.glob("*.part"))
    assert progress(app.state.store)["new_unique_images"] == 0


def test_spool_long_path_preserves_download_across_restart(tmp_path):
    root = tmp_path
    while len(str(root / ("0" * 64 + ".part"))) < 280:
        root /= "nested-collector-path"
    task = "original-task"
    data = b"fixture data that must survive restart"
    spool = Spool(root)
    spool.enqueue(task, "behance", {})
    with spool.runner():
        assert spool.write(task, [data]) == data
    reopened = Spool(root)
    with reopened.runner():
        row, = reopened.rows()
        assert row["task_id"] == task and reopened.cached(row) == data
        assert not list(reopened.root.glob("*.part"))


def test_spool_lock_path_and_atomic_reservation(tmp_path):
    spool = Spool(tmp_path / "private", max_bytes=MAX_IMAGE, min_free=0)
    spool.enqueue("../outside", "behance", {})
    spool.enqueue("b", "behance", {})
    assert spool.file("../outside").parent == spool.root
    with spool.runner():
        with pytest.raises(Backpressure):
            with Spool(spool.root, min_free=0).runner():
                pass
        spool.reserve("../outside")
        with pytest.raises(Backpressure, match="^spool_capacity$"):
            spool.reserve("b")
    with spool.runner():
        spool.reserve("b")


def test_executor_adapter_uses_reader_factory_existing_meta_and_receipts(env, tmp_path):
    app, client, _, leases, _, spool, _, _ = setup(env, tmp_path)
    readers = []
    @contextmanager
    def factory(source):
        readers.append(source)
        class Reader:
            def image(self, candidate):
                assert candidate["basis"] == "project-detail"
                return image(1)
        yield Reader()
    result = drain_source_candidates(spool, client, "behance", leases["behance"],
        [{"meta": metadata(), "image_identity": "stable:1"}], factory, max_images=1)
    assert result["remaining"] == 0 and readers == ["behance"]
    assert progress(app.state.store)["new_unique_images"] == 1


def test_hard_concurrency_limits_across_sources(env, tmp_path):
    _, client, _, leases, gateway, spool, _, _ = setup(env, tmp_path)
    leases["huaban"] = start(client, "huaban")
    lock, barrier = threading.Lock(), threading.Barrier(4)
    live = {"all": 0, "behance": 0, "huaban": 0, "uploads": 0}
    peak = dict(live)
    def download(candidate):
        source = candidate["meta"]["source_id"]
        with lock:
            live["all"] += 1; live[source] += 1
            for key in live: peak[key] = max(peak[key], live[key])
        try:
            barrier.wait(timeout=5)
            yield image(1)
        finally:
            with lock:
                live["all"] -= 1; live[source] -= 1
    upload_barrier = threading.Barrier(2)
    original = gateway.upload
    def upload(*args):
        with lock:
            live["uploads"] += 1; peak["uploads"] = max(peak["uploads"], live["uploads"])
        try:
            upload_barrier.wait(timeout=5)
            return original(*args)
        finally:
            with lock: live["uploads"] -= 1
    gateway.upload = upload
    pipeline = CollectorPipeline(spool, gateway, download, downloads=4, uploads=2, per_source=2, queue_size=4)
    for source in ("behance", "huaban"):
        for n in (1, 2): add(pipeline, source, n)
    assert pipeline.run_once()["remaining"] == 0
    assert peak == {"all": 4, "behance": 2, "huaban": 2, "uploads": 2}


def test_499_to_500_concurrent_uploads_keep_original_quota_authority(env, tmp_path):
    from datetime import datetime, timezone
    app, _, clock, _, gateway, spool, _, _ = setup(env, tmp_path)
    store = app.state.store
    at = datetime.fromtimestamp(clock[0], timezone.utc).isoformat()
    with store.db() as db:
        for n in range(499):
            value = {"id": "baseline-" + str(n), "sha256": hashlib.sha256(str(n).encode()).hexdigest(),
                     "source_id": "behance", "project_id": "historical", "revision": 1, "status": "pending"}
            db.execute("INSERT INTO assets VALUES(?,?,'pending',1,?)", (value["id"], json.dumps(value), at))
    assert progress(store)["new_unique_images"] == 499
    def download(candidate):
        yield image(int(candidate["image_identity"].split(":")[1]))
    pipeline = CollectorPipeline(spool, gateway, download, downloads=2, uploads=2, per_source=2)
    for n in (1, 2):
        pipeline.enqueue("behance", meta=metadata("behance", n), image_identity="module:" + str(n))
    pipeline.run_once()
    assert progress(store)["new_unique_images"] == 500
    with store.db() as db:
        assert db.execute("SELECT count(*) FROM collection_task_receipts").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM project_case_members").fetchone()[0] == 1


def test_pipeline_store_task_failure_rolls_back_all_business_rows(env, tmp_path, monkeypatch):
    from omnisignal.workbench import collection_tasks
    from omnisignal.workbench.store import Conflict
    app, _, _, _, gateway, spool, _, download = setup(env, tmp_path)
    pipeline = CollectorPipeline(spool, gateway, download)
    task_id = add(pipeline)
    original = collection_tasks.commit_import
    def fail(*args, **kwargs):
        original(*args, **kwargs)
        raise Conflict("synthetic_commit_failure")
    monkeypatch.setattr(collection_tasks, "commit_import", fail)
    pipeline.run_once()
    with app.state.store.db() as db:
        for table in ("assets", "project_case_members", "project_occurrences", "collection_task_receipts", "local_collection_imports"):
            assert db.execute("SELECT count(*) FROM " + table).fetchone()[0] == 0
    assert progress(app.state.store)["new_unique_images"] == 0
    assert gateway.outcome("behance", task_id)["receipt"] is None
    assert spool.rows()[0]["state"] == "unknown"


def test_query_outage_preserves_unknown_without_retry_or_deleting_file(env, tmp_path, monkeypatch):
    _, _, _, _, gateway, spool, calls, download = setup(env, tmp_path)
    pipeline = CollectorPipeline(spool, gateway, download)
    task_id = add(pipeline)
    monkeypatch.setattr(gateway, "upload", lambda *args: (_ for _ in ()).throw(GatewayError("unknown")))
    pipeline.run_once()
    monkeypatch.setattr(gateway, "outcome", lambda *args: (_ for _ in ()).throw(GatewayError("query_unavailable")))
    pipeline.run_once()
    assert len(calls) == 1 and spool.file(task_id).exists()
    assert spool.rows()[0]["state"] == "unknown"


def test_restart_recovers_fsynced_part_after_digest_checkpoint(env, tmp_path):
    _, _, _, _, gateway, spool, calls, download = setup(env, tmp_path)
    pipeline = CollectorPipeline(spool, gateway, download)
    task_id = add(pipeline)
    data = image(1)
    spool.update(task_id, sha=hashlib.sha256(data).hexdigest(), size=len(data))
    spool.file(task_id, ".part").write_bytes(data)
    pipeline.run_once()
    assert calls == [] and gateway.outcome("behance", task_id)["status"] == "committed"


@pytest.mark.parametrize("name", ["spool.sqlite3", "spool.sqlite3-wal", "spool.sqlite3-shm", "spool.sqlite3-journal", "runner.lock"])
def test_spool_internal_symlinks_rejected_without_touching_target(tmp_path, name):
    target = tmp_path / "outside"
    target.write_bytes(b"untouched")
    root = tmp_path / "spool"; root.mkdir()
    path = root / name
    try:
        path.symlink_to(target)
    except OSError:
        pytest.skip("host does not permit symlink fixture")
    with pytest.raises(Backpressure):
        spool = Spool(root, min_free=0)
        with spool.runner():
            pass
    assert target.read_bytes() == b"untouched"


def test_decodable_but_too_small_image_fails_before_upload(env, tmp_path):
    import io
    from PIL import Image
    _, _, _, _, gateway, spool, _, _ = setup(env, tmp_path)
    stream = io.BytesIO(); Image.new("RGB", (16, 16)).save(stream, "PNG")
    pipeline = CollectorPipeline(spool, gateway, lambda candidate: [stream.getvalue()])
    task_id = add(pipeline)
    result = pipeline.run_once()
    assert result["states"]["blocked"] == 1
    assert gateway.outcome("behance", task_id)["status"] == "failed"
    assert gateway.outcome("behance", task_id)["receipt"] is None


def test_actual_process_exit_between_digest_and_rename_recovers_bytes(tmp_path):
    import os
    from pathlib import Path
    import subprocess
    import sys
    root = tmp_path / "crash-spool"
    code = """import os,sys
from omnisignal.workbench.collector_spool import Spool
s=Spool(sys.argv[1],min_free=0)
s.enqueue('task','behance',{})
s.reserve('task')
os.replace=lambda *args: os._exit(72)
s.write('task',[b'fsynced-test-bytes'])
"""
    child_env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    result = subprocess.run([sys.executable, "-c", code, str(root)], env=child_env, capture_output=True, timeout=15)
    assert result.returncode == 72, result.stderr.decode(errors="replace")
    spool = Spool(root, min_free=0)
    assert spool.file("task", ".part").exists() and not spool.file("task").exists()
    with spool.runner():
        assert spool.cached(spool.rows()[0]) == b"fsynced-test-bytes"
    assert not spool.file("task", ".part").exists()


@pytest.mark.parametrize("width,expected", [(64, "done"), (65, "blocked")])
def test_huaban_adapter_preserves_observed_fields_into_real_public_reader(env, tmp_path, width, expected):
    from omnisignal.workbench.automatic_sources import PublicReader
    app, client, _, _, _, spool, _, _ = setup(env, tmp_path)
    lease = start(client, "huaban")
    meta = metadata("huaban")
    observed = {"url": meta["source_image_url"], "basis": "project-detail",
                "declared_width": width, "declared_height": 64, "declared_type": "image/png"}
    seen, downloaded = [], []
    @contextmanager
    def factory(source):
        # Real PublicReader.image and its Huaban dimension/type validation;
        # only network transport replaced with a controlled synthetic PNG.
        reader = PublicReader(source, client=object())
        reader._get = lambda url, limit, **kwargs: downloaded.append(url) or image(1)
        original = reader.image
        def capture(candidate):
            seen.append(dict(candidate))
            return original(candidate)
        reader.image = capture
        yield reader
    result = drain_source_candidates(spool, client, "huaban", lease,
        [{"meta": meta, "image_identity": "huaban:observed", "image_candidate": observed}], factory, max_images=1)
    assert seen == [observed] and downloaded == [observed["url"]]
    assert result["states"] == {expected: 1}
    assert progress(app.state.store)["new_unique_images"] == (1 if expected == "done" else 0)
    with spool.db() as db:
        row = db.execute("SELECT candidate,error FROM jobs").fetchone()
        assert json.loads(row["candidate"])["image_candidate"] == observed
        if expected == "blocked":
            assert row["error"] == "invalid_image"


@pytest.mark.parametrize("change", [{"url": "https://gd-hbimg.huaban.com/other.png"}, {"cookie": "not-allowed"}, {"declared_width": None}])
def test_observed_image_candidate_rejected_before_registration(env, tmp_path, change):
    app, _, _, _, gateway, spool, _, download = setup(env, tmp_path)
    pipeline = CollectorPipeline(spool, gateway, download)
    meta = metadata()
    observed = {"url": meta["source_image_url"], "basis": "project-detail", **change}
    with pytest.raises(ValueError):
        pipeline.enqueue("behance", meta=meta, image_identity="invalid", image_candidate=observed)
    with app.state.store.db() as db:
        assert db.execute("SELECT count(*) FROM collection_tasks").fetchone()[0] == 0


def test_huaban_missing_observed_dimensions_never_guessed(env, tmp_path):
    _, _, _, _, gateway, spool, _, download = setup(env, tmp_path)
    with pytest.raises(ValueError, match="observed_image_candidate_required"):
        CollectorPipeline(spool, gateway, download).enqueue("huaban", meta=metadata("huaban"), image_identity="pin:1")


@pytest.mark.parametrize('code,expected', [('access_denied','access_denied'),('source_network_error','source_network_error'),('unknown with private body','source_access_or_validation_failure')])
def test_source_access_error_is_not_spool_corruption(env, tmp_path, code, expected):
    from omnisignal.workbench.automatic_sources import SourceFailure
    _, _, _, _, gateway, spool, _, _ = setup(env, tmp_path)
    def denied(candidate):
        raise SourceFailure(code)
    pipeline = CollectorPipeline(spool, gateway, denied)
    task_id = add(pipeline)
    assert pipeline.run_once()["states"] == {"pending" if code=='source_network_error' else "blocked": 1}
    with spool.db() as db:
        assert db.execute("SELECT error FROM jobs").fetchone()[0] == expected
    assert gateway.outcome("behance", task_id)["status"] == ("downloading" if code=='source_network_error' else "failed")


def test_preupload_transport_retry_waits_for_expiry_and_stops_after_three(env,tmp_path):
    from omnisignal.workbench.automatic_sources import SourceFailure
    app,client,clock,leases,gateway,spool,calls,_=setup(env,tmp_path)
    def broken(candidate):
        calls.append('download');raise SourceFailure('source_network_error')
    pipeline=CollectorPipeline(spool,gateway,broken)
    task=add(pipeline)
    pipeline.run_once();pipeline.run_once()
    assert len(calls)==1 and gateway.outcome('behance',task)['receipt'] is None
    for _ in range(2):
        clock[0]+=601
        leases['behance']=start(client)
        pipeline.run_once()
    assert len(calls)==3 and spool.counts()=={'blocked':1}
    assert gateway.outcome('behance',task)['status']=='failed'
    clock[0]+=601;leases['behance']=start(client);pipeline.run_once()
    assert len(calls)==3 and gateway.outcome('behance',task)['receipt'] is None


def test_preupload_transport_retry_can_recover_without_charging_twice(env,tmp_path):
    from omnisignal.workbench.automatic_sources import SourceFailure
    app,client,clock,leases,gateway,spool,calls,_=setup(env,tmp_path)
    def once(candidate):
        calls.append('download')
        if len(calls)==1:raise SourceFailure('source_network_error')
        yield image(1)
    pipeline=CollectorPipeline(spool,gateway,once);task=add(pipeline)
    pipeline.run_once();clock[0]+=601;leases['behance']=start(client);pipeline.run_once()
    assert spool.counts()=={'done':1} and len(calls)==2
    assert progress(app.state.store)['new_unique_images']==1
    assert gateway.outcome('behance',task)['receipt']['created'] is True
