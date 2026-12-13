"""An open question survives the job that asked it. Only new evidence can wake it."""

import json
import re
import uuid

from ..inspiration_methods import tokens
from ..store import encode
from .inputs import material, permitted, version, viewable


def record(db, job, snap, result, produced):
    # Same transaction as the completed job. A hypothesis is a proposed answer,
    # not proof that the design works. No output keeps the question open.
    if result.question:
        db.execute(
            """INSERT INTO em_questions(id,lane,origin,question,cursor) VALUES(?,?,?,?,?)""",
            ("eq_" + uuid.uuid4().hex, job["lane"], job["id"], encode(result.question.model_dump()),
             snap["review_watermark"]),
        )
    if produced and snap.get("revisit"):
        db.execute("UPDATE em_questions SET answer=? WHERE id=? AND answer IS NULL",
                   (job["id"], snap["revisit"]["id"]))


def waiting(db, lane, qid):
    return db.execute(
        """SELECT 1 FROM em_questions WHERE id=? AND lane=? AND answer IS NULL""",
        (qid, lane),
    ).fetchone() is not None


def reopen(db, lane, asset):
    """A withdrawn answer cannot permanently silence the original question."""
    for row in db.execute(
        """SELECT q.id, q.answer, j.snapshot FROM em_dependencies d
        JOIN em_versions v ON v.method=d.method AND v.version=d.version
        JOIN em_questions q ON q.answer=v.job JOIN em_jobs j ON j.id=q.answer
        WHERE d.asset=? AND q.lane=?""", (asset, lane)
    ).fetchall():
        if not permitted(db, json.loads(row["snapshot"])["deps"]):
            db.execute("UPDATE em_questions SET answer=NULL WHERE id=?", (row["id"],))


_GENERAL = tokens("图片 画面 作品 对比 不同 相同 一张 更多 出现 可见 是否 参考 包装 设计 视觉 主体 需要 示例 能够 效果 清晰 颜色")


def overlap(question, item, origin):
    # Only match observable content. A title, inference or suggested use cannot
    # supply missing evidence. The model decides whether the overlap matters.
    wanted = tokens(question["missing"]) - _GENERAL
    previous = {o["text"] for o in origin["observations"].values()}
    seen = set().union(*(tokens(o["text"]) for o in item["observations"] if o["text"] not in previous))
    return sorted(wanted & seen)


def scan(db, config):
    """Catch up even if another job batched a review or it arrived during inference."""
    if config.materials < 2:
        return
    last = db.execute("SELECT coalesce(max(id),0) FROM em_events WHERE kind='review'").fetchone()[0]
    rows = db.execute(
        """SELECT q.*,j.snapshot FROM em_questions q JOIN em_jobs j ON j.id=q.origin
        WHERE q.lane=? AND q.answer IS NULL AND q.cursor<?
        AND NOT EXISTS (SELECT 1 FROM em_wakes w
          LEFT JOIN em_processed p ON p.event=w.event AND p.lane=q.lane
          LEFT JOIN em_jobs r ON r.id=p.job
          WHERE w.question=q.id AND (p.event IS NULL OR r.status IN ('queued','running','blocked')))
        ORDER BY q.cursor,q.rowid LIMIT 24""", (config.lane, last)
    ).fetchall()
    cache = {}
    for row in rows:
        origin = json.loads(row["snapshot"])
        question = json.loads(row["question"])
        cursor = last
        if permitted(db, origin["deps"], cache=cache):
            groups = {g for b in origin["deps"] for g in b["groups"]}
            shas = {b["sha"] for b in origin["deps"]}
            for event in db.execute(
                """SELECT id,ref,revision FROM em_events
                WHERE kind='review' AND id>? AND id<=? ORDER BY id LIMIT 48""",
                (row["cursor"], last),
            ):
                cursor = event["id"]
                aid = event["ref"]
                if aid not in cache:
                    cache[aid] = material(db, aid)
                item = cache[aid]
                if not item:
                    continue
                b = item["binding"]
                if (event["revision"] != b["revision"] or b["sha"] in shas
                        or groups.intersection(b["groups"]) or not overlap(question, item, origin)):
                    continue
                if db.execute("SELECT 1 FROM em_wakes WHERE question=? AND sha=?",
                              (row["id"], b["sha"])).fetchone():
                    continue
                wake = db.execute(
                    "INSERT INTO em_events(kind,ref,revision) VALUES('revisit',?,?)",
                    (row["id"], event["id"]),
                ).lastrowid
                db.execute("INSERT INTO em_wakes VALUES(?,?,?)", (row["id"], b["sha"], wake))
                break
        db.execute("UPDATE em_questions SET cursor=? WHERE id=?", (cursor, row["id"]))


