"""Isolated SQLite ledger tests; no sites, model, production data or workers."""
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import threading

import pytest

from omnisignal.workbench import collection_tasks as tasks, local_agent
from omnisignal.workbench.store import Conflict, Store


NOW = 1800000000.0
IMAGE_SHA = hashlib.sha256(b"synthetic-image-a").hexdigest()


@pytest.mark.parametrize("level,key,bad", [
    ("outer", "task_id", "other"), ("outer", "generation", True), ("outer", "receipt", None),
    ("outer", "status", "ready"), ("outer", "ever_upload_started", False),
    ("inner", "task_id", "other"), ("inner", "source_id", "huaban"),
    ("inner", "owner_kind", "plan_run"), ("inner", "generation", 2), ("inner", "generation", True),
    ("inner", "asset_id", " "), ("inner", "image_sha", "invalid"), ("inner", "created", 1),
    ("inner", "created", False),
])
def test_contradictory_receipt_is_not_import_evidence(level, key, bad):
    receipt = {"task_id": "task", "generation": 1, "created": True, "asset_id": "asset",
               "image_sha": IMAGE_SHA, "owner_kind": "source_lease", "source_id": "behance"}
    outcome = {"task_id": "task", "generation": 1, "status": "committed", "receipt": receipt}
    (outcome if level == "outer" else receipt)[key] = bad
    with pytest.raises(tasks.ReceiptMismatch):
        tasks.confirmed_import(outcome, "task", "behance", IMAGE_SHA)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.delenv("OMNISIGNAL_WORKBENCH_COLLECTION_DAILY_IMAGES", raising=False)
    monkeypatch.delenv("OMNISIGNAL_WORKBENCH_COLLECTION_SOURCE_QUOTAS", raising=False)
    store = Store(tmp_path / "isolated", clock=lambda: NOW, recover_publications=False)
    with store.db() as db:
        tasks.initialize_schema(db)
    local_agent.control(store, "behance", {"enabled": True, "expected_revision": 1}, "operator")
    lease = local_agent.claim(store, "behance", {}, "operator")
    assert lease["should_run"]
    owner = {"kind": "source_lease", "source_id": "behance", "run_id": lease["run_id"], "actor": "operator"}
    return store, owner, lease


@contextmanager
def tx(store):
    with store.db() as db:
        db.execute("BEGIN IMMEDIATE")
        yield db


def ready(store, owner, *, image="module:1", project="project-1"):
    with tx(store) as db:
        return tasks.register(db, owner, project_id=project, image_identity=image, at=NOW)


def claimed(store, owner, **kwargs):
    row = ready(store, owner, **kwargs)
    with tx(store) as db:
        return tasks.claim(db, row["id"], owner, expected_generation=row["generation"], at=NOW)


def uploading(store, owner, *, image="module:1", sha=IMAGE_SHA):
    context = claimed(store, owner, image=image)
    with tx(store) as db:
        for stage in ("downloading", "validating", "staged", "uploading"):
            args = {"image_sha": sha, "byte_count": 128} if stage == "staged" else {}
            tasks.checkpoint(db, context, owner, stage=stage, at=NOW, **args)
    return context


def insert_asset(db, *, asset_id="asset-a", sha=IMAGE_SHA):
    document = {"id": asset_id, "sha256": sha, "source_id": "behance", "project_id": "project-1"}
    db.execute("INSERT INTO assets VALUES(?,?,'pending',1,'2027-01-15T08:00:00+00:00')",
               (asset_id, json.dumps(document)))


def insert_legacy(db, owner, *, asset_id="asset-a", sha=IMAGE_SHA, created=True):
    db.execute("INSERT INTO local_collection_imports VALUES(?,?,?,?,?,?)",
               (owner["run_id"], sha, owner["source_id"], asset_id, int(created), "synthetic"))


def complete(db, context, owner, *, asset_id="asset-a", sha=IMAGE_SHA, created=True, at=NOW):
    return tasks.commit_import(db, context, owner, asset_id=asset_id, image_sha=sha, created=created, at=at)


def test_schema_additive_repeatable_and_does_not_commit(env):
    store, owner, _ = env
    with store.db() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("INSERT INTO meta VALUES('rollback-sentinel','yes')")
        tasks.initialize_schema(db)
        tasks.initialize_schema(db)
        assert db.in_transaction
        db.rollback()
    with store.db() as db:
        assert db.execute("SELECT value FROM meta WHERE key='rollback-sentinel'").fetchone() is None
        assert local_agent._read(db, owner["source_id"])["enabled"]


