"""One reserved request at a time. Network I/O never holds the SQLite write lock."""

from collections import defaultdict
from datetime import datetime, timezone
import json
import logging
import re
import sqlite3
import threading
import uuid

from pydantic import ValidationError

from ..store import encode, stamp
from ..pipeline_control import admission_allowed
from .inputs import catalogue, digest, permitted, scope_application, validation_state, version
from . import questions
from .model import (
    Batch, Config, DISCOVERY_VERSION, DiscoveryBatch, ProviderError, Qwen, REVISIT_VERSION,
    RevisitBatch, prompt_version,
)
from .planner import enqueue
from .retrieval import index_version


class InvalidResult(Exception):
    pass


def check(ok):
    if not ok:
        raise InvalidResult


def expand_discovery(data, snap):
    """Bind the short reply to this snapshot before normal candidate validation."""
    revisit = bool(snap.get("revisit"))
    if revisit:
        check(prompt_version(snap["prompt"]) == REVISIT_VERSION)
        batch = RevisitBatch.model_validate(data)
    else:
        check(prompt_version(snap["prompt"]) == DISCOVERY_VERSION and not snap["priors"] and not snap["feedback"])
        batch = DiscoveryBatch.model_validate(data)
    question = None if revisit else batch.question
    if not batch.candidates:
        return Batch(reason=batch.reason, candidates=[], question=question)
    item = batch.candidates[0]
    refs = [item.ref, item.new_ref] if revisit else [item.ref]
    check(all(ref in snap["observations"] for ref in refs))
    source = next(
        (m for m in snap["prompt"]["materials"] if any(o["ref"] == item.ref for o in m["observations"])),
        None,
    )
    quote = item.known_before.rstrip("。；;，,.").strip()
    check(source and quote and quote in source["known"])
    move = item.move
    return Batch.model_validate({
        "reason": batch.reason,
        "question": question,
        "candidates": [{
            "problem": move.task,
            "principle": batch.reason,
            "known_before": item.known_before,
            "new_inference": move.step,
            "design_move": {"keep": move.keep, "vary": [move.vary]},
            "applies_when": [move.task],
            "fails_when": [item.test.failure],
            "transfer_example": move.step,
            "test": item.test.try_it,
            "evidence_refs": [{"ref": ref, "claim": snap["observations"][ref]["text"]} for ref in refs],
            "feedback_refs": [],
            "relation": {
                "action": "new", "target": item.target if revisit else None, "reason": batch.reason,
                "prior_move": item.known_before, "difference": move.step,
            },
        }],
    })


def validate(raw, snap, *, protocol=None):
    def unique(pairs):
        data = dict(pairs)
        check(len(data) == len(pairs))
        return data

    check(isinstance(raw, str) and len(raw.encode()) <= 512000)
    data = json.loads(raw, object_pairs_hook=unique)
    short = protocol in {DISCOVERY_VERSION, "emergence-discovery-1", REVISIT_VERSION}
    result = expand_discovery(data, snap) if short else Batch.model_validate(data)
    if result.question:
        check(snap["prompt"]["trigger"] == "review" and "review_watermark" in snap)
        check(result.question.ref in snap["observations"])
    if snap.get("revisit"):
        check(len(result.candidates) <= 1)
    targets, moves = defaultdict(list), set()
    for c in result.candidates:
        action, target = c.relation.action, c.relation.target
        check(target in snap["priors"] or (target is None and action in {"new", "defer"}))
        check(all(x.ref in snap["observations"] for x in c.evidence_refs))
        if snap.get("revisit"):
            refs = [e.ref for e in c.evidence_refs]
            check(action == "new" and len(refs) == 2 and refs[0] == snap["prompt"]["question"]["ref"])
            check(snap["observations"][refs[1]]["binding"]["asset"] == snap["revisit"]["new_asset"])
        check(
            all(
                f.ref in snap["feedback"]
                and target
                and snap["feedback"][f.ref]["method"] == snap["priors"][target][0]
                for f in c.feedback_refs
            )
        )
        check(len(set(x.ref for x in c.evidence_refs)) == len(c.evidence_refs))
        check(len(set(x.ref for x in c.feedback_refs)) == len(c.feedback_refs))
        if action == "new" and snap["priors"]:
            check(target is not None)
            check(
                all(
                    c.design_move.model_dump() != m["design_move"] or c.problem != m["problem"]
                    for m in snap["prompt"]["methods"]
                )
            )
        if action == "strengthen":
            cited = {f.ref for f in c.feedback_refs}
            examined = [snap["feedback"][ref] for ref in cited]
            # A favorable assessment of this version must account for known
            # trials with the opposite result, even when they used separate briefs.
            favorable_versions = {
                (f["method"], f["version"]) for f in examined
                if f["execution"] == "applied" and f["outcome"] == "helpful" and f["basis"] and f["task_context"]
            }
            for ref, opinion in snap["feedback"].items():
                if ((opinion["method"], opinion["version"]) in favorable_versions
                        and opinion["execution"] == "applied" and opinion["outcome"] in {"failed", "limited"}
                        and opinion["basis"] and opinion["task_context"]):
                    check(ref in cited)
                if any(
                    opinion["application"] == f["application"]
                    and opinion["method"] == f["method"]
                    and opinion["execution"] == f["execution"] == "applied"
                    and {opinion["outcome"], f["outcome"]} & {"helpful"}
                    and {opinion["outcome"], f["outcome"]} & {"failed", "limited"}
                    for f in examined
                ):
                    check(ref in cited)
        if action not in {"covered", "defer"}:
            key = digest(c.design_move.model_dump())
            check(key not in moves)
            moves.add(key)
        if target and action not in {"new", "covered", "defer"}:
            targets[target].append(action)
    for actions in targets.values():
        check(
            (len(actions) >= 2 and set(actions) == {"split"}) or (len(actions) == 1 and actions[0] != "split")
        )
    return result


