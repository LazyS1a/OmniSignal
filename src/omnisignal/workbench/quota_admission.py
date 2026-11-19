"""Capacity admission derived from the existing image-task and asset ledgers.

This module never spends quota or persists a second counter. A successful claim
is the reservation; its original generation, expiry, transition and receipt are
the only reservation lifecycle. Call admission and claim/import inside the SAME
BEGIN IMMEDIATE transaction. Authentication and task-token checks remain with
the existing task kernel and import path.
"""
from __future__ import annotations

from .acquisition import progress_in_transaction, source_budget


ROLLOUT_TARGETS = (500, 600, 800, 1000)
SOURCES = frozenset({"adsofbrands", "potw", "bpando", "itsnicethat",
                     "huaban", "zcool", "behance"})


def _require(condition, code):
    if not condition:
        from .store import Conflict
        raise Conflict(code)


def inflight(db, *, at, exclude_task_id=None):
    """Read conservative holds, including expired unknown uploads across days.

    A SHA proven to exist anywhere in assets needs no new-image slot. Different
    uncommitted tasks with the same SHA each hold a slot until one commits; this
    conservatism cannot consume actual quota. Pre-upload attempts release on
    expiry because the original token can no longer import. Unknown uploads do
    NOT release on expiry: only the kernel's receipt/reconcile transition does.
    """
    exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='collection_tasks'").fetchone()
    if not exists:
        _require(exclude_task_id is None, "quota_task_not_found")
        return {"total": 0, "by_source": {}, "unknown_uploads": 0}
    rows = db.execute("""SELECT t.source_id,t.status,count(*) AS n FROM collection_tasks t
        WHERE (t.status IN ('uploading','reconciling') OR
            (t.status IN ('claimed','downloading','validating','staged') AND t.expires>?))
        AND (? IS NULL OR t.id<>?)
        AND (t.image_sha IS NULL OR t.image_sha NOT IN (
            SELECT json_extract(a.document,'$.sha256') FROM assets a
            WHERE json_extract(a.document,'$.sha256') IS NOT NULL))
        GROUP BY t.source_id,t.status""", (at, exclude_task_id, exclude_task_id)).fetchall()
    per_source, unknown = {}, 0
    for row in rows:
        per_source[row["source_id"]] = per_source.get(row["source_id"], 0) + row["n"]
        if row["status"] in {"uploading", "reconciling"}:
            unknown += row["n"]
    return {"total": sum(per_source.values()), "by_source": per_source, "unknown_uploads": unknown}


def admission_budget(store, db, source_id, *, task_id=None):
    """Read effective allowance; actual counts are always returned separately.

    task_id excludes only the caller's current reservation. Mutating callers
    must validate its owner/generation/token before committing. Never expose an
    arbitrary client-supplied exclusion through a read-only API.
    """
    _require(source_id in SOURCES, "quota_invalid_source")
    if task_id is not None:
        row = db.execute("SELECT source_id FROM collection_tasks WHERE id=?", (task_id,)).fetchone()
        _require(row is not None and row["source_id"] == source_id, "quota_task_source_mismatch")
    totals = progress_in_transaction(store, db)
    holds = inflight(db, at=store.clock(), exclude_task_id=task_id)
    actual = source_budget(store, source_id, totals=totals)
    # Feed occupied opportunities into the EXISTING hard-cap and morning-share
    # formula. Counting holds towards a source share prevents reserving it twice.
    effective = {**totals,
                 "remaining": None if totals["remaining"] is None else max(0, totals["remaining"] - holds["total"]),
                 "by_source": {key: totals["by_source"].get(key, 0) + holds["by_source"].get(key, 0)
                               for key in totals["by_source"].keys() | holds["by_source"].keys()}}
    available = source_budget(store, source_id, totals=effective)
    waiting = None
    if available["allowed_remaining"] == 0:
        waiting = ("inflight_capacity_reserved" if actual["allowed_remaining"] != 0 else
                   "source_share_reserved" if actual.get("reservation_waiting") else "quota_exhausted")
    return {**actual, "allowed_remaining": available["allowed_remaining"],
            "actual_allowed_remaining": actual["allowed_remaining"],
            "inflight_reserved": holds["total"],
            "source_inflight_reserved": holds["by_source"].get(source_id, 0),
            "inflight_by_source": holds["by_source"],
            "unknown_uploads": holds["unknown_uploads"],
            "new_unique_images": totals["new_unique_images"],
            "admission_waiting_reason": waiting,
            "reservation_basis": "active_collection_tasks_not_ingested_count",
            "effective_reserved_for_other_sources": available.get("reserved_for_other_sources", 0)}


def check_claim(store, db, source_id, task_id):
    """Require a slot before task claim; rollback the whole claim on failure.

    The caller immediately invokes collection_tasks.claim in this transaction;
    that kernel remains authoritative for claimability, owner and generation.
    Persisted SHA from a prior validated attempt can prove a duplicate; a client
    cannot supply a SHA hint to bypass admission.
    """
    _require(db.in_transaction, "quota_transaction_required")
    from .pipeline_control import admission_allowed
    if not admission_allowed(store, 'collection', db=db):
        staged = db.execute("SELECT image_sha FROM collection_tasks WHERE id=?", (task_id,)).fetchone()
        _require(staged is not None and bool(staged['image_sha']), 'pipeline_paused')
    budget = admission_budget(store, db, source_id, task_id=task_id)
    known = db.execute("""SELECT 1 FROM collection_tasks t JOIN assets a
        ON json_extract(a.document,'$.sha256')=t.image_sha WHERE t.id=? LIMIT 1""", (task_id,)).fetchone()
    _require(known is not None or budget["allowed_remaining"] is None
             or budget["allowed_remaining"] > 0, "collection_quota_exhausted")
    return {**budget, "known_duplicate": known is not None}


def import_budget(store, db, source_id, *, task_id=None):
    """Final new-SHA transaction allowance, protecting other in-flight tasks.

    Call ONLY on the new-content path; existing SHA imports still preserve their
    source/project relations without spending quota. The caller keeps the
    existing collection_quota_exhausted rejection and complete import rollback.
    """
    _require(db.in_transaction, "quota_transaction_required")
    return admission_budget(store, db, source_id, task_id=task_id)
