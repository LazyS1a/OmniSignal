"""Persistent server leases and measured imports for external collection executors."""
from __future__ import annotations
from datetime import datetime, timezone
import hashlib
import hmac
import json
import math
import re
import secrets
import time
import uuid
from .acquisition import LOCAL_COLLECTION_SOURCES, progress_in_transaction, source_budget
from .store import Conflict, encode, require

SOURCES = LOCAL_COLLECTION_SOURCES
DEFAULT_INTERVAL_MINUTES = 10
MIN_INTERVAL_MINUTES, MAX_INTERVAL_MINUTES = 1, 1440
LEASE_SECONDS, MAX_RUN_IMAGES = 300, 20
STATUSES = {"ok", "partial", "failed", "skipped", "blocked", "quota_exhausted"}
COUNTERS = {"feed_pins", "fresh_pins", "collected", "ingested", "ingest_failed", "duplicates", "failed", "skipped"}
VALID_REPORT_KEYS = COUNTERS | {"run_id", "lease_token", "status", "duration_seconds", "finished_at", "error", "cursor", "metrics"}
METRIC_SECONDS = {"discovery_seconds", "detail_seconds", "render_seconds", "download_seconds", "validation_seconds", "download_validation_seconds", "encode_seconds", "upload_seconds", "server_ingest_seconds", "total_seconds"}
METRIC_COUNTS = {"request_count", "render_count", "download_count", "preupload_holds"}


def _key(source):
    require(source in SOURCES, "unsupported_collection_source")
    return "local-agent.v1:" + source


def _iso(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat()


def _timestamp(value):
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.timestamp() if parsed.tzinfo else 0
    except (ValueError, TypeError):
        return 0


def default_state(source):
    _key(source)
    return {"source": source, "protocol_version": 2, "enabled": False,
            "interval_minutes": DEFAULT_INTERVAL_MINUTES, "run_now": False,
            "claimed_at": None, "last_run": None, "revision": 1,
            "updated_at": None, "updated_by": "system", "last_seen_at": None,
            "lease": None, "cursor": None, "cadence": None}


def _read(db, source):
    state = default_state(source)
    row = db.execute("SELECT value FROM meta WHERE key=?", (_key(source),)).fetchone()
    if row:
        try:
            value = json.loads(row[0])
            require(isinstance(value, dict), "invalid_collection_state")
            state.update({k: v for k, v in value.items() if k in state})
        except (ValueError, TypeError):
            raise Conflict("invalid_collection_state") from None
    require(type(state["enabled"]) is bool and type(state["revision"]) is int
            and type(state["interval_minutes"]) is int
            and MIN_INTERVAL_MINUTES <= state["interval_minutes"] <= MAX_INTERVAL_MINUTES,
            "invalid_collection_state")
    state["protocol_version"] = 2
    return state


def _write(store, db, source, state, actor=None, action=None, detail=None):
    state["updated_at"] = _iso(store.clock())
    if actor is not None:
        state["updated_by"] = actor
    db.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (_key(source), encode(state)))
    if action:
        store.audit(db, "local-agent:" + source, actor, action, detail or {})


def _counts(db, source, run_id):
    r = db.execute("SELECT count(*) n,coalesce(sum(created),0) created FROM local_collection_imports WHERE source_id=? AND run_id=?",
                   (source, run_id)).fetchone()
    return {"import_requests": r["n"], "ingested": r["created"], "duplicates": r["n"] - r["created"]}


def _budget(store, db, source):
    totals = progress_in_transaction(store, db)
    b = source_budget(store, source, totals=totals)
    return {"target": totals["target"], "used": totals["new_unique_images"],
            "remaining": b["allowed_remaining"], "global_remaining": totals["remaining"],
            "source_target": b["source_target"], "source_remaining": b["source_remaining"],
            "reservation_waiting": b.get("reservation_waiting", False),
            "reservation_release_at": b.get("reservation_release_at"),
            "reserved_for_other_sources": b.get("reserved_for_other_sources", 0),
            "date": totals["date"], "timezone": totals["timezone"]}


