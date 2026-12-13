"""Sprint 1 real Store/TestClient integration; synthetic PNGs, no external calls."""
import base64
import hashlib
import json
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient

from omnisignal.workbench import auth, local_agent, project_cases, collection_tasks
from omnisignal.workbench.acquisition import progress
from omnisignal.workbench.app import create_app
from omnisignal.workbench.store import Conflict, Store
from test_workbench_local_agent_leases import image, payload


NOW = 1800000000.0
BASE = "/workbench/api"


@contextmanager
def local_workbench(tmp_path, monkeypatch):
    for name in ("OMNISIGNAL_WORKBENCH_COLLECTION_SOURCE_QUOTAS", "OMNISIGNAL_WORKBENCH_COLLECTION_RESERVATIONS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OMNISIGNAL_WORKBENCH_COLLECTION_DAILY_IMAGES", "500")
    for name in ("OMNISIGNAL_KNOWLEDGE_SIGNING_KEY_FILE", "OMNISIGNAL_PREPARATION_DIR",
                 "OMNISIGNAL_WORKBENCH_DAILY_PILOT_CONFIG", "OMNISIGNAL_WORKBENCH_AUTO_EDITORIAL_CONFIG"):
        monkeypatch.setenv(name, "")
    monkeypatch.setenv("OMNISIGNAL_WORKBENCH_SECURE_COOKIE", "false")
    users = tmp_path / "users.json"
    users.write_text(json.dumps([{"username": role, "role": role, "password_hash": auth.password_hash("fixture-password")}
                                  for role in ("operator", "viewer")]), encoding="utf-8")
    monkeypatch.setenv("OMNISIGNAL_WORKBENCH_USERS_FILE", str(users))
    app = create_app(tmp_path / "store", start_worker=False)
    clock = [NOW]
    app.state.store.clock = lambda: clock[0]
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post(BASE + "/session", json={"username": "operator", "password": "fixture-password"})
        assert response.status_code == 200
        client.headers["x-csrf-token"] = response.json()["csrf_token"]
        yield app, client, clock


@pytest.fixture
def env(tmp_path, monkeypatch):
    with local_workbench(tmp_path, monkeypatch) as state:
        yield state


def start(client, source="behance"):
    route = BASE + "/local-agent/" + source
    state = client.get(route).json()
    response = client.post(route + "/control", json={"enabled": True, "expected_revision": state["revision"]})
    assert response.status_code == 200, response.text
    claim = client.post(route + "/claim", json={})
    assert claim.status_code == 200 and claim.json()["should_run"], claim.text
    return claim.json()


def metadata(source="behance", n=1):
    value = payload({"run_id": "unused", "lease_token": "unused"}, source, n)
    return {key: item for key, item in value.items() if key not in {"run_id", "lease_token"}}


def snapshot(store):
    with store.db() as db:
        return {name: [tuple(row) for row in db.execute("SELECT * FROM " + name + " ORDER BY rowid")]
                for name in ("assets", "project_source_projects", "project_cases", "project_observations",
                             "project_occurrences", "project_case_members", "local_collection_imports",
                             "collection_task_receipts", "audit")}


def task_call(client, lease, action, args, source="behance"):
    return client.post(BASE + "/local-agent/" + source + "/tasks/" + action,
                       json={"run_id": lease["run_id"], "lease_token": lease["lease_token"], "args": args})


def upload_context(client, lease, *, n=1, bound_sha=None):
    data = payload(lease, "behance", n)
    registered = task_call(client, lease, "register", {"project_id": data["project_id"], "image_identity": "module:" + str(n)})
    assert registered.status_code == 200, registered.text
    row = registered.json()
    claimed = task_call(client, lease, "claim", {"task_id": row["id"], "expected_generation": row["generation"]})
    assert claimed.status_code == 200, claimed.text
    context = claimed.json()
    for stage in ("downloading", "validating", "staged", "uploading"):
        args = {"context": context, "stage": stage}
        if stage == "staged":
            args.update(image_sha=bound_sha or hashlib.sha256(image(n)).hexdigest(), byte_count=len(image(n)))
        response = task_call(client, lease, "checkpoint", args)
        assert response.status_code == 200, response.text
    return context


def post_image(client, lease, *, n=1, context=None, source="behance"):
    data = {**payload(lease, source, n), "image_base64": base64.b64encode(image(n)).decode()}
    if context is not None:
        data["task_context"] = context
    return client.post(BASE + "/local-agent/" + source + "/assets", json=data)


def test_store_global_duplicate_keeps_original_and_links_two_sources(env):
    app, _, _ = env
    store = app.state.store
    first = store.import_asset(metadata("behance"), image(1), "operator", deduplicate_images=True)
    before = snapshot(store)["assets"]
    second = store.import_asset(metadata("zcool"), image(1), "operator", deduplicate_images=True)
    assert first["id"] == second["id"] and not second["created"]
    with store.db() as db:
        cases = project_cases.list_cases(db)
        assert len(cases) == 2
        assert {case["source_project"]["source_id"] for case in cases} == {"behance", "zcool"}
        assert all(case["members"][0]["asset_id"] == first["id"] for case in cases)
        assert all(case["hero_asset_id"] is None for case in cases)
    assert snapshot(store)["assets"] == before


