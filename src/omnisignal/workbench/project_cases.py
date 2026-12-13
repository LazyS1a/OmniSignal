"""Source-project relationships; all writes belong to the caller's transaction.

This module neither grants permissions nor changes legacy asset/case identifiers.
Observations and occurrences are append-only. Roles are an explicit editorial
projection; importing an image never selects a hero or establishes completeness.
"""
from __future__ import annotations

import hashlib
import json
import re


ROLES = frozenset({"hero", "overview", "detail", "application", "process", "comparison", "unknown"})
STATES = frozenset({"unknown", "partial", "snapshot_complete", "truncated", "blocked"})


def _require(condition, message):
    # Store initializes this module, so avoid a module-level circular dependency.
    if not condition:
        from .store import Conflict
        raise Conflict(message)


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _id(prefix, *parts):
    return prefix + hashlib.sha256(_json(parts).encode()).hexdigest()


def _observation_facts(descriptor):
    # Identity adapter intentionally excludes a legacy reference from its key:
    # filling that reference is not a new page observation or a new case revision.
    return {key: value for key, value in descriptor.items() if key != "legacy_project_id"}


def initialize_schema(db):
    """Add tables without implicit commits (not sqlite3.executescript)."""
    statements = (
        """CREATE TABLE IF NOT EXISTS project_source_projects(
            id TEXT PRIMARY KEY, source_id TEXT NOT NULL, native_project_id TEXT NOT NULL,
            descriptor TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            UNIQUE(source_id,native_project_id))""",
        """CREATE TABLE IF NOT EXISTS project_cases(
            id TEXT PRIMARY KEY, source_project_id TEXT NOT NULL UNIQUE
                REFERENCES project_source_projects(id),
            revision INTEGER NOT NULL CHECK(revision>=1), required_roles TEXT NOT NULL,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS project_observations(
            id TEXT PRIMARY KEY, source_project_id TEXT NOT NULL
                REFERENCES project_source_projects(id),
            observation_key TEXT NOT NULL, descriptor TEXT NOT NULL,
            historical INTEGER NOT NULL CHECK(historical IN (0,1)), observed_at TEXT NOT NULL,
            UNIQUE(source_project_id,observation_key,historical))""",
        """CREATE TABLE IF NOT EXISTS project_occurrences(
            id TEXT PRIMARY KEY, observation_id TEXT NOT NULL REFERENCES project_observations(id),
            asset_id TEXT NOT NULL REFERENCES assets(id), image_sha TEXT NOT NULL,
            created_at TEXT NOT NULL, UNIQUE(observation_id,asset_id))""",
        """CREATE TABLE IF NOT EXISTS project_case_members(
            case_id TEXT NOT NULL REFERENCES project_cases(id),
            asset_id TEXT NOT NULL REFERENCES assets(id), image_sha TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'unknown' CHECK(role IN
                ('hero','overview','detail','application','process','comparison','unknown')),
            created_at TEXT NOT NULL, PRIMARY KEY(case_id,asset_id))""",
        """CREATE UNIQUE INDEX IF NOT EXISTS project_case_one_hero
            ON project_case_members(case_id) WHERE role='hero'""",
        """CREATE INDEX IF NOT EXISTS project_observations_source
            ON project_observations(source_project_id)""",
        """CREATE INDEX IF NOT EXISTS project_occurrences_asset
            ON project_occurrences(asset_id)""",
    )
    for statement in statements:
        db.execute(statement)
    from .project_snapshots import initialize_schema as initialize_snapshots
    initialize_snapshots(db)


def _validate_descriptor(descriptor):
    _require(isinstance(descriptor, dict), "project_descriptor_invalid")
    _require(descriptor.get("schema_version") == 1, "project_descriptor_version")
    for name in ("source_id", "native_project_id", "source_url"):
        value = descriptor.get(name)
        _require(isinstance(value, str) and 0 < len(value) <= 4096, "project_descriptor_" + name)
    legacy = descriptor.get("legacy_project_id")
    _require(legacy is None or (isinstance(legacy, str) and len(legacy) <= 4096), "project_descriptor_legacy_project_id")
    _require(descriptor.get("identity_status") in {"verified", "provisional"}, "project_identity_status")
    _require(descriptor.get("item_kind") in {"project", "article", "pin", "ad_entry"}, "project_item_kind")
    _require(isinstance(descriptor.get("observation_key"), str)
             and re.fullmatch(r"[0-9a-f]{64}", descriptor["observation_key"]), "project_observation_key")
    manifest = descriptor.get("manifest")
    _require(isinstance(manifest, dict) and manifest.get("coverage_state") in STATES, "project_manifest_invalid")
    for key in ("discovered_count", "expected_count", "candidate_count"):
        value = manifest.get(key)
        _require(value is None or (type(value) is int and value >= 0), "project_manifest_count")
    _require(isinstance(descriptor.get("evidence"), dict), "project_evidence_invalid")
    try:
        encoded = _json(descriptor)
    except (ValueError, TypeError):
        _require(False, "project_descriptor_json")
    _require(len(encoded.encode()) <= 65536, "project_descriptor_too_large")
    return encoded