def test_mutations_require_caller_transaction(env):
    store, owner, _ = env
    with store.db() as db, pytest.raises(Conflict, match="transaction_required"):
        tasks.register(db, owner, project_id="p", image_identity="i", at=NOW)


def test_idempotent_identity_and_content_version(env):
    store, owner, _ = env
    first = ready(store, owner)
    assert ready(store, owner)["id"] == first["id"]
    assert ready(store, owner, project="other")["id"] != first["id"]
    with tx(store) as db:
        newer = tasks.register(db, owner, project_id="project-1", image_identity="module:1",
                               content_version="v2", at=NOW)
        assert newer["id"] != first["id"]
        assert db.execute("SELECT count(*) FROM collection_tasks").fetchone()[0] == 3
        assert db.execute("SELECT count(*) FROM collection_task_events").fetchone()[0] == 3


@pytest.mark.parametrize("change", [{"kind": "fake"}, {"source_id": "potw"}, {"run_id": "fake"},
                                    {"actor": "intruder"}, {"active": True}])
def test_owner_must_be_real_binding(env, change):
    store, owner, _ = env
    with tx(store) as db, pytest.raises(Conflict):
        tasks.register(db, {**owner, **change}, project_id="p", image_identity="i", at=NOW)


def test_competing_sqlite_connections_claim_once(env):
    store, owner, _ = env
    row = ready(store, owner)
    gate = threading.Barrier(2)

    def attempt():
        gate.wait(timeout=5)
        try:
            with tx(store) as db:
                return tasks.claim(db, row["id"], owner, expected_generation=0, at=NOW)
        except Conflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: attempt(), range(2)))
    assert sum(x is not None for x in results) == 1
    with store.db() as db:
        value = tasks.get_task(db, row["id"], owner)
        assert value["generation"] == value["attempt"] == 1
        assert "token_hash" not in value


@pytest.mark.parametrize("stage", ["staged", "uploading", "committed", "ready"])
def test_cannot_skip_pipeline_stages(env, stage):
    store, owner, _ = env
    context = claimed(store, owner)
    with tx(store) as db, pytest.raises(Conflict, match="transition"):
        tasks.checkpoint(db, context, owner, stage=stage, at=NOW)


def test_staged_must_include_bounded_validated_image(env):
    store, owner, _ = env
    context = claimed(store, owner)
    with tx(store) as db:
        for stage in ("downloading", "validating"):
            tasks.checkpoint(db, context, owner, stage=stage, at=NOW)
    for sha, size in [("invalid", 100), (IMAGE_SHA, 0), (IMAGE_SHA, True), (IMAGE_SHA, 10 * 1024 * 1024 + 1)]:
        with tx(store) as db, pytest.raises(Conflict, match="invalid_task_image"):
            tasks.checkpoint(db, context, owner, stage="staged", at=NOW, image_sha=sha, byte_count=size)


def test_commit_and_legacy_receipt_same_transaction_idempotent(env):
    store, owner, _ = env
    context = uploading(store, owner)
    with tx(store) as db:
        insert_asset(db)
        insert_legacy(db, owner)
        receipt = complete(db, context, owner)
        assert receipt["created"] is True
        # A duplicate HTTP import sees created=False; original receipt stays true.
        assert complete(db, context, owner, created=False) == receipt
    with store.db() as db:
        value = tasks.outcome(db, context["task_id"], owner)
        assert value["status"] == "committed"
        assert db.execute("SELECT count(*) FROM collection_task_receipts").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM collection_task_events WHERE action='committed'").fetchone()[0] == 1


def test_duplicate_task_keeps_relationship_without_new_asset_or_quota(env):
    store, owner, _ = env
    a = uploading(store, owner)
    b = uploading(store, owner, image="module:2")
    with tx(store) as db:
        insert_asset(db)
        insert_legacy(db, owner)
        complete(db, a, owner)
        assert complete(db, b, owner, created=False)["created"] is False
    with store.db() as db:
        assert tasks.outcome(db, b["task_id"], owner)["status"] == "duplicate"
        assert db.execute("SELECT count(*) FROM assets").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM local_collection_imports").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM collection_task_receipts").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM usage").fetchone()[0] == 0


