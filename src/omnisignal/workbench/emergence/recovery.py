"""Local operator reconciliation. Never infer an unbilled request from a timeout."""

import argparse
import json
from pathlib import Path
import uuid

from ..store import Store, encode, require
from .inputs import digest
from .worker import validate


def reconcile(store, jid, request_id, disposition, note, reply=None):
    require(isinstance(note, str) and 0 < len(note.strip()) <= 400, "需要供应商核对说明")
    with store.db() as db:
        db.execute("BEGIN IMMEDIATE")
        job = db.execute("SELECT * FROM em_jobs WHERE id=?", (jid,)).fetchone()
        require(job and job["request"] == request_id and request_id, "任务或请求编号不匹配")
        uncertain = job["status"] == "blocked" and bool(job["request"])
        if disposition == "completed":
            require(
                uncertain
                and isinstance(reply, dict)
                and set(reply) == {"request", "model", "provider_id", "usage", "batch"}
                and reply["request"] == request_id
                and all(
                    isinstance(reply[k], str) and 0 < len(reply[k]) <= 200 for k in ("model", "provider_id")
                ),
                "回执与任务不匹配",
            )
            usage = reply["usage"]
            require(
                usage is None
                or isinstance(usage, dict)
                and set(usage) <= {"prompt_tokens", "completion_tokens", "total_tokens"}
                and all(type(v) is int and v >= 0 for v in usage.values()),
                "回执用量无效",
            )
            result = validate(
                encode(reply["batch"]), json.loads(job["snapshot"]), protocol=json.loads(job["config"])["prompt"]
            )
            db.execute(
                """UPDATE em_jobs SET reason='recovered_receipt',status='running',response=?,receipt=?
                WHERE id=?""",
                (
                    result.model_dump_json(),
                    encode(
                        {
                            "adapter": "provider_reconciled",
                            **{k: reply[k] for k in ("model", "provider_id", "usage")},
                        }
                    ),
                    jid,
                ),
            )
            next_id = jid
        else:
            require(
                disposition == "confirmed_not_executed"
                and uncertain
                or disposition == "retry_failed"
                and job["status"] == "failed",
                "仅可重试已核对的未执行请求或明确失败",
            )
            parent = db.execute("SELECT root FROM em_retries WHERE child=?", (jid,)).fetchone()
            root = parent[0] if parent else jid
            require(
                not db.execute("SELECT 1 FROM em_retries WHERE parent=?", (jid,)).fetchone()
                and db.execute("SELECT count(*) FROM em_retries WHERE root=?", (root,)).fetchone()[0] < 2,
                "任务已重排或达到重试上限",
            )
            next_id = "ej_" + uuid.uuid4().hex
            db.execute(
                """INSERT INTO em_jobs(id,lane,fingerprint,snapshot,config,status,reason)
                VALUES(?,?,?,?,?,'queued','explicit_retry')""",
                (next_id, job["lane"], digest([jid, next_id]), job["snapshot"], job["config"]),
            )
            db.execute("INSERT INTO em_retries VALUES(?,?,?)", (root, jid, next_id))
            db.execute("UPDATE em_processed SET job=? WHERE job=?", (next_id, jid))
            db.execute("UPDATE em_jobs SET status='failed',reason=? WHERE id=?", (disposition, jid))
        store.audit(
            db,
            jid,
            "local:emergence-operator",
            "reconciled",
            {"disposition": disposition, "note": note, "next_job": next_id},
        )
        return next_id


def release_feedback(store, number, note):
    require(note.strip() and len(note) <= 400, "需要核查说明")
    with store.db() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM em_feedback WHERE id=?", (number,)).fetchone()
        require(
            row and db.execute("DELETE FROM em_held WHERE feedback=?", (number,)).rowcount == 1,
            "没有待核对反馈",
        )
        require(not db.execute("SELECT 1 FROM em_echoes WHERE feedback=?", (number,)).fetchone(), "重复意见")
        db.execute(
            "INSERT INTO em_events(kind,ref,revision) VALUES('feedback',?,?)", (str(number), row["version"])
        )
        store.audit(db, str(number), "local:emergence-operator", "feedback_released", {"note": note})


def evaluate(store, jid, note):
    require(note.strip() and len(note) <= 400, "需要评测说明")
    with store.db() as db:
        db.execute("BEGIN IMMEDIATE")
        parent = db.execute("SELECT status FROM em_jobs WHERE id=?", (jid,)).fetchone()
        require(parent and parent[0] == "completed", "显式评测仅针对已完成的原任务")
        event = db.execute(
            "INSERT INTO em_events(kind,ref,revision) VALUES('evaluate',?,1)", (jid,)
        ).lastrowid
        store.audit(
            db, jid, "local:emergence-operator", "evaluation_requested", {"event": event, "note": note}
        )
        return event


def repair_events(store):
    with store.db() as db:
        db.execute("BEGIN IMMEDIATE")
        return db.execute(
            """INSERT INTO em_events(kind,ref,revision) SELECT 'review',i.asset_id,i.revision
            FROM inspiration_decisions i WHERE (action!='archive' OR EXISTS(SELECT 1 FROM em_supplements s WHERE s.asset=i.asset_id)) AND NOT EXISTS(SELECT 1 FROM em_events e
            WHERE e.kind='review' AND e.ref=i.asset_id AND e.revision=i.revision)"""
        ).rowcount


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("repair-events")
    e = sub.add_parser("evaluate")
    e.add_argument("job")
    e.add_argument("--note", required=True)
    f = sub.add_parser("release-feedback")
    f.add_argument("number", type=int)
    f.add_argument("--note", required=True)
    p = sub.add_parser("reconcile")
    p.add_argument("job")
    p.add_argument("request")
    p.add_argument("disposition", choices=["completed", "confirmed_not_executed", "retry_failed"])
    p.add_argument("--note", required=True)
    p.add_argument("--reply", type=Path)
    args = parser.parse_args()
    if not (args.directory / "workbench.sqlite3").is_file():
        parser.error("需要已有工作台数据目录")
    store = Store(args.directory)
    if args.action == "repair-events":
        print(repair_events(store))
    elif args.action == "evaluate":
        print(evaluate(store, args.job, args.note))
    elif args.action == "release-feedback":
        release_feedback(store, args.number, args.note)
    else:
        if args.reply and args.reply.stat().st_size > 512000:
            parser.error("回执过大")
        reply = json.loads(args.reply.read_text()) if args.reply else None
        print(reconcile(store, args.job, args.request, args.disposition, args.note, reply))


if __name__ == "__main__":
    main()
