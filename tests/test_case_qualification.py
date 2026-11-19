"""Qualification uses real local images, reviewed records and Ed25519 releases.

No model/site/production calls. Complete descriptors represent trusted parser
facts inside the fixture, never arbitrary HTTP client's completeness flags.
"""
import io
import json
from concurrent.futures import ThreadPoolExecutor
import threading

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from PIL import Image
import pytest

from omnisignal.workbench import case_qualification as qualification
from omnisignal.workbench import project_cases, project_snapshots
from omnisignal.workbench.publishing import publish_store_assets, withdraw_assets
from omnisignal.workbench.review import DESIGN_FIELDS
from omnisignal.workbench.store import Conflict, Store
from test_workbench_library_publication import setup as library_setup, enable_library, RECIPIENT, POLICY
from test_workbench_auto_editorial import asset as automatic_asset, complete as automatic_complete


AT = "2026-11-11T00:00:00+00:00"


def review_content():
    return {"source_job_id": None, "summary_zh": "自有合成色块的人工核对设计摘要。",
            "design": {key: {"text": "人工核对的设计依据：" + key,
                             "kind": "visual_observation" if i < 5 else "analysis_inference"}
                       for i, key in enumerate(DESIGN_FIELDS)}}


def approve(store, item):
    return store.review(item["id"], {"expected_revision": item["revision"], "status": "accepted",
        "kind": "reference", "purposes": [], "reason": "自有合成图隔离测试",
        "permissions": {"analysis": "allowed", "display": "allowed", "export": "allowed"},
        "permission_note": "测试作者自有图片用于本地验收",
        "reviewed_analysis": review_content(), "reviewed_taxonomy": {
            "tags": {"industry": ["food-beverage"], "medium": ["packaging"], "task": ["series"]},
            "note": "合成图的人工分类依据"}}, "synthetic-reviewer", "admin")


def descriptor(item, *, native="12345", expected=1, coverage="snapshot_complete"):
    value = {"schema_version": 1, "source_id": "behance", "native_project_id": native,
        "legacy_project_id": item["project_id"], "identity_status": "verified", "item_kind": "project",
        "source_url": f"https://www.behance.net/gallery/{native}/Synthetic",
        "evidence": {"native_id": native, "image_sha256": item["sha256"]},
        "manifest": {"coverage_state": coverage, "expected_count": expected,
            "candidate_count": expected, "discovered_count": expected,
            "basis": "trusted-synthetic-parser", "truncation_reason": None}}
    value["observation_key"] = qualification.digest(value)
    return value


def link(store, item, desc=None, *, historical=False, hero=True):
    with store.db() as db:
        db.execute("BEGIN IMMEDIATE")
        result = project_cases.link_import(db, item, desc or descriptor(item), at=AT, historical=historical)
        case = project_cases.get_case(db, result["case_id"])
        if hero:
            case = project_cases.set_roles(db, case["id"], case["revision"], {item["id"]: "hero"}, at=AT)
        # These existing tests isolate qualification/signature behavior. Supply
        # an explicit synthetic parser snapshot; real parser and authenticated
        # capture/import binding are exercised in test_project_snapshots.py.
        proof = {'manifest':case['source_project']['manifest'],
                 'bindings':{m['asset_id']:{'asset_id':m['asset_id'],'image_sha':m['image_sha']} for m in case['members']}}
        sid = qualification.digest([case['id'],case['revision'],proof])
        db.execute('INSERT OR IGNORE INTO project_source_snapshots VALUES(?,?,?,?,?,?,?)',
                   (sid,case['id'],case['revision'],project_snapshots.relation_hash(case),json.dumps(proof),'synthetic-parser',AT))
        return case