def test_failed_commit_rolls_back_asset_and_legacy_receipt(env):
    store, owner, _ = env
    context = uploading(store, owner)
    bad = {**context, "token": "stale-token"}
    with pytest.raises(Conflict, match="stale_task_context"):
        with tx(store) as db:
            insert_asset(db)
            insert_legacy(db, owner)
            complete(db, bad, owner)
    with store.db() as db:
        assert db.execute("SELECT count(*) FROM assets").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM local_collection_imports").fetchone()[0] == 0
        assert tasks.outcome(db, context["task_id"], owner)["status"] == "uploading"


def test_terminal_write_rolls_back_with_parent_transaction(env):
    store, owner, _ = env
    context = uploading(store, owner)
    with pytest.raises(RuntimeError):
        with tx(store) as db:
            insert_asset(db)
            insert_legacy(db, owner)
            complete(db, context, owner)
            raise RuntimeError("failure after task receipt")
    with store.db() as db:
        assert tasks.outcome(db, context["task_id"], owner)["receipt"] is None
        assert db.execute("SELECT count(*) FROM assets").fetchone()[0] == 0


def test_commit_requires_uploading_actual_asset_and_original_receipt(env):
    store, owner, _ = env
    context = uploading(store, owner)
    with tx(store) as db, pytest.raises(Conflict, match="asset_mismatch"):
        complete(db, context, owner)
    with tx(store) as db:
        insert_asset(db)
    with tx(store) as db, pytest.raises(Conflict, match="legacy_receipt_missing"):
        complete(db, context, owner)
    with tx(store) as db, pytest.raises(Conflict, match="image_mismatch"):
        complete(db, context, owner, sha="a" * 64)


def test_unknown_upload_is_not_ordinary_retry_and_old_token_fenced(env):
    store, owner, _ = env
    context = uploading(store, owner)
    for stage in ("failed", "cancelled", "claimed"):
        with tx(store) as db, pytest.raises(Conflict):
            tasks.checkpoint(db, context, owner, stage=stage, at=NOW)
    with tx(store) as db, pytest.raises(Conflict, match="not_claimable"):
        tasks.claim(db, context["task_id"], owner, expected_generation=1, at=NOW)
    with tx(store) as db, pytest.raises(Conflict, match="not_reconcilable"):
        tasks.reconcile(db, context["task_id"], owner, expected_generation=1, at=NOW)
    with tx(store) as db:
        tasks.checkpoint(db, context, owner, stage="reconciling", at=NOW)
        result = tasks.reconcile(db, context["task_id"], owner, expected_generation=1, at=NOW)
        assert result["generation"] == 2 and result["status"] == "ready"
    with pytest.raises(Conflict, match="stale_task_context"):
        with tx(store) as db:
            insert_asset(db)
            insert_legacy(db, owner)
            complete(db, context, owner)
    with tx(store) as db:
        new = tasks.claim(db, context["task_id"], owner, expected_generation=2, at=NOW)
        assert new["generation"] == 3 and new["token"] != context["token"]
        assert db.execute("SELECT count(*) FROM assets").fetchone()[0] == 0


def test_reconcile_does_not_repeat_committed_unknown_response(env):
    store, owner, _ = env
    context = uploading(store, owner)
    with tx(store) as db:
        insert_asset(db)
        insert_legacy(db, owner)
        first = complete(db, context, owner)
    with tx(store) as db:
        recovered = tasks.reconcile(db, context["task_id"], owner, expected_generation=1, at=NOW, reopen=False)
        assert recovered["receipt"] == first and recovered["generation"] == 1
    with tx(store) as db, pytest.raises(Conflict, match="not_claimable"):
        tasks.claim(db, context["task_id"], owner, expected_generation=1, at=NOW)


def test_memory_deferral_keeps_the_same_unconfirmed_upload(env):
    store, owner, _ = env
    context = uploading(store, owner)
    with tx(store) as db:
        tasks.checkpoint(db, context, owner, stage="reconciling", at=NOW)
        original = tasks.outcome(db, context["task_id"], owner)
        events = db.execute("SELECT count(*) FROM collection_task_events").fetchone()[0]
        for _ in range(3):
            assert tasks.reconcile(db, context["task_id"], owner, expected_generation=1, at=NOW,
                                   reopen=False) == original
        assert db.execute("SELECT count(*) FROM collection_task_events").fetchone()[0] == events
        assert original["generation"] == 1 and original["status"] == "reconciling"
        resumed = tasks.reconcile(db, context["task_id"], owner, expected_generation=1, at=NOW)
        assert resumed["generation"] == 2 and resumed["status"] == "ready"


