"""Adapter boundary. A legacy review.* label is never an observation binding."""

import hashlib
import json

from .. import inspiration_methods as index
from .supplements import supplement
from ..publication_use import existing_basis


def digest(value):
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def material(db, asset_id):
    row = db.execute("SELECT * FROM inspiration_decisions WHERE asset_id=?", (asset_id,)).fetchone()
    if not row:
        return None
    pair = index.current(db, row)
    if not pair:
        return None
    asset, card = pair
    if row["action"] == "archive" and (card["job_id"] or card["observations"]):
        return None
    card = supplement(db, asset, card)
    if (
        not card
        or not card["job_id"]
        or not card["observations"]
        or any(o["id"].startswith("review.") for o in card["observations"])
    ):
        return None
    job = db.execute(
        "SELECT details_sha256 FROM analysis_jobs WHERE id=? AND status='completed'", (card["job_id"],)
    ).fetchone()
    if not job or not job[0]:
        return None
    groups = [
        r[0]
        for r in db.execute(
            """SELECT DISTINCT c.id FROM project_occurrences x
               JOIN project_observations o ON x.observation_id=o.id
               JOIN project_cases c ON o.source_project_id=c.source_project_id
               WHERE x.asset_id=? AND x.image_sha=? AND json_extract(o.descriptor,'$.source_id')=?
               AND (json_extract(o.descriptor,'$.source_url')=? OR
                    json_extract(o.descriptor,'$.legacy_project_id')=?) ORDER BY c.id""",
            (asset_id, row["sha"], asset["source_id"], asset["source_url"], asset.get("project_id") or None),
        )
    ]
    source = {
        "asset": asset_id,
        "revision": row["revision"],
        "sha": row["sha"],
        "job": card["job_id"],
        "source_revision": card["source_revision"],
        "analysis": job[0],
        "review": digest(card),
        "groups": groups
        or [
            digest(
                [
                    asset.get("source_id"),
                    (
                        asset.get("project_id")
                        if asset.get("project_id") not in {None, "", asset_id}
                        else asset["source_url"]
                    ),
                ]
            )
        ],
    }
    return {
        "binding": source,
        "task": card["task"],
        "known": card["method"],
        "conditions": card["applicability"],
        "limits": card["limitations"],
        "observations": card["observations"],
        "medium": (asset.get("reviewed_taxonomy") or {}).get("tags", {}).get("medium", []),
        "title": asset["title"],
        "url": asset["source_url"],
        "asset_record": asset,
    }


def permitted(db, deps, policy=None, cache=None):
    cache = {} if cache is None else cache
    for binding in deps:
        aid = binding["asset"]
        if aid not in cache:
            current = material(db, aid)
            if current and policy:
                try:
                    basis = existing_basis(db, current["asset_record"], recipient=policy["recipient"])
                    if not basis or basis["policy_sha256"] != digest(policy):
                        current = None
                except (ValueError, KeyError, TypeError):
                    current = None
            cache[aid] = current
        if not cache[aid] or cache[aid]["binding"] != binding:
            return False
    return bool(deps)


def catalogue(db, lane):
    row = db.execute("SELECT revision FROM em_catalog WHERE lane=?", (lane,)).fetchone()
    return row[0] if row else 0


def version(db, mid, number=None):
    return db.execute(
        """SELECT m.*, v.version AS selected,v.document,v.deps,v.audiences FROM em_methods m
        JOIN em_versions v ON v.method=m.id WHERE m.id=? AND v.version=coalesce(?,m.version)""",
        (mid, number),
    ).fetchone()


def scope_application(db, note, mid, document):
    """Only an application of this prediction can support or challenge it."""
    if note["role"] == "prior_application":
        return note
    if note["method"] == mid:
        original = json.loads(version(db, mid, note["version"])["document"])
        prediction = ("problem", "principle", "new_inference", "design_move", "applies_when", "fails_when", "test")
        if all(original[key] == document[key] for key in prediction):
            has_result = note["role"] in {"counterexample", "application_support"}
            if has_result and not (note["task_context"] and note["basis"]):
                return {**note, "role": "execution_note"}
            return note
    return {**note, "role": "prior_application"}


def validation_state(applications):
    roles = {note["role"] for note in applications}
    if "counterexample" in roles:
        return "contested"
    if "application_support" in roles:
        return "supported_in_context"
    return "hypothesis"


def viewable(db, row, policy=None, cache=None, *, historical=False):
    if not row or row["lifecycle"] not in ({"retired", "active"} if historical else {"active"}):
        return False
    audiences = json.loads(row["audiences"]) if row["audiences"] else None
    if policy and audiences is not None and digest(policy["recipient"]) not in audiences:
        return False
    return permitted(db, json.loads(row["deps"]), policy, cache)
