import hashlib
import hmac
import json
import math
import re
from pathlib import Path

from fastapi import Depends, HTTPException, Query, Request
from fastapi.responses import RedirectResponse

from .. import auth
from ..publication_use import validate_policy
from . import library, questions
from .inputs import material, permitted
from .model import Config, Qwen, setting


def readiness(db, store, analysis, worker_enabled):
    """Expose aggregate admission checks only. Reading this never plans a job."""
    try:
        cfg = Config.load()
        text_ready, limit, max_tokens = Qwen(cfg).ready, cfg.daily, cfg.max_tokens
    except ValueError:
        text_ready, limit, max_tokens = False, None, None
    # Stop at the first genuinely usable binding. A legacy card with an
    # analysis ID or a completed image call alone is insufficient.
    cards = db.execute(
        """SELECT i.asset_id FROM inspiration_decisions i
        LEFT JOIN em_supplements s ON s.asset=i.asset_id
        JOIN analysis_details d ON d.job_id=coalesce(json_extract(i.card,'$.job_id'),s.job)
        WHERE i.action!='archive' OR s.asset IS NOT NULL"""
    )
    return {
        "worker_enabled": worker_enabled,
        "specialist_enabled": bool(getattr(analysis.provider, "design_skills", False)),
        "has_material": any(material(db, row[0]) for row in cards),
        "text_configured": text_ready,
        "daily_limit": limit,
        "max_tokens": max_tokens,
        "reserved_today": db.execute(
            "SELECT count(*) FROM em_jobs WHERE reserved_day=?", (store.day(),)
        ).fetchone()[0],
        "desktop_read": library.visible_switch(None),
    }


def output_stats(recent):
    """Keep censored and missing measurements out of completed output lengths."""
    groups = {}
    for job in recent:
        receipt = job.get("receipt") or {}
        if receipt.get("adapter") not in {"qwen_text", "provider_reconciled"}:
            continue
        key = job["lane"], job["prompt"], receipt.get("model")
        group = groups.setdefault(key, {"lengths": [], "truncated": 0})
        length = (receipt.get("usage") or {}).get("completion_tokens")
        if job["reason"] == "output_token_limit" and job["status"] == "failed":
            group["truncated"] += 1
        elif job["status"] == "completed" and type(length) is int and length >= 0:
            group["lengths"].append(length)
    for (lane, prompt, model), group in groups.items():
        lengths = sorted(group["lengths"])
        count = len(lengths)
        if count or group["truncated"]:
            yield {
                "lane": lane, "prompt": prompt, "model": model, "samples": count,
                "truncated": group["truncated"],
                "mean": round(sum(lengths) / count, 1) if count else None,
                "p95": lengths[math.ceil(count * .95) - 1] if count else None,
            }


