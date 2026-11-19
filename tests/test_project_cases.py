import hashlib
import json
import sqlite3

import pytest

from omnisignal.workbench import project_cases as cases
from omnisignal.workbench.store import Conflict


AT = "2026-11-11T00:00:00+00:00"
LATER = "2026-11-11T01:00:00+00:00"


@pytest.fixture
def db(tmp_path):
    connection = sqlite3.connect(tmp_path / "cases.db")
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("CREATE TABLE assets(id TEXT PRIMARY KEY,document TEXT NOT NULL)")
    cases.initialize_schema(connection)
    yield connection
    connection.close()


def asset(db, name="a"):
    document = {"id": name, "sha256": hashlib.sha256(name.encode()).hexdigest(),
                "source_id": "original", "project_id": "original-project", "permissions": {"display": "unknown"}}
    db.execute("INSERT INTO assets VALUES(?,?)", (name, json.dumps(document)))
    return document


def descriptor(source="zcool", native="123", coverage="unknown", **extra):
    data = {"schema_version": 1, "source_id": source, "native_project_id": native,
            "legacy_project_id": source + ":" + native, "identity_status": "provisional",
            "item_kind": "project", "source_url": "https://example.org/" + source + "/" + native,
            "evidence": {}, "manifest": {"coverage_state": coverage, "expected_count": None,
            "candidate_count": None, "discovered_count": None, "basis": "unknown", "truncation_reason": None}}
    data.update(extra)
    data["observation_key"] = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    return data


def link(db, item, desc=None, **kwargs):
    return cases.link_import(db, item, desc or descriptor(), at=kwargs.pop("at", AT), **kwargs)


def test_import_unknown_hero_and_no_asset_mutation(db):
    item = asset(db)
    result = link(db, item)
    case = cases.get_case(db, result["case_id"])
    assert case["id"] != item["id"]
    assert case["revision"] == 1
    assert case["hero_asset_id"] is None
    assert case["required_roles"] == ["hero"]
    assert case["members"] == [{"asset_id": "a", "image_sha": item["sha256"], "role": "unknown"}]
    assert case["observations"][0]["manifest"]["expected_count"] is None
    assert json.loads(db.execute("SELECT document FROM assets").fetchone()[0]) == item


def test_one_image_multiple_sources_and_projects_never_merged(db):
    item = asset(db)
    identifiers = [link(db, item, descriptor(source, native))["case_id"]
                   for source, native in (("zcool", "123"), ("behance", "123"), ("zcool", "456"))]
    assert len(set(identifiers)) == 3
    assert db.execute("SELECT count(*) FROM assets").fetchone()[0] == 1
    assert db.execute("SELECT count(*) FROM project_occurrences").fetchone()[0] == 3
    assert {(c["source_project"]["source_id"], c["source_project"]["native_project_id"])
            for c in cases.list_cases(db)} == {("zcool", "123"), ("behance", "123"), ("zcool", "456")}


def test_repeat_no_revision_or_timestamp_change_and_restart(db):
    item = asset(db)
    first = link(db, item)
    db.commit()
    db.execute("BEGIN")
    second = link(db, item, at=LATER)
    assert second == {**first, "relationship_added": False}
    assert cases.get_case(db, first["case_id"])["updated_at"] == AT
    assert db.execute("SELECT count(*) FROM project_occurrences").fetchone()[0] == 1


def test_new_member_and_manifest_each_bump_once(db):
    first = link(db, asset(db))
    second_item = asset(db, "b")
    second = link(db, second_item)
    assert second["revision"] == 2
    third = link(db, second_item, descriptor(coverage="partial"), at=LATER)
    assert third["revision"] == 3
    case = cases.get_case(db, first["case_id"])
    assert len(case["members"]) == 2 and len(case["observations"]) == 2
    assert case["source_project"]["manifest"]["coverage_state"] == "partial"
    assert case["hero_asset_id"] is None


def test_caller_rollback_undoes_asset_and_every_relationship(db):
    item = asset(db)
    link(db, item)
    assert db.in_transaction
    db.rollback()
    for table in ("assets", "project_source_projects", "project_cases", "project_observations", "project_occurrences", "project_case_members"):
        assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0


def test_schema_creation_does_not_commit_existing_transaction(db):
    asset(db)
    cases.initialize_schema(db)
    db.rollback()
    assert db.execute("SELECT count(*) FROM assets").fetchone()[0] == 0


def test_writes_require_explicit_or_existing_caller_transaction(db):
    item = asset(db)
    db.commit()
    with pytest.raises(Conflict, match="transaction_required"):
        link(db, item)
    db.execute("BEGIN")
    first = link(db, item)
    db.commit()
    with pytest.raises(Conflict, match="transaction_required"):
        cases.set_roles(db, first["case_id"], 1, {"a": "hero"}, at=AT)


def test_roles_patch_swap_noop_and_rollback(db):
    first = link(db, asset(db))
    link(db, asset(db, "b"))
    case_id = first["case_id"]
    changed = cases.set_roles(db, case_id, 2, {"a": "hero", "b": "detail"}, at=LATER)
    assert changed["revision"] == 3 and changed["hero_asset_id"] == "a"
    assert cases.set_roles(db, case_id, 3, {"a": "hero"}, at=LATER)["revision"] == 3
    db.commit()
    db.execute("BEGIN")
    swapped = cases.set_roles(db, case_id, 3, {"a": "overview", "b": "hero"}, at=LATER)
    assert swapped["hero_asset_id"] == "b" and swapped["revision"] == 4
    db.rollback()
    assert cases.get_case(db, case_id)["hero_asset_id"] == "a"