def test_reconcile_rollback_does_not_revoke_original_generation(env):
    store, owner, _ = env
    context = uploading(store, owner)
    with tx(store) as db:
        tasks.checkpoint(db, context, owner, stage="reconciling", at=NOW)
    with pytest.raises(RuntimeError):
        with tx(store) as db:
            tasks.reconcile(db, context["task_id"], owner, expected_generation=1, at=NOW)
            raise RuntimeError("before commit")
    with store.db() as db:
        value = tasks.outcome(db, context["task_id"], owner)
        assert value["generation"] == 1 and value["status"] == "reconciling"


def test_expired_download_reclaims_but_expired_upload_must_reconcile(env):
    store, owner, _ = env
    context = claimed(store, owner)
    with tx(store) as db:
        # Keep source lease live, expire task only (e.g. source heartbeat).
        db.execute("UPDATE collection_tasks SET expires=? WHERE id=?", (NOW - 1, context["task_id"]))
        new = tasks.claim(db, context["task_id"], owner, expected_generation=1, at=NOW)
        assert new["generation"] == 2
    context2 = uploading(store, owner, image="module:2")
    with tx(store) as db:
        db.execute("UPDATE collection_tasks SET expires=? WHERE id=?", (NOW - 1, context2["task_id"]))
    with tx(store) as db, pytest.raises(Conflict, match="not_claimable"):
        tasks.claim(db, context2["task_id"], owner, expected_generation=1, at=NOW)
    with tx(store) as db:
        assert tasks.reconcile(db, context2["task_id"], owner, expected_generation=1, at=NOW)["status"] == "ready"


def test_paused_read_outcome_allowed_but_mutation_denied(env):
    store, owner, _ = env
    context = uploading(store, owner)
    state = local_agent.read(store, "behance")
    local_agent.control(store, "behance", {"enabled": False, "expected_revision": state["revision"]}, "operator")
    with store.db() as db:
        assert tasks.outcome(db, context["task_id"], owner)["status"] == "uploading"
    with tx(store) as db, pytest.raises(Conflict, match="paused"):
        tasks.reconcile(db, context["task_id"], owner, expected_generation=1, at=NOW)


def test_plan_run_is_separate_real_binding_and_not_source_lease(env):
    store, _, _ = env
    owner = {"kind": "plan_run", "source_id": "potw", "plan_id": "plan-1", "run_id": "run-1", "actor": "collector"}
    with tx(store) as db, pytest.raises(Conflict, match="run_mismatch"):
        tasks.register(db, owner, project_id="p", image_identity="i", at=NOW)
    with tx(store) as db:
        db.execute("INSERT INTO plans VALUES('plan-1',?,1,1,0,'run-1')", (json.dumps({"source_id": "potw"}),))
        db.execute("INSERT INTO runs(id,plan_id,status,started_at) VALUES('run-1','plan-1','running','synthetic')")
        row = tasks.register(db, owner, project_id="p", image_identity="i", at=NOW)
        context = tasks.claim(db, row["id"], owner, expected_generation=0, at=NOW)
        for stage in ("downloading", "validating", "staged", "uploading"):
            args = {"image_sha": IMAGE_SHA, "byte_count": 128} if stage == "staged" else {}
            tasks.checkpoint(db, context, owner, stage=stage, at=NOW, **args)
        insert_asset(db)
        assert complete(db, context, owner)["owner_kind"] == "plan_run"
    wrong = {"kind": "source_lease", "source_id": "potw", "run_id": "run-1", "actor": "collector"}
    with store.db() as db, pytest.raises(Conflict):
        tasks.outcome(db, row["id"], wrong)


def test_tokens_are_hashed_and_never_in_events(env):
    store, owner, _ = env
    context = claimed(store, owner)
    with store.db() as db:
        dump = "\n".join(db.iterdump())
        assert context["token"] not in dump
        assert hashlib.sha256(context["token"].encode()).hexdigest() in dump


