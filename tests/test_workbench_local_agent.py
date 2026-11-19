"""Local-agent control plane: switches/cadence/state live on the server."""
import pytest

from omnisignal.workbench import local_agent
from omnisignal.workbench.store import Conflict, Store


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "store")


def test_default_is_disabled_and_never_implicitly_runs(store):
    state = local_agent.read(store, "huaban")
    assert state["enabled"] is False
    assert state["interval_minutes"] == 10
    assert local_agent.poll(store, "huaban")["should_run"] is False


def test_operator_enables_and_sets_cadence(store):
    state = local_agent.read(store, "huaban")
    result = local_agent.control(store, "huaban",
                                 {"enabled": True, "interval_minutes": 10,
                                  "expected_revision": state["revision"]}, "operator")
    assert result["enabled"] is True and result["interval_minutes"] == 10
    assert local_agent.read(store, "huaban")["enabled"] is True


def test_disabled_never_polls_true_even_with_run_now(store):
    state = local_agent.read(store, "huaban")
    local_agent.control(store, "huaban", {"enabled": False, "run_now_consumed": True,
                                         "expected_revision": state["revision"]}, "operator") if False else None
    # run_now while disabled must be rejected
    with pytest.raises(Conflict):
        local_agent.control(store, "huaban",
                            {"enabled": False, "action": "run_now",
                             "expected_revision": state["revision"]}, "operator")


def test_run_now_is_consumed_exactly_once(store):
    state = local_agent.read(store, "huaban")
    local_agent.control(store, "huaban", {"enabled": True, "action": "run_now",
                                         "expected_revision": state["revision"]}, "operator")
    first = local_agent.claim(store, "huaban", {}, "executor")
    second = local_agent.claim(store, "huaban", {}, "executor")
    assert first["should_run"] is True and first["reason"] == "claimed"
    assert second["run_now"] is False
    # The claimed run has not reported yet, so no second run may start.
    assert second["should_run"] is False and second["reason"] == "run_in_flight"
    from datetime import datetime, timezone
    local_agent.report(store, "huaban", {"run_id": first["run_id"], "lease_token": first["lease_token"],
                                          "status": "ok", "collected": 1, "ingested": 1,
                                          "finished_at": datetime.now(timezone.utc).isoformat()}, "executor")
    # After the report, cadence governs the next run.
    assert local_agent.poll(store, "huaban")["should_run"] is False


def test_report_sets_last_run_and_blocks_until_due(store):
    state = local_agent.read(store, "huaban")
    local_agent.control(store, "huaban", {"enabled": True, "interval_minutes": 60,
                                         "expected_revision": state["revision"]}, "operator")
    from datetime import datetime, timezone
    claim = local_agent.claim(store, "huaban", {}, "executor")
    local_agent.report(store, "huaban", {"run_id": claim["run_id"], "lease_token": claim["lease_token"],
                                          "status": "ok", "collected": 3, "ingested": 2,
                                          "finished_at": datetime.now(timezone.utc).isoformat()}, "executor")
    poll = local_agent.claim(store, "huaban", {}, "executor")
    assert poll["should_run"] is False and poll["reason"] == "not_due"
    assert poll["retry_after_seconds"] > 0
    read = local_agent.read(store, "huaban")
    assert read["last_run"]["collected"] == 3


def test_report_cannot_smuggle_enabled_or_unknown_fields(store):
    with pytest.raises(Conflict):
        local_agent.report(store, "huaban", {"status": "ok", "enabled": True}, "executor")
    with pytest.raises(Conflict):
        local_agent.report(store, "huaban", {"status": "ok", "injected": "x"}, "executor")


def test_control_requires_matching_revision(store):
    state = local_agent.read(store, "huaban")
    local_agent.control(store, "huaban", {"enabled": True,
                                         "expected_revision": state["revision"]}, "operator")
    with pytest.raises(Conflict):
        local_agent.control(store, "huaban", {"enabled": False,
                                             "expected_revision": state["revision"]}, "operator")


def test_invalid_interval_and_unknown_action_rejected(store):
    state = local_agent.read(store, "huaban")
    with pytest.raises(Conflict):
        local_agent.control(store, "huaban", {"enabled": True, "interval_minutes": 0,
                                             "expected_revision": state["revision"]}, "operator")
    with pytest.raises(Conflict):
        local_agent.control(store, "huaban", {"enabled": True, "action": "delete_everything",
                                             "expected_revision": state["revision"]}, "operator")


def test_first_enable_without_run_now_still_runs_once(store):
    state = local_agent.read(store, "huaban")
    local_agent.control(store, "huaban", {"enabled": True,
                                         "expected_revision": state["revision"]}, "operator")
    poll = local_agent.claim(store, "huaban", {}, "executor")
    assert poll["should_run"] is True and poll["reason"] == "claimed"


def test_disabling_after_run_stops_executor(store):
    state = local_agent.read(store, "huaban")
    local_agent.control(store, "huaban", {"enabled": True,
                                         "expected_revision": state["revision"]}, "operator")
    current = local_agent.read(store, "huaban")
    local_agent.control(store, "huaban", {"enabled": False,
                                         "expected_revision": current["revision"]}, "operator")
    assert local_agent.poll(store, "huaban")["should_run"] is False
