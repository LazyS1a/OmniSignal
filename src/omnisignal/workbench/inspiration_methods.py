"""A local, evidence-backed method index. Editorial transactions own writes."""
from __future__ import annotations

from collections import Counter
import hashlib
import json
import re
import unicodedata

from .store import Conflict, asset_from_row, encode

# Words are retrieval aliases, never pre-authored method cards. A shared topic
# alone cannot merge two different operations.
ALIASES = (
    ("口味", "风味", "flavours", "flavors", "flavour", "flavor"),
    ("颜色", "色彩", "配色", "色调", "colour", "color"),
    ("区分", "区别", "辨别", "分辨", "辨识", "区别开"),
    ("固定", "保持不变", "保持一致", "保持统一", "不变"),
    ("替换", "更换", "切换", "变换"), ("字标", "品牌标志", "品牌标识", "品牌标记", "logo"),
    ("图案", "图形", "纹样"), ("插画", "插图"), ("留白", "负空间", "空白区域"),
    ("层级", "层次", "阅读顺序", "信息主次"), ("标题", "题头", "headline"),
    ("轮廓", "外形", "外轮廓", "剪影"), ("图标", "icon", "图示"),
    ("叠加", "叠放", "叠置"), ("局部", "局部区域"), ("对齐", "排齐"),
)
_REPLACE = {w: group[0] for group in ALIASES for w in group}
_PATTERN = re.compile("|".join(map(re.escape, sorted(_REPLACE, key=len, reverse=True))))
_STOP = re.compile(r"如何|怎么(?:样)?|怎样|可以|能否|设计问题|的设计|通过|进行|使用|运用|一种|一个|或者|以及|而且|使得|让|的|了|与|和|在|将|把|以")
_NO_IDEA = re.compile(r"无可复用|没有可复用|尚无可复用|不提炼|不产出|无法提炼|仅归档|图中未体现|无法判断|无足够依据|仅供参考")
_GENERIC = {"设计美观", "配色协调", "构图合理", "视觉效果很好", "增强视觉吸引力", "暂无", "待分析"}


def tokens(text):
    text = unicodedata.normalize("NFKC", text).casefold()
    text = _PATTERN.sub(lambda m: _REPLACE[m[0]], text)
    words = re.findall(r"[a-z0-9]+|[\u3400-\u9fff]+", _STOP.sub(" ", text))
    return {t for word in words for t in ([word] if word.isascii() or len(word) <= 2
                                           else [word[i:i+2] for i in range(len(word)-1)]) if len(t) >= 2}


def similarity(a, b):
    return 2 * len(a & b) / (len(a) + len(b)) if a and b else 0


def equivalent(a, b):
    operation = similarity(tokens(a["method"]), tokens(b["method"]))
    problem = similarity(tokens(a["task"]), tokens(b["task"]))
    return operation >= .74 and problem >= .43


def initialize(db):
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='inspiration_decisions'").fetchone():
        return
    db.execute("""CREATE TABLE inspiration_decisions(
        asset_id TEXT PRIMARY KEY, revision INTEGER NOT NULL, sha TEXT NOT NULL,
        action TEXT NOT NULL, reason TEXT NOT NULL, method_id TEXT, card TEXT NOT NULL)""")
    db.execute("CREATE INDEX inspiration_method ON inspiration_decisions(method_id,asset_id)")
    db.execute("""CREATE TABLE inspiration_terms(term TEXT NOT NULL, asset_id TEXT NOT NULL,
               PRIMARY KEY(term, asset_id)) WITHOUT ROWID""")
    db.execute("CREATE INDEX inspiration_asset_terms ON inspiration_terms(asset_id)")
    for event, when in (("DELETE", ""), ("UPDATE", """WHEN NEW.revision!=OLD.revision OR NEW.status!=OLD.status
            OR json_extract(NEW.document,'$.permissions') IS NOT json_extract(OLD.document,'$.permissions')
            OR json_extract(NEW.document,'$.publication_status')='withdrawn'
            OR json_extract(NEW.document,'$.sha256') IS NOT json_extract(OLD.document,'$.sha256')
            OR json_extract(NEW.document,'$.reviewed_analysis') IS NOT json_extract(OLD.document,'$.reviewed_analysis')""")):
        db.execute(f"""CREATE TRIGGER inspiration_asset_{event} AFTER {event} ON assets {when} BEGIN
            DELETE FROM inspiration_terms WHERE asset_id=OLD.id;
            DELETE FROM inspiration_decisions WHERE asset_id=OLD.id; END""")
    # One-time adoption of existing reviewed records, in the schema transaction.
    for row in db.execute("""SELECT * FROM assets WHERE status='accepted'
                          AND json_type(document,'$.reviewed_analysis')='object' ORDER BY created_at,id"""):
        index_asset(db, asset_from_row(row))


