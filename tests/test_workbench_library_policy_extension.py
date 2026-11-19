"""Explicit source-only feed extensions; all data and providers are synthetic."""
from copy import deepcopy
import json

import pytest

import omnisignal.workbench.library_publication as library
from omnisignal.knowledge.release import materialize_release, read_latest
from omnisignal.workbench.publication_use import digest, existing_basis
from omnisignal.workbench.store import Conflict
from test_workbench_auto_editorial import CONFIG, asset, complete
from test_workbench_library_publication import POLICY, RECIPIENT, enable_library, files, raw, setup, table

ACTOR = "synthetic-admin"


def expanded():
    return {**deepcopy(POLICY), "source_ids": [*POLICY["source_ids"], "zcool", "behance"]}


def record(store, receipt):
    key = "library-policy-extension:" + receipt["extension_id"]
    with store.db() as db:
        return json.loads(db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()[0])


def audits(store):
    with store.db() as db:
        return [tuple(row) for row in db.execute("SELECT actor,action,details FROM audit WHERE action LIKE 'library_feed_policy_exten%' ORDER BY id")]


def test_extension_preserves_history_and_unblocks_new_source_offline(setup):
    store, analysis, auto, provider, _ = setup
    root = enable_library(store, auto)
    old, _ = complete(store, analysis, auto, asset(store))
    assert auto.tick()["published"] == 1
    previous_marker = library.require_library_target(root, POLICY)
    previous_files = files(root)
    old_grants = table(store, "publication_library_grants")
    old_asset = raw(store, old["id"])
    old_latest = read_latest(root)
    new = expanded()
    auto._config = {**deepcopy(CONFIG), "source_ids": new["source_ids"], "publication_authorized": new}
    item, _ = complete(store, analysis, auto, asset(store, 1, source="zcool"))
    assert auto.tick()["blocked_reasons"]["publication_blocked"] == 1
    before_jobs = table(store, "analysis_jobs")
    receipt = library.extend_library_feed_policy(store, POLICY, new, ACTOR)
    active = library.require_library_target(root, new)
    assert {k: v for k, v in active.items() if k not in {"policy_sha256", "policy_extension_id"}} == {
        k: v for k, v in previous_marker.items() if k != "policy_sha256"}
    assert record(store, receipt)["previous_marker"] == previous_marker
    assert read_latest(root) == old_latest
    for name, content in previous_files.items():
        if name != ".workbench/library-target.json":
            assert (root / name).read_bytes() == content
    assert table(store, "publication_library_grants") == old_grants
    assert table(store, "analysis_jobs") == before_jobs
    assert raw(store, old["id"]) == old_asset and provider.calls == 2
    with store.db() as db:
        assert existing_basis(db, old_asset, recipient=RECIPIENT)["policy_sha256"] == digest(POLICY)
    assert auto.tick()["published"] == 1
    assert set(materialize_release(root)) == {old["id"], item["id"]}
    assert provider.calls == 2


@pytest.mark.parametrize("mutation", ["recipient", "purpose", "shrink", "same", "old_hash"])
def test_extension_rejects_other_changes_without_writes(setup, mutation):
    store, _, auto, _, _ = setup
    root = enable_library(store, auto)
    before = files(root)
    previous, new = deepcopy(POLICY), expanded()
    if mutation == "recipient": new["recipient"]["library_id"] = "other-library"
    if mutation == "purpose": new["purpose"] = "public_distribution"
    if mutation == "shrink": new["source_ids"].remove(POLICY["source_ids"][0])
    if mutation == "same": new["source_ids"] = list(reversed(POLICY["source_ids"]))
    if mutation == "old_hash": previous["policy_id"] = "other-authorization"
    with pytest.raises(Conflict):
        library.extend_library_feed_policy(store, previous, new, ACTOR)
    assert files(root) == before and not audits(store)


def test_extension_does_not_initialize_a_feed(setup):
    store, _, _, _, _ = setup
    root = library.target_root(store, POLICY)
    with pytest.raises(Conflict, match="not_initialized"):
        library.extend_library_feed_policy(store, POLICY, expanded(), ACTOR)
    assert not root.exists() and not audits(store)


