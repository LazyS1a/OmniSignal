"""Synthetic HTTP executor -> API -> SQLite -> report/cadence integration."""
import importlib.util
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from omnisignal.workbench import auth
from omnisignal.workbench.app import create_app
from omnisignal.workbench.source_adapters import project_identity
from test_workbench_local_agent_leases import image

spec = importlib.util.spec_from_file_location("integrated_source_agent", Path(__file__).parents[1] / "scripts/workbench_source_agent.py")
agent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent)


@pytest.fixture
def integration(tmp_path, monkeypatch):
    users = tmp_path / "users.json"
    users.write_text(json.dumps([{"username": "fixture", "role": "operator", "password_hash": auth.password_hash("fixture-pw")}]))
    monkeypatch.setenv("OMNISIGNAL_WORKBENCH_USERS_FILE", str(users))
    monkeypatch.setenv("OMNISIGNAL_WORKBENCH_WORKER", "false")
    monkeypatch.setenv("OMNISIGNAL_WORKBENCH_SECURE_COOKIE", "false")
    monkeypatch.setenv("OMNISIGNAL_KNOWLEDGE_SIGNING_KEY_FILE", "")
    monkeypatch.setenv("OMNISIGNAL_PREPARATION_DIR", "")
    monkeypatch.setenv("OMNISIGNAL_WORKBENCH_COLLECTION_DAILY_IMAGES", "500")
    monkeypatch.delenv("OMNISIGNAL_WORKBENCH_COLLECTION_RESERVATIONS", raising=False)
    monkeypatch.delenv("OMNISIGNAL_WORKBENCH_COLLECTION_SOURCE_QUOTAS", raising=False)
    app = create_app(tmp_path / "data")
    clock = [1794276000.0]
    app.state.store.clock = lambda: clock[0]
    credential = tmp_path / "fixture.env"
    credential.write_text("OMNI_USER=fixture\nOMNI_PASSWORD=fixture-pw\n")
    client = agent.WorkbenchClient("http://localhost", credential)
    client.client.close()
    client.client = TestClient(app, base_url="http://localhost", headers={"Origin": "http://localhost"})
    client.login()
    yield client, app.state.store, clock
    client.close()


class Images:
    def __init__(self, source, *, before_request, numbers=None, fail=None):
        self.source = source
        self.before_request = before_request
        self.numbers = list(range(25)) if numbers is None else numbers
        self.fail = fail
        self.downloaded = []
        self.timings = {"render_seconds": 0.01, "download_seconds": 0.02, "validation_seconds": 0.003}
        self.timing_counts = {"render_count": 1, "download_count": 0, "request_count": 1}
        self.url = "https://www.behance.net/gallery/12345/Fixture" if source == "behance" else "https://www.zcool.com.cn/work/ABC=.html"

    def projects(self, cursor):
        self.before_request()
        return [{"source_url": self.url}]

    def project(self, entry):
        self.before_request()
        host = "mir-s3-cdn-cf.behance.net" if self.source == "behance" else "img.zcool.cn"
        return {**project_identity(self.source, self.url), "source_id": self.source, "title": "Synthetic", "description": "",
                "images": [{"url": f"https://{host}/fixture/{n}.png", "basis": "project-detail"} for n in self.numbers]}

    def image(self, candidate):
        self.before_request()
        n = int(candidate["url"].rsplit("/", 1)[1].split(".")[0])
        if n == self.fail:
            raise agent.SourceFailure("request_failed")
        self.downloaded.append(n)
        self.timing_counts["download_count"] += 1
        return image(n)

    def close(self):
        pass


def enable(client, source):
    route = "/workbench/api/local-agent/" + source
    state = client.client.get(route).json()
    response = client.client.post(route + "/control", json={"enabled": True, "expected_revision": state["revision"]})
    assert response.status_code == 200


def run(client, source, **kwargs):
    readers = []
    def factory(*args, **parameters):
        reader = Images(*args, **parameters, **kwargs)
        readers.append(reader)
        return reader
    return agent.run_source(client, source, reader_factory=factory), readers[0]


def test_http_receipts_metrics_and_backlog_continue_without_duplicate_assets(integration):
    client, store, clock = integration
    enable(client, "behance")
    first, first_reader = run(client, "behance")
    assert first["status"] == "ok", first
    assert first["server_run"]["ingested"] == 20
    assert len(first_reader.downloaded) == 20
    state = client.client.get("/workbench/api/local-agent/behance").json()
    assert state["retry_after_seconds"] == 60
    assert state["last_run"]["metrics"]["server_ingest_seconds"] > 0
    assert state["last_run"]["metrics"]["render_count"] == 1
    clock[0] += 60
    second, reader = run(client, "behance", numbers=list(reversed(range(25))))
    assert second["server_run"]["ingested"] == 5
    assert set(reader.downloaded).isdisjoint(first_reader.downloaded)
    assert store.list_assets("all")["total"] == 25
    clock[0] += 600
    third, reader = run(client, "behance")
    assert reader.downloaded == []
    assert third["server_run"]["ingested"] == 0
    with store.db() as db:
        assert db.execute("SELECT count(*) FROM local_collection_imports").fetchone()[0] == 25
        assert db.execute("SELECT count(*) FROM analysis_jobs").fetchone()[0] == 0


def test_http_partial_download_failure_resumes_after_delay(integration):
    client, store, clock = integration
    enable(client, "behance")
    first, reader = run(client, "behance", numbers=[1, 2, 3], fail=2)
    assert first["status"] == "partial" and reader.downloaded == [1]
    assert client.client.get("/workbench/api/local-agent/behance").json()["retry_after_seconds"] == 600
    clock[0] += 600
    second, reader = run(client, "behance", numbers=[3, 1, 2])
    assert reader.downloaded == [3, 2]
    assert second["server_run"]["ingested"] == 2
    assert store.list_assets("all")["total"] == 3


def test_http_backlog_never_overrides_final_shared_budget(integration, monkeypatch):
    client, store, clock = integration
    monkeypatch.setenv("OMNISIGNAL_WORKBENCH_COLLECTION_DAILY_IMAGES", "22")
    enable(client, "behance")
    first, _ = run(client, "behance")
    assert first["server_run"]["ingested"] == 20
    clock[0] += 60
    second, reader = run(client, "behance")
    assert second["status"] == "quota_exhausted"
    assert reader.downloaded == [20, 21]
    assert store.list_assets("all")["total"] == 22
    state = client.client.get("/workbench/api/local-agent/behance").json()
    assert state["waiting_reason"] == "quota_exhausted"
    assert state["quota"]["used"] == 22
    assert agent.run_source(client, "behance")["reason"] == "quota_exhausted"