def current(db, job, snap, config):
    if snap.get("revisit") and not questions.waiting(db, config.lane, snap["revisit"]["id"]):
        return False
    if (
        json.loads(job["config"])["identity"] != config.identity()
        or digest(catalogue(db, config.lane)) != snap["catalog"]
        or not permitted(db, snap["deps"])
    ):
        return False
    # A correction or new opinion arriving in flight has its own durable event.
    for mid, _ in snap["priors"].values():
        if db.execute(
            """SELECT 1 FROM em_feedback WHERE method=? AND id>?
                AND id NOT IN (SELECT feedback FROM em_echoes) AND id NOT IN (SELECT feedback FROM em_held) AND (json_extract(document,'$.adopted')=1 OR json_extract(document,'$.corrects') IS NOT NULL)""",
            (mid, snap["feedback_watermark"]),
        ).fetchone():
            return False
    return True


def stale(db, job):
    db.execute(
        "UPDATE em_jobs SET status='stale',reason='input_or_catalog_changed',finished=? WHERE id=?",
        (stamp(), job["id"]),
    )
    db.execute("DELETE FROM em_processed WHERE job=?", (job["id"],))


def distinct(values):
    return list({digest(v): v for v in values}.values())


def repeats_source_move(move, materials, *, task=None, step=None):
    """A verbatim choice from one organization card adds no new operation."""

    def contains_phrase(text, phrase, *, scope=False):
        phrase = phrase.strip().rstrip("。；;，,.").strip()
        if not phrase:
            return False
        # Match entire clauses. In particular “不要旋转瓶身” does not cover “旋转瓶身”.
        start = r"(?:^|[。；;，,：:\n])\s*(?:\d+[.、]\s*)?"
        if scope:
            start += r"(?:适用于|适合)?(?:需要)?"
        return re.search(start + re.escape(phrase) + r"\s*(?=$|[。；;，,：:.\n])", text) is not None

    for material in materials:
        known = material["known"]
        # A short reply can copy the old operation into the new task/step
        # while filling keep/vary with unrelated details from the image.
        if (task and contains_phrase(known, task)) or (step and contains_phrase(known, step)):
            return True
        if contains_phrase(known, move.keep) and all(
            contains_phrase(known, variation, scope=True)
            or contains_phrase(material["conditions"], variation, scope=True)
            or contains_phrase(material["limits"], variation)
            for variation in move.vary
        ):
            return True
    return False


