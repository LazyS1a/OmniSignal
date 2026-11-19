"""Synthetic local SQLite data, real source identity parser, no network."""
import hashlib
import importlib.util
import json
from pathlib import Path
import sqlite3

import pytest

from omnisignal.workbench import project_cases
from omnisignal.workbench.automatic_sources import evidence
from omnisignal.workbench.collection import project_id
from omnisignal.workbench.store import Conflict


spec = importlib.util.spec_from_file_location("project_case_backfill_cli", Path(__file__).parents[1] / "scripts/project_case_backfill.py")
backfill = importlib.util.module_from_spec(spec)
spec.loader.exec_module(backfill)


def document(name="a", *, proof=True, native="123"):
    data = ("synthetic-image-" + name).encode()
    source_url = f"https://www.behance.net/gallery/{native}/Fixture"
    result = {"id": name, "sha256": hashlib.sha256(data).hexdigest(), "source_id": "behance",
              "source_url": source_url, "project_id": project_id("behance", source_url),
              "source_image_url": "https://mir-s3-cdn-cf.behance.net/project_modules/source/fixture.png",
              "title": "PRIVATE MATERIAL TITLE", "description": "PRIVATE MATERIAL TEXT",
              "status": "pending", "revision": 9, "permissions": {"display": "unknown"}}
    if proof:
        result["collection_evidence"] = evidence({**result, "native_id": native},
            {"url": result["source_image_url"], "basis": "project-detail"}, data)
    return result


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "existing.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE assets(id TEXT PRIMARY KEY,document TEXT,status TEXT,revision INTEGER)")
        db.execute("CREATE TABLE usage(name TEXT PRIMARY KEY, used INTEGER)")
        db.execute("INSERT INTO usage VALUES('original',123)")
    return path


def insert(path, data, *, key=None):
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO assets VALUES(?,?,?,?)", (key or data["id"], json.dumps(data), "pending", 9))


def tables(path):
    with sqlite3.connect(path) as db:
        return [row[0] for row in db.execute("SELECT name FROM sqlite_master ORDER BY name")]


def test_dry_run_default_uses_ro_and_changes_no_schema_or_bytes(database, monkeypatch):
    insert(database, document())
    original = database.read_bytes()
    before = tables(database)
    connect = sqlite3.connect
    calls = []
    def traced(database_uri, **kwargs):
        calls.append((database_uri, kwargs))
        return connect(database_uri, **kwargs)
    monkeypatch.setattr(backfill.sqlite3, "connect", traced)
    result = backfill.run_backfill(database)
    assert calls[0][0].endswith("?mode=ro") and calls[0][1]["uri"] is True
    assert result["counts"]["verified_identity"] == 1
    assert result["relationships_added"] is None
    assert database.read_bytes() == original
    assert tables(database) == before


def test_apply_real_identity_is_historical_idempotent_preserves_assets_and_quota(database):
    original = document()
    insert(database, original)
    with sqlite3.connect(database) as db:
        before = db.execute("SELECT * FROM assets").fetchall()
    first = backfill.run_backfill(database, apply=True)
    second = backfill.run_backfill(database, apply=True)
    assert first["relationships_added"] == 1 and second["relationships_added"] == 0
    assert second["relationships_linked"] == 1
    assert second["qualification_events_created"] == 0
    assert second["image_bytes_revalidated"] is False
    with sqlite3.connect(database) as db:
        db.row_factory = sqlite3.Row
        case = project_cases.list_cases(db)[0]
        assert case["revision"] == 1
        assert case["hero_asset_id"] is None
        assert case["observations"][0]["historical"] is True
        assert case["observations"][0]["manifest"]["coverage_state"] == "unknown"
        assert [tuple(row) for row in db.execute("SELECT * FROM assets")] == before
        assert db.execute("SELECT used FROM usage").fetchone()[0] == 123
    assert all("qualification" not in table for table in tables(database))


def test_unknown_and_conflicting_evidence_are_counted_not_invented(database):
    insert(database, document("a", proof=False))
    invalid = document("b")
    invalid["collection_evidence"]["native_id"] = "999"
    insert(database, invalid)
    unknown = document("c", proof=False)
    unknown["source_url"] = "https://www.behance.net/"
    insert(database, unknown)
    insert(database, {**document("d"), "sha256": "not-a-sha"})
    result = backfill.run_backfill(database, apply=True)
    assert result["counts"] == {"processed": 4, "eligible": 1, "verified_identity": 0,
        "provisional_identity": 1, "unsupported_or_unverifiable": 1,
        "invalid_asset_document": 1, "invalid_source_evidence": 1}
    assert result["last_processed_id"] == "d"


def test_boundaries_and_cursor_include_rejected_rows(database):
    insert(database, document("a"))
    insert(database, {**document("b"), "id": "mismatch"}, key="b")
    insert(database, document("c"))
    first = backfill.run_backfill(database, limit=2)
    assert first["last_processed_id"] == "b" and first["has_more"]
    second = backfill.run_backfill(database, limit=2, after_id=first["last_processed_id"])
    assert second["counts"]["processed"] == 1 and not second["has_more"]
    assert second["last_processed_id"] == "c"
    empty = backfill.run_backfill(database, after_id="z")
    assert empty["last_processed_id"] is None and empty["counts"]["processed"] == 0


def test_savepoint_rejects_partial_item_and_continues(database, monkeypatch):
    insert(database, document("a"))
    insert(database, document("b", native="456"))
    real_link = project_cases.link_import
    def reject_after_write(db, asset, desc, **kwargs):
        result = real_link(db, asset, desc, **kwargs)
        if asset["id"] == "a":
            raise Conflict("INTERNAL SECRET DETAIL")
        return result
    monkeypatch.setattr(project_cases, "link_import", reject_after_write)
    result = backfill.run_backfill(database, apply=True)
    assert result["counts"]["invalid_source_evidence"] == 1
    assert result["relationships_added"] == 1
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT asset_id FROM project_case_members").fetchall() == [("b",)]


def test_infrastructure_failure_rolls_back_whole_batch_including_schema(database, monkeypatch):
    insert(database, document("a"))
    insert(database, document("b"))
    before = tables(database)
    real_link = project_cases.link_import
    def fail_second(db, asset, desc, **kwargs):
        if asset["id"] == "b":
            raise sqlite3.OperationalError("private database detail")
        return real_link(db, asset, desc, **kwargs)
    monkeypatch.setattr(project_cases, "link_import", fail_second)
    with pytest.raises(sqlite3.OperationalError):
        backfill.run_backfill(database, apply=True)
    assert tables(database) == before


def test_cli_prints_only_safe_aggregates(database, capsys):
    insert(database, document())
    assert backfill.main(["--db", str(database)]) == 0
    text = capsys.readouterr().out
    assert "PRIVATE" not in text and "https:" not in text and str(database) not in text
    assert json.loads(text)["counts"]["processed"] == 1


def test_missing_db_never_created_and_cli_error_is_safe(tmp_path, capsys):
    path = tmp_path / "PRIVATE-PATH.db"
    assert backfill.main(["--db", str(path), "--apply"]) == 1
    assert not path.exists()
    text = capsys.readouterr().out
    assert "PRIVATE" not in text
    assert json.loads(text) == {"error": "backfill_failed", "batch_committed": False}


@pytest.mark.parametrize("limit", [0, -1, 1001, True, 1.5])
def test_invalid_limit(database, limit):
    with pytest.raises(ValueError):
        backfill.run_backfill(database, limit=limit)
