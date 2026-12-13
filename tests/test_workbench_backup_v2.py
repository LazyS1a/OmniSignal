import hashlib
import json
import sqlite3
from contextlib import closing

import pytest

from omnisignal.knowledge import snapshot_v3
from omnisignal.workbench import backup_snapshot
from omnisignal.workbench.__main__ import backup, restore
from omnisignal.workbench.analysis import AnalysisService
from omnisignal.workbench.collector_spool import Spool
from omnisignal.workbench.library_publication import library_root
from omnisignal.workbench.pipeline_control import read_config
from omnisignal.workbench.store import Store
from test_snapshot_v3 import synthetic_inputs
from test_workbench_analysis import FakeProvider, prepared
from test_project_foundation_integration import env


@pytest.mark.parametrize("damage", ["missing", "wrong_bytes", "wrong_size"])
def test_missing_or_invalid_staged_bytes_reject_backup_and_incomplete_restore(tmp_path, damage):
    store = Store(tmp_path / "workbench")
    spool = Spool(store.root / "collector-spool" / ("1" * 64), min_free=0)
    spool.enqueue("stage", "behance", {})
    spool.write("stage", [b"staged original"])
    spool.update("stage", state="staged")
    snapshot = backup(store.root, tmp_path / "snapshot")
    staged = spool.file("stage")
    name = f"collector-spool/{spool.root.name}/{staged.name}"
    snapshot_blob = snapshot / name
    manifest = json.loads((snapshot / "manifest.json").read_bytes())
    if damage == "missing":
        staged.unlink()
        snapshot_blob.unlink()
        del manifest["files"][name]
    elif damage == "wrong_bytes":
        staged.write_bytes(b"staged replaced")
        snapshot_blob.write_bytes(staged.read_bytes())
        manifest["files"][name] = backup_snapshot.sha256_file(snapshot_blob)
    else:
        spool.update("stage", size=999)
        ledger = f"collector-spool/{spool.root.name}/{spool.path.name}"
        with closing(sqlite3.connect(snapshot / ledger)) as db, db:
            db.execute("UPDATE jobs SET size=999")
        manifest["files"][ledger] = backup_snapshot.sha256_file(snapshot / ledger)
    (snapshot / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="暂存任务"):
        backup(store.root, tmp_path / "bad-snapshot")
    with pytest.raises(ValueError, match="暂存任务"):
        restore(snapshot, tmp_path / "bad-restore")
    manifest["schema"] = 1
    (snapshot / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="暂存任务"):
        restore(snapshot, tmp_path / "bad-legacy-restore")
    assert not (tmp_path / "bad-snapshot").exists()
    assert not (tmp_path / "bad-restore").exists()


def test_restore_recovers_fsynced_part_and_preserves_pre_download_receipt_hold(tmp_path):
    store = Store(tmp_path / "workbench")
    folder = "collector-spool/" + "1" * 64
    spool = Spool(store.root / folder, min_free=0)
    spool.enqueue("stage", "behance", {})
    spool.write("stage", [b"recoverable part"])
    spool.file("stage").rename(spool.file("stage", ".part"))
    spool.update("stage", state="uploading")
    spool.enqueue("other", "behance", {})
    spool.hold_mismatched_receipt("other")
    root = restore(backup(store.root, tmp_path / "snapshot"), tmp_path / "restored")
    recovered = Spool(root / folder, min_free=0)
    with recovered.runner():
        stage, other = recovered.rows()
        assert recovered.cached(stage) == b"recoverable part"
        assert (other["state"], other["error"], other["sha"]) == ("unknown", "receipt_mismatch", None)


@pytest.mark.parametrize("damage", ["whole_ledger", "absent_row", "different_bytes"])
def test_cloud_checkpoint_requires_its_own_spool_row_and_bytes(tmp_path, monkeypatch, damage):
    from test_plan_pipeline import Fetcher, executor, process, start
    from omnisignal.workbench.collector_pipeline import GatewayError
    store = Store(tmp_path / "workbench", recover_publications=False)
    plan, run = start(store)
    worker = executor(store, plan, run, Fetcher())
    def disconnected(*args):
        raise GatewayError("unconfirmed_upload")
    monkeypatch.setattr(worker.gateway, "upload", disconnected)
    assert not process(worker, 1)["selected_candidates_acquired"]
    backup(store.root, tmp_path / "before")
    if damage == "whole_ledger":
        worker.spool.path.unlink()
    elif damage == "absent_row":
        with worker.spool.db() as db:
            db.execute("DELETE FROM jobs")
    else:
        row, = worker.spool.rows()
        worker.spool.write(row["task_id"], [b"self-consistent but not the image staged at the server"])
    with pytest.raises(ValueError, match="暂存"):
        backup(store.root, tmp_path / "broken")
    assert not (tmp_path / "broken").exists()