def commit_result(db, job, snap, result):
    produced, replacements = 0, defaultdict(list)
    discovery = json.loads(job["config"])["prompt"] in {DISCOVERY_VERSION, "emergence-discovery-1", REVISIT_VERSION}
    repeated = []
    for position, c in enumerate(result.candidates, 1):
        r = c.relation
        if r.action in {"covered", "defer"}:
            continue
        if r.action == "new" and repeats_source_move(
            c.design_move, snap["prompt"]["materials"],
            task=c.problem if discovery else None, step=c.new_inference if discovery else None,
        ):
            repeated.append(str(position))
            continue
        prior = version(db, *snap["priors"][r.target]) if r.target else None
        if r.action == "suspend":
            db.execute("UPDATE em_methods SET lifecycle='suspended' WHERE id=?", (prior["id"],))
            # The immutable job records the suspension reason and source versions.
            continue
        # An independently re-derived, identical choice may regain its ID after a
        # withdrawal. Never send the invalid predecessor text to the model or
        # carry its evidence, permissions, opinions or wording into the new version.
        restored = None
        if r.action == "new":
            for unavailable in snap.get("recheck", []):
                previous = version(db, unavailable)
                original = json.loads(previous["document"])
                if (
                    all(
                        original[k] == getattr(c, k)
                        for k in ("problem", "principle", "applies_when", "fails_when", "test")
                    )
                    and original["design_move"] == c.design_move.model_dump()
                ):
                    restored = previous
                    break
        if restored:
            prior = restored
        new = r.action in {"new", "split"} and not restored
        mid = "em_" + uuid.uuid4().hex if new else prior["id"]
        number = 1 if new else prior["version"] + 1
        old = json.loads(prior["document"]) if prior else {}
        content = c.model_dump(exclude={"relation", "evidence_refs", "feedback_refs"})
        if r.action == "strengthen":
            # Strengthening cannot change the action or silently rewrite its boundaries.
            content = {k: old[k] for k in content}
        evidence = [
            {"role": "observation", "claim": e.claim, **snap["observations"][e.ref]} for e in c.evidence_refs
        ]
        applications = []
        for f in c.feedback_refs:
            fb = snap["feedback"][f.ref]
            role = (
                "execution_note"
                if fb["execution"] != "applied" or fb["outcome"] == "unknown"
                else "application_support" if fb["outcome"] == "helpful" else "counterexample"
            )
            applications.append(
                {
                    "role": role,
                    "claim": f.claim,
                    "event": fb["id"],
                    "application": fb["application"],
                    "method": fb["method"],
                    "version": fb["version"],
                    "task_context": fb["task_context"],
                    "basis": fb["basis"],
                    "assessed_by": fb["assessed_by"],
                    "channel": fb["channel"],
                }
            )
        if not new and not restored:
            evidence = distinct([*old["evidence"], *evidence])
        if r.action == "strengthen":
            # Only carry forward effective (uncorrected) assessments.
            for previous in old["applications"]:
                if not db.execute(
                    """SELECT 1 FROM em_feedback f JOIN em_feedback c ON c.actor=f.actor
                  AND json_extract(c.document,'$.corrects')=f.event WHERE f.id=? AND c.id NOT IN (SELECT feedback FROM em_held)""",
                    (previous["event"],),
                ).fetchone():
                    applications.append(previous)
        applications = [
            scope_application(db, note, mid, content)
            for note in {x["event"]: x for x in applications}.values()
        ]
        state = validation_state(applications) if r.action == "strengthen" else "hypothesis"
        doc = {
            **content,
            "validation": state,
            "evidence": evidence,
            "applications": applications,
            "relation": {**r.model_dump(), "target": snap["priors"].get(r.target)},
            "reason": r.reason,
            "media": sorted({m for item in snap["prompt"]["materials"] for m in item["medium"]}),
        }
        if (
            r.action == "strengthen"
            and doc["evidence"] == old["evidence"]
            and doc["applications"] == old["applications"]
            and state == old["validation"]
        ):
            continue
        if new:
            db.execute(
                "INSERT INTO em_methods(id,lane,version,lifecycle) VALUES(?,?,1,'active')", (mid, job["lane"])
            )
        else:
            db.execute("UPDATE em_methods SET version=?,lifecycle='active' WHERE id=?", (number, mid))
        db.execute(
            "INSERT INTO em_versions VALUES(?,?,?,?,?,?)",
            (
                mid,
                number,
                job["id"],
                encode(doc),
                encode(snap["deps"]),
                encode(snap["audiences"]) if snap["audiences"] is not None else None,
            ),
        )
        db.executemany(
            "INSERT INTO em_dependencies VALUES(?,?,?)", [(b["asset"], mid, number) for b in snap["deps"]]
        )
        index_version(db, job["lane"], mid, doc)
        if r.action == "split":
            replacements[prior["id"]].append(mid)
        produced += 1
    for mid, children in replacements.items():
        db.execute(
            "UPDATE em_methods SET lifecycle='retired',successors=? WHERE id=?", (encode(children), mid)
        )
    questions.record(db, job, snap, result, produced)
    reason = result.reason
    if repeated:
        notice = "候选 " + "、".join(repeated) + " 的操作已见于原整理卡，未新增灵感。"
        reason = notice if len(repeated) == len(result.candidates) else reason + "（" + notice + "）"
    db.execute(
        "UPDATE em_jobs SET status='completed',reason=?,outputs=?,finished=? WHERE id=?",
        (reason, produced, stamp(), job["id"]),
    )