def eligible(asset):
    p = asset.get("permissions") or {}
    return (asset["status"] == "accepted" and asset.get("publication_status") != "withdrawn"
            and not asset.get("storage_consistency") and p.get("analysis") == p.get("display") == "allowed")


def candidate(db, asset):
    from .design_skills import OBSERVATION_FIELDS, details_required, require_publishable_details
    from .review import fresh_review, validate_automated_quality
    review = fresh_review(asset)
    if not review:
        return None
    design = review["design"]
    details = None
    if review["provenance"] == "model_automated_review":
        details = validate_automated_quality(db, asset)
    elif review["source_job_id"]:
        job = db.execute("SELECT * FROM analysis_jobs WHERE id=?", (review["source_job_id"],)).fetchone()
        if job is None or job["status"] != "completed" or job["asset_id"] != asset["id"]:
            raise Conflict("分析来源已失效")
        if details_required(job):
            details = require_publishable_details(db, job, asset)
    # A reviewer can reject an observation by reclassifying it as inference
    # without changing a single character. Respect that decision on reindex.
    use_details = details and all(
        design[item["field"]] == {"text": item["text"], "kind": kind}
        for group, kind in (("observations", "visual_observation"), ("inferences", "analysis_inference"))
        for item in details[group]
    )
    if use_details:
        card = details["inspiration_card"]
        obs = [o for o in details["observations"] if o["id"] in card["evidence_ids"]]
        task = card["task"]
    else:
        # Human edits and legacy eight-field reviews only cite visible observations
        # in their own reviewed revision. Never attribute edited text to a model.
        task = design["applicability"]["text"]
        obs = [{"id": f"review.{k}", "field": k, "text": design[k]["text"]} for k in OBSERVATION_FIELDS
               if design[k]["kind"] == "visual_observation"]
    return {"method": design["reusable_ideas"]["text"], "task": task,
            "applicability": design["applicability"]["text"], "limitations": design["limitations"]["text"],
            "observations": [o for o in obs if len(o["text"].strip()) >= 6 and not _NO_IDEA.search(o["text"])
                             and o["text"].strip("。 .") not in _GENERIC],
            "job_id": review["source_job_id"], "model": review["model_version"], "provenance": review["provenance"],
            "source_revision": details["source"]["revision"] if use_details else asset["revision"]}


def rank(db, terms):
    terms = sorted(terms)[:400]
    if not terms:
        return []
    sql = f"""SELECT asset_id,count(*) AS hits FROM inspiration_terms WHERE term IN
        ({','.join('?' for _ in terms)}) GROUP BY asset_id ORDER BY hits DESC,asset_id"""
    return db.execute(sql, terms)


def current(db, row):
    asset_row = db.execute("SELECT * FROM assets WHERE id=?", (row["asset_id"],)).fetchone()
    if asset_row is None:
        return None
    asset = asset_from_row(asset_row)
    if not eligible(asset) or asset["revision"] != row["revision"] or asset["sha256"] != row["sha"]:
        return None
    try:
        card = candidate(db, asset)
    except (Conflict, TypeError, KeyError, ValueError):
        return None
    return (asset, card) if card is not None and encode(card) == row["card"] else None