def test_committed_receipt_and_original_recover_upload_without_spooled_bytes(env, tmp_path):
    from test_project_foundation_integration import image, post_image, start, upload_context
    app, client, _ = env
    lease = start(client)
    context = upload_context(client, lease)
    assert post_image(client, lease, context=context).is_success
    task_id = context["task_id"]
    folder = "collector-spool/" + "a" * 64
    spool = Spool(app.state.store.root / folder, min_free=0)
    spool.enqueue(task_id, "behance", {})
    spool.update(task_id, state="unknown", sha=hashlib.sha256(image(1)).hexdigest(), size=len(image(1)))
    restored = restore(backup(app.state.store.root, tmp_path / "snapshot"), tmp_path / "restored")
    recovered = Spool(restored / folder, min_free=0)
    from omnisignal.workbench.collection_tasks import outcome
    with Store(restored, recover_publications=False).db() as db:
        owner = {"kind": "source_lease", "source_id": "behance", "actor": "operator", "run_id": lease["run_id"]}
        receipt = recovered.confirm_import(recovered.rows()[0], outcome(db, task_id, owner))
    assert receipt["created"] and recovered.counts() == {"done": 1}
    spool.update(task_id, size=1)
    with pytest.raises(ValueError, match="暂存任务"):
        backup(app.state.store.root, tmp_path / "length-conflict")


def test_restored_local_volume_verifies_scoped_snapshot_and_unknown_upload(tmp_path, monkeypatch):
    store = Store(tmp_path / "workbench")
    volumes = tmp_path / "publication-volume"
    monkeypatch.setenv("OMNISIGNAL_KNOWLEDGE_DIR", str(volumes))
    args = synthetic_inputs(tmp_path / "input")
    target = library_root(volumes, args["recipient"])
    marker = target / ".workbench" / "library-target.json"
    marker.parent.mkdir(parents=True)
    marker.write_text(json.dumps({"recipient": args["recipient"]}), encoding="utf-8")
    signed = snapshot_v3.publish_snapshot(**{**args, "root": target})
    snapshot_v3.publish_snapshot(**{**args, "root": volumes})
    (volumes / "private-key.pem").write_text("do not copy")
    (store.root / "login-owner.txt").write_text("do not copy")
    namespace = hashlib.sha256(b"plan").hexdigest()
    spool = Spool(store.root / "collector-spool" / namespace, min_free=0)
    spool.enqueue("image-task", "source", {"id": 1})
    spool.write("image-task", [b"upload awaiting receipt"])
    spool.update("image-task", state="unknown")

    snapshot = backup(store.root, tmp_path / "snapshot")
    recovered = restore(snapshot, tmp_path / "restored")
    assert not list(snapshot.rglob("*.pem")) and not list(snapshot.rglob("login-*.txt"))
    restored_target = library_root(recovered / "published", args["recipient"])
    manifest = snapshot_v3.read_manifest(restored_target, signed["release_id"],
                                         {args["key_id"]: args["private_key"].public_key()})
    records, images = snapshot_v3.snapshot_inventory(restored_target, manifest, verify_images=True)
    assert len(records) == len(args["records"]) and len(images) == 1
    assert snapshot_v3.read_snapshot_latest(recovered / "published")["release_id"] == signed["release_id"]
    assert (restored_target / "v3" / ".history.sqlite").is_file()
    restored_spool = Spool(recovered / "collector-spool" / namespace, min_free=0)
    row, = restored_spool.rows()
    assert row["state"] == "unknown" and restored_spool.cached(row) == b"upload awaiting receipt"
    with Store(recovered, recover_publications=False).db() as db:
        assert all(x["paused"] for x in read_config(db)["stages"].values())


def test_staged_analysis_replays_once_from_restored_database(prepared, tmp_path, monkeypatch):
    store, asset = prepared
    provider = FakeProvider()
    service = AnalysisService(store, provider)
    job = service.enqueue(asset["id"], asset["revision"], "fixture")
    monkeypatch.setattr(service, "_persist_journal", lambda *_: None)
    assert service.run_pending() is None
    assert service.journal.read(job["id"])["phase"] == "ready"
    snapshot = backup(store.root, tmp_path / "snapshot")
    recovered = Store(restore(snapshot, tmp_path / "restored"), recover_publications=False)
    resumed = AnalysisService(recovered, provider)
    assert resumed.recover_pending()[0]["status"] == "completed"
    assert resumed.recover_pending() == (None, False)
    with recovered.db() as db:
        assert db.execute("SELECT sum(used) FROM analysis_usage").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM audit WHERE action='analysis_completed'").fetchone()[0] == 1
    assert provider.calls == 1