def test_extension_is_idempotent_and_preserves_original_actor(setup):
    store, _, auto, _, _ = setup
    root = enable_library(store, auto)
    first = library.extend_library_feed_policy(store, POLICY, expanded(), ACTOR)
    before_files, before_audit = files(root), audits(store)
    second = library.extend_library_feed_policy(store, POLICY, expanded(), "synthetic-recovery-operator")
    assert second == first and files(root) == before_files and audits(store) == before_audit
    assert record(store, first)["actor"] == ACTOR
    assert [row[1] for row in before_audit] == ["library_feed_policy_extension_prepared", "library_feed_policy_extended"]
    detail = json.loads(before_audit[-1][2])
    assert detail["added_source_ids"] == ["behance", "zcool"]
    assert detail["previous_policy_sha256"] == digest(POLICY)
    assert detail["new_policy_sha256"] == digest(expanded())


@pytest.mark.parametrize("stage", ["journal", "marker", "completion_audit", "completion_journal"])
def test_extension_recovers_interruptions_and_pending_new_policy_stays_closed(setup, monkeypatch, stage):
    store, _, auto, _, _ = setup
    root = enable_library(store, auto)
    original_write, original_audit = library._atomic_json, store.audit
    def write(path, value):
        if ((stage == "journal" and value.get("status") == "prepared")
                or (stage == "marker" and path.name == "library-target.json")
                or (stage == "completion_journal" and value.get("status") == "completed")):
            raise OSError("synthetic-interruption")
        return original_write(path, value)
    def audit(db, entity, actor, action, details=None):
        if stage == "completion_audit" and action == "library_feed_policy_extended":
            raise OSError("synthetic-interruption")
        return original_audit(db, entity, actor, action, details)
    monkeypatch.setattr(library, "_atomic_json", write)
    monkeypatch.setattr(store, "audit", audit)
    with pytest.raises(OSError):
        library.extend_library_feed_policy(store, POLICY, expanded(), ACTOR)
    with pytest.raises(Conflict):
        library.require_library_target(root, expanded())
    monkeypatch.setattr(library, "_atomic_json", original_write)
    monkeypatch.setattr(store, "audit", original_audit)
    receipt = library.extend_library_feed_policy(store, POLICY, expanded(), ACTOR)
    assert library.require_library_target(root, expanded())["policy_extension_id"] == receipt["extension_id"]
    assert [row[1] for row in audits(store)].count("library_feed_policy_extended") == 1


@pytest.mark.parametrize("tamper", ["marker", "journal"])
def test_completed_extension_does_not_repair_tampered_state(setup, tamper):
    store, _, auto, _, _ = setup
    root = enable_library(store, auto)
    receipt = library.extend_library_feed_policy(store, POLICY, expanded(), ACTOR)
    path = (root / ".workbench/library-target.json" if tamper == "marker"
            else library._extension_file(root, receipt["extension_id"]))
    value = json.loads(path.read_text())
    value["initial_eligible_count" if tamper == "marker" else "actor"] = "tampered"
    library._atomic_json(path, value)
    before = path.read_bytes()
    with pytest.raises(Conflict):
        library.require_library_target(root, expanded()) if tamper == "marker" else None
        library.extend_library_feed_policy(store, POLICY, expanded(), ACTOR)
    assert path.read_bytes() == before


def test_sequential_extensions_keep_all_initial_metadata(setup):
    store, _, auto, _, _ = setup
    root = enable_library(store, auto)
    initial = library.require_library_target(root, POLICY)
    first = library.extend_library_feed_policy(store, POLICY, expanded(), ACTOR)
    third = {**expanded(), "source_ids": [*expanded()["source_ids"], "huaban"]}
    second = library.extend_library_feed_policy(store, expanded(), third, ACTOR)
    active = library.require_library_target(root, third)
    assert active["initial_eligible_count"] == initial["initial_eligible_count"]
    assert active["initialized_at"] == initial["initialized_at"]
    assert active["rebaseline_plan_sha256"] == initial["rebaseline_plan_sha256"]
    assert record(store, second)["previous_marker"]["policy_extension_id"] == first["extension_id"]