def install(app, store, policy_loader, body, analysis):
    from ..app import BASE

    prefix = BASE + "/emergence"

    @app.exception_handler(library.Invisible)
    async def invisible(request, error):
        from fastapi.responses import JSONResponse

        return JSONResponse(status_code=404, content={"detail": "方法暂不可读"})

    def desktop_read(identity=Depends(auth.principal)):
        return None, "desktop:" + identity["actor"]

    def desktop_write(identity=Depends(auth.operator)):
        return None, "desktop:" + identity["actor"]

    def service_access(permission):
        def access(request: Request):
            header = request.headers.get("authorization", "")
            raw = header[7:] if header.startswith("Bearer ") else ""
            if not 32 <= len(raw) <= 512:
                raise HTTPException(401, "服务凭据无效")
            target = hashlib.sha256(raw.encode()).hexdigest()
            try:
                path = Path(setting("CLIENTS_FILE", ""))
                if not path.is_file() or path.stat().st_size > 32768:
                    raise ValueError
                matches = [
                    r for r in json.loads(path.read_text()) if hmac.compare_digest(r["sha256"], target)
                ]
                if len(matches) != 1:
                    raise HTTPException(401, "服务凭据无效")
                record = matches[0]
                if not isinstance(record["id"], str) or not re.fullmatch(
                    r"[A-Za-z0-9._-]{1,128}", record["id"]
                ):
                    raise ValueError
                if permission not in record["permissions"] or not isinstance(record["permissions"], list):
                    raise HTTPException(403, "服务凭据没有此权限")
                policy = validate_policy((policy_loader() or {}).get("publication_authorized"))
                if (
                    not policy
                    or policy["recipient"].get("kind") != "library"
                    or record["recipient"] != policy["recipient"]
                ):
                    raise library.Invisible
                return policy, "agent:" + record["id"]
            except (TypeError, ValueError, OSError, KeyError):
                raise HTTPException(503, "服务授权配置不可用") from None

        return access

    def routes(root, reader, writer):
        @app.get(root + "/methods")
        def search(
            q: str = Query("", max_length=200),
            validation: library.Validation | None = None,
            medium: str = Query("", max_length=80),
            constraint: str = Query("", max_length=200),
            offset: int = Query(0, ge=0, le=100000),
            limit: int = Query(20, ge=1, le=60),
            who=Depends(reader),
        ):
            return library.search(
                store, q.strip(), validation, medium, constraint.strip(), offset, limit, who[0]
            )

        @app.get(root + "/methods/{mid}")
        def detail(mid: str, version: int | None = Query(None, ge=1), who=Depends(reader)):
            return library.read(store, mid, version, who[0])

        @app.post(root + "/feedback")
        async def feedback(request: Request, who=Depends(writer)):
            return library.accept(store, await body(request, 6000), who[1], who[0])

    routes(prefix, desktop_read, desktop_write)
    routes("/knowledge/emergence/v1", service_access("read"), service_access("feedback"))

    @app.get(prefix + "/questions")
    def open_questions(
        q: str = Query("", max_length=200), offset: int = Query(0, ge=0, le=100000),
        limit: int = Query(10, ge=1, le=30), who=Depends(desktop_read),
    ):
        from itertools import islice

        if not library.visible_switch(None):
            return {"items": [], "has_more": False}
        with store.db() as db:
            db.execute("BEGIN")
            rows = questions.recent(db, -1, desktop=True, query=q.strip())
            items = list(islice(rows, offset, offset + limit + 1))
            return {"items": items[:limit], "has_more": len(items) > limit}

    @app.get(prefix + "/methods/{mid}/sources/{aid}")
    def source(mid: str, aid: str, version: int = Query(ge=1), who=Depends(desktop_read)):
        if not library.visible_switch(None):
            raise library.Invisible
        with store.db() as db:
            db.execute("BEGIN")
            cache = {}
            row = library.allowed_version(db, mid, version, None, cache, historical=True)
            item = cache.get(aid)
            if not item or not any(
                e["binding"]["asset"] == aid for e in json.loads(row["document"])["evidence"]
            ):
                raise library.Invisible
            return RedirectResponse(item["url"], status_code=303)

    @app.get(prefix + "/runs")
    def runs(identity=Depends(auth.operator)):
        with store.db() as db:
            db.execute("BEGIN")
            lane = setting("MODE", "off")
            recent = []
            for r in db.execute("SELECT * FROM em_jobs ORDER BY rowid DESC LIMIT 30"):
                safe = {
                    k: r[k] for k in ("id", "lane", "status", "created", "finished", "request", "outputs")
                }
                safe["receipt"] = json.loads(r["receipt"]) if r["receipt"] else None
                safe["prompt"] = json.loads(r["config"]).get("prompt")
                # A free-text completion reason can name a withdrawn work.
                safe["reason"] = (
                    r["reason"]
                    if r["status"] != "completed" or permitted(db, json.loads(r["snapshot"])["deps"])
                    else "source_unavailable"
                )
                recent.append(safe)
            return {
                "mode": lane,
                "readiness": readiness(db, store, analysis, app.state.collector is not None),
                "recent": recent,
                "questions": list(questions.recent(db)),
                "output_stats": list(output_stats(recent)),
                "pending_events": db.execute(
                    """SELECT count(*) FROM em_events e WHERE NOT EXISTS(
                         SELECT 1 FROM em_processed p WHERE p.event=e.id AND p.lane=?)""",
                    (lane,),
                ).fetchone()[0],
                "held_feedback": db.execute("SELECT count(*) FROM em_held").fetchone()[0],
                "requests": db.execute("SELECT count(*) FROM em_jobs WHERE request IS NOT NULL").fetchone()[
                    0
                ],
                "batched_events": db.execute(
                    "SELECT count(*) FROM em_processed WHERE reason='batched'"
                ).fetchone()[0],
                "feedback_delay_seconds": db.execute(
                    """SELECT avg(max(0,(julianday(j.finished)-julianday(e.at))*86400))
                         FROM em_events e JOIN em_processed p ON p.event=e.id JOIN em_jobs j ON j.id=p.job
                         WHERE e.kind='feedback' AND j.status='completed'"""
                ).fetchone()[0],
                "counts": {
                    r[0]: r[1] for r in db.execute("SELECT status,count(*) FROM em_jobs GROUP BY status")
                },
                "zero_output": db.execute(
                    "SELECT count(*) FROM em_jobs WHERE status='completed' AND outputs=0"
                ).fetchone()[0],
            }