def _reason(store, state, quota):
    if not state["enabled"]:
        return "disabled", 60
    lease = state.get("lease")
    if lease:
        return ("run_in_flight", 30) if lease["expires"] > store.clock() else ("lease_expired", 0)
    if quota["remaining"] == 0:
        if quota.get("reservation_waiting"):
            return "source_share_reserved", 60
        return "quota_exhausted", 60
    if state["run_now"]:
        return "ready", 0
    finished = _timestamp((state.get("last_run") or {}).get("finished_at"))
    cadence = state.get("cadence") or {}
    delay = cadence.get("delay_seconds", state["interval_minutes"] * 60)
    wait = finished + delay - store.clock()
    return ("not_due", max(1, int(wait))) if wait > 0 else ("ready", 0)


def _public(store, db, source, state):
    result = {k: v for k, v in state.items() if k not in {"lease", "cursor", "updated_by"}}
    quota = _budget(store, db, source)
    from .pipeline_control import read_config, admission_allowed
    result['control_revision'] = _control_revision(db)
    result['allow_new_work'] = admission_allowed(store, 'collection', db=db)
    result["quota"] = quota
    newest = db.execute("SELECT max(at) FROM collection_task_receipts WHERE source_id=? AND created=1", (source,)).fetchone()[0]
    result["last_new_receipt_at"] = _iso(newest) if newest is not None else None
    result["waiting_reason"], result["retry_after_seconds"] = _reason(store, state, quota)
    result["executor_connected"] = bool(state["last_seen_at"] and store.clock() - _timestamp(state["last_seen_at"]) < 180)
    lease = state.get("lease")
    result["active_run"] = ({"run_id": lease["run_id"], "started_at": lease["started_at"],
                              "lease_expires_at": _iso(lease["expires"]), **_counts(db, source, lease["run_id"])} if lease else None)
    return result


def read(store, source):
    with store.db() as db:
        return _public(store, db, source, _read(db, source))


def control(store, source, body, actor):
    require(isinstance(body, dict) and not set(body) - {"enabled", "interval_minutes", "action", "expected_revision"}, "控制参数无效")
    with store.db() as db:
        db.execute("BEGIN IMMEDIATE")
        current = _read(db, source)
        require(type(body.get("expected_revision")) is int and body["expected_revision"] == current["revision"], "状态已被修改，请刷新后重试")
        enabled = body.get("enabled", current["enabled"])
        interval = body.get("interval_minutes", current["interval_minutes"])
        action = body.get("action")
        require(type(enabled) is bool, "开关值无效")
        require(type(interval) is int and MIN_INTERVAL_MINUTES <= interval <= MAX_INTERVAL_MINUTES, "检查间隔应为 1–1440 分钟")
        require(action in (None, "run_now"), "操作无效")
        require(action != "run_now" or enabled, "请先启用采集")
        current.update(enabled=enabled, interval_minutes=interval, run_now=action == "run_now", revision=current["revision"] + 1)
        # An explicit operator schedule change supersedes adaptive scheduling.
        if "interval_minutes" in body:
            current["cadence"] = None
        if not enabled and current.get("lease"):
            current["lease"]["cancelled"] = True
        _write(store, db, source, current, actor, "local_agent_control", {"enabled": enabled, "interval_minutes": interval, "action": action})
        return _public(store, db, source, current)


def poll(store, source):
    return {**read(store, source), "should_run": False, "reason": "upgrade_required"}


