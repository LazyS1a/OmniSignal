"""Adaptive scheduling uses confirmed imports and survives process replacement."""
import json

import pytest

from omnisignal.workbench import local_agent as agent
from omnisignal.workbench.store import Store, Conflict
from test_workbench_local_agent_leases import image, payload, token


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("OMNISIGNAL_WORKBENCH_COLLECTION_DAILY_IMAGES", "500")
    monkeypatch.delenv("OMNISIGNAL_WORKBENCH_COLLECTION_RESERVATIONS", raising=False)
    monkeypatch.delenv("OMNISIGNAL_WORKBENCH_COLLECTION_SOURCE_QUOTAS", raising=False)
    clock = [1794276000.0]
    store = Store(tmp_path / "store", clock=lambda: clock[0])
    agent.control(store, "behance", {"enabled": True, "expected_revision": 1}, "operator")
    return store, clock


def finish(store, claim, backlog=False, idle=False, **extra):
    return agent.report(store, "behance", {**token(claim), "status": "ok",
        "cursor": {"cadence_v1": {"backlog": backlog, "discovery_exhausted": idle}}, **extra}, "operator")


def imported(store):
    claim = agent.claim(store, "behance", {}, "operator")
    result = agent.import_asset(store, "behance", payload(claim, "behance"), image(1), "operator")
    assert result["collection_metrics"]["server_ingest_ms"] >= 0
    with store.db() as db:
        assert "collection_metrics" not in db.execute("SELECT document FROM assets WHERE id=?", (result["id"],)).fetchone()[0]
    return claim


def test_backlog_uses_receipts_survives_restart_and_keeps_single_owner(env):
    store, clock = env
    claim = imported(store)
    result = finish(store, claim, backlog=True)
    assert result["retry_after_seconds"] == 60
    assert "cursor" not in result
    resumed = Store(store.root, clock=lambda: clock[0])
    assert not agent.claim(resumed, "behance", {}, "operator")["should_run"]
    clock[0] += 60
    assert agent.claim(resumed, "behance", {}, "operator")["should_run"]
    assert agent.claim(store, "behance", {}, "operator")["reason"] == "run_in_flight"


def test_backlog_without_confirmed_work_does_not_accelerate(env):
    store, _ = env
    claim = agent.claim(store, "behance", {}, "operator")
    assert finish(store, claim, backlog=True)["retry_after_seconds"] == 600


@pytest.mark.parametrize("extra", [{"status": "blocked"}, {"status": "failed"},
    {"status": "partial", "failed": 1}, {"ingest_failed": 1}, {"error": "network_error"}])
def test_failures_never_fast_retry_even_with_backlog(env, extra):
    store, _ = env
    assert finish(store, imported(store), backlog=True, **extra)["retry_after_seconds"] == 600


def test_idle_backoff_and_legacy_report_reset(env):
    store, clock = env
    for seconds in (600, 1200, 2400, 3600, 3600):
        claim = agent.claim(store, "behance", {}, "operator")
        assert finish(store, claim, idle=True)["retry_after_seconds"] == seconds
        clock[0] += seconds
    claim = agent.claim(store, "behance", {}, "operator")
    result = agent.report(store, "behance", {**token(claim), "status": "ok"}, "operator")
    assert result["cadence"] is None and result["retry_after_seconds"] == 600


def test_pause_and_quota_override_backlog(env, monkeypatch):
    store, clock = env
    finish(store, imported(store), backlog=True)
    clock[0] += 60
    monkeypatch.setenv("OMNISIGNAL_WORKBENCH_COLLECTION_DAILY_IMAGES", "1")
    assert agent.claim(store, "behance", {}, "operator")["reason"] == "quota_exhausted"
    state = agent.read(store, "behance")
    agent.control(store, "behance", {"enabled": False, "expected_revision": state["revision"]}, "operator")
    assert agent.claim(store, "behance", {}, "operator")["reason"] == "disabled"


def test_operator_schedule_change_clears_adaptation(env):
    store, _ = env
    state = finish(store, imported(store), backlog=True)
    changed = agent.control(store, "behance", {"interval_minutes": 90,
        "expected_revision": state["revision"]}, "operator")
    assert changed["cadence"] is None and changed["retry_after_seconds"] == 5400


def test_invalid_signal_does_not_finish_or_replace_cursor(env):
    store, _ = env
    claim = agent.claim(store, "behance", {}, "operator")
    with pytest.raises(Conflict, match="invalid_collection_cadence"):
        finish(store, claim, backlog=True, idle=True)
    assert agent.read(store, "behance")["active_run"]["run_id"] == claim["run_id"]


def test_expired_owner_cannot_overwrite_new_schedule(env):
    store, clock = env
    claim = imported(store)
    clock[0] += agent.LEASE_SECONDS + 1
    fresh = agent.claim(store, "behance", {}, "operator")
    with pytest.raises(Conflict, match="stale_collection_lease"):
        finish(store, claim, backlog=True)
    assert finish(store, fresh, idle=True)["retry_after_seconds"] == 600


def test_other_source_ignores_adaptive_signal(env):
    store, _ = env
    agent.control(store, "huaban", {"enabled": True, "interval_minutes": 60, "expected_revision": 1}, "operator")
    claim = agent.claim(store, "huaban", {}, "operator")
    agent.import_asset(store, "huaban", payload(claim), image(1), "operator")
    result = agent.report(store, "huaban", {**token(claim), "status": "ok",
        "cursor": {"cadence_v1": {"backlog": True, "discovery_exhausted": False}}}, "operator")
    assert result["cadence"] is None and result["retry_after_seconds"] == 3600


@pytest.mark.parametrize("metrics", [{"upload_seconds": float("nan")}, {"upload_seconds": float("inf")},
    {"upload_seconds": -1}, {"request_count": 1.2}, {"request_count": True}, {"secret_url": "x"}])
def test_invalid_metrics_rejected_without_finishing_lease(env, metrics):
    store, _ = env
    claim = agent.claim(store, "behance", {}, "operator")
    with pytest.raises(Conflict, match="invalid_collection_metrics"):
        finish(store, claim, metrics=metrics)
    assert agent.read(store, "behance")["active_run"]["run_id"] == claim["run_id"]


def test_metrics_persist_in_report_and_audit_without_cursor(env):
    store, _ = env
    claim = agent.claim(store, "behance", {}, "operator")
    metrics = {"upload_seconds": 0.5, "server_ingest_seconds": 0.1, "request_count": 2}
    result = finish(store, claim, idle=True, metrics=metrics)
    assert result["last_run"]["metrics"] == metrics
    with store.db() as db:
        row = db.execute("SELECT details FROM audit WHERE action='local_agent_report' ORDER BY rowid DESC LIMIT 1").fetchone()
    assert json.loads(row[0])["metrics"] == metrics