def test_store_repeated_import_is_revision_and_evidence_idempotent(env):
    store = env[0].state.store
    store.import_asset(metadata(), image(1), "operator", deduplicate_images=True)
    before = snapshot(store)
    repeated = store.import_asset(metadata(), image(1), "operator", deduplicate_images=True)
    assert not repeated["created"]
    assert snapshot(store) == before


def test_legacy_manual_import_remains_supported_without_fabricated_project(env):
    store = env[0].state.store
    value = store.import_asset({"title": "Legacy upload", "source_url": "https://example.org/original"}, image(1), "operator")
    assert value["created"] and value["source_id"] == "manual"
    with store.db() as db:
        assert project_cases.list_cases(db) == []
    assert value["permissions"] == {"display": "unknown", "analysis": "unknown", "export": "unknown"}


def test_link_failure_rolls_back_asset_receipt_relationship_and_daily_usage(env, monkeypatch):
    app, client, _ = env
    store = app.state.store
    lease = start(client)
    before, budget = snapshot(store), progress(store)
    original = project_cases.link_import
    def fail_after_write(*args, **kwargs):
        original(*args, **kwargs)
        raise Conflict("synthetic_link_failure")
    monkeypatch.setattr(project_cases, "link_import", fail_after_write)
    response = post_image(client, lease)
    assert response.status_code == 409, response.text
    assert snapshot(store) == before
    assert progress(store) == budget


def test_task_failure_after_receipt_rolls_back_whole_import(env, monkeypatch):
    app, client, _ = env
    store = app.state.store
    lease = start(client)
    context = upload_context(client, lease)
    before, budget = snapshot(store), progress(store)
    original = collection_tasks.commit_import
    def fail_after_write(*args, **kwargs):
        original(*args, **kwargs)
        raise Conflict("synthetic_task_failure")
    monkeypatch.setattr(collection_tasks, "commit_import", fail_after_write)
    response = post_image(client, lease, context=context)
    assert response.status_code == 409, response.text
    assert snapshot(store) == before and progress(store) == budget
    result = client.get(BASE + "/local-agent/behance/tasks/" + context["task_id"], params={"run_id": lease["run_id"]})
    assert result.json()["status"] == "uploading" and result.json()["receipt"] is None


@pytest.mark.parametrize("access,expected", [("unauthenticated", 401), ("viewer", 403), ("no_csrf", 403)])
def test_project_mutations_reject_unauthorized_requests(env, access, expected):
    app, client, _ = env
    store = app.state.store
    item = store.import_asset(metadata(), image(1), "operator")
    with store.db() as db:
        case = project_cases.list_cases(db)[0]
    lease = start(client)
    before = snapshot(store)
    if access == "unauthenticated":
        client.cookies.clear()
    elif access == "viewer":
        login = client.post(BASE + "/session", json={"username": "viewer", "password": "fixture-password"})
        client.headers["x-csrf-token"] = login.json()["csrf_token"]
    else:
        del client.headers["x-csrf-token"]
    for route in ("/projects", "/projects/summary", "/projects/" + case["id"]):
        assert client.get(BASE + route).status_code == (200 if access == "no_csrf" else expected)
    for suffix, body in (("roles", {"expected_revision": 1, "roles": {item["id"]: "hero"}}),
                         ("evaluate", {"expected_revision": 1})):
        response = client.post(BASE + "/projects/" + case["id"] + "/" + suffix, json=body)
        assert response.status_code == expected, response.text
    response = task_call(client, lease, "register", {"project_id": "p", "image_identity": "i"})
    assert response.status_code == expected
    assert snapshot(store) == before


def test_summary_unknown_and_failed_qualification_not_fake_zero_or_success(env):
    _, client, _ = env
    response = client.get(BASE + "/projects/summary")
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["independent_design_projects"] is None and data["effective_cases"] is None
    assert data["new_unique_images"] == 0
    assert all(row["discovered_projects"] is None and row["discovered_images"] is None
               and row["relationship_save_rate"] is None and row["backlog_age_seconds"] is None for row in data["sources"])


def test_http_task_full_flow_and_duplicate_confirmation(env):
    app, client, _ = env
    lease = start(client)
    context = upload_context(client, lease)
    first = post_image(client, lease, context=context)
    assert first.status_code == 201 and first.json()["created"], first.text
    route = BASE + "/local-agent/behance/tasks/" + context["task_id"]
    result = client.get(route, params={"run_id": lease["run_id"]})
    assert result.status_code == 200, result.text
    outcome = result.json()
    assert outcome["status"] == "committed" and outcome["receipt"]["asset_id"] == first.json()["id"]
    assert outcome["receipt"]["created"] is True
    assert "token" not in outcome and context["token"] not in result.text
    budget = progress(app.state.store)
    repeated = post_image(client, lease, context=context)
    assert repeated.status_code in {200, 201} and repeated.json()["created"] is False, repeated.text
    assert client.get(route, params={"run_id": lease["run_id"]}).json() == outcome
    assert progress(app.state.store) == budget
    assert budget["new_unique_images"] == 1