def context(db, lane, event):
    row = db.execute(
        """SELECT q.id,q.question,j.snapshot,e.ref,e.revision,w.sha FROM em_questions q
        JOIN em_jobs j ON j.id=q.origin JOIN em_wakes w ON w.question=q.id
        JOIN em_events e ON e.id=? AND e.kind='review'
        WHERE q.id=? AND q.lane=? AND q.answer IS NULL AND w.event=?""",
        (event["revision"], event["ref"], lane, event["id"]),
    ).fetchone()
    if not row:
        return None
    origin = json.loads(row["snapshot"])
    question = json.loads(row["question"])
    new = material(db, row["ref"])
    if (not new or new["binding"]["revision"] != row["revision"] or new["binding"]["sha"] != row["sha"]
            or not permitted(db, origin["deps"])):
        return None
    return {
        "id": row["id"], "question": question,
        "original": origin["observations"][question["ref"]], "new_asset": row["ref"],
        "matches": overlap(question, new, origin), "deps": origin["deps"], "audiences": origin["audiences"],
    }


def comparison_text(reason, snap):
    """Name the two works in desktop prose. Keep the verbatim reply in the ledger."""
    def source(match):
        observation = snap["observations"].get(match[0])
        if not observation:
            return match[0]
        return "新图" if observation["binding"]["asset"] == snap["revisit"]["new_asset"] else "原作"

    text = re.sub(r"(?<![a-zA-Z0-9])o[0-9]+\.[0-9]+(?![a-zA-Z0-9])", source, reason)
    text = re.sub(r"原问题\s*missing\s*", "原问题", text)
    text = re.sub(r"\bmissing\b", "所缺线索", text)
    return re.sub(r"(新图|原作)\s*\1", r"\1", text)


def recent(db, limit=30, *, desktop=False, query=""):
    """Desktop sees only live questions. Never expose a withdrawn comparison."""
    cache = {}
    terms = tokens(query)
    for row in db.execute(
        """SELECT q.*,j.snapshot FROM em_questions q JOIN em_jobs j ON j.id=q.origin
        WHERE (?=0 OR q.lane='live') ORDER BY q.rowid DESC LIMIT ?""", (desktop, limit)
    ):
        q = json.loads(row["question"])
        if query and not terms.intersection(tokens(q["text"] + " " + q["missing"])):
            continue
        origin = json.loads(row["snapshot"])
        if not permitted(db, origin["deps"], cache=cache):
            continue
        obs = origin["observations"][q["ref"]]
        latest = db.execute(
            """SELECT j.* FROM em_wakes w JOIN em_processed p ON w.event=p.event AND p.lane=?
            JOIN em_jobs j ON j.id=p.job WHERE w.question=? ORDER BY w.event DESC LIMIT 1""",
            (row["lane"], row["id"]),
        ).fetchone()
        state, last, answer = "waiting", None, None
        if latest:
            snap = json.loads(latest["snapshot"])
            if permitted(db, snap["deps"], cache=cache):
                state = ("proposed" if row["answer"] else "waiting") if latest["status"] == "completed" else latest["status"]
                matches = set(snap["revisit"]["matches"])
                new = cache[snap["revisit"]["new_asset"]]
                observed = max(new["observations"], key=lambda o: len(tokens(o["text"]) & matches))
                last = {"job": latest["id"], "reason": latest["reason"], "observation": observed["text"],
                        "matches": sorted(matches), "title": new["title"]}
            elif row["answer"]:
                state = "source_unavailable"
        if state == "proposed":
            issued = db.execute("SELECT method,version,document FROM em_versions WHERE job=?",
                                (row["answer"],)).fetchone()
            if issued and viewable(db, version(db, issued["method"]), cache=cache):
                doc = json.loads(issued["document"])
                answer = {"method_id": issued["method"], "version": issued["version"],
                          "step": doc["new_inference"], "test": doc["test"]}
            else:
                state, last = "source_unavailable", None
        if desktop:
            if state not in {"proposed", "waiting"}:
                state, last = "waiting", None
            if last:
                last.pop("job")
                last["reason"] = comparison_text(last["reason"], snap)
        item = {
            "id": row["id"], "state": state, "answer": answer,
            "text": q["text"], "missing": q["missing"], "observation": obs["text"],
            "title": cache[obs["binding"]["asset"]]["title"], "last": last,
        }
        if not desktop:
            item.update(origin=row["origin"], lane=row["lane"])
        yield item
