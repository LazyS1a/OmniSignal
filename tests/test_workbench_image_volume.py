from contextlib import contextmanager
import io
import hashlib

import pytest
from PIL import Image

from omnisignal.knowledge.resource_control import ResourceBlocked
from omnisignal.workbench import image_storage as storage
from omnisignal.workbench.backup_snapshot import backup
from omnisignal.workbench.resource_execution import decision
from omnisignal.workbench.store import Conflict, Store

UUID = "303b1717-735d-4356-9408-876d5a95a7da"


def add(store, color):
    stream = io.BytesIO()
    Image.new("RGB", (160, 160), color).save(stream, "PNG")
    return store.import_asset({"source_url": "https://example.org/test", "title": "image"},
                              stream.getvalue(), deduplicate_images=True)


@pytest.mark.parametrize("registered", [False, True])
@pytest.mark.parametrize("location", ["legacy", "volume"])
def test_import_refuses_same_size_corruption_without_recording_success(tmp_path, monkeypatch, registered, location):
    store = Store(tmp_path / "workbench")
    directory = store.images
    if location == "volume":
        directory = store.root / storage.MOUNT
        directory.mkdir()
        monkeypatch.setenv(storage.VOLUME_ENV, UUID)
        @contextmanager
        def mounted(legacy, expected):
            yield directory
        monkeypatch.setattr(storage, "checked_volume", mounted)
        monkeypatch.setattr(storage, "_sync_directory", lambda _: None)
    payload = io.BytesIO()
    Image.new("RGB", (160, 160), "blue").save(payload, "PNG")
    content = payload.getvalue()
    meta = {"source_url": "https://example.org/a", "title": "fixture"}
    if registered:
        store.import_asset(meta, content, deduplicate_images=True)
    file = directory / (hashlib.sha256(content).hexdigest() + ".png")
    bad = bytes([content[0] ^ 1]) + content[1:]
    file.write_bytes(bad)
    with pytest.raises(Conflict, match="stored_original_sha_mismatch"):
        store.import_asset({**meta, "source_url": "https://example.org/b"}, content, deduplicate_images=True)
    assert file.read_bytes() == bad
    with store.db() as db:
        assert db.execute("SELECT COUNT(*) FROM assets").fetchone()[0] == int(registered)
        assert db.execute("SELECT COUNT(*) FROM audit WHERE action='import'").fetchone()[0] == int(registered)
        assert db.execute("SELECT COUNT(*) FROM collection_task_receipts").fetchone()[0] == 0


def test_absent_mount_preserves_legacy_reads_and_rejects_new_writes(tmp_path, monkeypatch):
    store = Store(tmp_path)
    old = add(store, "blue")
    before = sorted(store.images.iterdir())
    monkeypatch.setenv(storage.VOLUME_ENV, UUID)
    (tmp_path / storage.MOUNT).mkdir()
    (tmp_path / storage.MOUNT / storage.MARKER).write_text(UUID)
    assert storage.image_path(store.images, old["thumbnail_file"]).is_file()
    assert not add(store, "blue")["created"]
    assert decision(store, "collection", "cloud")["reason_code"] == "image_data_volume_unavailable"
    with pytest.raises(ResourceBlocked, match="image_data_volume_unavailable"):
        add(store, "red")
    assert sorted(store.images.iterdir()) == before
    with store.db() as db:
        assert db.execute("SELECT count(*) FROM assets").fetchone()[0] == 1


def test_image_workers_defer_before_claim_and_resume_after_memory_cooldown(tmp_path, monkeypatch):
    from omnisignal.knowledge import resource_control
    from omnisignal.workbench.pipeline_control import admission_allowed
    store = Store(tmp_path)
    mib = 2**20
    monkeypatch.setattr(resource_control, "_memory", lambda: (768*mib, 750*mib, 18*mib, "cgroup_v2"))
    for stage in ("collection", "analysis"):
        assert not admission_allowed(store, stage)
        assert decision(store, stage, stage)["reason_code"] == "memory_headroom"
    monkeypatch.setattr(resource_control, "_memory", lambda: (768*mib, 400*mib, 368*mib, "cgroup_v2"))
    clock = [1004.0]
    monkeypatch.setattr(resource_control.time, "time", lambda: clock[0])
    resource_control._write_state(store.root, {"reason": "memory_headroom_low", "blocked_at": 990.0,
                                              "healthy_since": 1000.0})
    assert decision(store, "collection", "cloud")["reason_code"] == "resource_recovery_cooldown"
    clock[0] = 1031.0
    assert admission_allowed(store, "collection") and admission_allowed(store, "analysis")


def test_store_and_portable_backup_read_both_roots(tmp_path, monkeypatch):
    store = Store(tmp_path / "workbench")
    old = add(store, "blue")
    data = store.root / storage.MOUNT
    data.mkdir()
    @contextmanager
    def checked(legacy, expected):
        assert legacy.samefile(store.images) and expected == UUID
        yield data
    monkeypatch.setenv(storage.VOLUME_ENV, UUID)
    monkeypatch.setattr(storage, "checked_volume", checked)
    # Windows has no directory fsync. Real mount/dirfd tests run on Linux.
    if __import__("os").name == "nt":
        monkeypatch.setattr(storage, "_sync_directory", lambda directory: None)
    new = add(store, "red")
    assert not add(store, "blue")["created"] and not add(store, "red")["created"]
    saved = backup(store.root, tmp_path / "backup")
    for asset, location in ((old, store.images), (new, data)):
        for key in ("image_file", "thumbnail_file"):
            path = location / asset[key]
            assert storage.image_path(store.images, asset[key]) == path
            assert (saved / "images" / asset[key]).read_bytes() == path.read_bytes()
    assert len(list(data.iterdir())) == len(list(store.images.iterdir())) == 2