@pytest.fixture
def setup(tmp_path, monkeypatch):
    for variable in ("OMNISIGNAL_KNOWLEDGE_DIR", "OMNISIGNAL_WORKBENCH_AUTO_EDITORIAL_CONFIG",
                     "OMNISIGNAL_WORKBENCH_COLLECTION_DAILY_IMAGES"):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("OMNISIGNAL_SNAPSHOT_V3_ENABLED", "false")
    key = Ed25519PrivateKey.generate()
    key_path = tmp_path / "synthetic-signing-only.pem"
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    monkeypatch.setenv("OMNISIGNAL_KNOWLEDGE_SIGNING_KEY_FILE", str(key_path))
    monkeypatch.setenv("OMNISIGNAL_KNOWLEDGE_KEY_ID", "synthetic-only")
    store = Store(tmp_path / "isolated-store", recover_publications=False)
    with store.db() as db:
        project_cases.initialize_schema(db)
        qualification.initialize_schema(db)
    out = io.BytesIO()
    Image.new("RGB", (320, 240), (25, 90, 170)).save(out, "PNG")
    item = store.import_asset({"title": "自有合成参考图", "source_id": "behance", "project_id": "behance-synthetic",
        "source_url": "https://www.behance.net/gallery/12345/Synthetic"}, out.getvalue())
    item = approve(store, item)
    # Fixture represents assets predating project tracking. Live import now writes
    # relationships automatically; remove only fixture relations before explicit
    # trusted parser observations are supplied by each qualification test.
    with store.db() as db:
        for table in ('project_occurrences','project_case_members','project_observations','project_cases','project_source_projects'):
            db.execute('DELETE FROM '+table)
    root = tmp_path / "published"
    monkeypatch.setenv("OMNISIGNAL_KNOWLEDGE_DIR", str(root))
    return store, item, root, key


def publish(setup):
    store, item, root, _ = setup
    return publish_store_assets(store, [item["id"]], "synthetic-publisher", publication_root=root)


def evaluate(setup, case):
    store, _, root, _ = setup
    with store.db() as db:
        revision = project_cases.get_case(db, case["id"])["revision"]
    return qualification.evaluate(store, case["id"], revision, "synthetic-evaluator", publication_root=root)


def events(store, case):
    with store.db() as db:
        return [row[0] for row in db.execute("SELECT event_type FROM case_qualification_events WHERE case_id=? ORDER BY rowid",
                                           (case["id"],))]


def raw_change(store, aid, change):
    with store.db() as db:
        db.execute("BEGIN IMMEDIATE")
        item = json.loads(db.execute("SELECT document FROM assets WHERE id=?", (aid,)).fetchone()[0])
        change(item)
        db.execute("UPDATE assets SET document=?,status=?,revision=? WHERE id=?",
                   (json.dumps(item), item["status"], item["revision"], aid))


def test_actual_signed_publication_satisfies_p0_p4_and_first_once(setup, monkeypatch):
    store, item, _, _ = setup
    case = link(store, item)
    published = publish(setup)
    assert published["status"] == "published" and published["receipt_status"] == "unconfirmed"
    result = evaluate(setup, case)
    assert result["qualified"], result["gates"]
    assert set(result["gates"]) == {"P0", "P1", "P2", "P3", "P4"}
    assert all(g["status"] == "passed" for g in result["gates"].values())
    assert result["claims"][0]["image_sha"] == item["sha256"]
    assert result["claims"][0]["provenance"] == "manual_human_review"
    assert evaluate(setup, case)["qualified"]
    assert events(store, case).count("first_qualified") == 1
    monkeypatch.setattr(qualification, "RULE_VERSION", "synthetic-next-rule")
    assert evaluate(setup, case)["qualified"]
    assert events(store, case).count("first_qualified") == 1


def test_partial_project_does_not_scan_entire_signed_inventory(setup, monkeypatch):
    store, item, _, _ = setup
    case = link(store, item, descriptor(item, coverage='partial'))
    def forbidden(*args, **kwargs):
        raise AssertionError('Incomplete project must not scan the publication')
    monkeypatch.setattr(qualification, '_signed_inventory', forbidden)
    result = evaluate(setup, case)
    assert not result['qualified']
    assert result['gates']['P4']['reasons'] == ['prerequisite_evidence_incomplete']


