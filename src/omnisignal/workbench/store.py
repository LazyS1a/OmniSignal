"""Persistent editorial state. No network requests or automatic approvals."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import time
from urllib.parse import urlsplit
import unicodedata
import uuid

from PIL import Image

from .image_storage import image_path as stored_image_path, verify_original, write_pair
from .filesystem_paths import sha256_file


class Conflict(ValueError):
    pass


def stamp():
    return datetime.now(timezone.utc).isoformat()


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def require(condition, message):
    if not condition:
        raise Conflict(message)


def asset_row_consistent(row):
    """The indexed identity and embedded document must describe one revision."""
    if row is None:
        return False
    item = json.loads(row["document"])
    return (item.get("id") == row["id"] and type(item.get("revision")) is int
            and item["revision"] == row["revision"] and item.get("status") == row["status"])


def asset_from_row(row, *, strict=False):
    require(row is not None, "素材不存在")
    consistent = asset_row_consistent(row)
    require(not strict or consistent, "素材存储版本不一致，请管理员核对；未调用模型")
    item = json.loads(row["document"])
    # Never present a stale embedded revision as the current indexed revision.
    item.update(id=row["id"], revision=row["revision"], status=row["status"])
    if not consistent:
        item["storage_consistency"] = "revision_mismatch"
        item["analysis_status"] = "not_analyzed"
    return item


def public_url(value):
    require(isinstance(value, str) and len(value) <= 4096, "来源链接无效")
    try:
        parts = urlsplit(value)
        require(parts.scheme in {"http", "https"} and parts.hostname and not parts.username and not parts.password, "请填写有效的来源网页链接")
    except ValueError:
        raise Conflict("来源链接无效") from None
    return value


def sources():
    # Verification here means the bounded parser is supported, not advertising suitability.
    result = [
        {"id": "adsofbrands", "label": "Ads of Brands · 户外广告", "category": "advertising", "verified": True,
         "description": "已验证户外广告项目正文与静态图片获取。广告目的及用途权限仍需逐图审核。", "requires_credentials": False},
        {"id": "bpando", "label": "BP&O", "category": "supplemental", "verified": True,
         "description": "品牌设计与包装参考。逐图审核后才能进入广告主库。", "requires_credentials": False},
        {"id": "itsnicethat", "label": "It’s Nice That", "category": "supplemental", "verified": True,
         "description": "平面设计参考。正文或图片不完整时会跳过。", "requires_credentials": False},
        {"id": "potw", "label": "Packaging of the World", "category": "supplemental", "verified": True,
         "description": "包装设计档案。只取项目正文与本站上传图片，遵守站点 Crawl-Delay；逐图审核后才能进入广告主库。",
         "requires_credentials": False},
        {"id": "adsoftheworld", "label": "Ads of the World", "category": "advertising", "verified": False,
         "description": "候选广告来源：自动获取尚未验收，可手工导入有来源的图片。", "requires_credentials": False},
        {"id": "manual", "label": "手工导入", "category": "manual", "verified": True,
         "description": "导入已有素材，保留来源并人工确认分类与用途。", "requires_credentials": False},
    ]
    from .source_adapters import source_catalog
    from .source_readiness import source_readiness
    for item in source_catalog():
        readiness = source_readiness(item["id"])
        item.update(verified=readiness["verified"], readiness=readiness)
        result.append(item)
    return result


class Store:
    def __init__(self, root: Path | str, clock=time.time, *, recover_publications=True):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.images = self.root / "images"
        self.images.mkdir(exist_ok=True)
        self.clock = clock
        self.path = self.root / "workbench.sqlite3"
        with self.db() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS assets(id TEXT PRIMARY KEY, document TEXT NOT NULL,
                    status TEXT NOT NULL, revision INTEGER NOT NULL, created_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS plans(id TEXT PRIMARY KEY, document TEXT NOT NULL,
                    enabled INTEGER NOT NULL, revision INTEGER NOT NULL, next_run REAL NOT NULL,
                    active_run TEXT);
                CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY, plan_id TEXT NOT NULL,
                    status TEXT NOT NULL, started_at TEXT NOT NULL, finished_at TEXT, reason TEXT,
                    imported INTEGER NOT NULL DEFAULT 0, requests INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS usage(plan_id TEXT NOT NULL, day TEXT NOT NULL,
                    used INTEGER NOT NULL, PRIMARY KEY(plan_id,day));
                CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY, entity TEXT NOT NULL,
                    actor TEXT NOT NULL, action TEXT NOT NULL, at TEXT NOT NULL, details TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS audit_collector_import_entity ON audit(entity)
                    WHERE actor='collector' AND action='import';
                CREATE INDEX IF NOT EXISTS acquisition_content_rank ON assets(
                    json_extract(document,'$.sha256'),julianday(created_at),id)
                    WHERE json_extract(document,'$.sha256') IS NOT NULL;
                CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY, actor TEXT NOT NULL,
                    role TEXT NOT NULL, csrf TEXT NOT NULL, expires REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS login_attempts(key TEXT PRIMARY KEY, count INTEGER, since REAL);
                CREATE TABLE IF NOT EXISTS releases(version TEXT PRIMARY KEY, document TEXT NOT NULL,
                    created_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS local_collection_imports(
                    run_id TEXT NOT NULL, image_sha TEXT NOT NULL, source_id TEXT NOT NULL,
                    asset_id TEXT NOT NULL, created INTEGER NOT NULL, at TEXT NOT NULL,
                    PRIMARY KEY(run_id,image_sha));
            """)
            if "credential_fingerprint" not in {row[1] for row in db.execute("PRAGMA table_info(sessions)")}:
                db.execute("ALTER TABLE sessions ADD COLUMN credential_fingerprint TEXT NOT NULL DEFAULT ''")
            from . import project_cases, collection_tasks, case_qualification
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            project_cases.initialize_schema(db)
            collection_tasks.initialize_schema(db)
            case_qualification.initialize_schema(db)
            from . import inspiration_methods
            inspiration_methods.initialize(db)
            from .emergence.schema import initialize as initialize_emergence
            initialize_emergence(db)
        if recover_publications:
            self.recover_withdrawals()

    def recover_withdrawals(self, publication_root=None):
        """Signed revocations survive a crash before the editorial DB commit."""
        from omnisignal.knowledge.release import _withdrawn, KnowledgeError
        from omnisignal.knowledge.scope import envelope_recipient
        from .library_publication import publication_targets
        published = Path(publication_root or os.getenv("OMNISIGNAL_KNOWLEDGE_DIR", str(self.root / "published")))
        try:
            withdrawn = set()
            for target, recipient in publication_targets(published):
                for path in (target / "withdrawals").glob("*.json"):
                    require(not path.is_symlink() and envelope_recipient(json.loads(path.read_text(encoding="utf-8"))) == recipient,
                            "withdrawal_recipient_mismatch")
                withdrawn.update(_withdrawn(target))
        except (KnowledgeError, OSError, ValueError):
            raise Conflict("签名撤回目录不可读取，暂停打开工作台以避免重新显示已撤回素材") from None
        if not withdrawn:
            return
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            for row in db.execute("SELECT id,document FROM assets").fetchall():
                if row["id"] not in withdrawn:
                    continue
                item = json.loads(row["document"])
                if item.get("publication_status") == "withdrawn" and item["status"] == "excluded":
                    continue
                item.update(publication_status="withdrawn", status="excluded", analysis_status="not_analyzed")
                item["withdrawal_reason"] = item.get("withdrawal_reason") or "根据发布端已签名的永久撤回记录恢复本地状态"
                item["revision"] += 1
                db.execute("UPDATE assets SET document=?,status='excluded',revision=? WHERE id=?",
                           (encode(item), item["revision"], item["id"]))
                self.audit(db, item["id"], "recovery", "withdraw_recovered", {"permanent": True, "receipt_status": "unconfirmed"})

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=20)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def audit(self, db, entity, actor, action, details=None):
        db.execute("INSERT INTO audit(entity,actor,action,at,details) VALUES(?,?,?,?,?)",
                   (entity, actor, action, stamp(), encode(details or {})))

    def import_asset(self, meta: dict, content: bytes, actor="operator", *, deduplicate_images=False,
                     collection_lease=None, collection_task=None, collection_plan=None):
        from .acquisition import LOCAL_COLLECTION_SOURCES, progress_in_transaction, source_budget
        require(isinstance(meta.get("source_id", "manual"), str) and 0 < len(meta.get("source_id", "manual")) <= 100,
                "来源标识无效")
        collected = actor == "collector" or meta.get("source_id") in LOCAL_COLLECTION_SOURCES
        deduplicate_images = deduplicate_images or meta.get("source_id") in LOCAL_COLLECTION_SOURCES
        require(0 < len(content) <= 10 * 1024 * 1024, "图片应小于 10 MiB")
        require(isinstance(meta.get("title"), str) and 0 < len(meta["title"].strip()) <= 500, "请填写不超过 500 字的标题")
        source_url = public_url(meta.get("source_url"))
        require(all(isinstance(meta.get(k, ""), str) and len(meta.get(k, "")) <= n for k, n in
                    (("brand", 200), ("description", 20000), ("project_id", 256), ("source_image_url", 4096))), "素材字段过长或无效")
        from omnisignal.knowledge.resource_control import image_slot, estimate_decode_bytes, ResourceBlocked
        from omnisignal.knowledge.image_derivatives import thumbnail_jpeg
        try:
            with Image.open(io.BytesIO(content)) as header:
                require(header.format in {'PNG', 'JPEG', 'WEBP'} and not getattr(header, 'is_animated', False), '首版支持静态 PNG、JPEG 和 WebP')
                require(32 <= header.width <= 16000 and 32 <= header.height <= 16000 and header.width * header.height <= 40_000_000, '图片尺寸不在支持范围内')
                decode_budget = estimate_decode_bytes(header.width, header.height)
        except (ResourceBlocked, Conflict):
            raise
        except Exception:
            raise Conflict("无法读取图片，请检查文件是否完整") from None
        with image_slot(self.root, 'storage', required_bytes=decode_budget, wait_seconds=2):
            try:
                with Image.open(io.BytesIO(content)) as image:
                    require(image.format in {"PNG", "JPEG", "WEBP"} and not getattr(image, "is_animated", False), "首版支持静态 PNG、JPEG 和 WebP")
                    require(32 <= image.width <= 16000 and 32 <= image.height <= 16000 and image.width * image.height <= 40_000_000, "图片尺寸不在支持范围内")
                    width, height, kind = image.width, image.height, image.format
                    image.verify()
                with Image.open(io.BytesIO(content)) as image:
                    thumbnail = thumbnail_jpeg(image, (640, 640), quality=82)
            except (Conflict, ResourceBlocked):
                raise
            except Exception:
                raise Conflict("无法读取图片，请检查文件是否完整") from None
        sha = hashlib.sha256(content).hexdigest()
        asset_id = hashlib.sha256((sha + "\n" + source_url + "\n" + meta.get("project_id", "")).encode()).hexdigest()[:32]
        extension = {"PNG": "png", "JPEG": "jpg", "WEBP": "webp"}[kind]
        image_name = sha + "." + extension
        thumb_name = sha + "-thumb.jpg"
        permissions = meta.get("permissions") or {}
        require(isinstance(permissions, dict) and all(v in {"unknown", "allowed", "denied"} for v in permissions.values()), "用途权限无效")
        purposes = meta.get("purposes", [])
        require(isinstance(purposes, list) and set(purposes) <= {"brand", "conversion"}, "广告分类无效")
        # Importing cannot establish permission or approval; those require an audited review.
        asset = {"id": asset_id, "title": meta["title"].strip(), "brand": meta.get("brand", ""),
                 "source_url": source_url, "source_image_url": meta.get("source_image_url", ""),
                 "source_id": meta.get("source_id", "manual"), "project_id": meta.get("project_id", asset_id),
                 "width": width, "height": height, "sha256": sha, "image_file": image_name,
                 "thumbnail_file": thumb_name, "status": "pending", "purposes": list(dict.fromkeys(purposes)),
                 "kind": "uncertain", "reason": "待人工核对广告相关性", "description": meta.get("description", ""),
                 "ocr_text": "", "permissions": {k: "unknown" for k in ("display", "analysis", "export")},
                 "permission_note": "", "revision": 1,
                 "created_at": datetime.fromtimestamp(self.clock(), timezone.utc).isoformat(),
                 "legacy": meta.get("legacy"), "analysis_status": "not_analyzed"}
        evidence = meta.get("collection_evidence")
        if evidence is not None:
            require(isinstance(evidence, dict) and set(evidence) <= {
                "basis", "verification", "native_id", "declared_width", "declared_height", "dimension_basis",
                "identity_basis", "canonical_status", "source_id", "project_id", "page_url", "image_sha256",
                "image_url_sha256", "observed_at", "collector_version"}, "采集证据字段无效")
            require(len(encode(evidence)) <= 2000, "采集证据字段过长")
            asset["collection_evidence"] = evidence
        from .project_identity import describe_import
        from .project_cases import link_import
        descriptor = describe_import(meta, sha)
        if descriptor is not None:
            asset["project_manifest"] = descriptor["manifest"]
        require(collection_task is None or collection_lease is not None or collection_plan is not None, "collection_task_requires_source_lease")
        require(collection_task is None or (isinstance(collection_task, dict)
                and set(collection_task) == {"task_id", "generation", "token"}), "invalid_collection_task_context")
        require(collection_plan is None or (collection_lease is None and collection_task is not None
                and actor == "collector" and isinstance(collection_plan, dict)
                and set(collection_plan) == {"plan_id", "run_id"}), "invalid_collection_plan_context")
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            task_owner = None
            if collection_plan is not None:
                from . import collection_tasks
                task_owner = {"kind": "plan_run", "source_id": asset["source_id"],
                              "plan_id": collection_plan["plan_id"], "run_id": collection_plan["run_id"], "actor": actor}
                collection_tasks._active_owner(db, task_owner, self.clock())
                task = collection_tasks.get_task(db, collection_task["task_id"], task_owner)
                require(task["project_id"] == meta.get("project_id"), "collection_task_project_mismatch")
            if collection_lease is not None:
                from . import local_agent
                lease_state = local_agent.validate_lease(self, db, asset["source_id"], collection_lease, actor)
                local_agent.check_import_limit(db, asset["source_id"], lease_state, collection_lease, sha)
                if collection_task is not None:
                    from . import collection_tasks
                    require(isinstance(collection_task, dict) and set(collection_task) == {"task_id", "generation", "token"}, "invalid_collection_task_context")
                    task_owner = {"kind": "source_lease", "source_id": asset["source_id"],
                                  "run_id": collection_lease["run_id"], "actor": actor}
                    task = collection_tasks.get_task(db, collection_task["task_id"], task_owner)
                    require(task["project_id"] == meta.get("project_id"), "collection_task_project_mismatch")
            def relationships_and_task(saved, created):
                if descriptor is not None:
                    link_import(db, saved, descriptor, at=asset["created_at"])
                if collection_task is not None:
                    collection_tasks.commit_import(db, collection_task, task_owner, asset_id=saved["id"],
                                                   image_sha=sha, created=created, at=self.clock())
            existing = db.execute("SELECT document FROM assets WHERE id=?", (asset_id,)).fetchone()
            if not existing and deduplicate_images:
                existing = db.execute("SELECT document FROM assets WHERE json_extract(document,'$.sha256')=? LIMIT 1", (sha,)).fetchone()
            if existing:
                saved = json.loads(existing[0])
                require(saved.get("sha256") == sha, "stored_original_sha_mismatch")
                verify_original(stored_image_path(self.images, saved["image_file"]), sha, len(content))
                if collection_lease is not None:
                    local_agent.record_import(self, db, asset["source_id"], collection_lease,
                                              sha, saved["id"], False)
                relationships_and_task(saved, False)
                return {**saved, "created": False}
            known_content = db.execute("SELECT 1 FROM assets WHERE json_extract(document,'$.sha256')=? LIMIT 1", (sha,)).fetchone()
            if collected and not known_content:
                from .quota_admission import import_budget, SOURCES as QUOTA_SOURCES
                budget = (import_budget(self, db, asset["source_id"],
                          task_id=collection_task["task_id"] if collection_task is not None else None)
                          if asset["source_id"] in QUOTA_SOURCES else
                          source_budget(self, asset["source_id"], totals=progress_in_transaction(self, db)))
                require(budget["allowed_remaining"] is None or budget["allowed_remaining"] > 0,
                        "collection_quota_exhausted")
            write_pair(self.images, image_name, content, thumb_name, thumbnail)
            db.execute("INSERT INTO assets VALUES(?,?,?,?,?)", (asset_id, encode(asset), "pending", 1, asset["created_at"]))
            self.audit(db, asset_id, actor, "import", {"source_id": asset["source_id"], "legacy": asset["legacy"]})
            if collection_lease is not None:
                local_agent.record_import(self, db, asset["source_id"], collection_lease, sha, asset_id, True)
            relationships_and_task(asset, True)
        return {**asset, "created": True}

    def asset(self, asset_id, *, include_sources=False):
        from .review import describe_review
        with self.db() as db:
            row = db.execute("SELECT * FROM assets WHERE id=?", (asset_id,)).fetchone()
            require(row is not None, "素材不存在")
            result = asset_from_row(row)
            if include_sources:
                from .project_cases import reader_sources
                result["source_groups"] = reader_sources(db, result)
            result["audit"] = [{**dict(r), "details": json.loads(r["details"])} for r in db.execute(
                "SELECT actor,action,at,details FROM audit WHERE entity=? ORDER BY id DESC LIMIT 100", (asset_id,))]
            return describe_review(result, db)

    def list_assets(self, status="accepted", q="", purpose="", page=1, page_size=24, processing_group="", *, medium="", industry="", task=""):
        from omnisignal.knowledge.taxonomy import TAXONOMY
        from .review import describe_review
        from .taxonomy import taxonomy_status
        require(status in {"accepted", "pending", "supplemental", "excluded", "all"}, "素材状态无效")
        require(purpose in {"", "brand", "conversion"}, "广告分类无效")
        filters = {"medium": medium, "industry": industry, "task": task}
        has_taxonomy_filter = any(filters.values())
        require(processing_group in {"", "waiting_analysis", "technical_failure", "quality_issue", "unclassified", "stale", "ready", "published"}, "处理分组无效")
        where, args = [], []
        if status != "all":
            where.append("status=?"); args.append(status)
        if q:
            where.append("(json_extract(document,'$.title') LIKE ? ESCAPE '\\' OR json_extract(document,'$.brand') LIKE ? ESCAPE '\\' OR json_extract(document,'$.ocr_text') LIKE ? ESCAPE '\\')")
            term = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            args.extend([term] * 3)
        if purpose:
            where.append("EXISTS(SELECT 1 FROM json_each(assets.document,'$.purposes') WHERE value=?)"); args.append(purpose)
        for group, tag in filters.items():
            if tag:
                require(tag in TAXONOMY[group], {"medium": "媒介分类无效", "industry": "行业分类无效", "task": "设计任务分类无效"}[group])
                where.append("EXISTS(SELECT 1 FROM json_each(assets.document, ?) WHERE value=?)")
                args.extend((f"$.reviewed_taxonomy.tags.{group}", tag))
        condition = " WHERE " + " AND ".join(where) if where else ""
        with self.db() as db:
            if processing_group or has_taxonomy_filter:
                # Derive freshness/quality before pagination. Filtering a page in
                # the browser would hide matching items on subsequent pages.
                matches = []
                total = 0
                start = (page - 1) * page_size
                for row in db.execute("SELECT * FROM assets" + condition + " ORDER BY created_at DESC,id", args):
                    item = asset_from_row(row)
                    if has_taxonomy_filter and taxonomy_status(item) != "current":
                        continue
                    if processing_group:
                        item = describe_review(item, db)
                        if item.get("processing_group") != processing_group:
                            continue
                    if start <= total < start + page_size:
                        matches.append(item if processing_group else describe_review(item, db))
                    total += 1
                return {"items": matches, "total": total, "page": page, "page_size": page_size}
            total = db.execute("SELECT count(*) FROM assets" + condition, args).fetchone()[0]
            rows = db.execute("SELECT * FROM assets" + condition + " ORDER BY created_at DESC,id LIMIT ? OFFSET ?", (*args, page_size, (page-1)*page_size))
            return {"items": [describe_review(asset_from_row(r), db) for r in rows], "total": total, "page": page, "page_size": page_size}

    def review(self, asset_id, body, actor, role):
        from .review import bind_reviewed_analysis, describe_review
        from .taxonomy import bind_reviewed_taxonomy
        allowed = {"expected_revision", "status", "purposes", "reason", "kind", "title", "brand", "description", "ocr_text", "permissions", "permission_note", "reviewed_analysis", "reviewed_taxonomy"}
        require(not set(body) - allowed, "包含不支持的修改字段")
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM assets WHERE id=?", (asset_id,)).fetchone()
            require(row is not None, "素材不存在")
            item = asset_from_row(row, strict=True)
            require(type(body.get("expected_revision")) is int and body["expected_revision"] == item["revision"], "素材已被修改，请刷新后重试")
            patch = {k:v for k,v in body.items() if k not in {"expected_revision", "reviewed_analysis", "reviewed_taxonomy"}}
            require("permissions" not in patch or role == "admin", "用途权限需要管理员核对")
            item.update(patch)
            require(item["status"] in {"pending", "accepted", "supplemental", "excluded"}, "处理状态无效")
            require(item["kind"] in {"advertisement", "reference", "uncertain"}, "素材类型无效")
            require(isinstance(item["purposes"], list) and set(item["purposes"]) <= {"brand", "conversion"}, "广告分类无效")
            for key, limit in (("title",500),("brand",200),("reason",2000),("description",20000),("ocr_text",10000),("permission_note",4000)):
                require(isinstance(item.get(key), str) and len(item[key]) <= limit, "文字字段无效或过长")
            require(bool(item["title"].strip()) and bool(item["reason"].strip()), "请填写标题和判断依据")
            if item["status"] == "accepted":
                require(item["kind"] in {"advertisement", "reference"}, "收录前需确认是广告素材还是设计参考")
                require(item["kind"] != "advertisement" or bool(item["purposes"]), "广告素材收录前需确认至少一种传播目的")
            if "permissions" in patch:
                require(isinstance(item["permissions"],dict) and set(item["permissions"]) == {"display", "analysis", "export"}
                        and all(v in {"allowed", "denied", "unknown"} for v in item["permissions"].values()), "用途权限无效")
                require(bool(item["permission_note"].strip()), "修改用途权限需记录依据")
            # Removing a local approval cannot revoke already signed packages.
            # Require the explicit signed withdrawal flow before reducing access.
            if item["status"] != "accepted" or any(item["permissions"].get(k) != "allowed" for k in ("display", "export")):
                from omnisignal.knowledge.release import materialize_release, KnowledgeError
                from .library_publication import publication_targets
                published = Path(os.getenv("OMNISIGNAL_KNOWLEDGE_DIR", str(self.root / "published")))
                for target, _recipient in publication_targets(published):
                    if not (target / "latest.json").exists():
                        continue
                    try:
                        active = materialize_release(target)
                    except (KnowledgeError, OSError):
                        raise Conflict("无法核验已发布状态，暂不能降低权限；请检查发布目录") from None
                    require(asset_id not in active, "该素材已有签名发布版本，请先执行永久撤回，再变更状态或降低展示/导出权限")
            require(item.get("publication_status") != "withdrawn" or item["status"] != "accepted",
                    "此素材已永久撤回，原素材 ID 不得重新收录发布")
            if "reviewed_analysis" in body or "reviewed_taxonomy" in body:
                image_path = stored_image_path(self.images, item["image_file"])
                require(image_path.is_file()
                        and not image_path.is_symlink() and image_path.stat().st_size <= 10 * 1024 * 1024,
                        "审核图片路径或大小无效")
                require(sha256_file(image_path) == item["sha256"], "图片内容已变化，请重新导入并审核")
            if "reviewed_analysis" in body:
                item["reviewed_analysis"] = bind_reviewed_analysis(db, item, body["reviewed_analysis"], actor, item["revision"] + 1)
            if "reviewed_taxonomy" in body:
                item["reviewed_taxonomy"] = bind_reviewed_taxonomy(item, body["reviewed_taxonomy"], actor, item["revision"] + 1)
            item["revision"] += 1
            if item.get("analysis_suggestion_revision") != item["revision"]:
                item["analysis_status"] = "not_analyzed"
            db.execute("UPDATE assets SET document=?,status=?,revision=? WHERE id=?", (encode(item),item["status"],item["revision"],asset_id))
            from .inspiration_methods import index_asset
            index_asset(db, item)
            self.audit(db, asset_id, actor, "review", {"revision":item["revision"], "status":item["status"], "purposes":item["purposes"], "reason":item["reason"], "permissions":item["permissions"], "permission_note":item["permission_note"], "analysis_reviewed": "reviewed_analysis" in body, "source_job_id": item.get("reviewed_analysis", {}).get("source_job_id") if "reviewed_analysis" in body else None})
            if "reviewed_taxonomy" in body:
                self.audit(db, asset_id, actor, "taxonomy_review", {"revision": item["revision"],
                           "taxonomy_version": item["reviewed_taxonomy"]["taxonomy_version"],
                           "tags": item["reviewed_taxonomy"]["tags"]})
            return describe_review(item, db)

    def counts(self):
        with self.db() as db:
            result = {r[0]:r[1] for r in db.execute("SELECT status,count(*) FROM assets GROUP BY status")}
        return {"assets":sum(result.values()), **{k:result.get(k,0) for k in ("pending","accepted","supplemental","excluded")}}

    def known_project_ids(self, source_id):
        with self.db() as db:
            return {r[0] for r in db.execute("SELECT DISTINCT json_extract(document,'$.project_id') FROM assets WHERE json_extract(document,'$.source_id')=?",(source_id,))}

    def create_plan(self, body, actor):
        source = next((s for s in sources() if s["id"] == body.get("source_id")), None)
        require(source is not None and source["verified"] and source["category"] != "manual", "此来源尚未通过自动采集验收，请先手工导入")
        name, hours, limit = body.get("name"), body.get("interval_hours",24), body.get("request_limit",30)
        require(isinstance(name,str) and 1 <= len(name.strip()) <= 100, "请填写计划名称")
        require(type(hours) is int and 1 <= hours <= 168, "检查间隔应为 1–168 小时")
        require(type(limit) is int and 1 <= limit <= 500, "每日请求上限应为 1–500 次")
        plan = {"id":uuid.uuid4().hex, "name":name.strip(), "source_id":source["id"], "interval_hours":hours,
                "request_limit":limit, "created_at":stamp()}
        if source["id"] == "pexels":
            query = body.get("query", "")
            require(isinstance(query, str) and 1 <= len(query.strip()) <= 200, "请填写 Pexels 图片搜索词（不超过 200 字）")
            plan["query"] = query.strip()
        elif source["id"] == "pinterest" and "query" in body:
            query = body["query"]
            require(isinstance(query, str) and 1 <= len(query.strip()) <= 200
                    and not any(unicodedata.category(char) in {"Cc", "Cf", "Cs"} for char in query),
                    "Pinterest 搜索词应为 1–200 字，且不含控制字符；留空时请省略此字段")
            plan["query"] = query.strip()
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            require(db.execute("SELECT count(*) FROM plans").fetchone()[0] < 20, "试点最多创建 20 个计划")
            # Paused by default; creating a plan never starts network work.
            db.execute("INSERT INTO plans VALUES(?,?,0,1,0,NULL)", (plan["id"],encode(plan)))
            self.audit(db,plan["id"],actor,"plan_created",plan)
        return next(x for x in self.list_plans() if x["id"] == plan["id"])

    def day(self):
        return datetime.fromtimestamp(self.clock(), timezone.utc).date().isoformat()

    def list_plans(self, raw=False):
        with self.db() as db:
            result = []
            for row in db.execute("SELECT * FROM plans ORDER BY id"):
                item = {**json.loads(row["document"]), "enabled":bool(row["enabled"]), "revision":row["revision"], "next_run":row["next_run"], "active_run":row["active_run"]}
                if raw:
                    result.append(item); continue
                usage = db.execute("SELECT used FROM usage WHERE plan_id=? AND day=?",(item["id"],self.day())).fetchone()
                last = db.execute("SELECT * FROM runs WHERE plan_id=? ORDER BY started_at DESC,rowid DESC LIMIT 1",(item["id"],)).fetchone()
                used = usage[0] if usage else 0
                item["last_run"] = dict(last) if last else None
                item["budget"] = {"request_limit":item["request_limit"], "used":used, "period":"day", "timezone":"UTC", "actual_cost":None, "cost_basis":"未计入外部 API 或模型费用"}
                paused, exhausted = not item["enabled"], used >= item["request_limit"]
                item["readiness"] = {"state":"budget_exhausted" if exhausted else "ready",
                    "label":"今日请求预算已用完" if exhausted else "配置就绪",
                    "reasons":["次日 UTC 预算重置后可继续"] if exhausted else [],
                    "connection":"not_checked" if not last else "last_run_available"}
                from .source_readiness import source_readiness
                source_state = source_readiness(item["source_id"])
                if source_state["state"] != "ready":
                    item["readiness"] = {**source_state, "label": source_state["reasons"][0], "connection": "not_ready"}
                row_counts = db.execute("SELECT status,count(*) FROM assets WHERE json_extract(document,'$.source_id')=? GROUP BY status",(item["source_id"],)).fetchall()
                counter = dict(row_counts)
                item["counts"] = {"fetched":sum(counter.values()), "accepted":counter.get("accepted",0), "scope":"source"}
                result.append(item)
            return result

    def control_plan(self, plan_id, body, actor):
        action = body.get("action")
        require(action in {"pause", "resume", "run", "check"}, "计划操作无效")
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM plans WHERE id=?",(plan_id,)).fetchone()
            require(row is not None, "计划不存在")
            require(type(body.get("expected_revision")) is int and body["expected_revision"] == row["revision"], "计划已被修改，请刷新后重试")
            if action == "check":
                self.audit(db,plan_id,actor,"configuration_check",{"network_request":False})
            else:
                if action in {"resume", "run"}:
                    from .source_readiness import source_readiness
                    readiness = source_readiness(json.loads(row["document"])["source_id"])
                    require(readiness["state"] == "ready", "；".join(readiness["reasons"]))
                require(action != "run" or row["enabled"], "计划已暂停，请先恢复")
                require(action != "run" or not row["active_run"], "此计划已有运行中的任务")
                enabled = 0 if action == "pause" else 1
                next_run = 0 if action == "run" else row["next_run"]
                db.execute("UPDATE plans SET enabled=?,revision=revision+1,next_run=? WHERE id=?",(enabled,next_run,plan_id))
                self.audit(db,plan_id,actor,action,{"inflight_request":"allowed_to_finish"})
        return next(x for x in self.list_plans() if x["id"] == plan_id)

    def claim_plan(self, plan_id, force=False):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM plans WHERE id=?",(plan_id,)).fetchone()
            if not row or not row["enabled"] or row["active_run"] or (not force and row["next_run"] > self.clock()):
                return None
            plan = json.loads(row["document"])
            from .resource_execution import claim_allowed
            from .collection import cloud_plan_recovery_pending
            active = db.execute("SELECT COUNT(*) FROM runs WHERE status='running'").fetchone()[0]
            if not claim_allowed(self, 'collection', 'cloud', db, active=active,
                                 recovery=cloud_plan_recovery_pending(self, {**plan, 'id': plan_id})):
                return None
            usage = db.execute("SELECT used FROM usage WHERE plan_id=? AND day=?",(plan_id,self.day())).fetchone()
            if usage and usage[0] >= plan["request_limit"]:
                return None
            run_id = uuid.uuid4().hex
            db.execute("INSERT INTO runs(id,plan_id,status,started_at) VALUES(?,?,'running',?)",(run_id,plan_id,stamp()))
            db.execute("UPDATE plans SET active_run=?,next_run=? WHERE id=?",(run_id,self.clock()+plan["interval_hours"]*3600,plan_id))
            self.audit(db,plan_id,"collector","run_started",{"run_id":run_id})
            return run_id

    def reserve_request(self, plan_id, run_id):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM plans WHERE id=?",(plan_id,)).fetchone()
            if not row or not row["enabled"] or row["active_run"] != run_id:
                return False
            limit = json.loads(row["document"])["request_limit"]
            db.execute("INSERT OR IGNORE INTO usage VALUES(?,?,0)",(plan_id,self.day()))
            result = db.execute("UPDATE usage SET used=used+1 WHERE plan_id=? AND day=? AND used<?",(plan_id,self.day(),limit))
            if not result.rowcount:
                return False
            db.execute("UPDATE runs SET requests=requests+1 WHERE id=?",(run_id,))
            return True

    def finish_run(self, plan_id, run_id, status, reason, imported):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row=db.execute("SELECT active_run FROM plans WHERE id=?",(plan_id,)).fetchone()
            if not row or row[0] != run_id:
                return
            db.execute("UPDATE runs SET status=?,finished_at=?,reason=?,imported=? WHERE id=?",(status,stamp(),str(reason)[:1000],imported,run_id))
            db.execute("UPDATE plans SET active_run=NULL WHERE id=?",(plan_id,))
            self.audit(db,plan_id,"collector","run_finished",{"run_id":run_id,"status":status,"imported":imported})

    def recover_runs(self):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE runs SET status='interrupted',finished_at=?,reason='服务重启，未自动重复未完成请求' WHERE status='running'",(stamp(),))
            db.execute("UPDATE plans SET active_run=NULL WHERE active_run IS NOT NULL")

    def heartbeat(self):
        with self.db() as db:
            db.execute("INSERT INTO meta VALUES('heartbeat',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(str(self.clock()),))

    def worker_status(self):
        with self.db() as db:
            row=db.execute("SELECT value FROM meta WHERE key='heartbeat'").fetchone()
        return {"status":"not_started" if not row else "healthy" if self.clock()-float(row[0]) < 180 else "stale", "heartbeat":float(row[0]) if row else None}

    def migrate(self, legacy_root, actor):
        root=Path(legacy_root).resolve()
        require((root / "preparation.sqlite3").is_file(), "未找到旧素材准备区")
        created=skipped=0
        # Read-only access guarantees the old store and human revisions remain unchanged.
        connection=sqlite3.connect((root / "preparation.sqlite3").as_uri()+"?mode=ro",uri=True)
        try:
            rows=connection.execute("SELECT document,status FROM cases ORDER BY case_id").fetchall()
        finally:
            connection.close()
        failures=[]
        for raw,status in rows:
            case=json.loads(raw)
            if status == "withdrawn":
                skipped+=len(case.get("images",[])); continue
            source_map={s["source_id"]:s for s in case.get("sources",[])}
            for image in case.get("images",[]):
                try:
                    source=source_map[image["source_id"]]
                    relative=Path(image["path"])
                    path=(root/"assets"/relative).resolve()
                    require(path.is_relative_to(root/"assets") and path.is_file() and path.stat().st_size<=10*1024*1024,"旧图片路径或大小无效")
                    content=path.read_bytes()
                    require(hashlib.sha256(content).hexdigest()==image["sha256"],"旧图片哈希不一致")
                    result=self.import_asset({"title":case["title"],"brand":case.get("brand_or_team", ""),
                        "description":case.get("summary_zh", ""),"source_url":source["url"],"source_image_url":image.get("original_url", ""),
                        "project_id":case["case_id"],"source_id":case.get("ingestion",{}).get("source", "legacy"),
                        "legacy":{"case_id":case["case_id"],"revision":case["revision"],"image_id":image["image_id"],"status":status}},content,actor)
                    created+=int(result["created"]); skipped+=int(not result["created"])
                except (ValueError,KeyError,OSError):
                    failures.append({"case_id":case.get("case_id"),"image_id":image.get("image_id"),"reason":"图片或来源校验失败，旧数据保持不变"})
        with self.db() as db:
            self.audit(db,"migration",actor,"legacy_import",{"created":created,"skipped":skipped,"failed":len(failures)})
        return {"created":created,"skipped":skipped,"failures":failures,"old_store_modified":False}

    def record_release(self, result, actor):
        with self.db() as db:
            db.execute("INSERT OR IGNORE INTO releases VALUES(?,?,?)",(result["version"],encode(result),stamp()))
            self.audit(db,result["version"],actor,"publish",{"receipt_status":"unconfirmed"})

    def releases(self):
        with self.db() as db:
            return [json.loads(r[0]) for r in db.execute("SELECT document FROM releases ORDER BY created_at DESC LIMIT 100")]