@pytest.mark.parametrize("roles,revision,error", [({"a": "hero", "b": "hero"}, 2, "multiple_heroes"),
    ({"other": "hero"}, 2, "roles_invalid"), ({"a": "invalid"}, 2, "roles_invalid"),
    ({"a": "hero"}, 1, "revision_conflict"), ({"a": []}, 2, "roles_invalid")])
def test_invalid_roles_do_not_mutate(db, roles, revision, error):
    first = link(db, asset(db))
    link(db, asset(db, "b"))
    before = cases.get_case(db, first["case_id"])
    with pytest.raises(Conflict, match=error):
        cases.set_roles(db, first["case_id"], revision, roles, at=LATER)
    assert cases.get_case(db, first["case_id"]) == before


def test_historical_kept_separate_without_overwriting_live(db):
    item = asset(db)
    first = link(db, item, descriptor(coverage="partial"))
    link(db, item, historical=True, at=LATER)
    case = cases.get_case(db, first["case_id"])
    assert [o["historical"] for o in case["observations"]] == [False, True]
    assert case["source_project"]["manifest"]["coverage_state"] == "partial"
    assert "first_qualified" not in case
    assert case["revision"] == 2
    assert link(db, item, historical=True)["revision"] == 2


def test_reused_key_with_contradictory_facts_rejected_before_write(db):
    item = asset(db)
    original = descriptor()
    first = link(db, item, original)
    changed = descriptor(coverage="partial")
    changed["observation_key"] = original["observation_key"]
    with pytest.raises(Conflict, match="observation_conflict"):
        link(db, item, changed)
    assert cases.get_case(db, first["case_id"])["revision"] == 1


def test_asset_must_exist_with_same_sha(db):
    item = asset(db)
    with pytest.raises(Conflict, match="asset_not_persisted"):
        link(db, {**item, "sha256": "0" * 64})
    with pytest.raises(Conflict, match="asset_not_persisted"):
        link(db, {**item, "id": "missing"})
    assert cases.list_cases(db) == []


def test_bounded_list_and_readonly_reopen(db):
    link(db, asset(db))
    link(db, asset(db, "b"), descriptor(native="456"))
    db.commit()
    path = db.execute("PRAGMA database_list").fetchone()["file"]
    ro = sqlite3.connect("file:" + path + "?mode=ro", uri=True)
    ro.row_factory = sqlite3.Row
    try:
        assert len(cases.list_cases(ro, limit=1, offset=1)) == 1
        assert len(cases.list_cases(ro)) == 2
        assert not ro.in_transaction
    finally:
        ro.close()
    for params in ({"limit": 101}, {"limit": 0}, {"offset": -1}, {"limit": True}):
        with pytest.raises(Conflict):
            cases.list_cases(db, **params)


def test_fresh_connection_recovers_identity_and_confirmed_members(db):
    item = asset(db)
    first = link(db, item)
    db.commit()
    path = db.execute("PRAGMA database_list").fetchone()["file"]
    reopened = sqlite3.connect(path)
    reopened.row_factory = sqlite3.Row
    try:
        reopened.execute("BEGIN IMMEDIATE")
        repeated = link(reopened, item)
        assert repeated["case_id"] == first["case_id"]
        assert repeated["revision"] == 1 and repeated["relationship_added"] is False
        next_item = asset(reopened, "new")
        assert link(reopened, next_item)["revision"] == 2
        reopened.commit()
    finally:
        reopened.close()
    assert len(cases.get_case(db, first["case_id"])["members"]) == 2


def test_legacy_reference_change_is_not_a_new_observation(db):
    item = asset(db)
    original = descriptor()
    first = link(db, item, original)
    changed = {**original, "legacy_project_id": "different-legacy-reference"}
    assert link(db, item, changed)["revision"] == 1
    assert cases.get_case(db, first["case_id"])["source_project"]["legacy_project_id"] == original["legacy_project_id"]


@pytest.mark.parametrize("missing", [None, ""])
def test_unknown_historical_legacy_reference_not_fabricated(db, missing):
    first = link(db, asset(db), descriptor(legacy_project_id=missing), historical=True)
    case = cases.get_case(db, first["case_id"])
    assert case["source_project"]["legacy_project_id"] == missing
    assert case["observations"][0]["historical"] is True


def test_new_evidence_updates_revision_but_keeps_source_case_identity(db):
    item = asset(db)
    first = link(db, item)
    second = link(db, item, descriptor(identity_status="verified"))
    assert first["case_id"] == second["case_id"]
    assert second["revision"] == 2
    assert first["observation_id"] != second["observation_id"]
    snapshots = list(db.execute("SELECT descriptor FROM project_observations ORDER BY rowid"))
    assert json.loads(snapshots[0][0])["identity_status"] == "provisional"
    assert json.loads(snapshots[1][0])["identity_status"] == "verified"


def test_transaction_trace_never_commits_or_starts_inside_helpers(db):
    trace = []
    db.execute("BEGIN IMMEDIATE")
    db.set_trace_callback(trace.append)
    item = asset(db)
    first = link(db, item)
    cases.set_roles(db, first["case_id"], 1, {"a": "hero"}, at=AT)
    cases.initialize_schema(db)
    db.set_trace_callback(None)
    assert not any(sql.lstrip().upper().startswith(("BEGIN", "COMMIT", "ROLLBACK", "SAVEPOINT")) for sql in trace)
    assert db.in_transaction