def test_v3_signed_member_uses_real_scoped_grant_and_verified_objects(library_setup, monkeypatch):
    store, analysis, auto, provider, _ = library_setup
    monkeypatch.setenv("OMNISIGNAL_SNAPSHOT_V3_ENABLED", "true")
    target = enable_library(store, auto)
    item, _ = automatic_complete(store, analysis, auto, automatic_asset(store))
    assert auto.tick()["published"] == 1
    assert provider.calls == 1  # in-process synthetic provider, no model HTTP
    with store.db() as db:
        project_cases.initialize_schema(db)
        qualification.initialize_schema(db)
    # This test's P4 inputs have the same real source/project as the signed item.
    desc = descriptor(item)
    desc["source_id"] = item["source_id"]
    desc["source_url"] = item["source_url"]
    desc["observation_key"] = qualification.digest({k: v for k, v in desc.items() if k != "observation_key"})
    case = link(store, item, desc)
    checked = qualification.evaluate(store, case["id"], case["revision"], "synthetic-evaluator",
                                     policy=POLICY)
    assert checked["qualified"], checked["gates"]
    assert checked["gates"]["P4"]["status"] == "passed", checked["gates"]
    inventory = qualification._signed_inventory(target, RECIPIENT)
    assert inventory["members"][item["id"]]["shas"] == [item["sha256"]]


def test_missing_hero_blocks_quality_without_auto_picking_first_image(setup):
    store, item, _, _ = setup
    case = link(store, item, hero=False)
    publish(setup)
    result = evaluate(setup, case)
    assert not result["qualified"]
    assert "required_image_roles_missing" in result["gates"]["P2"]["reasons"]
    assert "first_qualified" not in events(store, case)


def test_project_v3_verifies_only_selected_object_but_all_metadata(library_setup, monkeypatch):
    from omnisignal.knowledge import snapshot_v3
    store, analysis, auto, _, _ = library_setup
    monkeypatch.setenv('OMNISIGNAL_SNAPSHOT_V3_ENABLED', 'true')
    root = enable_library(store, auto)
    items = [automatic_complete(store, analysis, auto, automatic_asset(store, i))[0] for i in range(2)]
    assert auto.tick()['published'] == 1  # First item's preceding tick already published it.
    real = snapshot_v3.validate_object
    seen = []
    def checked(data, descriptor):
        seen.append(descriptor['sha256'])
        return real(data, descriptor)
    monkeypatch.setattr(snapshot_v3, 'validate_object', checked)
    selected = items[0]
    result = qualification._signed_inventory(root, RECIPIENT, asset_ids={selected['id']})
    assert seen == [selected['sha256']]
    assert set(result['members']) == {selected['id']}
    blob = snapshot_v3.storage(root)/'objects'/selected['sha256']
    assert str(blob) in result['proof_files']
    blob.write_bytes(b'corrupt selected published object')
    with pytest.raises(ValueError):
        qualification._signed_inventory(root, RECIPIENT, asset_ids={selected['id']})


def test_project_v3_selection_does_not_skip_unrelated_part_integrity(library_setup, monkeypatch):
    from omnisignal.knowledge import snapshot_v3
    store, analysis, auto, _, _ = library_setup
    monkeypatch.setenv('OMNISIGNAL_SNAPSHOT_V3_ENABLED', 'true')
    root = enable_library(store, auto)
    item, _ = automatic_complete(store, analysis, auto, automatic_asset(store))
    assert auto.tick()['published'] == 1
    manifest = snapshot_v3.read_manifest(root, snapshot_v3.read_snapshot_latest(root)['release_id'])
    path = snapshot_v3.storage(root)/'parts'/manifest['parts'][0]['sha256']
    path.write_bytes(b'corrupt metadata even when no member is requested')
    with pytest.raises(ValueError):
        qualification._signed_inventory(root, RECIPIENT, asset_ids=set())


@pytest.mark.parametrize("coverage", ["unknown", "partial", "truncated", "blocked"])
def test_successfully_signed_partial_project_is_not_qualified(setup, coverage):
    store, item, _, _ = setup
    case = link(store, item, descriptor(item, coverage=coverage))
    publish(setup)
    result = evaluate(setup, case)
    assert not result["qualified"] and result["gates"]["P0"]["status"] != "passed"