def test_new_run_can_reconcile_expired_attempt_without_forging_old_owner(env):
    store, owner, _ = env
    context = uploading(store, owner)
    # Simulate the real control plane replacing an expired source lease.
    store.clock = lambda: NOW + 301
    next_lease = local_agent.claim(store, "behance", {}, "next-operator")
    assert next_lease["should_run"]
    next_owner = {**owner, "run_id": next_lease["run_id"], "actor": "next-operator"}
    with tx(store) as db:
        existing = tasks.register(db, next_owner, project_id="project-1", image_identity="module:1", at=store.clock())
        assert existing["id"] == context["task_id"]
        result = tasks.reconcile(db, context["task_id"], next_owner, expected_generation=1, at=store.clock())
        assert result["generation"] == 2
        new = tasks.claim(db, context["task_id"], next_owner, expected_generation=2, at=store.clock())
        assert new["generation"] == 3
        history = db.execute("SELECT run_id,actor FROM collection_task_events WHERE task_id=? ORDER BY id",
                             (context["task_id"],)).fetchall()
        assert history[0]["run_id"] == owner["run_id"]
        assert history[-1]["run_id"] == next_owner["run_id"]
    with tx(store) as db, pytest.raises(Conflict, match="owner_run_mismatch"):
        tasks.checkpoint(db, context, owner, stage="reconciling", at=store.clock())


def test_active_attempt_cannot_be_stolen_even_with_current_owner(env):
    store, owner, _ = env
    context = claimed(store, owner)
    with tx(store) as db, pytest.raises(Conflict, match="not_claimable"):
        tasks.claim(db, context["task_id"], owner, expected_generation=1, at=NOW + 1)
    with tx(store) as db, pytest.raises(Conflict, match="owner_expired"):
        tasks.checkpoint(db, context, owner, stage="downloading", at=NOW + 301)


def test_failed_task_does_not_block_different_image(env):
    store, owner, _ = env
    first = claimed(store, owner)
    with tx(store) as db:
        tasks.checkpoint(db, first, owner, stage="failed", at=NOW)
    second = uploading(store, owner, image="module:2")
    with tx(store) as db:
        insert_asset(db)
        insert_legacy(db, owner)
        assert complete(db, second, owner)["created"]
    with tx(store) as db, pytest.raises(Conflict, match="not_claimable"):
        tasks.claim(db, first["task_id"], owner, expected_generation=1, at=NOW)


def test_commit_races_unknown_upload_report_and_reconcile_atomically(env):
    store, owner, _ = env
    context = uploading(store, owner)
    barrier = threading.Barrier(2)

    def import_request():
        barrier.wait(timeout=5)
        try:
            with tx(store) as db:
                insert_asset(db)
                insert_legacy(db, owner)
                complete(db, context, owner)
            return "committed"
        except Conflict:
            return "rejected"

    def timeout_request():
        barrier.wait(timeout=5)
        with tx(store) as db:
            result = tasks.outcome(db, context["task_id"], owner)
            if result["receipt"] is not None:
                return tasks.reconcile(db, context["task_id"], owner, expected_generation=1, at=NOW)["status"]
            tasks.checkpoint(db, context, owner, stage="reconciling", at=NOW)
            return tasks.reconcile(db, context["task_id"], owner, expected_generation=1, at=NOW)["status"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        writer = pool.submit(import_request)
        reconciler = pool.submit(timeout_request)
        pair = writer.result(timeout=10), reconciler.result(timeout=10)
    assert pair in {("committed", "committed"), ("rejected", "ready")}
    with store.db() as db:
        result = tasks.outcome(db, context["task_id"], owner)
        expected = int(result["status"] == "committed")
        for table in ("assets", "local_collection_imports", "collection_task_receipts"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == expected


def test_staged_hash_cannot_silently_change_on_attempt_recovery(env):
    store, owner, _ = env
    context = uploading(store, owner)
    with tx(store) as db:
        tasks.checkpoint(db, context, owner, stage="reconciling", at=NOW)
        tasks.reconcile(db, context["task_id"], owner, expected_generation=1, at=NOW)
        new = tasks.claim(db, context["task_id"], owner, expected_generation=2, at=NOW)
        tasks.checkpoint(db, new, owner, stage="downloading", at=NOW)
        tasks.checkpoint(db, new, owner, stage="validating", at=NOW)
    with tx(store) as db, pytest.raises(Conflict, match="content_changed"):
        tasks.checkpoint(db, new, owner, stage="staged", image_sha="b" * 64, byte_count=128, at=NOW)
