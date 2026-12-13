"""One authorization and version projection for desktop and service clients."""

import json
from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from ..inspiration_methods import tokens
from ..store import Conflict, encode
from .inputs import digest, scope_application, validation_state, version, viewable
from .retrieval import fields, ranked
from .model import Strict, integer, setting

Validation = Literal["hypothesis", "supported_in_context", "contested"]
Identifier = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")]
Summary = Annotated[str, StringConstraints(strip_whitespace=True, max_length=800)]


class Opinion(Strict):
    event_id: Identifier
    application_id: Identifier
    method_id: Identifier
    method_version: Annotated[int, Field(ge=1)]
    adopted: bool
    execution: Literal["applied", "not_applied", "unknown"]
    outcome: Literal["helpful", "limited", "failed", "unknown"]
    assessed_by: Literal["agent", "designer"]
    task_context: Summary = ""
    basis: Summary = ""
    corrects: Identifier | None = None


class Invisible(LookupError):
    pass


def visible_switch(policy):
    return setting("AGENT_READ" if policy else "DESKTOP_READ", "false") == "true"


def readable_validation(issued, applications):
    # Legacy records can cite a result about an earlier choice. Reading may
    # withhold an unsupported grade; only a worker revision can award one.
    if issued != "hypothesis" and validation_state(applications) == issued:
        return issued
    return "hypothesis"


def allowed_version(db, mid, number, policy, cache, *, historical=False):
    row = version(db, mid, number)
    if not row or row["lane"] != "live" or not viewable(db, row, policy, cache, historical=historical):
        raise Invisible
    if row["selected"] != row["version"] and not viewable(
        db, version(db, mid), policy, cache, historical=historical
    ):
        raise Invisible
    return row


def search(store, query, validation=None, medium=None, constraint="", offset=0, limit=20, policy=None):
    items, cache = [], {}
    if visible_switch(policy):
        terms, constraints = tokens(query), tokens(constraint)
        with store.db() as db:
            db.execute("BEGIN")
            for hit in ranked(db, "live", terms):
                row = version(db, hit["method"])
                doc = json.loads(row["document"])
                if medium and medium not in doc["media"]:
                    continue
                searchable, bounds = fields(doc)
                matches = terms & searchable
                if query and not matches or constraint and not constraints & bounds:
                    continue
                if not viewable(db, row, policy, cache):
                    continue
                doc["validation"] = readable_validation(
                    doc["validation"], (scope_application(db, a, row["id"], doc) for a in doc["applications"])
                )
                if validation and doc["validation"] != validation:
                    continue
                items.append(
                    {
                        "method_id": row["id"],
                        "version": row["version"],
                        **{k: doc[k] for k in ("problem", "principle", "design_move", "validation", "new_inference", "test")},
                        "match_reason": (
                            "关联词 · " + "、".join(sorted(matches)[:4]) if matches else "当前可读版本"
                        ),
                    }
                )
                if len(items) > offset + limit:
                    break
    return {"items": items[offset : offset + limit], "has_more": len(items) > offset + limit}


def read(store, mid, number=None, policy=None):
    if not visible_switch(policy):
        raise Invisible
    with store.db() as db:
        db.execute("BEGIN")
        cache = {}
        row = allowed_version(db, mid, number, policy, cache, historical=number is not None)
        doc = json.loads(row["document"])
        evidence = []
        for e in doc["evidence"]:
            b = e["binding"]
            item = cache[b["asset"]]
            data = {
                "role": e["role"],
                "claim": e["claim"],
                "observation": e["text"],
                "ref": e["observation_id"],
                "revision": b["revision"],
                "title": item["title"],
            }
            if not policy:
                data.update(
                    asset_id=b["asset"],
                    source_method=item["known"],
                    job_id=b["job"],
                    sha256=b["sha"],
                    source_revision=b["source_revision"],
                    source_path=f"/emergence/methods/{mid}/sources/{b['asset']}?version={row['selected']}",
                )
            evidence.append(data)
        scoped = [scope_application(db, a, mid, doc) for a in doc["applications"]]
        doc["validation"] = readable_validation(doc["validation"], scoped)
        applications = [
            {k: v for k, v in a.items() if k not in {"event", "application", "method"}}
            for a in scoped
        ]
        return {
            "method_id": mid,
            "version": row["selected"],
            "current_version": row["version"],
            "superseded": row["lifecycle"] == "retired" or row["version"] != row["selected"],
            "lifecycle": row["lifecycle"],
            "successors": [
                s for s in json.loads(row["successors"]) if viewable(db, version(db, s), policy, cache)
            ],
            **{
                k: doc[k]
                for k in (
                    "problem",
                    "principle",
                    "design_move",
                    "known_before",
                    "new_inference",
                    "applies_when",
                    "fails_when",
                    "transfer_example",
                    "test",
                    "validation",
                    "reason",
                )
            },
            "evidence": evidence,
            "applications": applications,
            "application_evidence_count": len(
                {
                    a["application"]
                    for a in scoped
                    if a["role"] in {"application_support", "counterexample"}
                }
            ),
        }