def test_manifest_complete_label_cannot_hide_missing_project_member(setup):
    store, item, _, _ = setup
    case = link(store, item, descriptor(item, expected=2))
    publish(setup)
    result = evaluate(setup, case)
    assert not result["qualified"] and result["gates"]["P0"]["status"] != "passed"


def test_image_tamper_blocks_even_when_original_signed_package_is_valid(setup):
    store, item, _, _ = setup
    case = link(store, item)
    publish(setup)
    assert evaluate(setup, case)["qualified"]
    (store.images / item["image_file"]).write_bytes(b"synthetic tampered image")
    result = evaluate(setup, case)
    assert not result["qualified"]
    assert "project_image_missing_or_changed" in result["gates"]["P0"]["reasons"]
    assert events(store, case).count("first_qualified") == 1


def test_signature_tamper_blocks_p4(setup):
    store, item, root, _ = setup
    case = link(store, item)
    release = publish(setup)
    path = root / "releases" / release["version"] / "manifest.json"
    value = json.loads(path.read_text(encoding="utf-8"))
    value["sequence"] += 1
    path.write_text(json.dumps(value), encoding="utf-8")
    result = evaluate(setup, case)
    assert not result["qualified"]
    assert result["gates"]["P4"]["status"] != "passed"


def test_real_signed_withdrawal_revokes_p4_without_relying_on_asset_projection(setup):
    store, item, root, _ = setup
    case = link(store, item)
    publish(setup)
    assert evaluate(setup, case)["qualified"]
    withdrawn = withdraw_assets(root, [store.asset(item["id"])], "synthetic-admin", "自有测试素材撤回")
    assert withdrawn["status"] == "withdrawn"
    result = evaluate(setup, case)
    assert not result["qualified"] and result["gates"]["P4"]["status"] != "passed"
    assert "disqualified" in events(store, case)


def test_current_asset_revision_invalidates_review_taxonomy_and_signed_member(setup):
    store, item, _, _ = setup
    case = link(store, item)
    publish(setup)
    assert evaluate(setup, case)["qualified"]
    store.review(item["id"], {"expected_revision": item["revision"], "reason": "补充实际编辑内容"}, "editor", "operator")
    result = evaluate(setup, case)
    assert not result["qualified"]
    for gate in ("P1", "P2", "P4"):
        assert result["gates"][gate]["status"] != "passed"


def test_same_sha_new_project_cannot_inherit_original_analysis_and_use_basis(setup):
    store, item, _, _ = setup
    original = link(store, item)
    publish(setup)
    assert evaluate(setup, original)["qualified"]
    another = {**item, "project_id": "behance-other-project"}
    case = link(store, item, descriptor(another, native="67890"))
    result = evaluate(setup, case)
    assert not result["qualified"]
    assert "project_scoped_analysis_missing" in result["gates"]["P1"]["reasons"]
    assert "project_scoped_use_basis_missing" in result["gates"]["P3"]["reasons"]
    with store.db() as db:
        assert db.execute("SELECT count(*) FROM assets").fetchone()[0] == 1


def test_historical_backfill_not_new_and_later_live_observation_does_not_launder_first(setup):
    store, item, _, _ = setup
    case = link(store, item, historical=True)
    publish(setup)
    result = evaluate(setup, case)
    assert result["qualified"] and result["historical_only"]
    assert events(store, case) == ["first_observed_qualified"]
    case = link(store, item, historical=False)
    result = evaluate(setup, case)
    assert result["qualified"] and not result["historical_only"]
    assert "first_qualified" not in events(store, case)


def test_evidence_cas_rejects_changed_asset_between_check_and_record(setup):
    store, item, root, _ = setup
    case = link(store, item)
    publish(setup)
    with store.db() as db:
        snapshot = qualification.inputs(db, case["id"])
        result = qualification.check(store, db, snapshot, publication_root=root)
    assert result["qualified"]
    store.review(item["id"], {"expected_revision": item["revision"], "reason": "并发修改"}, "editor", "operator")
    with store.db() as db, pytest.raises(Conflict, match="evidence_changed"):
        db.execute("BEGIN IMMEDIATE")
        qualification.record(db, result, actor="reviewer", at=AT)
    assert events(store, case) == []


