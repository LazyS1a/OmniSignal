"""Bounded, evidence-only historical project backfill; dry run by default.

No Store instance, image decoding, model calls, network access, permissions or
qualification events. Applying writes only the additive project relationship
tables. A savepoint isolates rejected evidence; infrastructure errors roll back
the entire batch, including its schema changes.
"""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from omnisignal.workbench import project_cases
from omnisignal.workbench.store import Conflict


def run_backfill(db_path, *, apply=False, limit=100, after_id=None):
    """Scan one lexicographic ID batch; cursor includes skipped rows too.

    Historical means first *observed now*, never retroactively qualified. SHA
    provenance is taken from the existing asset record, not re-decoded or newly
    verified. Missing or contradictory evidence is never reconstructed from an
    import receipt or another asset's provenance.
    """
    from omnisignal.workbench.project_identity import describe_import

    if type(apply) is not bool or type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("invalid_backfill_options")
    if after_id is not None and (not isinstance(after_id, str) or len(after_id) > 256):
        raise ValueError("invalid_backfill_cursor")
    uri = Path(db_path).resolve().as_uri() + ("?mode=rw" if apply else "?mode=ro")
    counts = Counter(processed=0, eligible=0, verified_identity=0, provisional_identity=0,
                     unsupported_or_unverifiable=0, invalid_asset_document=0, invalid_source_evidence=0)
    linked = added = 0
    at = datetime.now(timezone.utc).isoformat()
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        if not apply:
            db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        try:
            rows = db.execute("SELECT id,document FROM assets WHERE id>? ORDER BY id LIMIT ?",
                              (after_id or "", limit + 1)).fetchall()
            batch = rows[:limit]
            if apply:
                project_cases.initialize_schema(db)
            for row in batch:
                counts["processed"] += 1
                try:
                    asset = json.loads(row["document"])
                    if (not isinstance(asset, dict) or asset.get("id") != row["id"]
                            or not isinstance(asset.get("sha256"), str)
                            or not re.fullmatch(r"[0-9a-f]{64}", asset["sha256"])):
                        raise ValueError("invalid_asset_document")
                except (ValueError, TypeError):
                    counts["invalid_asset_document"] += 1
                    continue
                if apply:
                    db.execute("SAVEPOINT project_case_backfill_item")
                try:
                    descriptor = describe_import(asset, asset["sha256"], historical=True)
                    if descriptor is None:
                        counts["unsupported_or_unverifiable"] += 1
                    else:
                        result = project_cases.link_import(db, asset, descriptor, at=at, historical=True) if apply else None
                        counts["eligible"] += 1
                        counts[descriptor["identity_status"] + "_identity"] += 1
                        if apply:
                            linked += 1
                            added += int(result["relationship_added"])
                except (Conflict, ValueError, TypeError):
                    if apply:
                        db.execute("ROLLBACK TO SAVEPOINT project_case_backfill_item")
                    counts["invalid_source_evidence"] += 1
                finally:
                    if apply:
                        db.execute("RELEASE SAVEPOINT project_case_backfill_item")
            if apply:
                db.commit()
            else:
                db.rollback()
        except BaseException:
            db.rollback()
            raise
    return {"schema_version": 1, "generated_at": at, "mode": "apply" if apply else "dry_run",
            "counts": dict(counts), "relationships_linked": linked if apply else None,
            "relationships_added": added if apply else None,
            "last_processed_id": batch[-1]["id"] if batch else None, "has_more": len(rows) > limit,
            "image_bytes_revalidated": False, "qualification_events_created": 0,
            "historical": True}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, help="Explicit existing SQLite database path")
    parser.add_argument("--apply", action="store_true", help="Apply this bounded batch (default is read-only)")
    parser.add_argument("--limit", type=int, default=100, help="Maximum rows, 1..1000")
    parser.add_argument("--after-id", default=None, help="Exclusive lexicographic asset-ID cursor")
    args = parser.parse_args(argv)
    try:
        result = run_backfill(args.db, apply=args.apply, limit=args.limit, after_id=args.after_id)
    except Exception:
        # Never echo a document, account, path or database exception payload.
        print(json.dumps({"error": "backfill_failed", "batch_committed": False}))
        return 1
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
