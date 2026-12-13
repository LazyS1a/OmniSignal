"""Collect a bounded comparison around an outbox event. No calls during search."""

import json
from itertools import islice
import uuid

from ..inspiration_methods import tokens, rank
from ..store import encode
from . import __version__, questions
from .inputs import catalogue, digest, material, permitted, version, viewable
from .model import prompt_version
from .retrieval import ranked


def effective_feedback(db, mid, limit=16):
    return db.execute(
        """SELECT f.* FROM em_feedback f WHERE f.method=? AND json_extract(f.document,'$.adopted')=1
        AND f.id NOT IN (SELECT feedback FROM em_echoes) AND f.id NOT IN (SELECT feedback FROM em_held) AND NOT EXISTS(
        SELECT 1 FROM em_feedback c WHERE c.actor=f.actor AND c.id NOT IN (SELECT feedback FROM em_held) AND json_extract(c.document,'$.corrects')=f.event)
        ORDER BY f.id DESC LIMIT ?""",
        (mid, limit),
    ).fetchall()


def freeze(db, config, event):
    ref, kind = event["ref"], event["kind"]
    seeds, feedback_target, recheck = [], None, []
    experiment = None
    revisit = None
    if kind == "revisit":
        revisit = questions.context(db, config.lane, event)
        if not revisit or config.materials < 2:
            return None, "question_unavailable"
        seeds = [revisit["original"]["binding"]["asset"], revisit["new_asset"]]
    elif kind == "evaluate":
        parent = db.execute("SELECT * FROM em_jobs WHERE id=?", (ref,)).fetchone()
        if parent["lane"] != config.lane:
            return None, "other_lane"
        # A new evaluation is allowed to reuse only current, authorized material.
        original = json.loads(parent["snapshot"])
        seeds.extend(b["asset"] for b in original["deps"])
        experiment = {"parent_job": ref, "event": event["id"]}
        if parent["response"] and permitted(db, original["deps"]):
            targets = [
                c["relation"]["target"]
                for c in json.loads(parent["response"])["candidates"]
                if c["relation"]["action"] == "suspend"
            ]
            for alias in targets:
                mid = original["priors"][alias][0]
                row = version(db, mid)
                if row and row["lifecycle"] == "suspended" and permitted(db, json.loads(row["deps"])):
                    feedback_target = mid
                    break
    elif kind == "feedback":
        fb = db.execute("SELECT * FROM em_feedback WHERE id=?", (ref,)).fetchone()
        prior = version(db, fb["method"], fb["version"])
        if prior["lane"] != config.lane:
            return None, "other_lane"
        if not viewable(db, prior) or not viewable(db, version(db, fb["method"])):
            return None, "source_unavailable"
        feedback_target = fb["method"]
        seeds.extend(d["asset"] for d in json.loads(prior["deps"]))
    elif kind == "invalidated":
        questions.reopen(db, config.lane, ref)
        unchanged = material(db, ref)
        if unchanged and unchanged["binding"]["revision"] == event["revision"]:
            return None, "unchanged_reindex"
        # Do not show a revoked title, even as a nearest neighbour. Re-evaluate
        # remaining current sources without asking the model to read the old claim.
        for r in db.execute(
            """SELECT v.deps,m.id FROM em_dependencies d JOIN em_methods m ON m.id=d.method
            JOIN em_versions v ON v.method=m.id AND v.version=m.version
            WHERE d.asset=? AND d.version=m.version AND m.lane=? AND m.lifecycle='active'""",
            (ref, config.lane),
        ):
            recheck.append(r[1])
            seeds.extend(d["asset"] for d in json.loads(r[0]) if d["asset"] != ref)
    else:
        seeds.append(ref)
    picked, reasons, shas = [], {}, set()

    def add(aid, reason):
        if aid in reasons or len(picked) >= config.materials:
            return
        item = material(db, aid)
        if item and item["binding"]["sha"] not in shas:
            picked.append(item)
            reasons[aid] = reason
            shas.add(item["binding"]["sha"])

    for aid in seeds:
        reason = kind
        if revisit:
            reason = "new_evidence" if aid == revisit["new_asset"] else "original"
        add(aid, reason)
    if not picked:
        return None, "source_unavailable_or_unbound"
    if kind == "review" and picked[0]["binding"]["revision"] != event["revision"]:
        return None, "superseded_input"
    terms = tokens(picked[0]["task"] + " " + picked[0]["known"])
    if revisit:
        if len(picked) != 2:
            return None, "question_unavailable"
        terms |= tokens(revisit["question"]["text"])
    reserve = 0 if revisit else min(config.exploration, config.materials - 1)
    repeated, overflow = [], []
    for hit in islice(rank(db, terms), 0 if revisit else 64):
        if len(picked) >= config.materials - reserve:
            overflow.append(hit["asset_id"])
            continue
        item = material(db, hit["asset_id"])
        if not item:
            continue
        if any(set(item["binding"]["groups"]) & set(p["binding"]["groups"]) for p in picked):
            repeated.append(hit["asset_id"])
        else:
            add(hit["asset_id"], "related_operation_or_problem")
    if reserve:
        media = picked[0]["medium"]
        # Work through a deterministic rotating window so new events can explore
        # another medium even when no labels or query terms overlap.
        pool = db.execute(
            """SELECT asset_id,card FROM inspiration_decisions WHERE action!='archive'
            ORDER BY abs(rowid % 97 - ?) LIMIT 64""",
            (event["id"] % 97,),
        ).fetchall()
        for r in pool:
            if len(picked) >= config.materials:
                break
            other = material(db, r["asset_id"])
            if other and other["medium"] != media:
                add(r["asset_id"], "cross_medium_exploration")
                if len(picked) >= config.materials:
                    break
    for aid in overflow:
        add(aid, "related_operation_or_problem")
    for aid in repeated:
        add(aid, "same_work_contrast")
    picked.sort(key=lambda item: item["binding"]["asset"])
    entries, obs, deps = [], {}, {}
    for i, item in enumerate(picked, 1):
        b = item["binding"]
        deps[b["asset"]] = b
        observed = []
        for j, o in enumerate(item["observations"], 1):
            alias = f"o{i}.{j}"
            obs[alias] = {"binding": b, "observation_id": o["id"], "text": o["text"]}
            observed.append({"ref": alias, "text": o["text"]})
        entries.append(
            {
                **{k: item[k] for k in ("task", "known", "conditions", "limits", "medium")},
                "groups": b["groups"],
                "observations": observed,
                "selection": reasons[b["asset"]],
            }
        )

    catalog = catalogue(db, config.lane)
    related = []
    cache = {}
    nearest = [r["method"] for r in islice(ranked(db, config.lane, terms), 48)]
    if not nearest:
        nearest = [
            r[0]
            for r in db.execute(
                "SELECT id FROM em_methods WHERE lane=? AND lifecycle='active' ORDER BY rowid DESC LIMIT 8",
                (config.lane,),
            )
        ]
    for mid in dict.fromkeys(([feedback_target] if feedback_target else []) + nearest):
        row = version(db, mid)
        if viewable(db, row, cache=cache) or (
            experiment
            and mid == feedback_target
            and row["lifecycle"] == "suspended"
            and permitted(db, json.loads(row["deps"]), cache=cache)
        ):
            related.append((mid, row, json.loads(row["document"])))
            if len(related) == 5:
                break
    methods, priors, opinions, feedback = [], {}, [], {}
    audiences = None  # None = subject to asset grants, [] = internal only
    if revisit:
        # The question can reflect any material previously shown to the model.
        deps.update({b["asset"]: b for b in revisit["deps"]})
        if revisit["audiences"] is not None:
            audiences = set(revisit["audiences"])
    for i, (mid, row, doc) in enumerate(related, 1):
        alias = f"m{i}"
        priors[alias] = [mid, row["selected"]]
        for b in json.loads(row["deps"]):
            deps[b["asset"]] = b
        restricted = json.loads(row["audiences"]) if row["audiences"] else None
        if restricted is not None:
            audiences = set(restricted) if audiences is None else audiences & set(restricted)
        methods.append(
            {
                "ref": alias,
                "lifecycle": row["lifecycle"],
                **{
                    k: doc[k]
                    for k in ("problem", "principle", "design_move", "applies_when", "fails_when", "test")
                },
            }
        )
        for fb in effective_feedback(db, mid):
            d = json.loads(fb["document"])
            fb_version = version(db, mid, fb["version"])
            if not d["adopted"] or not (
                viewable(db, fb_version, cache=cache)
                or (
                    experiment
                    and mid == feedback_target
                    and fb_version["lifecycle"] == "suspended"
                    and permitted(db, json.loads(fb_version["deps"]), cache=cache)
                )
            ):
                continue
            original = version(db, mid, fb["version"])
            for b in json.loads(original["deps"]):
                deps[b["asset"]] = b
            inherited = json.loads(original["audiences"]) if original["audiences"] else None
            allowed = {fb["audience"]} if fb["audience"] else set()
            if inherited is not None:
                allowed &= set(inherited)
            audiences = allowed if audiences is None else audiences & allowed
            fref = f"f{fb['id']}"
            feedback[fref] = {
                "id": fb["id"],
                "method": mid,
                "version": fb["version"],
                "application": fb["application"],
                "channel": fb["channel"],
                **d,
            }
            opinions.append(
                {
                    "ref": fref,
                    "method": alias,
                    "version": fb["version"],
                    "original_claim": {
                        k: v
                        for k, v in json.loads(original["document"]).items()
                        if k in ("principle", "design_move", "applies_when", "fails_when", "test")
                    },
                    **{k: d[k] for k in ("task_context", "execution", "outcome", "assessed_by", "basis")},
                }
            )
    prompt = {
        "trigger": kind,
        "materials": entries,
        "methods": methods,
        "opinions": opinions,
        "question_origin": (
            "从入选作品的差异提出可解释的问题"
            if not feedback_target
            else "复核实际应用。用正例补强时，一并引用同一版本有任务和依据的反例，包括来自其他应用的意见。"
        ),
        "counterexamples": (
            "见应用意见" if any(o["outcome"] in {"limited", "failed"} for o in opinions) else "尚无反例记录"
        ),
    }
    extra = {}
    if kind == "review":
        extra["review_watermark"] = db.execute(
            "SELECT coalesce(max(id),0) FROM em_events WHERE kind='review'"
        ).fetchone()[0]
    if revisit:
        # Aliases are local to a snapshot. Rebind by the full immutable observation.
        ref = next((k for k, v in obs.items() if v == revisit["original"]), None)
        if not ref:
            return None, "question_unavailable"
        prompt["question"] = {**revisit["question"], "ref": ref}
        prompt["question_origin"] = "此前留下的问题。只比较原观察与新素材能否补足的证据。"
        extra["revisit"] = {k: revisit[k] for k in ("id", "new_asset", "matches")}
    return {
        **extra,
        "prompt": prompt,
        "recheck": sorted(recheck),
        "experiment": experiment,
        "observations": obs,
        "priors": priors,
        "feedback": feedback,
        "feedback_watermark": db.execute("SELECT coalesce(max(id),0) FROM em_feedback").fetchone()[0],
        "deps": [deps[k] for k in sorted(deps)],
        "catalog": digest(catalog),
        "audiences": sorted(audiences) if audiences is not None else None,
    }, "queued"


