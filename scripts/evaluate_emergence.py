"""Build local blinded comparisons from authorized shadow runs, without model calls.

Input plan: {"development":["asset-id"],"cases":[{"job":"ej_...","brief":"..."}]}.
The destination must be a new private directory. Keep key.json with the evaluator.
"""

import argparse
import json
from pathlib import Path
import secrets
import sqlite3

from omnisignal.workbench.auto_editorial import validate_config
from omnisignal.workbench.emergence.inputs import digest, material, permitted, version, viewable
from omnisignal.workbench.inspiration_sample import SAMPLE
from omnisignal.workbench.publication_use import library_recipient


def build(db, plan, *, policy=None):
    recipient = library_recipient(policy)
    if ("recipient" in plan or policy is not None) and (not recipient or plan.get("recipient") != recipient):
        raise ValueError("作图 Agent 的接收库必须与当前发布授权一致")
    sample = json.loads(SAMPLE.read_text())
    sample_urls = {w["url"] for w in sample["works"].values()}
    sample_shas = {i["sha256"] for i in sample["images"]}

    def identifiers(item):
        if not item or item["url"] in sample_urls or item["binding"]["sha"] in sample_shas:
            raise ValueError("来源不可用或与五图小样重合")
        return {item["binding"]["sha"], digest(item["url"]), *item["binding"]["groups"]}

    if not plan["development"] or not plan["cases"]:
        raise ValueError("分别登记开发作品和留出任务")
    dev = set().union(*(identifiers(material(db, aid)) for aid in plan["development"]))
    packets, key, ledger = [], {}, []
    for case in plan["cases"]:
        job = db.execute("SELECT * FROM em_jobs WHERE id=? AND lane='shadow'", (case["job"],)).fetchone()
        if not job or not isinstance(case["brief"], str) or not case["brief"].strip():
            raise ValueError("需要影子任务和新的创作 brief")
        snap = json.loads(job["snapshot"])
        cache = {}
        if not permitted(db, snap["deps"], policy, cache):
            raise ValueError("评测来源权限或绑定已变化，或接收库缺少用途授权")
        audiences = snap["audiences"]
        if recipient and audiences is not None and digest(recipient) not in audiences:
            raise ValueError("任务引用的反馈未获准提供给此接收库")
        if any(identifiers(m) & dev for m in cache.values()):
            raise ValueError("开发作品、同源裁切或图片哈希与留出输入重合")
        row = {
            "job": job["id"],
            "config": json.loads(job["config"]),
            "status": job["status"],
            "request": job["request"],
            "receipt": json.loads(job["receipt"]) if job["receipt"] else None,
            "reason": job["reason"],
            "recipient": recipient,
            "inputs": [
                {"source": m["url"], "use_basis": m["asset_record"]["permission_note"], **m["binding"]}
                for m in cache.values()
            ],
        }
        ledger.append(row)
        if job["status"] != "completed":
            continue
        # Do not present a stub result or a recovered unidentified call as a real-model comparison.
        if (
            not row["receipt"]
            or row["receipt"].get("adapter") not in {"qwen_text", "provider_reconciled"}
            or not row["receipt"].get("provider_id")
            or any(t in row["receipt"]["model"].lower() for t in ("fixture", "synthetic", "mock", "stub"))
        ):
            raise ValueError("需要可核对的真实模型回执")
        baseline = [
            {
                "choice": m["known"],
                "when": m["conditions"],
                "limits": m["limits"],
                "evidence": [o["text"] for o in m["observations"]],
            }
            for m in snap["prompt"]["materials"]
        ]
        augmented = list(baseline)
        for mid, number in db.execute(
            "SELECT method, version FROM em_versions WHERE job=? ORDER BY method", (job["id"],)
        ):
            selected = version(db, mid, number)
            if not viewable(db, selected, policy, cache) or (
                selected["version"] != number and not viewable(db, version(db, mid), policy, cache)
            ):
                raise ValueError("评测方法或当前版本已不可读")
            doc = json.loads(selected["document"])
            move = doc["design_move"]
            augmented.append(
                {
                    "choice": f"{doc['principle']}。{doc['new_inference']}。固定项为「{move['keep']}」，可变项为{'、'.join(move['vary'])}。",
                    "when": "；".join(doc["applies_when"]),
                    "limits": "；".join(doc["fails_when"]),
                    "evidence": [
                        e["text"] if e["text"] == e["claim"] else f"{e['text']}（用于支持「{e['claim']}」）"
                        for e in doc["evidence"]
                    ],
                }
            )
        pair = secrets.token_hex(8)
        arms = [("baseline", baseline), ("with_emergence", augmented)]
        secrets.SystemRandom().shuffle(arms)
        for label, cards in arms:
            token = secrets.token_hex(8)
            packets.append(
                {
                    "case": pair,
                    "variant": token,
                    "brief": case["brief"],
                    "choices": cards,
                    "source_observations": [o["text"] for o in snap["observations"].values()],
                }
            )
            key[token] = {"job": job["id"], "arm": label}
    if recipient:
        reviews = {f"agent-{p['variant']}.json": {**p, "recipient": recipient} for p in packets}
    else:
        reviews = {"review.json": packets}
    return {**reviews, "key.json": key, "ledger.json": ledger}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("database", type=Path)
    p.add_argument("plan", type=Path)
    p.add_argument("out", type=Path)
    p.add_argument("--agent-config", type=Path, help="接收库当前生效的工作台自动整理配置")
    args = p.parse_args()
    policy = None
    if args.agent_config:
        config = validate_config(json.loads(args.agent_config.read_text(encoding="utf-8")))
        policy = config.get("publication_authorized")
        if not library_recipient(policy):
            p.error("作图 Agent 需要当前生效的接收库授权")
    with sqlite3.connect(args.database.resolve().as_uri() + "?mode=ro", uri=True) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        files = build(db, json.loads(args.plan.read_text(encoding="utf-8")), policy=policy)
    args.out.mkdir(mode=0o700, parents=False, exist_ok=False)
    for name, data in files.items():
        (args.out / name).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"已记录 {len(files['ledger.json'])} 个任务，生成 {len(files['key.json'])//2} 对盲评材料。")


if __name__ == "__main__":
    main()
