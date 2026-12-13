"""Explicit, local-only approval of additional observations on a legacy card."""

from ..design_skills import require_publishable_details
from ..filesystem_paths import sha256_file
from ..image_storage import image_path
from ..inspiration_methods import actionable, current
from ..review import completed_source_job
from ..store import require


def _observations(db, asset, job_id, expected_digest):
    job = completed_source_job(db, asset, job_id)
    require(job and job["charged"] == 1 and job["details_sha256"] == expected_digest
            and job["revision"] == asset["revision"] and job["input_binding"]
            and asset.get("analysis_job_id") == job_id, "专项任务或素材版本已变化")
    details = require_publishable_details(db, job, asset)
    require(details and details["quality"]["status"] == "passed", "专项观察未通过核对")
    refs = details["inspiration_card"]["evidence_ids"]
    return [o for o in details["observations"] if o["id"] in refs]


def supplement(db, asset, card):
    if card["job_id"]:
        return card
    row = db.execute("SELECT * FROM em_supplements WHERE asset=? AND revision=?",
                     (asset["id"], asset["revision"])).fetchone()
    if row is None:
        return None
    try:
        observations = _observations(db, asset, row["job"], row["digest"])
    except (ValueError, KeyError, TypeError):
        return None
    return {**card, "observations": observations, "job_id": row["job"],
            "provenance": "supplemental_observations"}


def approve(store, asset_id, revision, job_id, details_sha256, *, actor):
    """Pin an inspected analysis by digest. Never change the editorial or published card."""
    require(isinstance(actor, str) and 0 < len(actor.strip()) <= 200, "缺少操作人")
    with store.db() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM inspiration_decisions WHERE asset_id=? AND revision=?",
                         (asset_id, revision)).fetchone()
        pair = current(db, row) if row else None
        require(pair and not pair[1]["job_id"], "仅可补充当前无模型来源的有效整理卡")
        # Only fill missing observations. Never revive a duplicate or rejected idea.
        require(row["action"] != "archive" or (not pair[1]["observations"] and actionable(pair[1])),
                "该整理卡未通过做法筛选")
        asset = pair[0]
        path = image_path(store.images, asset["image_file"])
        require(path.is_file() and not path.is_symlink() and path.stat().st_size <= 10 * 1024 * 1024
                and sha256_file(path) == asset["sha256"], "原图已变化")
        require(_observations(db, asset, job_id, details_sha256), "缺少可引用的观察")
        existing = db.execute("SELECT job,digest FROM em_supplements WHERE asset=?", (asset_id,)).fetchone()
        if existing:
            require(tuple(existing) == (job_id, details_sha256), "该版本已有专项观察")
            return False
        db.execute("INSERT INTO em_supplements VALUES(?,?,?,?)", (asset_id, revision, job_id, details_sha256))
        db.execute("INSERT INTO em_events(kind,ref,revision) VALUES('review',?,?)", (asset_id, revision))
        store.audit(db, asset_id, actor, "emergence_supplement", {
            "revision": revision, "job": job_id, "details_sha256": details_sha256,
        })
        return True