@pytest.mark.parametrize("changed", ["workbench", "spool", "file"])
def test_unstable_source_never_exposes_snapshot(tmp_path, monkeypatch, changed):
    store = Store(tmp_path / "workbench")
    spool = Spool(store.root / "collector-spool" / ("2" * 64), min_free=0)
    spool.enqueue("image", "source", {})
    spool.write("image", [b"initial"])
    target = tmp_path / "snapshot"
    original = backup_snapshot.sha256_file
    def mutate(path):
        if changed == "workbench":
            with store.db() as db:
                db.execute("INSERT OR REPLACE INTO meta VALUES('backup-test', random())")
        elif changed == "spool":
            with spool.db() as db:
                db.execute("UPDATE jobs SET error=random()")
        else:
            with spool.file("image").open("ab") as out:
                out.write(b"x")
        return original(path)
    monkeypatch.setattr(backup_snapshot, "sha256_file", mutate)
    with pytest.raises(ValueError, match="备份期间数据变化"):
        backup(store.root, target)
    assert not target.exists() and not list(tmp_path.glob(".omni-backup-*"))


def test_outstanding_publication_candidate_blocks_local_snapshot(tmp_path, monkeypatch):
    store = Store(tmp_path / "workbench")
    volumes = tmp_path / "volume"
    monkeypatch.setenv("OMNISIGNAL_KNOWLEDGE_DIR", str(volumes))
    stage = volumes / "libraries" / ("1" * 24) / ".workbench" / "staging" / "candidate-1"
    stage.mkdir(parents=True)
    with pytest.raises(ValueError, match="发布候选"):
        backup(store.root, tmp_path / "snapshot")
    assert not (tmp_path / "snapshot").exists()


def test_legacy_image_name_and_missing_declared_file(prepared, tmp_path):
    store, asset = prepared
    path = store.images / "legacy project.PNG"
    (store.images / asset["image_file"]).rename(path)
    with store.db() as db:
        db.execute("UPDATE assets SET document=json_set(document,'$.image_file',?)", (path.name,))
    original = restore(backup(store.root, tmp_path / "good"), tmp_path / "restored")
    assert (original / "images" / path.name).read_bytes() == path.read_bytes()
    path.unlink()
    with pytest.raises(ValueError, match="备份引用"):
        backup(store.root, tmp_path / "broken")
    assert not (tmp_path / "broken").exists()


def test_old_manifest_restores_to_new_location(tmp_path):
    store = Store(tmp_path / "workbench")
    old = tmp_path / "old"
    old.mkdir()
    with store.db() as src, closing(sqlite3.connect(old / "workbench.sqlite3")) as dest:
        src.backup(dest)
    old.joinpath("manifest.json").write_text(json.dumps({"schema": 1, "files": {
        "workbench.sqlite3": backup_snapshot.sha256_file(old / "workbench.sqlite3")
    }}))
    assert (restore(old, tmp_path / "restored") / "workbench.sqlite3").exists()


def test_private_signing_key_misplaced_inside_included_files_is_never_copied(tmp_path, monkeypatch):
    store = Store(tmp_path / "workbench")
    misplaced = store.images / "mistaken-image.jpg"
    misplaced.write_bytes(b"synthetic key placeholder")
    monkeypatch.setenv("OMNISIGNAL_KNOWLEDGE_SIGNING_KEY_FILE", str(misplaced))
    with pytest.raises(ValueError, match="签名私钥"):
        backup(store.root, tmp_path / "snapshot")
    assert not (tmp_path / "snapshot").exists()


def test_database_release_requires_publication_volume(tmp_path, monkeypatch):
    store = Store(tmp_path / "workbench")
    store.record_release({"version": "fixture-1", "manifest_sha256": "d" * 64}, "test")
    monkeypatch.setenv("OMNISIGNAL_KNOWLEDGE_DIR", str(tmp_path / "missing-volume"))
    with pytest.raises(ValueError, match="备份引用"):
        backup(store.root, tmp_path / "snapshot")
    assert not (tmp_path / "snapshot").exists()