def _claim(store, source, body, actor):
    require(isinstance(body, dict) and not set(body) - {"executor_id", "control_revision", "control_protocol"}, "invalid_claim")
    executor = body.get("executor_id", "local")
    require(isinstance(executor, str) and bool(re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", executor)), "invalid_executor_id")
    with store.db() as db:
        db.execute("BEGIN IMMEDIATE")
        state = _read(db, source)
        state["last_seen_at"] = _iso(store.clock())
        old = state.get("lease")
        if old and old["expires"] <= store.clock():
            state["last_run"] = {"run_id": old["run_id"], "status": "interrupted", "error": "lease_expired",
                                 "finished_at": _iso(old["expires"]), **_counts(db, source, old["run_id"])}
            state.update(lease=None, claimed_at=None, run_now=True)
            state["cadence"] = None
            store.audit(db, "local-agent:" + source, actor, "local_agent_expired", {"run_id": old["run_id"]})
        from .pipeline_control import admission_allowed
        allowed = admission_allowed(store, 'collection', db=db)
        recovery_only = not allowed and body.get('control_protocol') == 1 and executor == 'collector-v22'
        quota = _budget(store, db, source)
        if not allowed and not recovery_only:
            _write(store, db, source, state)
            return {**_public(store, db, source, state), 'should_run': False, 'reason': 'pipeline_paused'}
        reason, retry = _reason(store, state, quota)
        if recovery_only and reason in ('quota_exhausted', 'source_share_reserved'):
            # Recovery leases cannot claim new images; committed receipts remain
            # readable even when the normal acquisition budget is exhausted.
            reason, retry = 'ready', 0
        if reason != "ready":
            _write(store, db, source, state)
            return {**_public(store, db, source, state), "should_run": False, "reason": reason, "retry_after_seconds": retry}
        token = secrets.token_urlsafe(32)
        lease = {"run_id": uuid.uuid4().hex, "token_hash": hashlib.sha256(token.encode()).hexdigest(),
                 "actor": actor, "executor_id": executor, "started_at": _iso(store.clock()),
                 "expires": store.clock() + LEASE_SECONDS, "cancelled": False, "max_images": MAX_RUN_IMAGES}
        state.update(lease=lease, run_now=False, claimed_at=lease["started_at"])
        _write(store, db, source, state, actor, "local_agent_run_claimed", {"run_id": lease["run_id"], "executor_id": executor})
        return {**_public(store, db, source, state), "should_run": True, "reason": "claimed", "run_id": lease["run_id"], "supports_preupload_holds": True,
                "supports_project_snapshot": source == 'behance',
                "lease_token": token, "lease_expires_at": _iso(lease["expires"]), "max_images": MAX_RUN_IMAGES,
                "remaining": quota["remaining"], "cursor": state["cursor"], "recovery_only": recovery_only}


def validate_lease(store, db, source, body, actor, *, finishing=False):
    require(isinstance(body, dict) and isinstance(body.get("run_id"), str) and isinstance(body.get("lease_token"), str)
            and len(body["lease_token"]) <= 128, "invalid_collection_lease")
    state = _read(db, source)
    lease = state.get("lease")
    require(lease is not None and lease["run_id"] == body["run_id"] and lease["actor"] == actor
            and hmac.compare_digest(lease["token_hash"], hashlib.sha256(body["lease_token"].encode()).hexdigest()), "stale_collection_lease")
    require(lease["expires"] > store.clock(), "collection_lease_expired")
    if not finishing:
        require(state["enabled"] and not lease.get("cancelled"), "collection_paused")
    return state


def _heartbeat(store, source, body, actor):
    require(isinstance(body, dict) and not set(body) - {"run_id", "lease_token", "control_revision"}, "invalid_heartbeat")
    with store.db() as db:
        db.execute("BEGIN IMMEDIATE")
        state = validate_lease(store, db, source, body, actor)
        state["lease"]["expires"] = store.clock() + LEASE_SECONDS
        state["last_seen_at"] = _iso(store.clock())
        _write(store, db, source, state)
        quota = _budget(store, db, source)
        counts = _counts(db, source, body["run_id"])
        from .pipeline_control import admission_allowed, read_config
        allowed = admission_allowed(store, 'collection', db=db)
        return {'control_revision': _control_revision(db), 'allow_new_work': allowed,
                "enabled": True, "should_continue": allowed and quota["remaining"] != 0 and counts["import_requests"] < state["lease"]["max_images"],
                "remaining": quota["remaining"], "max_images": state["lease"]["max_images"],
                "lease_expires_at": _iso(state["lease"]["expires"]), **counts}


def check_import_limit(db, source, state, lease, sha):
    prior = db.execute("SELECT 1 FROM local_collection_imports WHERE run_id=? AND image_sha=?", (lease["run_id"], sha)).fetchone()
    if prior:
        return False
    require(_counts(db, source, lease["run_id"])["import_requests"] < state["lease"]["max_images"], "collection_run_limit")
    return True


def record_import(store, db, source, lease, sha, asset_id, created):
    if not check_import_limit(db, source, _read(db, source), lease, sha):
        return
    db.execute("INSERT INTO local_collection_imports VALUES(?,?,?,?,?,?)",
               (lease["run_id"], sha, source, asset_id, int(created), _iso(store.clock())))


def import_asset(store, source, body, content, actor):
    from .source_adapters import project_identity, _https, SOURCE_CONFIGS, SourceAdapterError
    require(isinstance(body, dict), "invalid_collection_asset")
    meta = dict(body)
    lease = {key: meta.pop(key, None) for key in ("run_id", "lease_token")}
    task_context = meta.pop("task_context", None)
    require(not set(meta) - {"title", "brand", "source_url", "description", "purposes", "filename",
                            "source_id", "project_id", "source_image_url", "collection_evidence", "project_manifest"}, "invalid_collection_asset_fields")
    require(meta.get("source_id") == source, "collection_source_mismatch")
    try:
        identity = project_identity(source, meta.get("source_url"))
        _https(meta.get("source_image_url"), SOURCE_CONFIGS[source]["image_hosts"], keep_query=True)
    except SourceAdapterError:
        raise Conflict("invalid_collection_provenance") from None
    evidence = meta.get("collection_evidence")
    require(meta.get("project_id") == identity["project_id"] and isinstance(evidence, dict)
            and evidence.get("native_id") == identity["native_id"]
            and evidence.get("basis") in {"project-detail", "listing-preview", "project-cover"}, "invalid_collection_provenance")
    for field, expected in {"source_id": source, "project_id": identity["project_id"], "page_url": identity["source_url"],
                            "image_sha256": hashlib.sha256(content).hexdigest(),
                            "image_url_sha256": hashlib.sha256(meta["source_image_url"].encode()).hexdigest()}.items():
        require(evidence.get(field) == expected, "invalid_collection_provenance")
    started = time.perf_counter()
    kwargs = {"collection_task": task_context} if task_context is not None else {}
    result = store.import_asset(meta, content, actor, deduplicate_images=True, collection_lease=lease, **kwargs)
    return {**result, "collection_metrics": {"server_ingest_ms": round((time.perf_counter() - started) * 1000, 3)}}


def _update_cadence(state, source, entry, cursor, counts):
    """Only a new executor's explicit, successful evidence enables fast draining."""
    signal = cursor.get("cadence_v1") if isinstance(cursor, dict) else None
    old = state.get("cadence") or {}
    state["cadence"] = None
    if source != "behance" or not isinstance(signal, dict):
        return
    require(set(signal) == {"backlog", "discovery_exhausted"}
            and all(type(v) is bool for v in signal.values())
            and not all(signal.values()), "invalid_collection_cadence")
    if (entry["status"] not in {"ok", "partial"} or entry.get("error")
            or entry.get("failed", 0) or entry.get("ingest_failed", 0)):
        return
    if signal["backlog"] and counts["import_requests"] > 0:
        state["cadence"] = {"mode": "backlog", "delay_seconds": 60, "idle_runs": 0}
    elif signal["discovery_exhausted"] and counts["import_requests"] == 0:
        idle = min(4, old.get("idle_runs", 0) + 1)
        # Keep an operator's longer interval; default schedule grows 10/20/40/60.
        delay = max(state["interval_minutes"] * 60, (600, 1200, 2400, 3600)[idle - 1])
        state["cadence"] = {"mode": "idle", "delay_seconds": delay, "idle_runs": idle}


def _report(store, source, body, actor):
    require(isinstance(body, dict) and not set(body) - VALID_REPORT_KEYS - {"control_revision"}, "上报字段无效")
    require(body.get("status") in STATUSES, "运行状态无效")
    for key in COUNTERS:
        require(type(body.get(key, 0)) is int and 0 <= body.get(key, 0) <= 100000, "统计值无效")
    if "error" in body:
        require(isinstance(body["error"], str) and bool(re.fullmatch(r"[a-zA-Z0-9_.:-]{1,120}", body["error"])), "invalid_error_code")
    if "duration_seconds" in body:
        require(type(body["duration_seconds"]) in (int, float) and 0 <= body["duration_seconds"] <= 86400, "invalid_duration")
    if "cursor" in body:
        require(isinstance(body["cursor"], (dict, type(None))) and len(encode(body["cursor"])) <= 16000, "invalid_collection_cursor")
    if "metrics" in body:
        metrics = body["metrics"]
        require(isinstance(metrics, dict) and not set(metrics) - METRIC_SECONDS - METRIC_COUNTS, "invalid_collection_metrics")
        for key, value in metrics.items():
            require(type(value) in ((int, float) if key in METRIC_SECONDS else (int,))
                    and math.isfinite(value) and 0 <= value <= (86400 if key in METRIC_SECONDS else 100000),
                    "invalid_collection_metrics")
    with store.db() as db:
        db.execute("BEGIN IMMEDIATE")
        state = validate_lease(store, db, source, body, actor, finishing=True)
        counts = _counts(db, source, body["run_id"])
        entry = {key: value for key, value in body.items() if key not in {"lease_token", "cursor", "finished_at", "ingested", "duplicates"}}
        entry.update(counts)
        if entry["status"] == "ok" and (entry.get("ingest_failed", 0) or entry.get("failed", 0)):
            entry["status"] = "partial" if counts["ingested"] else "failed"
        entry["finished_at"] = _iso(store.clock())
        entry["reported_at"] = entry["finished_at"]
        _update_cadence(state, source, entry, body.get("cursor"), counts)
        state.update(last_run=entry, lease=None, claimed_at=None, last_seen_at=entry["finished_at"])
        if "cursor" in body:
            state["cursor"] = body["cursor"]
        _write(store, db, source, state, actor, "local_agent_report", {"run_id": body["run_id"], "status": entry["status"], **counts,
                **({"metrics": entry["metrics"]} if "metrics" in entry else {})})
        return _public(store, db, source, state)


def _ack(store, source, body, result):
    from .pipeline_control import PipelineControl
    revision = body.get('control_revision')
    if type(revision) is int and type(result.get('control_revision')) is int:
        active = 1 if result.get('active_run') or 'lease_expires_at' in result else 0
        PipelineControl(store).observe('collection', source, active,
            observed_revision=revision, reason='external_executor_ack')
    return result


def claim(store, source, body, actor):
    return _ack(store, source, body, _claim(store, source, body, actor))


def heartbeat(store, source, body, actor):
    return _ack(store, source, body, _heartbeat(store, source, body, actor))


def report(store, source, body, actor):
    return _ack(store, source, body, _report(store, source, body, actor))


def _control_revision(db):
    from .pipeline_control import read_config
    from .store import Conflict
    try:
        return read_config(db)['revision']
    except (Conflict, ValueError, TypeError, KeyError):
        # Invalid admission configuration blocks new work but must not roll
        # back lease renewal or a completed run's final receipt/report.
        return None