def actionable(card):
    method = card["method"].strip("。 .")
    return (len(tokens(method)) >= 3 and method not in _GENERIC and not _NO_IDEA.search(method)
            and all(tokens(card[k]) and not _NO_IDEA.search(card[k]) for k in ("task", "applicability"))
            and bool(card["limitations"].strip()))


def index_asset(db, asset):
    """Run in the caller's immediate transaction, including migration/backfill."""
    if not eligible(asset):
        return
    old = db.execute("SELECT * FROM inspiration_decisions WHERE asset_id=?", (asset["id"],)).fetchone()
    if old and old["revision"] == asset["revision"]:
        return
    try:
        card = candidate(db, asset)
    except (Conflict, KeyError, TypeError, ValueError):
        return  # Unusable / invalid input is never counted as a successful archive.
    if card is None:
        return
    action, reason, mid = "archive", "当前观察不足以支持有适用条件和边界的具体做法。", None
    method = card["method"].strip("。 .")
    if card["observations"] and actionable(card):
        terms = tokens(card["task"]) | tokens(method) | tokens(card["applicability"])
        for hit in rank(db, terms):
            row = db.execute("SELECT * FROM inspiration_decisions WHERE asset_id=?", (hit["asset_id"],)).fetchone()
            other = current(db, row)
            if other and equivalent(card, other[1]):
                mid = row["method_id"]
                break
        if mid:
            duplicate = db.execute("SELECT 1 FROM inspiration_decisions WHERE method_id=? AND sha=?",
                                   (mid, asset["sha256"])).fetchone()
            action, reason = (("archive", "相同图片已支持这个做法。") if duplicate else
                              ("strengthen", "设计任务和具体做法相符，补入另一张图的可见依据。"))
        else:
            mid = "im-" + hashlib.sha256(encode([sorted(tokens(card["task"])), method]).encode()).hexdigest()[:24]
            action, reason = "new", "可见依据支持这一做法，当前库中未找到同一任务下的相同做法。"
        db.executemany("INSERT INTO inspiration_terms VALUES(?,?)", ((term, asset["id"]) for term in terms))
    db.execute("INSERT INTO inspiration_decisions VALUES(?,?,?,?,?,?,?)",
               (asset["id"], asset["revision"], asset["sha256"], action, reason, mid, encode(card)))


def search(store, query, limit=20):
    terms = tokens(query)
    results = []
    with store.db() as db:
        db.execute("BEGIN")
        seen = set()
        hits = (rank(db, terms) if query.strip() else db.execute(
            "SELECT asset_id FROM inspiration_decisions WHERE method_id IS NOT NULL ORDER BY rowid DESC"))
        for hit in hits:
            row = db.execute("SELECT * FROM inspiration_decisions WHERE asset_id=?", (hit["asset_id"],)).fetchone()
            mid = row["method_id"]
            if mid in seen:
                continue
            bound = current(db, row)
            if not bound:
                continue
            _, card = bound
            if query.strip():
                matched = terms & (tokens(card["task"]) | tokens(card["method"]) | tokens(card["applicability"]))
                if not matched or (len(matched) == 1 and len(terms) > 2 and not matched.intersection(_REPLACE.values())):
                    continue
            seen.add(mid)
            evidence, shas = [], set()
            for other in db.execute("SELECT * FROM inspiration_decisions WHERE method_id=? ORDER BY rowid", (mid,)):
                pair = bound if other["asset_id"] == row["asset_id"] else current(db, other)
                if not pair or other["sha"] in shas:
                    continue
                asset, support = pair
                shas.add(other["sha"])
                if len(evidence) < 12:
                    evidence.append({"asset_id": asset["id"], "title": asset["title"], "url": asset["source_url"],
                        "revision": asset["revision"], "sha256": asset["sha256"], "observations": support["observations"],
                        "source_revision": support["source_revision"], "job_id": support["job_id"], "model": support["model"],
                        "provenance": support["provenance"], "action": other["action"], "reason": other["reason"]})
            results.append({"id": mid, **{k: card[k] for k in ("task","method","applicability","limitations")},
                            "evidence_count": len(shas), "evidence": evidence})
            if len(results) == limit:
                break
    return {"query": query, "items": results}
