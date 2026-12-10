import json

from omnisignal.workbench import local_agent
from omnisignal.workbench.source_operations import operational_sources
from omnisignal.workbench.store import Store


def state(tmp_path, monkeypatch, value):
    store = Store(tmp_path, recover_publications=False)
    with store.db() as db:
        db.execute("INSERT INTO meta VALUES(?,?)", ("local-agent.v1:zcool", "{}"))
    monkeypatch.setattr(local_agent, "read", lambda *_: value)
    before = store.counts()
    result = operational_sources(store, catalog=[{"id": "zcool", "verified": False}], worker_enabled=False)[0]
    assert store.counts() == before
    assert result["verified"] is False
    return result["operations"]


def test_local_success_is_visible_without_fake_server_plan_or_site_login(tmp_path, monkeypatch):
    result = state(tmp_path, monkeypatch, {"enabled": True, "executor_connected": True,
        "waiting_reason": "not_due", "last_seen_at": "2026-11-09T01:00:00Z",
        "last_run": {"status": "ok", "ingested": 3, "finished_at": "2026-11-09T00:59:00Z"},
        "lease_token": "secret-not-for-projection"})
    assert result["state"] == "has_collection_history"
    assert result["execution_kind"] == "local_agent"
    assert result["plan_count"] == 0
    assert result["session"]["state"] == "connected"
    assert result["continuous_collection_verified"] is None
    assert result["collection_evidence"]["successful_runs"] is None
    assert "secret-not-for-projection" not in json.dumps(result)


def test_reported_ok_cannot_hide_failures(tmp_path, monkeypatch):
    result = state(tmp_path, monkeypatch, {"enabled": True, "executor_connected": True,
        "last_run": {"status": "ok", "ingested": 0, "ingest_failed": 2}})
    assert result["state"] == "last_run_issue"
    assert result["last_failure"]["code"] == "local_collection_incomplete"


def test_configured_but_disconnected_executor_not_ready(tmp_path, monkeypatch):
    result = state(tmp_path, monkeypatch, {"enabled": True, "executor_connected": False,
        "last_run": {"status": "ok", "ingested": 9}})
    assert result["state"] == "worker_unavailable"
    assert result["label"] == "来源执行器未连接，请检查执行器服务"
    assert result["session"]["state"] == "unknown"


def test_paused_source_is_not_running_even_if_lease_still_finishing(tmp_path, monkeypatch):
    result = state(tmp_path, monkeypatch, {"enabled": False, "executor_connected": True,
        "active_run": {"run_id": "pending-finish"}})
    assert result["state"] == "paused"
    assert result["label"] == "自动采集已暂停"
