"""Optional image-task ledger. Callers own authentication, budgets and transactions.

No network, file writes, scheduling or model calls live here. Mutators require an
existing transaction; production callers must use BEGIN IMMEDIATE and roll back
the entire import on Conflict. A task token is NOT a source-lease credential.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
import secrets
import uuid


EXTERNAL_SOURCES = frozenset({"huaban", "zcool", "behance"})
PLAN_SOURCES = frozenset({"adsofbrands", "potw", "bpando", "itsnicethat"})
SHA = re.compile(r"[0-9a-f]{64}\Z")
TERMINAL = frozenset({"committed", "duplicate", "failed", "cancelled"})
BEFORE_UPLOAD = frozenset({"claimed", "downloading", "validating", "staged"})
NEXT = {"claimed": "downloading", "downloading": "validating",
        "validating": "staged", "staged": "uploading", "uploading": "reconciling"}


class ReceiptMismatch(ValueError):
    """The original task must be queried again before treating it as imported."""


def confirmed_import(outcome, task_id, source, expected_sha=None):
    """Return the matching durable import receipt, or None for a valid unfinished/refused task.

    The original run may have ended; task identity survives a change of source lease.
    generation is compared to this authoritative task outcome, not the caller's run.
    """
    if (not isinstance(outcome, dict) or outcome.get("task_id") != task_id
            or type(outcome.get("generation")) is not int or outcome["generation"] < 0
            or "receipt" not in outcome or not isinstance(outcome.get("status"), str)):
        raise ReceiptMismatch("receipt_mismatch")
    status, receipt = outcome["status"], outcome["receipt"]
    if status not in {"committed", "duplicate"}:
        if receipt is None and (status == "ready" or status in BEFORE_UPLOAD or status in TERMINAL
                                or status in {"uploading", "reconciling"}):
            return None
        raise ReceiptMismatch("receipt_mismatch")
    owner = "source_lease" if source in EXTERNAL_SOURCES else "plan_run" if source in PLAN_SOURCES else None
    if (not isinstance(receipt, dict) or receipt.get("task_id") != task_id
            or owner is None or receipt.get("owner_kind") != owner or receipt.get("source_id") != source
            or type(receipt.get("generation")) is not int or outcome["generation"] == 0
            or receipt["generation"] != outcome["generation"]
            or not isinstance(receipt.get("asset_id"), str) or not receipt["asset_id"].strip()
            or not isinstance(receipt.get("image_sha"), str) or not SHA.fullmatch(receipt["image_sha"])
            or (expected_sha is not None and expected_sha != receipt["image_sha"])
            or receipt.get("created") is not (status == "committed")
            or outcome.get("ever_upload_started", True) is not True):
        raise ReceiptMismatch("receipt_mismatch")
    return receipt


def _require(condition, code):
    if not condition:
        from .store import Conflict
        raise Conflict(code)


def _text(value, limit=256):
    return isinstance(value, str) and 0 < len(value) <= limit and not any(ord(c) < 32 for c in value)


def _time(at):
    _require(type(at) in (int, float) and math.isfinite(at) and at >= 0, "invalid_task_time")


def _mutation(db, at):
    _require(db.in_transaction, "task_transaction_required")
    _time(at)


def initialize_schema(db):
    """Additive and repeatable; deliberately never executescript/commit."""
    for sql in (
        """CREATE TABLE IF NOT EXISTS collection_tasks(
            id TEXT PRIMARY KEY, identity_key TEXT NOT NULL UNIQUE,
            owner_kind TEXT NOT NULL CHECK(owner_kind IN ('source_lease','plan_run')),
            source_id TEXT NOT NULL, plan_id TEXT, project_id TEXT NOT NULL,
            image_identity TEXT NOT NULL, identity_version TEXT NOT NULL,
            content_version TEXT NOT NULL, run_id TEXT NOT NULL, actor TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('ready','claimed','downloading','validating',
                'staged','uploading','reconciling','committed','duplicate','failed','cancelled')),
            generation INTEGER NOT NULL DEFAULT 0, attempt INTEGER NOT NULL DEFAULT 0,
            token_hash TEXT, expires REAL, image_sha TEXT, byte_count INTEGER,
            created_at REAL NOT NULL, updated_at REAL NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS collection_task_events(
            id INTEGER PRIMARY KEY, task_id TEXT NOT NULL,
            generation INTEGER NOT NULL, action TEXT NOT NULL, at REAL NOT NULL,
            run_id TEXT NOT NULL, actor TEXT NOT NULL,
            FOREIGN KEY(task_id) REFERENCES collection_tasks(id))""",
        """CREATE TABLE IF NOT EXISTS collection_task_receipts(
            task_id TEXT PRIMARY KEY, generation INTEGER NOT NULL, asset_id TEXT NOT NULL,
            image_sha TEXT NOT NULL, created INTEGER NOT NULL CHECK(created IN (0,1)),
            owner_kind TEXT NOT NULL, source_id TEXT NOT NULL, run_id TEXT NOT NULL,
            at REAL NOT NULL, FOREIGN KEY(task_id) REFERENCES collection_tasks(id),
            FOREIGN KEY(asset_id) REFERENCES assets(id))""",
        "CREATE INDEX IF NOT EXISTS collection_tasks_pending ON collection_tasks(source_id,status,updated_at)",
    ):
        db.execute(sql)


def _owner(owner):
    _require(isinstance(owner, dict), "invalid_task_owner")
    kind = owner.get("kind")
    keys = {"kind", "source_id", "run_id", "actor"}
    _require(kind in {"source_lease", "plan_run"}, "invalid_task_owner")
    if kind == "plan_run":
        keys.add("plan_id")
    _require(set(owner) == keys and all(_text(owner[k]) for k in keys), "invalid_task_owner")
    _require(owner["source_id"] in (EXTERNAL_SOURCES if kind == "source_lease" else PLAN_SOURCES),
             "task_owner_source_mismatch")
    if kind == "plan_run":
        _require(owner["actor"] == "collector", "task_plan_actor_mismatch")


def _active_owner(db, owner, at):
    """Check real persisted binding, never accept a caller's 'active=True'.

    The authenticated route must ALSO validate source lease token before calling.
    """
    _owner(owner)
    if owner["kind"] == "source_lease":
        from .local_agent import _read
        state = _read(db, owner["source_id"])
        lease = state.get("lease")
        _require(isinstance(lease, dict) and lease.get("run_id") == owner["run_id"]
                 and lease.get("actor") == owner["actor"], "task_owner_run_mismatch")
        expires = lease.get("expires")
        _require(type(expires) in (int, float) and math.isfinite(expires) and expires > at,
                 "task_owner_expired")
        _require(state["enabled"] and not lease.get("cancelled"), "task_owner_paused")
        return expires
    row = db.execute("SELECT p.document,p.enabled,p.active_run,r.status FROM plans p "
                     "JOIN runs r ON r.plan_id=p.id WHERE p.id=? AND r.id=?",
                     (owner["plan_id"], owner["run_id"])).fetchone()
    _require(row is not None and row["active_run"] == owner["run_id"] and row["status"] == "running",
             "task_owner_run_mismatch")
    _require(json.loads(row["document"]).get("source_id") == owner["source_id"],
             "task_owner_source_mismatch")
    _require(bool(row["enabled"]), "task_owner_paused")
    return at + 300


def _row(db, task_id, owner):
    _owner(owner)
    _require(_text(task_id), "invalid_task_id")
    row = db.execute("SELECT * FROM collection_tasks WHERE id=?", (task_id,)).fetchone()
    _require(row is not None, "task_not_found")
    _require(row["owner_kind"] == owner["kind"] and row["source_id"] == owner["source_id"]
             and row["plan_id"] == owner.get("plan_id"), "task_owner_mismatch")
    return row


def _event(db, task_id, generation, action, at):
    db.execute("INSERT INTO collection_task_events(task_id,generation,action,at,run_id,actor) "
               "SELECT id,?,?,?,run_id,actor FROM collection_tasks WHERE id=?",
               (generation, action, at, task_id))


def get_task(db, task_id, owner):
    """Safe metadata only. Caller authorizes source access, including paused reads."""
    row = _row(db, task_id, owner)
    return {key: row[key] for key in row.keys() if key != "token_hash"}


def outcome(db, task_id, owner):
    row = _row(db, task_id, owner)
    receipt = db.execute("SELECT * FROM collection_task_receipts WHERE task_id=?", (task_id,)).fetchone()
    ever_upload_started = bool(db.execute("""SELECT 1 FROM collection_task_events
        WHERE task_id=? AND action IN ('uploading','reconciling','committed','duplicate') LIMIT 1""",
        (task_id,)).fetchone())
    return {"task_id": task_id, "status": row["status"], "generation": row["generation"],
            "ever_upload_started": ever_upload_started,
            "receipt": None if receipt is None else {**dict(receipt), "created": bool(receipt["created"])}}


def identity_key(source_id, *, project_id, image_identity, identity_version, content_version):
    _require(_text(project_id) and _text(image_identity, 2048) and _text(identity_version, 64)
             and _text(content_version), "invalid_task_identity")
    # Deliberately independent of run/actor/time, so restarts do not create work.
    return hashlib.sha256(json.dumps([source_id, project_id, identity_version,
                                    image_identity, content_version], ensure_ascii=True,
                                   separators=(",", ":")).encode()).hexdigest()


def register(db, owner, *, project_id, image_identity, identity_version="v1",
             content_version="unversioned", at):
    _mutation(db, at)
    _active_owner(db, owner, at)
    key = identity_key(owner["source_id"], project_id=project_id, image_identity=image_identity,
                       identity_version=identity_version, content_version=content_version)
    existing = db.execute("SELECT id FROM collection_tasks WHERE identity_key=?", (key,)).fetchone()
    if existing:
        return get_task(db, existing["id"], owner)
    task_id = uuid.uuid4().hex
    db.execute("""INSERT INTO collection_tasks(id,identity_key,owner_kind,source_id,plan_id,
        project_id,image_identity,identity_version,content_version,run_id,actor,status,created_at,updated_at)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,'ready',?,?)""",
        (task_id, key, owner["kind"], owner["source_id"], owner.get("plan_id"), project_id,
         image_identity, identity_version, content_version, owner["run_id"], owner["actor"], at, at))
    _event(db, task_id, 0, "registered", at)
    return get_task(db, task_id, owner)


def claim(db, task_id, owner, *, expected_generation, at, ttl_seconds=300):
    _mutation(db, at)
    owner_expires = _active_owner(db, owner, at)
    _require(type(expected_generation) is int and expected_generation >= 0, "invalid_task_generation")
    _require(type(ttl_seconds) is int and 1 <= ttl_seconds <= 300, "invalid_task_ttl")
    row = _row(db, task_id, owner)
    _require(row["generation"] == expected_generation, "stale_task_generation")
    recoverable = row["status"] in BEFORE_UPLOAD and row["expires"] is not None and row["expires"] <= at
    _require(row["status"] == "ready" or recoverable, "task_not_claimable")
    token = secrets.token_urlsafe(32)
    generation = expected_generation + 1
    changed = db.execute("""UPDATE collection_tasks SET status='claimed',generation=?,attempt=attempt+1,
        token_hash=?,expires=?,run_id=?,actor=?,updated_at=? WHERE id=? AND generation=?""",
        (generation, hashlib.sha256(token.encode()).hexdigest(), min(at + ttl_seconds, owner_expires),
         owner["run_id"], owner["actor"], at, task_id, expected_generation)).rowcount
    _require(changed == 1, "stale_task_generation")
    _event(db, task_id, generation, "claimed", at)
    return {"task_id": task_id, "generation": generation, "token": token}


def _context(db, context, owner, at, *, require_live=True):
    _require(isinstance(context, dict) and set(context) == {"task_id", "generation", "token"}
             and type(context["generation"]) is int and context["generation"] > 0
             and _text(context["token"], 128), "invalid_task_context")
    row = _row(db, context["task_id"], owner)
    _require(row["generation"] == context["generation"] and row["token_hash"] is not None
             and hmac.compare_digest(row["token_hash"], hashlib.sha256(context["token"].encode()).hexdigest())
             and row["run_id"] == owner["run_id"] and row["actor"] == owner["actor"], "stale_task_context")
    if require_live:
        _require(row["expires"] is not None and row["expires"] > at, "task_attempt_expired")
    return row


def checkpoint(db, context, owner, *, stage, at, image_sha=None, byte_count=None):
    _mutation(db, at)
    _active_owner(db, owner, at)
    row = _context(db, context, owner, at)
    allowed = NEXT.get(row["status"]) == stage or (row["status"] in BEFORE_UPLOAD and stage in {"failed", "cancelled"})
    _require(allowed, "invalid_task_transition")
    if stage == "staged":
        _require(isinstance(image_sha, str) and SHA.fullmatch(image_sha) is not None
                 and type(byte_count) is int and 0 < byte_count <= 10 * 1024 * 1024, "invalid_task_image")
        _require(row["image_sha"] is None or (row["image_sha"] == image_sha and row["byte_count"] == byte_count),
                 "task_content_changed")
    else:
        _require(image_sha is None and byte_count is None, "unexpected_task_image")
    db.execute("UPDATE collection_tasks SET status=?,image_sha=coalesce(?,image_sha),"
               "byte_count=coalesce(?,byte_count),updated_at=? WHERE id=? AND generation=?",
               (stage, image_sha, byte_count, at, row["id"], row["generation"]))
    _event(db, row["id"], row["generation"], stage, at)
    return get_task(db, row["id"], owner)


def reconcile(db, task_id, owner, *, expected_generation, at, reopen=True):
    """Authoritative outcome lookup + generation revocation in one write txn.

    No receipt is not permission to resend until this transaction commits.
    Active uploads must first be reported unknown using their attempt token.
    """
    _mutation(db, at)
    _active_owner(db, owner, at)
    row = _row(db, task_id, owner)
    _require(type(expected_generation) is int and row["generation"] == expected_generation,
             "stale_task_generation")
    result = outcome(db, task_id, owner)
    if result["receipt"] is not None:
        _require(row["status"] in {"committed", "duplicate"}, "task_receipt_inconsistent")
        return result
    _require(row["status"] == "reconciling" or (row["status"] == "uploading"
             and row["expires"] is not None and row["expires"] <= at), "task_not_reconcilable")
    if not reopen:
        return result
    db.execute("UPDATE collection_tasks SET generation=generation+1,status='ready',token_hash=NULL,"
               "expires=NULL,run_id=?,actor=?,updated_at=? WHERE id=? AND generation=?",
               (owner["run_id"], owner["actor"], at, task_id, expected_generation))
    _event(db, task_id, expected_generation + 1, "attempt_revoked", at)
    return outcome(db, task_id, owner)


def retry_preupload(db, task_id, owner, *, expected_generation, at):
    """Explicit operator recovery, once, only for a provably pre-upload failure.

    No model job is touched. Original failed events and attempt count remain.
    A repeated request before the next claim is idempotent, not a new attempt.
    """
    _mutation(db, at)
    _active_owner(db, owner, at)
    row = _row(db, task_id, owner)
    _require(owner['kind'] == 'source_lease', 'retry_external_source_only')
    _require(type(expected_generation) is int and row['generation'] == expected_generation, 'stale_task_generation')
    _require(db.execute('SELECT 1 FROM collection_task_receipts WHERE task_id=?',(task_id,)).fetchone() is None,
             'retry_receipt_exists')
    events = list(db.execute('SELECT action,generation FROM collection_task_events WHERE task_id=? ORDER BY id',(task_id,)))
    _require(not any(r['action'] in {'uploading','reconciling','committed','duplicate'} for r in events), 'retry_upload_may_have_started')
    _require(row['image_sha'] is None and row['byte_count'] is None, 'retry_image_already_staged')
    retries = [r for r in events if r['action'] == 'preupload_retry_authorized']
    if row['status'] == 'ready' and retries and retries[-1]['generation'] == row['generation']:
        return outcome(db,task_id,owner)
    _require(row['status'] == 'failed' and not retries, 'retry_not_eligible')
    db.execute("UPDATE collection_tasks SET status='ready',generation=generation+1,token_hash=NULL,expires=NULL,run_id=?,actor=?,updated_at=? WHERE id=?",
               (owner['run_id'],owner['actor'],at,task_id))
    _event(db,task_id,row['generation']+1,'preupload_retry_authorized',at)
    return outcome(db,task_id,owner)


def commit_import(db, context, owner, *, asset_id, image_sha, created, at):
    """Run only inside Store's validated import transaction, after legacy receipt.

    Validates staged bytes SHA and an actual asset row. External imports must
    also have the original same-run source receipt. Budget accounting stays in
    Store; this function neither decides nor charges collection capacity.
    """
    _mutation(db, at)
    _active_owner(db, owner, at)
    row = _context(db, context, owner, at)
    _require(_text(asset_id) and isinstance(image_sha, str) and SHA.fullmatch(image_sha) is not None
             and type(created) is bool, "invalid_task_import")
    _require(row["image_sha"] == image_sha, "task_image_mismatch")
    existing = outcome(db, row["id"], owner)["receipt"]
    if existing is not None:
        _require(row["status"] in {"committed", "duplicate"} and existing["generation"] == row["generation"]
                 and existing["asset_id"] == asset_id and existing["image_sha"] == image_sha,
                 "task_receipt_conflict")
        return existing
    _require(row["status"] == "uploading", "task_not_uploading")
    asset = db.execute("SELECT document FROM assets WHERE id=?", (asset_id,)).fetchone()
    _require(asset is not None and json.loads(asset["document"]).get("sha256") == image_sha,
             "task_asset_mismatch")
    if owner["kind"] == "source_lease":
        original = db.execute("SELECT source_id,asset_id,created FROM local_collection_imports WHERE run_id=? AND image_sha=?",
                              (owner["run_id"], image_sha)).fetchone()
        _require(original is not None and original["source_id"] == owner["source_id"]
                 and original["asset_id"] == asset_id, "task_legacy_receipt_missing")
        # A previous same-run SHA import can be reused by a second task; the
        # current validated Store created=False is authoritative for this task.
        _require(not created or original["created"] == 1, "task_created_mismatch")
    db.execute("INSERT INTO collection_task_receipts VALUES(?,?,?,?,?,?,?,?,?)",
               (row["id"], row["generation"], asset_id, image_sha, int(created), owner["kind"],
                owner["source_id"], owner["run_id"], at))
    terminal = "committed" if created else "duplicate"
    db.execute("UPDATE collection_tasks SET status=?,updated_at=? WHERE id=? AND generation=?",
               (terminal, at, row["id"], row["generation"]))
    _event(db, row["id"], row["generation"], terminal, at)
    return outcome(db, row["id"], owner)["receipt"]