def accept(store, data, actor, policy=None):
    op = Opinion.model_validate(data)
    if (
        not op.adopted
        and op.execution != "unknown"
        or op.execution != "applied"
        and op.outcome != "unknown"
        or not policy
        and op.assessed_by != "designer"
    ):
        raise ValueError("invalid_execution_assessment")
    channel, audience = ("drawing_agent", digest(policy["recipient"])) if policy else ("desktop", None)
    document = op.model_dump(exclude={"event_id", "application_id", "method_id", "method_version"})
    packed = encode(document)
    with store.db() as db:
        db.execute("BEGIN IMMEDIATE")
        allowed_version(db, op.method_id, op.method_version, policy, {})
        old = db.execute(
            "SELECT * FROM em_feedback WHERE actor=? AND event=?", (actor, op.event_id)
        ).fetchone()
        if old:
            if (old["application"], old["method"], old["version"], old["document"], old["audience"]) != (
                op.application_id,
                op.method_id,
                op.method_version,
                packed,
                audience,
            ):
                raise Conflict("反馈回执与原记录不一致")
            return {"accepted": True, "duplicate": True, "event_id": op.event_id}
        application = db.execute(
            "SELECT * FROM em_feedback WHERE application=? ORDER BY id LIMIT 1", (op.application_id,)
        ).fetchone()
        if application and (
            application["method"] != op.method_id
            or application["version"] != op.method_version
            or policy
            and application["audience"] != audience
        ):
            raise Conflict("应用记录与方法版本或访问范围不一致")
        if op.corrects:
            match = db.execute(
                "SELECT 1 FROM em_feedback WHERE actor=? AND event=? AND application=?",
                (actor, op.corrects, op.application_id),
            ).fetchone()
            if (
                not match
                or db.execute(
                    "SELECT 1 FROM em_feedback WHERE actor=? AND json_extract(document,'$.corrects')=?",
                    (actor, op.corrects),
                ).fetchone()
            ):
                raise Conflict("被修正的反馈不可用")
        echo = db.execute(
            """SELECT id FROM em_feedback WHERE application=? AND method=? AND version=?
            AND actor=? AND document=? AND id NOT IN (SELECT feedback FROM em_held) ORDER BY id LIMIT 1""",
            (op.application_id, op.method_id, op.method_version, actor, packed),
        ).fetchone()
        cursor = db.execute(
            """INSERT INTO em_feedback(event,application,method,version,actor,audience,channel,document)
            VALUES(?,?,?,?,?,?,?,?)""",
            (
                op.event_id,
                op.application_id,
                op.method_id,
                op.method_version,
                actor,
                audience,
                channel,
                packed,
            ),
        )
        excess = (
            db.execute(
                """SELECT count(*) FROM em_feedback WHERE actor=? AND at>=datetime('now','-1 hour')
            AND json_extract(document,'$.adopted')=1""",
                (actor,),
            ).fetchone()[0]
            > integer("FEEDBACK_PER_HOUR", 60, 10000)
        )
        if echo:
            db.execute("INSERT INTO em_echoes VALUES(?,?)", (cursor.lastrowid, echo[0]))
        elif excess:
            db.execute("INSERT INTO em_held VALUES(?,'concentrated_feedback')", (cursor.lastrowid,))
        elif op.adopted or op.corrects:
            db.execute(
                "INSERT INTO em_events(kind,ref,revision) VALUES('feedback',?,?)",
                (str(cursor.lastrowid), op.method_version),
            )
    return {"accepted": True, "duplicate": False, "event_id": op.event_id}