def test_denied_display_basis_blocks_even_with_existing_signed_member(setup):
    store, item, _, _ = setup
    case = link(store, item)
    publish(setup)
    raw_change(store, item["id"], lambda asset: asset["permissions"].update(display="denied"))
    result = evaluate(setup, case)
    assert not result["qualified"] and result["gates"]["P3"]["status"] != "passed"


def test_row_document_inconsistency_never_qualifies(setup):
    store, item, _, _ = setup
    case = link(store, item)
    publish(setup)
    with store.db() as db:
        db.execute("UPDATE assets SET status='rejected' WHERE id=?", (item["id"],))
    try:
        result = evaluate(setup, case)
    except Conflict:
        return
    assert not result["qualified"]


def test_state_rechecks_source_image_after_qualified(setup):
    store, item, _, _ = setup
    case = link(store, item)
    publish(setup)
    assert evaluate(setup, case)["qualified"]
    with store.db() as db:
        assert qualification.state(db, case["id"], store=store)["qualified"]
    (store.images / item["image_file"]).unlink()
    with store.db() as db:
        assert qualification.state(db, case["id"], store=store)["qualified"] is False


def test_state_rechecks_signed_withdrawal_marker_without_mutating_history(setup):
    store, item, root, _ = setup
    case = link(store, item)
    publish(setup)
    assert evaluate(setup, case)["qualified"]
    with store.db() as db:
        assert qualification.state(db, case["id"], store=store)["qualified"]
    before = events(store, case)
    withdraw_assets(root, [store.asset(item["id"])], "synthetic-admin", "撤回合成素材")
    with store.db() as db:
        value = qualification.state(db, case["id"], store=store)
    assert value["qualified"] is False
    assert events(store, case) == before


def test_state_rechecks_current_policy_and_does_not_invent_new_target_grant(setup):
    store, item, _, _ = setup
    case = link(store, item)
    publish(setup)
    assert evaluate(setup, case)["qualified"]
    with store.db() as db:
        value = qualification.state(db, case["id"], store=store, policy=POLICY)
    assert value["qualified"] is False


def test_state_rechecks_current_target_root_even_when_old_release_remains_valid(setup, monkeypatch, tmp_path):
    store, item, _, _ = setup
    case = link(store, item)
    publish(setup)
    assert evaluate(setup, case)["qualified"]
    with store.db() as db:
        assert qualification.state(db, case["id"], store=store)["qualified"]
    monkeypatch.setenv("OMNISIGNAL_KNOWLEDGE_DIR", str(tmp_path / "another-target"))
    with store.db() as db:
        assert qualification.state(db, case["id"], store=store)["qualified"] is False


def test_two_real_connections_record_same_checked_evidence_once(setup):
    store, item, root, _ = setup
    case = link(store, item)
    publish(setup)
    with store.db() as db:
        result = qualification.check(store, db, qualification.inputs(db, case["id"]), publication_root=root)
    assert result["qualified"]
    barrier = threading.Barrier(2)

    def writer(actor):
        barrier.wait(timeout=5)
        with store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            return qualification.record(db, result, actor=actor, at=AT)

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert all(value["qualified"] for value in pool.map(writer, ("reviewer-a", "reviewer-b")))
    assert events(store, case) == ["first_qualified"]


def test_qualification_event_and_projection_rollback_together(setup):
    store, item, root, _ = setup
    case = link(store, item)
    publish(setup)
    with store.db() as db:
        result = qualification.check(store, db, qualification.inputs(db, case["id"]), publication_root=root)
    with pytest.raises(RuntimeError):
        with store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            qualification.record(db, result, actor="synthetic-reviewer", at=AT)
            raise RuntimeError("synthetic caller failure")
    assert events(store, case) == []
    with store.db() as db:
        assert qualification.state(db, case["id"], store=store)["qualified"] is None
