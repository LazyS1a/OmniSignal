"""Real SQLite/task kernel tests; synthetic assets, no network or model calls."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import threading

import pytest

from omnisignal.workbench import collection_tasks as tasks, local_agent
from omnisignal.workbench.acquisition import progress, RESERVATION_ENV, SOURCE_QUOTA_ENV
from omnisignal.workbench.quota_admission import (
    SOURCES, ROLLOUT_TARGETS, admission_budget, check_claim, import_budget, inflight,
)
from omnisignal.workbench.store import Store, Conflict


@contextmanager
def tx(store):
    with store.db() as db:
        db.execute("BEGIN IMMEDIATE")
        yield db


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("OMNISIGNAL_WORKBENCH_COLLECTION_DAILY_IMAGES", "500")
    monkeypatch.delenv(RESERVATION_ENV, raising=False)
    monkeypatch.delenv(SOURCE_QUOTA_ENV, raising=False)
    now = [datetime(2026, 11, 13, 3, 59, tzinfo=timezone.utc).timestamp()]
    store = Store(tmp_path, clock=lambda: now[0], recover_publications=False)
    owners = {}
    for source in sorted(SOURCES):
        if source in tasks.EXTERNAL_SOURCES:
            local_agent.control(store, source, {"enabled": True, "expected_revision": 1}, "operator")
            lease = local_agent.claim(store, source, {}, "operator")
            owners[source] = {"kind": "source_lease", "source_id": source,
                              "run_id": lease["run_id"], "actor": "operator"}
        else:
            owners[source] = {"kind": "plan_run", "source_id": source,
                              "plan_id": "plan-" + source, "run_id": "run-" + source,
                              "actor": "collector"}
            with tx(store) as db:
                db.execute("INSERT INTO plans VALUES(?,?,1,1,0,?)",
                           ("plan-" + source, json.dumps({"source_id": source}), "run-" + source))
                db.execute("INSERT INTO runs(id,plan_id,status,started_at) VALUES(?,?,'running','synthetic')",
                           ("run-" + source, "plan-" + source))
    return store, now, owners


def seed(store, count, *, source="behance", suffix="", at=None):
    """Seed retained content/audit, not a second quota count."""
    with tx(store) as db:
        for n in range(count):
            asset_id = f"synthetic-{suffix}-{n}"
            sha = hashlib.sha256(asset_id.encode()).hexdigest()
            document = {"id": asset_id, "sha256": sha, "source_id": source}
            created = datetime.fromtimestamp(at or store.clock(), timezone.utc).isoformat()
            db.execute("INSERT INTO assets VALUES(?,?,'pending',1,?)", (asset_id, json.dumps(document), created))
            store.audit(db, asset_id, "collector", "import", {"source_id": source})


def ready(store, owner, image="one"):
    with tx(store) as db:
        return tasks.register(db, owner, project_id="synthetic-project", image_identity=image, at=store.clock())


def claim(store, owner, row):
    with tx(store) as db:
        check_claim(store, db, owner["source_id"], row["id"])
        return tasks.claim(db, row["id"], owner, expected_generation=row["generation"], at=store.clock())


def upload(store, owner, context, sha=None):
    sha = sha or hashlib.sha256(context["task_id"].encode()).hexdigest()
    with tx(store) as db:
        for stage in ("downloading", "validating", "staged", "uploading"):
            extra = {"image_sha": sha, "byte_count": 128} if stage == "staged" else {}
            tasks.checkpoint(db, context, owner, stage=stage, at=store.clock(), **extra)
    return sha


@pytest.mark.parametrize("target", ROLLOUT_TARGETS)
def test_seven_sources_atomic_last_slot_and_new_content_commit(env, monkeypatch, target):
    store, _, owners = env
    monkeypatch.setenv("OMNISIGNAL_WORKBENCH_COLLECTION_DAILY_IMAGES", str(target))
    seed(store, target - 1)
    work = [(owner, ready(store, owner)) for owner in owners.values()]
    barrier = threading.Barrier(7)
    def compete(item):
        owner, row = item
        barrier.wait()
        try:
            return owner, claim(store, owner, row)
        except Conflict as exc:
            assert str(exc) == "collection_quota_exhausted"
            return None
    with ThreadPoolExecutor(max_workers=7) as pool:
        results = [item for item in pool.map(compete, work) if item]
    assert len(results) == 1
    assert progress(store)["new_unique_images"] == target - 1
    owner, context = results[0]
    sha = upload(store, owner, context)
    # Same transaction contract used by Store: admission, asset, original run
    # receipt and task receipt. No counter increment exists in quota_admission.
    with tx(store) as db:
        assert import_budget(store, db, owner["source_id"])["allowed_remaining"] == 0
        assert import_budget(store, db, owner["source_id"], task_id=context["task_id"])["allowed_remaining"] == 1
        doc = {"id": "last", "sha256": sha, "source_id": owner["source_id"]}
        db.execute("INSERT INTO assets VALUES('last',?,'pending',1,?)",
                   (json.dumps(doc), datetime.fromtimestamp(store.clock(), timezone.utc).isoformat()))
        store.audit(db, "last", "collector", "import", {})
        if owner["kind"] == "source_lease":
            db.execute("INSERT INTO local_collection_imports VALUES(?,?,?,?,?,?)",
                       (owner["run_id"], sha, owner["source_id"], "last", 1, "synthetic"))
        tasks.commit_import(db, context, owner, asset_id="last", image_sha=sha, created=True, at=store.clock())
        assert inflight(db, at=store.clock())["total"] == 0
    assert progress(store)["new_unique_images"] == target
    with store.db() as db:
        assert admission_budget(store, db, "potw")["allowed_remaining"] == 0


def test_morning_shares_account_for_holds_once_and_release_at_beijing_noon(env, monkeypatch):
    store, now, owners = env
    monkeypatch.setenv("OMNISIGNAL_WORKBENCH_COLLECTION_DAILY_IMAGES", "4")
    monkeypatch.setenv(RESERVATION_ENV, json.dumps({"shares": {"behance": 1, "zcool": 1, "bpando": 1}, "release_hour": 12}))
    claim(store, owners["zcool"], ready(store, owners["zcool"]))
    with store.db() as db:
        result = admission_budget(store, db, "behance")
        assert result["allowed_remaining"] == 2
        assert result["effective_reserved_for_other_sources"] == 1
        assert result["new_unique_images"] == 0
    claim(store, owners["behance"], ready(store, owners["behance"], "a"))
    claim(store, owners["behance"], ready(store, owners["behance"], "b"))
    with store.db() as db:
        assert admission_budget(store, db, "behance")["allowed_remaining"] == 0
    now[0] += 60  # exactly noon in Beijing; task and owner leases still valid
    with store.db() as db:
        assert admission_budget(store, db, "behance")["allowed_remaining"] == 1
    monkeypatch.setenv(SOURCE_QUOTA_ENV, json.dumps({"behance": 2, "zcool": 1, "bpando": 1}))
    with store.db() as db:
        assert admission_budget(store, db, "behance")["allowed_remaining"] == 0


def test_preupload_expiry_releases_but_unknown_upload_requires_reconcile(env):
    store, now, owners = env
    owner = owners["potw"]
    a = claim(store, owner, ready(store, owner, "download"))
    b = claim(store, owner, ready(store, owner, "upload"))
    upload(store, owner, b)
    now[0] += 301
    with store.db() as db:
        result = admission_budget(store, db, "potw")
        assert result["inflight_reserved"] == result["unknown_uploads"] == 1
    # A new Store instance does not reset reservations or manufacture outcomes.
    reopened = Store(store.root, clock=store.clock, recover_publications=False)
    with tx(reopened) as db:
        assert inflight(db, at=store.clock())["total"] == 1
        tasks.reconcile(db, b["task_id"], owner, expected_generation=1, at=store.clock())
        assert inflight(db, at=store.clock())["total"] == 0
    with tx(store) as db, pytest.raises(Conflict, match="stale_task_context"):
        tasks.checkpoint(db, b, owner, stage="reconciling", at=store.clock())


def test_unknown_upload_survives_midnight_but_actual_daily_ledger_resets(env):
    store, now, owners = env
    seed(store, 2)
    owner = owners["potw"]
    context = claim(store, owner, ready(store, owner))
    upload(store, owner, context)
    now[0] = datetime(2026, 11, 13, 16, tzinfo=timezone.utc).timestamp()
    with store.db() as db:
        result = admission_budget(store, db, "potw")
        assert result["date"] == "2026-11-14"
        assert result["new_unique_images"] == 0
        assert result["inflight_reserved"] == 1 and result["allowed_remaining"] == 499


def test_claim_rollback_and_reconcile_rollback_leave_no_phantom_capacity(env):
    store, _, owners = env
    owner = owners["potw"]
    row = ready(store, owner)
    with pytest.raises(RuntimeError):
        with tx(store) as db:
            check_claim(store, db, "potw", row["id"])
            tasks.claim(db, row["id"], owner, expected_generation=0, at=store.clock())
            raise RuntimeError("synthetic crash before commit")
    with store.db() as db:
        assert inflight(db, at=store.clock())["total"] == 0
    context = claim(store, owner, row)
    upload(store, owner, context)
    with tx(store) as db:
        tasks.checkpoint(db, context, owner, stage="reconciling", at=store.clock())
    with pytest.raises(RuntimeError):
        with tx(store) as db:
            tasks.reconcile(db, context["task_id"], owner, expected_generation=1, at=store.clock())
            raise RuntimeError("synthetic crash before revoke commit")
    with store.db() as db:
        assert inflight(db, at=store.clock())["total"] == 1


def test_known_duplicate_has_no_new_content_hold_and_can_claim_at_full_budget(env):
    store, _, owners = env
    owner = owners["potw"]
    row = ready(store, owner)
    context = claim(store, owner, row)
    sha = hashlib.sha256(b"existing").hexdigest()
    upload(store, owner, context, sha)
    with tx(store) as db:
        db.execute("INSERT INTO assets VALUES('old',?,'pending',1,'2026-01-01T00:00:00+00:00')",
                   (json.dumps({"sha256": sha, "source_id": "behance"}),))
        tasks.checkpoint(db, context, owner, stage="reconciling", at=store.clock())
        tasks.reconcile(db, row["id"], owner, expected_generation=1, at=store.clock())
    seed(store, 500)
    with tx(store) as db:
        assert inflight(db, at=store.clock())["total"] == 0
        assert check_claim(store, db, "potw", row["id"])["known_duplicate"]
        tasks.claim(db, row["id"], owner, expected_generation=2, at=store.clock())
    assert progress(store)["new_unique_images"] == 500


def test_cannot_claim_without_transaction_or_wrong_source(env):
    store, _, owners = env
    row = ready(store, owners["potw"])
    with store.db() as db, pytest.raises(Conflict, match="transaction_required"):
        check_claim(store, db, "potw", row["id"])
    with tx(store) as db, pytest.raises(Conflict, match="source_mismatch"):
        check_claim(store, db, "behance", row["id"])


def test_unlimited_global_still_honors_source_cap_and_holds(env, monkeypatch):
    store, _, owners = env
    monkeypatch.setenv("OMNISIGNAL_WORKBENCH_COLLECTION_DAILY_IMAGES", "0")
    monkeypatch.setenv(SOURCE_QUOTA_ENV, json.dumps({"potw": 1}))
    claim(store, owners["potw"], ready(store, owners["potw"]))
    with store.db() as db:
        result = admission_budget(store, db, "potw")
        assert result["global_remaining"] is None and result["allowed_remaining"] == 0


def test_failed_import_transaction_keeps_unknown_hold_and_original_receipt_state(env):
    store, _, owners = env
    owner = owners["potw"]
    seed(store, 499)
    context = claim(store, owner, ready(store, owner))
    sha = upload(store, owner, context)
    with pytest.raises(RuntimeError):
        with tx(store) as db:
            assert import_budget(store, db, "potw", task_id=context["task_id"])["allowed_remaining"] == 1
            db.execute("INSERT INTO assets VALUES('uncommitted',?,'pending',1,?)",
                       (json.dumps({"sha256": sha, "source_id": "potw"}),
                        datetime.fromtimestamp(store.clock(), timezone.utc).isoformat()))
            store.audit(db, "uncommitted", "collector", "import", {})
            tasks.commit_import(db, context, owner, asset_id="uncommitted", image_sha=sha,
                                created=True, at=store.clock())
            raise RuntimeError("synthetic failure before asset/receipt commit")
    with store.db() as db:
        result = admission_budget(store, db, "potw")
        assert result["new_unique_images"] == 499
        assert result["inflight_reserved"] == 1 and result["allowed_remaining"] == 0
        assert result["admission_waiting_reason"] == "inflight_capacity_reserved"
        assert tasks.outcome(db, context["task_id"], owner)["receipt"] is None
        assert db.execute("SELECT 1 FROM assets WHERE id='uncommitted'").fetchone() is None


def test_invalid_morning_policy_stays_fail_closed(env, monkeypatch):
    store, _, owners = env
    row = ready(store, owners["potw"])
    monkeypatch.setenv(RESERVATION_ENV, '{"shares":{"potw":501},"release_hour":12}')
    with tx(store) as db, pytest.raises(ValueError, match="invalid_collection_reservations"):
        check_claim(store, db, "potw", row["id"])
    with store.db() as db:
        assert tasks.get_task(db, row["id"], owners["potw"])["status"] == "ready"
