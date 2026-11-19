"""Explicit rebaseline planning for a separate, recipient-bound library feed.

No source edits, paid analysis or history copying. Initialization only freezes
the operator's chosen target; the existing worker signs fresh eligible cases.
"""
from collections import Counter
from copy import deepcopy
import json
import os
from pathlib import Path
import re

from omnisignal.knowledge.release import _atomic_json, _file, _lock
from omnisignal.knowledge.scope import recipient_key, validate_library_recipient
from .publication_use import digest, library_recipient, permits_internal_delivery, validate_policy
from .store import asset_from_row, encode, require, stamp


def base_root(store, override=None):
    return Path(override or os.getenv("OMNISIGNAL_KNOWLEDGE_DIR", str(store.root / "published")))


def library_root(base, recipient):
    # Keep Windows fixture/worktree paths below ordinary MAX_PATH. The marker
    # still compares the complete recipient, so a prefix collision fails shut.
    return _file(Path(base), "libraries/" + recipient_key(recipient)[:24])


def publication_targets(base):
    """Discover explicitly initialized namespaces; never infer a new audience."""
    base = Path(base)
    targets = [(base, None)]
    directory = _file(base, "libraries")
    if directory.exists():
        require(directory.is_dir(), "invalid_library_directory")
        for entry in sorted(directory.iterdir()):
            require(not entry.is_symlink(), "invalid_library_directory")
            marker = _file(base, "libraries/" + entry.name + "/.workbench/library-target.json")
            if not marker.exists():
                continue
            require(marker.stat().st_size <= 16000, "invalid_library_target")
            value = json.loads(marker.read_text(encoding="utf-8"))
            recipient = validate_library_recipient(value.get("recipient"))
            require(entry.name == recipient_key(recipient)[:24], "invalid_library_target")
            targets.append((entry, recipient))
    return targets


def target_root(store, policy, override=None):
    base = base_root(store, override)
    recipient = library_recipient(policy)
    return library_root(base, recipient) if recipient is not None else base


def require_library_target(root, policy):
    recipient = library_recipient(policy)
    require(recipient is not None, "library_publication_policy_required")
    marker = _file(Path(root), ".workbench/library-target.json")
    require(marker.is_file() and marker.stat().st_size <= 16000, "library_rebaseline_not_initialized")
    value = json.loads(marker.read_text(encoding="utf-8"))
    require(value.get("recipient") == recipient and value.get("policy_sha256") == digest(policy), "library_rebaseline_policy_changed")
    extension_id = value.get("policy_extension_id")
    if extension_id is not None:
        record = _read_extension(_extension_file(root, extension_id))
        require(record is not None and record.get("status") == "completed"
                and record.get("extension_id") == extension_id and record.get("new_marker") == value
                and digest(record.get("new_policy")) == digest(policy), "library_policy_extension_incomplete")
    return value


def _extension_file(root, extension_id):
    require(isinstance(extension_id, str) and re.fullmatch(r"[0-9a-f]{64}", extension_id), "invalid_library_policy_extension")
    return _file(Path(root), ".workbench/extensions/" + extension_id[:24] + ".json")


def _read_extension(path):
    if not path.exists():
        return None
    require(path.is_file() and path.stat().st_size <= 64000, "invalid_library_policy_extension")
    value = json.loads(path.read_text(encoding="utf-8"))
    require(isinstance(value, dict), "invalid_library_policy_extension")
    return value