def enqueue(db, config):
    questions.scan(db, config)
    events = db.execute(
        """SELECT e.* FROM em_events e LEFT JOIN em_processed p ON p.event=e.id
        AND p.lane=? WHERE p.event IS NULL
        ORDER BY CASE e.kind WHEN 'invalidated' THEN 0 WHEN 'feedback' THEN 1 WHEN 'revisit' THEN 2 ELSE 3 END,e.id LIMIT 64""",
        (config.lane,),
    ).fetchall()
    for event in events:
        if event["kind"] == "review":
            # A redelivered revision may already have been compared in a
            # different question's job, with a different snapshot fingerprint.
            previous = db.execute(
                """SELECT p.job FROM em_events e JOIN em_processed p ON p.event=e.id
                WHERE e.kind='review' AND e.ref=? AND e.revision=? AND p.lane=? AND p.job IS NOT NULL
                ORDER BY e.id LIMIT 1""", (event["ref"], event["revision"], config.lane)
            ).fetchone()
            if previous:
                db.execute("INSERT OR IGNORE INTO em_processed VALUES(?,?,'batched',?)",
                           (event["id"], config.lane, previous["job"]))
                continue
        snap, reason = freeze(db, config, event)
        job = None
        if snap:
            key = digest(
                [
                    config.identity(),
                    snap,
                    event["kind"],
                    event["ref"] if event["kind"] == "feedback" else None,
                ]
            )
            job = "ej_" + uuid.uuid4().hex
            db.execute(
                """INSERT OR IGNORE INTO em_jobs(id,lane,fingerprint,snapshot,config,status,reason)
                VALUES(?,?,?,?,?,'queued','pending')""",
                (
                    job,
                    config.lane,
                    key,
                    encode(snap),
                    encode({
                        "identity": config.identity(),
                        "module_version": __version__,
                        "model": config.model,
                        "prompt": prompt_version(snap["prompt"]),
                        "max_tokens": config.max_tokens,
                        "max_input_bytes": config.max_input_bytes,
                    }),
                ),
            )
            job = db.execute("SELECT id FROM em_jobs WHERE fingerprint=?", (key,)).fetchone()[0]
            # Coalesce the exact reviewed revisions already included in this request.
            for b in (o["binding"] for o in snap["observations"].values()):
                db.execute(
                    """INSERT OR IGNORE INTO em_processed SELECT id,?,'batched',? FROM em_events
                    WHERE kind='review' AND ref=? AND revision=?""",
                    (config.lane, job, b["asset"], b["revision"]),
                )
            for fb in (() if snap.get("revisit") else snap["feedback"].values()):
                db.execute(
                    """INSERT OR IGNORE INTO em_processed SELECT id,?,'batched',? FROM em_events
                    WHERE kind='feedback' AND ref=?""",
                    (config.lane, job, str(fb["id"])),
                )
        db.execute(
            "INSERT OR IGNORE INTO em_processed VALUES(?,?,?,?)", (event["id"], config.lane, reason, job)
        )
        if job:
            return job
    return None