@pytest.mark.parametrize("mismatch", ["sha", "project", "token"])
def test_http_task_rejects_wrong_binding_without_import(env, mismatch):
    app, client, _ = env
    lease = start(client)
    context = upload_context(client, lease, bound_sha="0" * 64 if mismatch == "sha" else None)
    if mismatch == "token":
        context = {**context, "token": "wrong-token"}
    before, budget = snapshot(app.state.store), progress(app.state.store)
    response = post_image(client, lease, context=context, n=2 if mismatch == "project" else 1)
    assert response.status_code == 409, response.text
    assert snapshot(app.state.store) == before and progress(app.state.store) == budget


def test_http_old_source_lease_cannot_import_after_expiry(env):
    app, client, clock = env
    old = start(client)
    context = upload_context(client, old)
    clock[0] += local_agent.LEASE_SECONDS + 1
    fresh = client.post(BASE + "/local-agent/behance/claim", json={})
    assert fresh.status_code == 200 and fresh.json()["should_run"], fresh.text
    assert fresh.json()["run_id"] != old["run_id"]
    before = snapshot(app.state.store)
    response = post_image(client, old, context=context)
    assert response.status_code == 409, response.text
    assert snapshot(app.state.store) == before
    assert task_call(client, old, "reconcile", {"task_id": context["task_id"], "expected_generation": context["generation"]}).status_code == 409


def test_authenticated_roles_and_evaluation_do_not_auto_qualify(env):
    app, client, _ = env
    item = app.state.store.import_asset(metadata(), image(1), "operator")
    listing = client.get(BASE + "/projects").json()
    assert listing["total"] == 1
    case = listing["items"][0]
    assert case["qualification"]["qualified"] is None
    route = BASE + "/projects/" + case["id"]
    changed = client.post(route + "/roles", json={"expected_revision": 1, "roles": {item["id"]: "hero"}})
    assert changed.status_code == 200 and changed.json()["revision"] == 2, changed.text
    assert client.post(route + "/roles", json={"expected_revision": 1, "roles": {item["id"]: "detail"}}).status_code == 409
    forged = client.post(route + "/evaluate", json={"expected_revision": 2, "passed": True})
    assert forged.status_code == 409
    evaluated = client.post(route + "/evaluate", json={"expected_revision": 2})
    assert evaluated.status_code == 200, evaluated.text
    assert evaluated.json()["qualified"] is False
    assert client.get(BASE + "/projects/summary").json()["first_qualified_events"] == 0
    with app.state.store.db() as db:
        assert db.execute("SELECT count(*) FROM case_qualification_events WHERE event_type='first_qualified'").fetchone()[0] == 0


@pytest.mark.parametrize("action", ["register", "claim", "checkpoint", "reconcile"])
def test_missing_task_arguments_are_client_errors_without_mutation(env, action):
    app, client, _ = env
    lease = start(client)
    before = snapshot(app.state.store)
    response = task_call(client, lease, action, {})
    assert response.status_code in {409, 422}, response.text
    assert snapshot(app.state.store) == before


def test_source_links_and_related_images_remain_available_to_viewer(env):
    app, client, _ = env
    store = app.state.store
    first = store.import_asset(metadata(), image(1), "operator", deduplicate_images=True)
    other = metadata()
    other["title"] = "另一角度"
    other["collection_evidence"]["image_sha256"] = hashlib.sha256(image(2)).hexdigest()
    sibling = store.import_asset(other, image(2), "operator", deduplicate_images=True)
    # Another source uses the same image bytes. This creates a link, not permission.
    store.import_asset(metadata("zcool"), image(1), "operator", deduplicate_images=True)
    detail = BASE + "/assets/" + first["id"]
    link = detail + "/sources/" + sibling["id"] + "/image"
    client.post(BASE + "/session", json={"username": "viewer", "password": "fixture-password"})
    groups = client.get(detail).json()["source_groups"]
    assert len(groups) == 2
    assert all(set(group) == {"source_id", "url", "is_work", "images"} for group in groups)
    assert all(group["is_work"] and group["images"] == [] for group in groups)
    assert client.get(link).status_code == 404
    patch = {"expected_revision": 1, "reason": "fixture", "permission_note": "fixture display",
             "permissions": {"display": "allowed", "analysis": "unknown", "export": "unknown"}}
    store.review(sibling["id"], patch, "admin", "admin")
    groups = {group["source_id"]: group for group in client.get(detail).json()["source_groups"]}
    assert groups["behance"]["images"] == [{"id": sibling["id"], "title": "另一角度"}]
    assert groups["zcool"]["images"] == []
    assert client.get(link).content == image(2)
    patch["expected_revision"] = 2
    patch["permissions"]["display"] = "denied"
    store.review(sibling["id"], patch, "admin", "admin")
    assert client.get(link).status_code == 404