def link_import(db, asset, descriptor, *, at, historical=False):
    """Link an already-persisted asset, including a global-SHA duplicate.

    Source identity comes from the validated *incoming* descriptor, not from the
    retained asset's first attribution. Any failure must roll back the caller's
    whole import transaction. No helper in this module commits or rolls back.
    """
    _require(db.in_transaction, "project_transaction_required")
    _require(type(historical) is bool, "project_historical_invalid")
    _require(isinstance(at, str) and bool(at), "project_timestamp_required")
    encoded = _validate_descriptor(descriptor)
    _require(isinstance(asset, dict) and isinstance(asset.get("id"), str), "project_asset_invalid")
    sha = asset.get("sha256")
    _require(isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{64}", sha), "project_asset_sha_invalid")
    stored = db.execute("SELECT document FROM assets WHERE id=?", (asset["id"],)).fetchone()
    _require(stored is not None and json.loads(stored["document"]).get("sha256") == sha,
             "project_asset_not_persisted")
    source_id, native_id = descriptor["source_id"], descriptor["native_project_id"]
    project_id = _id("sp_", source_id, native_id)
    case_id = _id("pc_", source_id, native_id)
    observation_id = _id("po_", project_id, descriptor["observation_key"], historical)
    previous = db.execute("SELECT descriptor FROM project_observations WHERE id=?", (observation_id,)).fetchone()
    _require(previous is None or _observation_facts(json.loads(previous["descriptor"]))
             == _observation_facts(descriptor), "project_observation_conflict")
    member = db.execute("SELECT image_sha FROM project_case_members WHERE case_id=? AND asset_id=?",
                        (case_id, asset["id"])).fetchone()
    _require(member is None or member["image_sha"] == sha, "project_member_sha_conflict")
    existing = db.execute("SELECT revision FROM project_cases WHERE id=?", (case_id,)).fetchone()
    db.execute("""INSERT OR IGNORE INTO project_source_projects
        (id,source_id,native_project_id,descriptor,created_at,updated_at) VALUES(?,?,?,?,?,?)""",
               (project_id, source_id, native_id, encoded, at, at))
    db.execute("""INSERT OR IGNORE INTO project_cases
        (id,source_project_id,revision,required_roles,created_at,updated_at) VALUES(?,?,1,?,?,?)""",
               (case_id, project_id, '["hero"]', at, at))
    if previous is None:
        db.execute("""INSERT INTO project_observations
            (id,source_project_id,observation_key,descriptor,historical,observed_at) VALUES(?,?,?,?,?,?)""",
                   (observation_id, project_id, descriptor["observation_key"], encoded, int(historical), at))
        # Historical backfill must not replace an already observed live view.
        live = db.execute("SELECT 1 FROM project_observations WHERE source_project_id=? AND historical=0 LIMIT 1",
                          (project_id,)).fetchone()
        if not historical or live is None:
            db.execute("UPDATE project_source_projects SET descriptor=?,updated_at=? WHERE id=?", (encoded, at, project_id))
    occurrence_added = db.execute("""INSERT OR IGNORE INTO project_occurrences
        (id,observation_id,asset_id,image_sha,created_at) VALUES(?,?,?,?,?)""",
        (_id("pi_", observation_id, asset["id"]), observation_id, asset["id"], sha, at)).rowcount == 1
    if member is None:
        db.execute("""INSERT INTO project_case_members(case_id,asset_id,image_sha,role,created_at)
            VALUES(?,?,?,'unknown',?)""", (case_id, asset["id"], sha, at))
    if existing is not None and (previous is None or member is None or occurrence_added):
        db.execute("UPDATE project_cases SET revision=revision+1,updated_at=? WHERE id=?", (at, case_id))
    revision = db.execute("SELECT revision FROM project_cases WHERE id=?", (case_id,)).fetchone()["revision"]
    return {"case_id": case_id, "source_project_id": project_id, "observation_id": observation_id,
            "revision": revision, "relationship_added": member is None}


def get_case(db, case_id):
    row = db.execute("SELECT * FROM project_cases WHERE id=?", (case_id,)).fetchone()
    _require(row is not None, "project_case_not_found")
    source = db.execute("SELECT * FROM project_source_projects WHERE id=?", (row["source_project_id"],)).fetchone()
    members = [dict(item) for item in db.execute("""SELECT asset_id,image_sha,role FROM project_case_members
        WHERE case_id=? ORDER BY asset_id""", (case_id,))]
    observations = []
    for item in db.execute("SELECT * FROM project_observations WHERE source_project_id=? ORDER BY observed_at,id",
                           (row["source_project_id"],)):
        descriptor = json.loads(item["descriptor"])
        observations.append({"id": item["id"], "manifest": descriptor["manifest"],
                             "evidence": descriptor["evidence"], "historical": bool(item["historical"]),
                             "observed_at": item["observed_at"], "observation_key": item["observation_key"]})
    result = {"id": row["id"], "revision": row["revision"], "source_project_id": source["id"],
            "hero_asset_id": next((item["asset_id"] for item in members if item["role"] == "hero"), None),
            "required_roles": json.loads(row["required_roles"]),
            "source_project": {**json.loads(source["descriptor"]), "id": source["id"]},
            "members": members, "observations": observations,
            "created_at": row["created_at"], "updated_at": row["updated_at"]}
    from .project_snapshots import current
    result['source_snapshot'] = current(db, result)
    return result


def reader_sources(db, asset):
    """Source links and displayable siblings for the asset detail view."""
    if (asset["status"] == "excluded" or asset.get("publication_status") == "withdrawn"
            or asset.get("storage_consistency") == "revision_mismatch"):
        return []
    # Use this image's own source observations, including duplicate imports.
    rows = db.execute("""
        SELECT DISTINCT c.id, o.descriptor
        FROM project_occurrences x
        JOIN project_observations o ON o.id=x.observation_id
        JOIN project_cases c ON c.source_project_id=o.source_project_id
        WHERE x.asset_id=? AND x.image_sha=? ORDER BY c.id, o.id
    """, (asset["id"], asset["sha256"]))
    groups = {}
    for row in rows:
        source = json.loads(row["descriptor"])
        group = groups.setdefault(row["id"], {
            "source_id": source["source_id"], "url": source["source_url"],
            "is_work": False, "images": [],
        })
        if source["item_kind"] == "project" and source["identity_status"] == "verified":
            group["is_work"] = True
    for case_id, group in groups.items():
        # A shared SHA can occur in multiple projects. Display approval belongs
        # to the retained asset's own source context.
        members = db.execute("""
            SELECT a.id, json_extract(a.document, '$.title') AS title
            FROM project_case_members m JOIN assets a ON a.id=m.asset_id
            WHERE m.case_id=? AND a.id!=? AND a.status!='excluded'
              AND json_extract(a.document, '$.id')=a.id
              AND json_extract(a.document, '$.revision')=a.revision
              AND json_extract(a.document, '$.status')=a.status
              AND json_extract(a.document, '$.publication_status') IS NOT 'withdrawn'
              AND json_extract(a.document, '$.permissions.display')='allowed'
              AND json_extract(a.document, '$.sha256')=m.image_sha
              AND json_extract(a.document, '$.source_id')=?
              AND EXISTS (
                  SELECT 1 FROM project_occurrences x
                  JOIN project_observations o ON o.id=x.observation_id
                  JOIN project_cases c ON c.source_project_id=o.source_project_id
                  WHERE c.id=m.case_id AND x.asset_id=a.id AND x.image_sha=m.image_sha
                    AND (json_extract(o.descriptor, '$.source_url')=json_extract(a.document, '$.source_url')
                         OR json_extract(o.descriptor, '$.legacy_project_id')=json_extract(a.document, '$.project_id'))
              )
            ORDER BY m.created_at, a.id
        """, (case_id, asset["id"], group["source_id"]))
        group["images"] = [dict(member) for member in members]
    return list(groups.values())


def list_cases(db, *, limit=50, offset=0):
    _require(type(limit) is int and 1 <= limit <= 100, "project_limit_invalid")
    _require(type(offset) is int and offset >= 0, "project_offset_invalid")
    ids = db.execute("SELECT id FROM project_cases ORDER BY updated_at DESC,id LIMIT ? OFFSET ?", (limit, offset)).fetchall()
    return [get_case(db, row["id"]) for row in ids]


def set_roles(db, case_id, expected_revision, roles, *, at):
    """Patch member roles. Switching hero requires clearing the old hero too."""
    _require(db.in_transaction, "project_transaction_required")
    _require(type(expected_revision) is int, "project_revision_invalid")
    _require(isinstance(at, str) and bool(at), "project_timestamp_required")
    case = get_case(db, case_id)
    _require(case["revision"] == expected_revision, "project_revision_conflict")
    _require(isinstance(roles, dict), "project_roles_invalid")
    current = {item["asset_id"]: item["role"] for item in case["members"]}
    _require(all(key in current and isinstance(value, str) and value in ROLES for key, value in roles.items()),
             "project_roles_invalid")
    updated = {**current, **roles}
    _require(sum(value == "hero" for value in updated.values()) <= 1, "project_multiple_heroes")
    changes = {key: value for key, value in updated.items() if value != current[key]}
    if changes:
        # Clear first to allow a hero swap under the unique partial index.
        for key in changes:
            db.execute("UPDATE project_case_members SET role='unknown' WHERE case_id=? AND asset_id=?", (case_id, key))
        for key, role in changes.items():
            db.execute("UPDATE project_case_members SET role=? WHERE case_id=? AND asset_id=?", (role, case_id, key))
        db.execute("UPDATE project_cases SET revision=revision+1,updated_at=? WHERE id=?", (at, case_id))
    return get_case(db, case_id)