def extend_library_feed_policy(store, previous_policy, new_policy, actor, *, publication_root=None):
    """Explicitly extend one initialized feed, without changing any content/grant.

    SQLite binds the journal and audits first; the atomic file is the publication
    gate. A crash after marker replacement stays closed until this same operation
    is resumed. Neither a missing initialization nor an unexpected marker is fixed.
    """
    previous_policy, new_policy = validate_policy(previous_policy), validate_policy(new_policy)
    recipient = library_recipient(previous_policy)
    require(previous_policy is not None and new_policy is not None and recipient is not None,
            "library_publication_policy_required")
    require(recipient == library_recipient(new_policy) and previous_policy["purpose"] == new_policy["purpose"],
            "library_policy_extension_recipient_changed")
    before, after = set(previous_policy["source_ids"]), set(new_policy["source_ids"])
    require(before < after, "library_policy_extension_requires_added_sources")
    require(isinstance(actor, str) and 0 < len(actor.strip()) <= 200, "invalid_library_policy_extension_actor")
    transition = {"recipient": recipient, "previous_policy_sha256": digest(previous_policy),
                  "new_policy_sha256": digest(new_policy), "added_source_ids": sorted(after - before)}
    extension_id = digest(transition)
    root = target_root(store, previous_policy, publication_root)
    marker = _file(root, ".workbench/library-target.json")
    require(marker.is_file(), "library_rebaseline_not_initialized")
    journal = _extension_file(root, extension_id)
    key = "library-policy-extension:" + extension_id
    # Use the same DB -> workbench lock order as publication. The file lock is
    # held across the explicit commits needed for crash-safe file/DB handoff.
    with store.db() as db:
        db.execute("BEGIN IMMEDIATE")
        with _lock(root / ".workbench"):
            require(marker.stat().st_size <= 16000, "invalid_library_target")
            current = json.loads(marker.read_text(encoding="utf-8"))
            row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            on_disk = _read_extension(journal)
            if row is None:
                require(on_disk is None, "library_policy_extension_journal_mismatch")
                # Includes verification of any prior completed extension. Merely
                # replacing a mismatched policy digest is never an allowed repair.
                previous_marker = require_library_target(root, previous_policy)
                next_marker = {**deepcopy(previous_marker), "policy_sha256": digest(new_policy),
                               "policy_extension_id": extension_id}
                record = {"schema_version": 1, "extension_id": extension_id, "status": "prepared",
                          **transition, "previous_policy": previous_policy, "new_policy": new_policy,
                          "previous_marker": previous_marker, "new_marker": next_marker,
                          "actor": actor, "prepared_at": stamp()}
                db.execute("INSERT INTO meta(key,value) VALUES(?,?)", (key, encode(record)))
                store.audit(db, "library-policy-extension:" + extension_id, actor,
                            "library_feed_policy_extension_prepared", transition)
                db.commit()
            else:
                record = json.loads(row[0])
                require(isinstance(record, dict) and record.get("extension_id") == extension_id
                        and all(record.get(k) == v for k, v in transition.items())
                        and record.get("previous_policy") == previous_policy and record.get("new_policy") == new_policy
                        and record.get("status") in {"prepared", "completed"}, "library_policy_extension_journal_mismatch")
                db.commit()
            prepared = {k: v for k, v in record.items() if k != "completed_at"}
            prepared["status"] = "prepared"
            require(on_disk is None or on_disk == prepared or on_disk == record,
                    "library_policy_extension_journal_mismatch")
            if record["status"] == "completed":
                require(current == record["new_marker"] and on_disk is not None,
                        "library_policy_extension_marker_changed")
            else:
                require(current in (record["previous_marker"], record["new_marker"]),
                        "library_policy_extension_marker_changed")
                require(on_disk is not None or current == record["previous_marker"],
                        "library_policy_extension_journal_missing")
                if on_disk is None:
                    journal.parent.mkdir(parents=True, exist_ok=True)
                    _atomic_json(journal, prepared)
                if current == record["previous_marker"]:
                    _atomic_json(marker, record["new_marker"])
                db.execute("BEGIN IMMEDIATE")
                record = {**record, "status": "completed", "completed_at": stamp()}
                db.execute("UPDATE meta SET value=? WHERE key=?", (encode(record), key))
                store.audit(db, "library-policy-extension:" + extension_id, actor,
                            "library_feed_policy_extended", transition)
                db.commit()
            # Only after the durable completion audit may readers accept the new
            # marker. Replaying this write repairs interruption, not changed data.
            if on_disk != record:
                _atomic_json(journal, record)
            require_library_target(root, new_policy)
            return {"extension_id": extension_id, "status": "completed", **transition,
                    "prepared_at": record["prepared_at"], "completed_at": record["completed_at"]}


def library_rebaseline_plan(store, policy, *, publication_root=None):
    from .review import validate_automated_quality
    from .taxonomy import fresh_taxonomy
    policy = validate_policy(policy)
    recipient = library_recipient(policy)
    require(recipient is not None, "library_publication_policy_required")
    selected, reasons = [], Counter()
    with store.db() as db:
        for row in db.execute("SELECT * FROM assets ORDER BY id"):
            try:
                asset = asset_from_row(row, strict=True)
                require(asset.get("status") == "accepted" and asset.get("publication_status") != "withdrawn", "not_current_accepted")
                require(asset.get("source_id") in policy["source_ids"] and asset.get("permissions", {}).get("analysis") == "allowed"
                        and permits_internal_delivery(asset, policy), "outside_library_use_scope")
                validate_automated_quality(db, asset)
                require(fresh_taxonomy(asset) is not None, "taxonomy_missing")
                selected.append({"id": asset["id"], "revision": asset["revision"], "sha256": asset["sha256"],
                                 "input_sha256": digest({k: v for k, v in asset.items() if k not in {"publication_status", "publication_version"}})})
            except (ValueError, KeyError, TypeError):
                # No model/provider output, source text or inferred right is returned.
                reasons["not_eligible_for_current_library_policy"] += 1
    value = {"schema_version": 1, "recipient": recipient, "policy_sha256": digest(policy), "assets": selected}
    return {**value, "plan_sha256": digest(value), "eligible_count": len(selected), "blocked": dict(reasons),
            "read_only": True, "model_calls": 0, "scope_migration": "new_feed_only"}


def initialize_library_feed(store, policy, expected_plan_sha256, *, publication_root=None):
    """Explicit local activation step; does not sign or submit a job."""
    policy = validate_policy(policy)
    plan = library_rebaseline_plan(store, policy, publication_root=publication_root)
    require(plan["plan_sha256"] == expected_plan_sha256, "library_rebaseline_plan_changed")
    root = target_root(store, policy, publication_root)
    with _lock(root / ".workbench"):
        marker = _file(root, ".workbench/library-target.json")
        if marker.exists():
            return require_library_target(root, policy)
        require(not (root / "latest.json").exists() and not (root / "releases").exists()
                and not (root / "withdrawals").exists(), "library_target_must_be_empty")
        value = {"schema_version": 1, "recipient": plan["recipient"], "policy_sha256": plan["policy_sha256"],
                 "rebaseline_plan_sha256": expected_plan_sha256, "initialized_at": stamp(),
                 "initial_eligible_count": plan["eligible_count"], "authorization_source": "operator_policy"}
        _atomic_json(marker, value)
    return value