class Worker:
    def __init__(self, store, config=None, provider=None):
        self.store, self.config, self.provider = store, config, provider
        self.stop_event, self.threads = threading.Event(), []

    def recover(self):
        # Caller owns the exclusive lifespan lock. A saved result can be applied
        # without a second paid request. An unknown outcome cannot be replayed.
        with self.store.db() as db:
            db.execute(
                """UPDATE em_jobs SET status='blocked',reason='awaiting_provider_confirmation'
                WHERE status='running' AND response IS NULL"""
            )

    def tick(self):
        cfg = self.config or Config.load()
        if cfg.lane == "off":
            return None
        provider = self.provider or Qwen(cfg)
        with self.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            day = datetime.fromtimestamp(self.store.clock(), timezone.utc).date().isoformat()
            row = db.execute(
                """SELECT * FROM em_jobs WHERE lane=? AND status='running' AND response IS NOT NULL
                ORDER BY rowid LIMIT 1""",
                (cfg.lane,),
            ).fetchone()
            if (
                not row
                and db.execute(
                    "SELECT count(*) FROM em_jobs WHERE status='running' AND response IS NULL"
                ).fetchone()[0]
                >= cfg.concurrency
            ):
                return None
            if not row:
                enqueue(db, cfg)
                row = db.execute(
                    """SELECT * FROM em_jobs WHERE lane=? AND (status='queued' OR
                    (status='blocked' AND reason IN ('capability_unavailable','daily_budget','analysis_paused','input_size_limit')))
                    ORDER BY (status='blocked'), (reason='input_size_limit'), created,rowid LIMIT 1""",
                    (cfg.lane,),
                ).fetchone()
            if not row:
                return None
            jid = row["id"]
            snap = json.loads(row["snapshot"])
            if not current(db, row, snap, cfg):
                stale(db, row)
                return jid
            raw = row["response"]
            if raw is None:
                spent = db.execute("SELECT count(*) FROM em_jobs WHERE reserved_day=?", (day,)).fetchone()[0]
                reason = (
                    "capability_unavailable"
                    if not provider.ready
                    else "daily_budget" if spent >= cfg.daily else ""
                )
                if len(encode(snap["prompt"]).encode()) > cfg.max_input_bytes:
                    reason = "input_size_limit"
                if not reason and not admission_allowed(self.store, "analysis", db=db):
                    reason = "analysis_paused"
                if reason:
                    db.execute("UPDATE em_jobs SET status='blocked',reason=? WHERE id=?", (reason, jid))
                    return jid
                request_id = uuid.uuid4().hex
                db.execute(
                    "UPDATE em_jobs SET status='running',reason='submitted',request=?,reserved_day=? WHERE id=?",
                    (request_id, day, jid),
                )
        if raw is None:
            try:
                raw, receipt = provider.run(snap["prompt"], request_id)
                receipt = {**receipt, "adapter": "qwen_text" if type(provider) is Qwen else "injected"}
            except ProviderError as error:
                with self.store.db() as db:
                    db.execute(
                        "UPDATE em_jobs SET status=?,reason=?,finished=? WHERE id=?",
                        ("blocked" if error.uncertain else "failed", error.code, stamp(), jid),
                    )
                return jid
            # Persist the receipt even when the candidate structure fails validation.
            with self.store.db() as db:
                db.execute("UPDATE em_jobs SET receipt=? WHERE id=?", (encode(receipt), jid))
            try:
                # Injected providers and persisted responses use the canonical Batch.
                protocol = json.loads(row["config"])["prompt"] if isinstance(provider, Qwen) else None
                result = validate(raw, snap, protocol=protocol)
            except (InvalidResult, ValidationError, ValueError, TypeError, RecursionError):
                reason = "output_token_limit" if receipt.get("finish_reason") == "length" else "invalid_model_output"
                with self.store.db() as db:
                    db.execute(
                        "UPDATE em_jobs SET status='failed',reason=?,finished=? WHERE id=?",
                        (reason, stamp(), jid),
                    )
                return jid
            with self.store.db() as db:
                db.execute("UPDATE em_jobs SET response=? WHERE id=?", (result.model_dump_json(), jid))
        else:
            result = validate(raw, snap)
        with self.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM em_jobs WHERE id=?", (jid,)).fetchone()
            if row["status"] == "running":
                if current(db, row, snap, self.config or Config.load()):
                    commit_result(db, row, snap, result)
                else:
                    stale(db, row)
        return jid

    def start(self):
        self.recover()

        def loop():
            while not self.stop_event.is_set():
                interval = 30
                try:
                    cfg = self.config or Config.load()
                    interval = cfg.interval
                    self.tick()
                except (ValueError, sqlite3.Error, OSError):
                    logging.getLogger(__name__).error("emergence_worker_configuration_or_storage_error")
                self.stop_event.wait(interval)

        self.stop_event.clear()
        try:
            concurrency = (self.config or Config.load()).concurrency
        except ValueError:
            concurrency = 1  # The loop reports invalid configuration without breaking upstream work.
        self.threads = [
            threading.Thread(target=loop, name="emergence-worker", daemon=True) for _ in range(concurrency)
        ]
        for thread in self.threads:
            thread.start()

    def stop(self):
        self.stop_event.set()
        for thread in self.threads:
            thread.join()
