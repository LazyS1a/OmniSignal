"""Real SQLite/review/API contracts. Model and image inputs below are explicitly synthetic."""

import hashlib
import json
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from omnisignal.workbench import auth
from omnisignal.workbench.app import BASE, create_app
from omnisignal.workbench.emergence import __version__ as emergence_version, library
from omnisignal.workbench.emergence.inputs import material
from omnisignal.workbench.emergence.model import Config, ProviderError
from omnisignal.workbench.emergence.worker import Worker
from omnisignal.workbench.review import apply_automated_review
from test_workbench_design_skills import completed
from test_workbench_local_agent_leases import image


class Stub:
    ready = True

    def __init__(self):
        self.batch = {"reason": "夹具返回零条", "candidates": []}
        self.calls = []
        self.hook = None

    def run(self, prompt, request_id):
        self.calls.append((prompt, request_id))
        if self.hook:
            self.hook()
        return json.dumps(self.batch), {"model": "synthetic-text", "usage": None, "provider_id": "fixture"}


def candidate(keep="维持容器与标题的距离", action="new", target=None):
    return {
        "problem": "更换颜色怎样保持系列感",
        "principle": keep,
        "known_before": "包装改变主色",
        "new_inference": "元素间距也可作为系列识别线索",
        "design_move": {"keep": keep, "vary": ["主色", "主体"]},
        "applies_when": ["可辨认边缘"],
        "fails_when": ["横幅裁切"],
        "transfer_example": "在展览海报中保留该距离",
        "test": "遮住品牌后检查归组与标题可读性",
        "evidence_refs": [{"ref": "o1.1", "claim": "容器主色可辨认"}],
        "feedback_refs": [],
        "relation": {
            "action": action,
            "target": target,
            "reason": "夹具模拟操作比较",
            "prior_move": "按主色区分系列",
            "difference": "固定主图与标题的关系",
        },
    }


def discovery():
    return {
        "reason": "用间距识别系列",
        "candidates": [{
            "ref": "o1.1",
            "known_before": "保持中央识别位置固定并用主色区分系列。",
            "move": {
                "task": "更换海报主图后怎样保持系列感",
                "keep": "维持容器与标题的距离",
                "vary": "主色和主体",
                "step": "给每张海报的标题和主体之间留出一个字高",
            },
            "test": {"try_it": "遮住品牌后对照两版的归组准确率", "failure": "固定距离后归组错误增加"},
        }],
    }


@pytest.fixture
def system(tmp_path, monkeypatch):
    from omnisignal.workbench.store import Store

    monkeypatch.setenv("OMNISIGNAL_WORKBENCH_MODEL_DAILY_REQUEST_LIMIT", "20")
    store = Store(tmp_path / "store")
    cfg = replace(Config.load(), lane="live", daily=15, model="qwen-fixture")
    monkeypatch.setenv("OMNISIGNAL_EMERGENCE_DESKTOP_READ", "true")
    return fixture_system(store, cfg)


def fixture_system(store, cfg):
    """Isolated test database only. The UI smoke also uses these real writes."""
    asset = store.import_asset(
        {"source_id": "potw", "title": "合成测试包装", "source_url": "https://example.invalid/fixture"},
        image(1),
    )
    # Source, analysis and three use permissions go through the real editorial adapter.
    asset = store.review(
        asset["id"],
        {
            "expected_revision": asset["revision"],
            "permissions": {"display": "allowed", "analysis": "allowed", "export": "allowed"},
            "permission_note": "自制测试图",
        },
        "operator",
        "admin",
    )
    _, _, _, _, job, _ = completed((store, asset))
    asset = apply_automated_review(store, asset["id"], asset["revision"], job["id"])
    with store.db() as db:
        assert material(db, asset["id"])["observations"]
    provider = Stub()
    return store, asset, provider, Worker(store, cfg, provider)


def job(store, jid):
    with store.db() as db:
        return dict(db.execute("SELECT * FROM em_jobs WHERE id=?", (jid,)).fetchone())


def generate(system):
    store, _, provider, worker = system
    provider.batch["candidates"] = [candidate()]
    assert job(store, worker.tick())["outputs"] == 1
    return library.search(store, "")["items"][0]["method_id"]


def feedback(mid, **updates):
    return {
        "method_id": mid,
        "method_version": 1,
        "application_id": "app-test",
        "event_id": "evt-1",
        "adopted": True,
        "execution": "applied",
        "outcome": "limited",
        "assessed_by": "designer",
        "task_context": "横幅",
        "basis": "裁切后丢失接触点",
        **updates,
    }


def test_partial_source_multiple_choices_and_zero_are_distinct(system):
    store, asset, provider, worker = system
    provider.batch["candidates"] = [candidate(), candidate("让图案承担口味区分")]
    j = job(store, worker.tick())
    assert (j["status"], j["outputs"]) == ("completed", 2)
    assert json.loads(j["config"])["module_version"] == emergence_version
    assert worker.tick() is None
    assert len(library.search(store, "系列")["items"]) == 2
    assert library.search(store, "液压阀门")["items"] == []
    assert len(provider.calls) == 1 and "asset_record" not in str(provider.calls[0][0])
    assert j["request"] == provider.calls[0][1] and json.loads(j["receipt"])["model"] == "synthetic-text"
    for m in library.search(store, "")["items"]:
        d = library.read(store, m["method_id"])
        assert d["validation"] == "hypothesis" and d["application_evidence_count"] == 0
        assert d["evidence"][0]["sha256"] == asset["sha256"]


def test_zero_with_reason_does_not_rerun_on_read(system):
    store, _, model, w = system
    j = job(store, w.tick())
    assert (j["status"], j["outputs"], j["reason"]) == ("completed", 0, model.batch["reason"])
    library.search(store, "")
    assert w.tick() is None and len(model.calls) == 1


@pytest.mark.parametrize("change", ["none", "text", "kind"])
def test_manual_card_needs_current_specialist_text_and_evidence_types(system, change):
    store, asset, provider, worker = system
    old = asset["reviewed_analysis"]
    draft = {"summary_zh": old["summary_zh"], "design": old["design"], "source_job_id": None}
    saved = store.review(asset["id"], {"expected_revision": asset["revision"], "reviewed_analysis": draft},
                         "reviewer", "operator")
    assert worker.tick() is None and provider.calls == []
    _, _, _, _, job_record, done = completed((store, saved))
    assert done["status"] == "completed"
    draft["source_job_id"] = job_record["id"]
    if change == "text":
        draft["design"]["palette"]["text"] = "人工重写的颜色说明不能冒用原观察编号。"
    if change == "kind":
        draft["design"]["palette"]["kind"] = "analysis_inference"
    reviewed = store.review(asset["id"], {"expected_revision": saved["revision"], "reviewed_analysis": draft},
                            "reviewer", "operator")
    with store.db() as db:
        item = material(db, asset["id"])
    if change == "none":
        assert item["binding"]["job"] == job_record["id"]
        assert item["binding"]["revision"] == reviewed["revision"]
        assert item["binding"]["source_revision"] == saved["revision"]
        assert worker.tick() and worker.tick() is None and len(provider.calls) == 1
    else:
        assert item is None and worker.tick() is None and not provider.calls


def test_source_card_repetition_does_not_hide_an_independent_hypothesis(system):
    store, asset, model, worker = system
    with store.db() as db:
        source = material(db, asset["id"])
    copied = candidate(source["known"])
    copied["design_move"]["vary"] = [source["conditions"]]
    independent = candidate(source["known"])
    independent["design_move"]["vary"] = ["让标题朝每册书脊的内侧转折"]
    model.batch["candidates"] = [copied, independent]

    run = job(store, worker.tick())
    assert (run["status"], run["outputs"]) == ("completed", 1)
    assert "候选 1 的操作已见于原整理卡" in run["reason"]
    assert len(json.loads(run["response"])["candidates"]) == 2
    pending, = library.search(store, "", validation="hypothesis")["items"]
    assert pending["design_move"] == independent["design_move"]
    assert pending["new_inference"] == independent["new_inference"] and pending["test"] == independent["test"]
    assert library.read(store, pending["method_id"])["evidence"][0]["source_method"] == source["known"]
    assert library.search(store, "", validation="supported_in_context")["items"] == []


def test_repeating_a_clause_is_different_from_reversing_its_instruction():
    from omnisignal.workbench.emergence.model import Move
    from omnisignal.workbench.emergence.worker import repeats_source_move

    card = {"known": "保持书名完整，只拆插画。避免切开笔画。", "conditions": "适用于横排书名。", "limits": ""}
    assert repeats_source_move(Move(keep="保持书名完整", vary=["只拆插画"]), [card])
    assert not repeats_source_move(Move(keep="切开笔画", vary=["横排书名"]), [card])


@pytest.mark.parametrize("copied_field", ["task", "step"])
def test_short_reply_cannot_relabel_known_move_as_a_new_task_or_step(system, copied_field):
    from omnisignal.workbench.emergence.recovery import reconcile

    store, _, model, worker = system

    def interrupted():
        raise ProviderError("awaiting_provider_confirmation", True)

    model.hook = interrupted
    row = job(store, worker.tick())
    reply = discovery()
    item = reply["candidates"][0]
    item["move"][copied_field] = item["known_before"].rstrip("。")
    reconcile(store, row["id"], row["request"], "completed", "测试短回执重放", {
        "request": row["request"], "model": "qwen-fixture", "provider_id": "fixture",
        "usage": None, "batch": reply,
    })
    result = job(store, worker.tick())
    assert result["status"] == "completed" and result["outputs"] == 0
    assert "已见于原整理卡" in result["reason"]
    assert len(json.loads(result["response"])["candidates"]) == 1
    assert not library.search(store, "")["items"] and len(model.calls) == 1


@pytest.mark.parametrize("updates", [
    {"execution": "not_applied", "outcome": "unknown"},
    {"outcome": "helpful", "task_context": ""},
    {"outcome": "helpful", "basis": ""},
])
def test_strengthen_without_a_documented_trial_stays_pending(system, updates):
    store, _, model, worker = system
    mid = generate(system)
    library.accept(store, feedback(mid, **updates), "desktop:one")
    with store.db() as db:
        number = db.execute("SELECT id FROM em_feedback WHERE method=?", (mid,)).fetchone()[0]
    c = candidate(action="strengthen", target="m1")
    c["feedback_refs"] = [{"ref": f"f{number}", "claim": "收到一次反馈"}]
    model.batch["candidates"] = [c]
    assert job(store, worker.tick())["status"] == "completed"
    detail = library.read(store, mid)
    assert detail["validation"] == "hypothesis" and detail["application_evidence_count"] == 0
    assert detail["applications"][0]["role"] == "execution_note"
    assert library.search(store, "", validation="supported_in_context")["items"] == []


def test_favorable_review_cannot_drop_another_trial_of_the_same_version(system):
    from omnisignal.workbench.emergence.recovery import reconcile

    store, _, model, worker = system
    mid = generate(system)
    library.accept(store, feedback(mid, outcome="helpful", event_id="positive", basis="单册书名可读"), "desktop:a")
    library.accept(store, feedback(mid, application_id="other", event_id="negative", basis="缩小后书名难读"), "desktop:b")
    with store.db() as db:
        refs = {e: f"f{n}" for e, n in db.execute("SELECT event,id FROM em_feedback")}
    c = candidate(action="strengthen", target="m1")
    c["feedback_refs"] = [{"ref": refs["positive"], "claim": "单册书名可读"}]
    model.batch["candidates"] = [c]
    rejected = job(store, worker.tick())
    assert rejected["status"] == "failed"
    assert library.read(store, mid)["validation"] == "hypothesis"
    c["feedback_refs"].append({"ref": refs["negative"], "claim": "缩小后书名难读"})
    reconcile(store, rejected["id"], rejected["request"], "retry_failed", "补入同版反例")
    assert job(store, worker.tick())["outputs"] == 1
    detail = library.read(store, mid)
    assert detail["validation"] == "contested" and detail["application_evidence_count"] == 2


@pytest.mark.parametrize("bad", ["observation", "invented_method", "feedback", "missing", "bad_split"])
def test_malformed_batch_rejects_all_candidates(system, bad):
    store, _, model, w = system
    c = candidate("另一种选择")
    if bad == "observation":
        c["evidence_refs"][0]["ref"] = "o9.3"
    if bad == "invented_method":
        c["relation"]["target"] = "m2"
    if bad == "feedback":
        c["feedback_refs"] = [{"ref": "f42", "claim": "自称支持"}]
    if bad == "missing":
        del c["test"]
    if bad == "bad_split":
        c["relation"]["action"] = "split"
    model.batch["candidates"] = [candidate(), c]
    j = job(store, w.tick())
    assert j["status"] == "failed" and j["outputs"] is None and j["receipt"]
    assert not library.search(store, "")["items"]


def test_limits_shadow_and_uncertain_recovery(system, monkeypatch):
    store, _, model, w = system
    w.config = replace(w.config, lane="shadow", daily=0)
    model.ready = False
    assert job(store, w.tick())["reason"] == "capability_unavailable"
    model.ready = True
    assert job(store, w.tick())["reason"] == "daily_budget" and not model.calls
    w.config = replace(w.config, daily=1)
    model.batch["candidates"] = [candidate()]
    jid = w.tick()
    assert job(store, jid)["outputs"] == 1 and not library.search(store, "")["items"]
    with store.db() as db:
        db.execute("UPDATE em_jobs SET status='running',response=NULL WHERE id=?", (jid,))
    w.recover()
    assert (
        w.tick() is None
        and job(store, jid)["reason"] == "awaiting_provider_confirmation"
        and len(model.calls) == 1
    )


def test_feedback_revisions_duplicate_conflicts_and_withdrawal(system):
    store, asset, model, w = system
    mid = generate(system)

    def send(**updates):
        return library.accept(store, feedback(mid, **updates), "desktop:test")

    send(event_id="view", adopted=False, execution="unknown", outcome="unknown")
    assert w.tick() is None
    send(event_id="not-executed", execution="not_applied", outcome="unknown")
    model.batch["candidates"] = []
    assert job(store, w.tick())["outputs"] == 0
    send(event_id="positive", outcome="helpful", basis="缩小时标题仍然清晰")
    c = candidate(action="strengthen", target="m1")
    with store.db() as db:
        pos = db.execute("SELECT id FROM em_feedback WHERE event='positive'").fetchone()[0]
    c["feedback_refs"] = [{"ref": f"f{pos}", "claim": "该缩小情形可读"}]
    model.batch["candidates"] = [c]
    assert job(store, w.tick())["outputs"] == 1
    assert library.read(store, mid)["validation"] == "supported_in_context"
    assert library.search(store, "", validation="supported_in_context")["items"][0]["method_id"] == mid
    assert not library.search(store, "", validation="hypothesis")["items"]
    assert send(event_id="counter")["accepted"]
    assert send(event_id="counter")["duplicate"]
    with store.db() as db:
        neg = db.execute("SELECT id FROM em_feedback WHERE event='counter'").fetchone()[0]
    c["feedback_refs"].append({"ref": f"f{neg}", "claim": "裁切影响阅读"})
    w.tick()
    d = library.read(store, mid)
    assert (d["validation"], len(d["applications"]), d["application_evidence_count"]) == ("contested", 2, 1)
    send(event_id="narrow", method_version=3, application_id="banner")
    c["relation"]["action"] = "revise"
    c["applies_when"] = ["文字与主体接触点完整保留"]
    w.tick()
    new = library.read(store, mid)
    assert (new["version"], new["validation"], new["applies_when"]) == (4, "hypothesis", c["applies_when"])
    assert new["application_evidence_count"] == 0
    assert {a["role"] for a in new["applications"]} == {"prior_application"}
    assert (
        library.read(store, mid, 1)["superseded"]
        and library.read(store, mid, 1)["applies_when"] != c["applies_when"]
    )
    assert library.read(store, mid, 3)["applications"][0]["version"] == 1
    assert w.tick() is None
    store.review(
        asset["id"], {"expected_revision": asset["revision"], "status": "excluded"}, "operator", "operator"
    )
    assert not library.search(store, "")["items"]
    for n in (None, 1, 2, 3, 4):
        with pytest.raises(library.Invisible):
            library.read(store, mid, n)


def test_inflight_revocation_cannot_commit(system):
    store, asset, model, w = system
    model.batch["candidates"] = [candidate()]
    model.hook = lambda: store.review(
        asset["id"], {"expected_revision": asset["revision"], "status": "excluded"}, "operator", "operator"
    )
    assert job(store, w.tick())["status"] == "stale"
    assert not library.search(store, "")["items"] and w.tick() is None


def test_concurrent_tick_does_not_reserve_or_publish_twice(system):
    store, _, model, w = system
    other = Worker(store, w.config, model)
    model.hook = lambda: pytest.fail("duplicate reservation") if other.tick() else None
    assert generate(system) and len(model.calls) == 1


def test_actual_http_actor_permissions_and_projections(system, tmp_path, monkeypatch):
    from omnisignal.workbench.publication_use import delivery_projection
    from omnisignal.workbench.auto_editorial import AutoEditorial

    store, asset, model, w = system
    mid = generate(system)
    users = tmp_path / "users.json"
    users.write_text(
        json.dumps(
            [
                {"username": r, "role": r, "password_hash": auth.password_hash("fixture-password")}
                for r in ("operator", "viewer")
            ]
        )
    )
    monkeypatch.setenv("OMNISIGNAL_WORKBENCH_USERS_FILE", str(users))
    recipient = {"kind": "library", "library_id": "fixture", "origin": "https://example.invalid"}
    policy = {
        "recipient": recipient,
        "policy_id": "fixture-grant",
        "authorized_at": "2026-12-01T00:00:00Z",
        "purpose": "company_internal_inspiration",
        "source_ids": ["potw"],
    }
    monkeypatch.setattr(AutoEditorial, "configuration", lambda self: {"publication_authorized": policy})
    tokens = {r: (r + "-") * 16 for r in ("read", "feedback")}
    clients = tmp_path / "clients.json"
    clients.write_text(
        json.dumps(
            [
                {
                    "id": role,
                    "sha256": hashlib.sha256(key.encode()).hexdigest(),
                    "permissions": [role],
                    "recipient": recipient,
                }
                for role, key in tokens.items()
            ]
        )
    )
    monkeypatch.setenv("OMNISIGNAL_EMERGENCE_CLIENTS_FILE", str(clients))
    monkeypatch.setenv("OMNISIGNAL_EMERGENCE_AGENT_READ", "true")
    ep = "/knowledge/emergence/v1"
    with TestClient(create_app(store.root, start_worker=False)) as client:
        assert client.get(BASE + "/emergence/methods").status_code == 401
        auth_hdr = lambda role: {"Authorization": "Bearer " + tokens[role]}
        assert client.get(ep + "/methods", headers=auth_hdr("read")).json()["items"] == []
        assert client.get(ep + "/methods/" + mid, headers=auth_hdr("read")).status_code == 404
        assert client.post(ep + "/feedback", headers=auth_hdr("read"), json=feedback(mid)).status_code == 403
        for role in ("viewer", "operator"):
            session = client.post(
                BASE + "/session", json={"username": role, "password": "fixture-password"}
            ).json()
            assert client.get(BASE + "/emergence/methods").json()["items"]
            assert client.post(BASE + "/emergence/feedback", json=feedback(mid)).status_code == 403
            r = client.post(
                BASE + "/emergence/feedback",
                json=feedback(mid),
                headers={"X-CSRF-Token": session["csrf_token"]},
            )
            assert r.status_code == (200 if role == "operator" else 403)
        # Only a real, current, recipient-specific publication basis enables Agent reads.
        # Grant creation must reject a mismatched source.
        with pytest.raises(ValueError), store.db() as db:
            delivery_projection(
                store,
                db,
                material(db, asset["id"])["asset_record"],
                policy={**policy, "source_ids": ["bpando"]},
                create=True,
            )
        assert (
            client.post(ep + "/feedback", headers=auth_hdr("feedback"), json=feedback(mid)).status_code == 404
        )
        with store.db() as db:
            delivery_projection(
                store, db, material(db, asset["id"])["asset_record"], policy=policy, create=True
            )
        read = lambda: client.get(ep + "/methods/" + mid, headers=auth_hdr("read"))
        projected = read()
        assert projected.status_code == 200 and projected.headers["cache-control"] == "no-store"
        assert {"asset_id", "source_method"}.isdisjoint(projected.json()["evidence"][0])
        agent_feedback = feedback(mid, application_id="agent-app", assessed_by="agent", basis="测试自评")
        post = lambda: client.post(ep + "/feedback", headers=auth_hdr("feedback"), json=agent_feedback)
        assert not post().json()["duplicate"] and post().json()["duplicate"]
        assert (
            client.post(
                BASE + "/emergence/feedback",
                json=feedback(mid, event_id="designer-agent-app", application_id="agent-app"),
                headers={"X-CSRF-Token": session["csrf_token"]},
            ).status_code
            == 200
        )
        with store.db() as db:
            db.execute("DELETE FROM publication_library_grants")
        assert (
            read().status_code == 404
            and not client.get(ep + "/methods", headers=auth_hdr("read")).json()["items"]
        )
        assert client.get(BASE + "/emergence/methods/" + mid).status_code == 200


def test_known_operation_is_covered_and_current_versions_split(system):
    store, _, model, w = system
    mid = generate(system)
    library.accept(store, feedback(mid), "desktop:one")
    model.batch["candidates"] = [candidate(action="covered", target="m1")]
    assert job(store, w.tick())["outputs"] == 0 and library.read(store, mid)["version"] == 1
    library.accept(store, feedback(mid, application_id="second", event_id="second"), "desktop:one")
    model.batch["candidates"] = [
        candidate("在缺口处改变图案方向", "split", "m1"),
        candidate("将字列与主体轮廓对齐", "split", "m1"),
    ]
    assert job(store, w.tick())["outputs"] == 2
    with pytest.raises(library.Invisible):
        library.read(store, mid)
    old = library.read(store, mid, 1)
    assert old["superseded"] and set(old["successors"]) == {
        m["method_id"] for m in library.search(store, "")["items"]
    }


def test_reconcile_interrupted_call_without_resubmitting(system):
    from omnisignal.workbench.emergence.recovery import reconcile, repair_events

    store, _, model, w = system

    def timeout():
        raise ProviderError("awaiting_provider_confirmation", True)

    model.hook = timeout
    jid = w.tick()
    j = job(store, jid)
    assert j["status"] == "blocked" and w.tick() is None
    assert repair_events(store) == 0
    reply = {
        "request": j["request"],
        "model": "qwen-recovery-fixture",
        "provider_id": "synthetic-receipt",
        "usage": None,
        "batch": discovery(),
    }
    assert reconcile(store, jid, j["request"], "completed", "模拟核对", reply) == jid
    w.recover()
    assert w.tick() == jid and len(model.calls) == 1 and job(store, jid)["outputs"] == 1


def test_checked_retry_gets_separate_request_and_budget_reservation(system):
    from omnisignal.workbench.emergence.recovery import reconcile

    store, _, model, w = system
    model.batch["candidates"] = [{}]
    jid = w.tick()
    j = job(store, jid)
    assert j["status"] == "failed"
    child = reconcile(store, jid, j["request"], "retry_failed", "明确失败")
    with pytest.raises(ValueError):
        reconcile(store, jid, j["request"], "retry_failed", "重复重试")
    w.config = replace(w.config, daily=1)
    assert w.tick() == child and job(store, child)["reason"] == "daily_budget"
    model.batch["candidates"] = []
    w.config = replace(w.config, daily=2)
    assert job(store, w.tick())["status"] == "completed" and model.calls[0][1] != model.calls[1][1]


def test_model_adapter_is_text_only_and_records_returned_identity(system, monkeypatch):
    import httpx
    from omnisignal.workbench.emergence.model import Qwen

    _, _, _, w = system
    monkeypatch.setenv("OMNISIGNAL_EMERGENCE_API_KEY", "test-placeholder")
    monkeypatch.setenv("OMNISIGNAL_EMERGENCE_TEXT_AUTHORIZED", "true")
    provider = Qwen(w.config)
    assert provider.ready
    content = {"reason": "没有更多依据", "candidates": []}
    n = []

    def respond(request):
        n.append(1)
        assert request.headers["X-Request-ID"] == "local-request"
        payload = json.loads(request.content)
        assert "tools" not in payload and "image_url" not in str(payload)
        assert isinstance(payload["messages"][1]["content"], str)
        return httpx.Response(
            200,
            json={
                "id": "provider-request",
                "model": "returned-model",
                "usage": {"total_tokens": 37},
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps(content), "reasoning_content": "not retained"},
                    }
                ],
            },
        )

    real = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: real(**kw, transport=httpx.MockTransport(respond)))
    raw, receipt = provider.run({"materials": []}, "local-request")
    assert (
        json.loads(raw) == content
        and receipt
        == {"model": "returned-model", "provider_id": "provider-request", "usage": {"total_tokens": 37}}
        and n == [1]
    )


def test_first_discovery_binds_one_card_then_returns_to_full_review(system, monkeypatch):
    import httpx
    from omnisignal.workbench.emergence.model import DISCOVERY_PROMPT, DISCOVERY_VERSION, PROMPT, Qwen

    store, asset, _, worker = system
    monkeypatch.setenv("OMNISIGNAL_EMERGENCE_API_KEY", "test-placeholder")
    monkeypatch.setenv("OMNISIGNAL_EMERGENCE_TEXT_AUTHORIZED", "true")
    worker.provider = Qwen(worker.config)
    calls = []

    def respond(req):
        messages = json.loads(req.content)["messages"]
        calls.append(messages[0]["content"])
        payload = json.loads(messages[1]["content"])
        if not payload["methods"]:
            reply = discovery()
        else:
            assert payload["opinions"] and payload["trigger"] == "feedback"
            reply = {"reason": "等待新证据", "candidates": []}
        return httpx.Response(200, json={
            "id": "test-receipt", "model": "qwen-fixture",
            "choices": [{"message": {"content": json.dumps(reply)}}],
        })

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(**kw, transport=httpx.MockTransport(respond)))
    first = job(store, worker.tick())
    assert json.loads(first["config"])["prompt"] == DISCOVERY_VERSION
    assert first["outputs"] == 1 and worker.tick() is None
    hit, = library.search(store, "", validation="hypothesis")["items"]
    doc = library.read(store, hit["method_id"], hit["version"])
    cited, = doc["evidence"]
    assert cited["asset_id"] == asset["id"] and cited["revision"] == asset["revision"]
    assert cited["job_id"] == asset["analysis_job_id"] and cited["ref"] == "o1"
    assert doc["known_before"] == cited["source_method"]
    assert doc["new_inference"] == discovery()["candidates"][0]["move"]["step"]
    assert not doc["applications"] and doc["validation"] == "hypothesis"
    library.accept(store, feedback(hit["method_id"]), "desktop:tester")
    second = job(store, worker.tick())
    assert second["status"] == "completed" and second["outputs"] == 0
    assert calls == [DISCOVERY_PROMPT, PROMPT]


@pytest.mark.parametrize("mistake", ["unknown_ref", "wrong_card", "extra", "two", "full", "duplicate", "no_reason"])
def test_discovery_rejects_unbound_or_ambiguous_output(system, mistake):
    from pydantic import ValidationError
    from omnisignal.workbench.emergence.model import DISCOVERY_VERSION
    from omnisignal.workbench.emergence.worker import InvalidResult, validate

    store, _, _, worker = system
    snap = json.loads(job(store, worker.tick())["snapshot"])
    reply = discovery()
    item = reply["candidates"][0]
    if mistake == "unknown_ref":
        item["ref"] = "o1.99"
    elif mistake == "wrong_card":
        snap["prompt"]["materials"].append({"known": "另一张卡的做法", "observations": []})
        item["known_before"] = "另一张卡的做法"
    elif mistake == "extra":
        item["validation"] = "supported_in_context"
    elif mistake == "two":
        reply["candidates"].append(item)
    elif mistake == "full":
        reply["candidates"] = [candidate()]
    elif mistake == "no_reason":
        reply = {"reason": " ", "candidates": []}
    raw = json.dumps(reply)
    if mistake == "duplicate":
        raw = '{"reason":"多余的字段",' + raw[1:]
    with pytest.raises((InvalidResult, ValidationError)):
        validate(raw, snap, protocol=DISCOVERY_VERSION)


def test_output_limit_is_a_failed_trial_with_a_receipt(system, monkeypatch):
    import httpx
    from omnisignal.workbench.emergence.model import Qwen

    store, _, _, worker = system
    monkeypatch.setenv("OMNISIGNAL_EMERGENCE_API_KEY", "test-placeholder")
    monkeypatch.setenv("OMNISIGNAL_EMERGENCE_TEXT_AUTHORIZED", "true")
    response = {
        "id": "truncated", "model": "qwen-fixture", "usage": {"completion_tokens": 25},
        "choices": [{"finish_reason": "length", "message": {"content": '{"reason":"未完成","candidates":[]}'}}],
    }
    client = httpx.Client
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=response))
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(**kw, transport=transport))
    worker.provider = Qwen(worker.config)
    run = job(store, worker.tick())
    assert (run["status"], run["reason"], run["outputs"]) == ("failed", "output_token_limit", None)
    assert json.loads(run["receipt"])["usage"]["completion_tokens"] == 25
    assert worker.tick() is None


def test_repeated_source_reindex_browse_and_quarantined_feedback_no_new_invocation(system, monkeypatch):
    store, asset, model, w = system
    mid = generate(system)
    with store.db() as db:
        row = db.execute("SELECT * FROM inspiration_decisions WHERE asset_id=?", (asset["id"],)).fetchone()
        db.execute("DELETE FROM inspiration_decisions WHERE asset_id=?", (asset["id"],))
        db.execute("INSERT INTO inspiration_decisions VALUES(?,?,?,?,?,?,?)", tuple(row))
    assert w.tick() is None
    monkeypatch.setenv("OMNISIGNAL_EMERGENCE_FEEDBACK_PER_HOUR", "0")
    library.accept(store, feedback(mid), "desktop:one")
    assert w.tick() is None and len(model.calls) == 1
    with store.db() as db:
        assert db.execute("SELECT count(*) FROM em_held").fetchone()[0] == 1


def test_uncited_input_remains_a_read_dependency(system):

    store, asset, model, w = system
    second = store.import_asset(
        {"source_id": "potw", "title": "合成近景", "source_url": "https://example.invalid/second"}, image(2)
    )
    second = store.review(
        second["id"],
        {"expected_revision": 1, "permissions": asset["permissions"], "permission_note": "合成测试"},
        "test",
        "admin",
    )
    *_, task, _ = completed((store, second))
    apply_automated_review(store, second["id"], second["revision"], task["id"])
    mid = generate(system)
    with store.db() as db:
        deps = json.loads(db.execute("SELECT deps FROM em_versions WHERE method=?", (mid,)).fetchone()[0])
    assert len(deps) == 2
    store.review(
        second["id"],
        {"expected_revision": second["revision"] + 1, "status": "excluded"},
        "operator",
        "operator",
    )
    with pytest.raises(library.Invisible):
        library.read(store, mid, 1)


def heldout_plan(store, asset, jid):
    import runpy
    from pathlib import Path

    build = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/evaluate_emergence.py"))[
        "build"
    ]
    second = store.import_asset(
        {"source_id": "potw", "title": "合成开发作品", "source_url": "https://example.invalid/dev"}, image(2)
    )
    second = store.review(
        second["id"],
        {"expected_revision": 1, "permissions": asset["permissions"], "permission_note": "合成测试"},
        "test",
        "admin",
    )
    *_, task, _ = completed((store, second))
    apply_automated_review(store, second["id"], second["revision"], task["id"])
    return build, {"development": [second["id"]], "cases": [{"job": jid, "brief": "异地展览"}]}


def test_heldout_pack_rejects_same_work_and_mock_receipts(system):
    store, asset, _, w = system
    w.config = replace(w.config, lane="shadow")
    build, plan = heldout_plan(store, asset, w.tick())
    with store.db() as db, pytest.raises(ValueError, match="重合"):
        build(db, {**plan, "development": [asset["id"]]})
    with store.db() as db, pytest.raises(ValueError, match="真实模型回执"):
        build(db, plan)


def test_agent_heldout_packets_require_grants_and_separate_both_sessions(system, monkeypatch):
    import httpx
    from omnisignal.workbench.publication_use import delivery_projection

    store, asset, _, _ = system
    model = "qwen/qwen3-vl-30b-a3b-instruct"
    endpoint = "https://fal.run/openrouter/router/openai/v1"
    monkeypatch.setenv("OMNISIGNAL_WORKBENCH_MODEL", model)
    monkeypatch.setenv("OMNISIGNAL_WORKBENCH_MODEL_BASE_URL", endpoint)
    monkeypatch.setenv("OMNISIGNAL_WORKBENCH_MODEL_API_KEY", "test-placeholder")
    monkeypatch.setenv("OMNISIGNAL_EMERGENCE_TEXT_AUTHORIZED", "true")
    response = discovery()

    def respond(req):
        assert str(req.url) == endpoint + "/chat/completions"
        assert json.loads(req.content)["model"] == model
        return httpx.Response(
            200,
            json={
                "id": "test-receipt",
                "model": model,
                "choices": [{"message": {"content": json.dumps(response)}}],
            },
        )

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(**kw, transport=httpx.MockTransport(respond)))
    jid = Worker(store, replace(Config.load(), lane="shadow", daily=1)).tick()
    build, plan = heldout_plan(store, asset, jid)
    recipient = {"kind": "library", "library_id": "test", "origin": "https://example.invalid"}
    policy = {
        "recipient": recipient,
        "policy_id": "test-grant",
        "source_ids": ["potw"],
        "purpose": "company_internal_inspiration",
        "authorized_at": "2026-12-01T00:00:00Z",
    }
    agent_plan = {**plan, "recipient": recipient}
    with store.db() as db:
        assert "review.json" in build(db, plan)
        with pytest.raises(ValueError, match="发布授权"):
            build(db, agent_plan)
        with pytest.raises(ValueError, match="接收库缺少"):
            build(db, agent_plan, policy=policy)
        delivery_projection(store, db, material(db, asset["id"])["asset_record"], policy=policy, create=True)
        files = build(db, agent_plan, policy=policy)
        packets = [p for k, p in files.items() if k.startswith("agent-")]
        assert len(packets) == 2 and "review.json" not in files
        assert all(p["recipient"] == recipient and "arm" not in p for p in packets)
        assert len({p["variant"] for p in packets}) == 2
        augmented = next(p for p in packets if files["key.json"][p["variant"]]["arm"] == "with_emergence")
        inferred = augmented["choices"][-1]
        assert all(s in inferred["choice"] for s in ("维持容器与标题的距离", "主色", "主体"))
        assert material(db, asset["id"])["observations"][0]["text"] in inferred["evidence"][0]
        with pytest.raises(ValueError, match="发布授权"):
            build(db, {**plan, "recipient": {**recipient, "library_id": "other"}}, policy=policy)
        db.execute("UPDATE em_versions SET audiences='[]' WHERE job=?", (jid,))
        with pytest.raises(ValueError, match="方法或当前版本已不可读"):
            build(db, agent_plan, policy=policy)
        db.execute(
            "UPDATE em_jobs SET snapshot=json_set(snapshot,'$.audiences',json('[]')) WHERE id=?", (jid,)
        )
        with pytest.raises(ValueError, match="反馈未获准"):
            build(db, agent_plan, policy=policy)


def test_overlapping_different_batches_compare_and_requeue(system):
    store, asset, one, w = system
    w.config = replace(w.config, concurrency=2)
    two = Stub()
    two.batch["candidates"] = [candidate()]

    def overlap():
        second = store.import_asset(
            {"source_id": "potw", "title": "合成作品二", "source_url": "https://example.invalid/two"},
            image(2),
        )
        second = store.review(
            second["id"],
            {"expected_revision": 1, "permissions": asset["permissions"], "permission_note": "合成测试"},
            "test",
            "admin",
        )
        *_, task, _ = completed((store, second))
        apply_automated_review(store, second["id"], second["revision"], task["id"])
        concurrent = Worker(store, w.config, two)
        assert job(store, concurrent.tick())["outputs"] == 1

    one.batch["candidates"] = [candidate()]
    one.hook = overlap
    assert job(store, w.tick())["status"] == "stale"
    one.hook = None
    one.batch["candidates"] = [candidate(action="covered", target="m1")]
    assert job(store, w.tick())["outputs"] == 0
    assert len(library.search(store, "")["items"]) == 1 and w.tick() is None


def test_missing_event_repair_ack_and_same_application_echo(system):
    from omnisignal.workbench.emergence.recovery import repair_events

    store, asset, model, w = system
    with store.db() as db:
        db.execute("DELETE FROM em_events")
    assert repair_events(store) == 1 and repair_events(store) == 0
    mid = generate(system)
    model.batch["candidates"] = []
    library.accept(store, feedback(mid), "desktop:a")
    assert job(store, w.tick())["status"] == "completed"
    library.accept(store, feedback(mid, event_id="echo"), "desktop:a")
    assert w.tick() is None
    with store.db() as db:
        assert db.execute("SELECT count(*) FROM em_echoes").fetchone()[0] == 1
    library.accept(
        store, feedback(mid, event_id="correction", corrects="evt-1", basis="更新后的观察"), "desktop:a"
    )
    w.tick()
    assert [item["basis"] for item in model.calls[-1][0]["opinions"]] == ["更新后的观察"]


@pytest.mark.parametrize("mode,output_limit,input_bytes,timeout", [
    ("shadow", 16000, 512000, 1800), ("live", 4500, 128000, 90), ("off", 4500, 128000, 90),
])
def test_lane_limits_reach_actual_request(monkeypatch, mode, output_limit, input_bytes, timeout):
    import httpx
    from omnisignal.workbench.emergence.model import Qwen

    for name, value in {
        "MODE": mode, "API_KEY": "fake-test-key", "TEXT_AUTHORIZED": "true", "MODEL": "qwen-fixture",
        "MAX_TOKENS": "", "READ_TIMEOUT_SECONDS": "", "DAILY_REQUESTS": "0",
    }.items():
        monkeypatch.setenv("OMNISIGNAL_EMERGENCE_" + name, value)
    cfg = Config.load()
    assert cfg.max_input_bytes == input_bytes and cfg.daily == 0
    assert cfg.max_tokens == output_limit and cfg.read_timeout == timeout

    def respond(req):
        assert json.loads(req.content)["max_tokens"] == output_limit
        assert req.extensions["timeout"]["read"] == timeout
        return httpx.Response(200, json={
            "model": "qwen-fixture", "choices": [{"message": {"content": "{}"}}],
        })

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(**kw, transport=httpx.MockTransport(respond)))
    assert Qwen(cfg).run({}, "test-request")[0] == "{}"
    monkeypatch.setenv("OMNISIGNAL_EMERGENCE_MAX_TOKENS", "8250")
    monkeypatch.setenv("OMNISIGNAL_EMERGENCE_READ_TIMEOUT_SECONDS", "720")
    assert Config.load().max_tokens == 8250 and Config.load().read_timeout == 720


def test_output_stats_separate_modes_protocols_and_incomplete_replies():
    from omnisignal.workbench.emergence.api import output_stats

    def completed_row(n):
        return {"status": "completed", "lane": "shadow", "prompt": "short", "reason": "ok",
                "receipt": {"adapter": "qwen_text", "model": "qwen", "usage": {"completion_tokens": n}}}

    rows = [completed_row(n) for n in range(1, 21)]
    rows.extend([
        completed_row(None), {**completed_row(400), "status": "failed", "reason": "invalid_model_output"},
        {**completed_row(500), "status": "failed", "reason": "output_token_limit"},
        {**completed_row(100), "lane": "live"}, {**completed_row(200), "prompt": "full"},
        {**completed_row(300), "receipt": {"adapter": "injected", "usage": {"completion_tokens": 300}}},
    ])
    short, live, full = output_stats(rows)
    assert (short["samples"], short["mean"], short["p95"], short["truncated"]) == (20, 10.5, 19, 1)
    assert live["mean"] == 100 and full["mean"] == 200


def test_run_readiness_checks_current_binding_without_spending(system, tmp_path, monkeypatch):
    store, asset, model, worker = system
    users = tmp_path / "operators.json"
    users.write_text(json.dumps([
        {"username": role, "role": role, "password_hash": auth.password_hash("p")}
        for role in ("viewer", "operator")
    ]))
    monkeypatch.setenv("OMNISIGNAL_WORKBENCH_USERS_FILE", str(users))
    monkeypatch.setenv("OMNISIGNAL_EMERGENCE_MODE", "shadow")
    monkeypatch.setenv("OMNISIGNAL_EMERGENCE_API_KEY", "private-test-key")
    monkeypatch.setenv("OMNISIGNAL_EMERGENCE_MODEL", "qwen-fixture")
    monkeypatch.setenv("OMNISIGNAL_EMERGENCE_TEXT_AUTHORIZED", "true")
    monkeypatch.setenv("OMNISIGNAL_EMERGENCE_DAILY_REQUESTS", "1")
    monkeypatch.delenv("OMNISIGNAL_EMERGENCE_MAX_TOKENS", raising=False)
    monkeypatch.setenv("OMNISIGNAL_WORKBENCH_DESIGN_SKILLS", "off")
    path = BASE + "/emergence/runs"
    with TestClient(create_app(store.root, start_worker=False)) as client:
        client.post(BASE + "/session", json={"username": "viewer", "password": "p"})
        assert client.get(path).status_code == 403
        client.post(BASE + "/session", json={"username": "operator", "password": "p"})
        reply = client.get(path)
        assert "private-test-key" not in reply.text
        assert reply.json()["readiness"] == {
            "worker_enabled": False, "specialist_enabled": False, "has_material": True,
            "text_configured": True, "daily_limit": 1, "reserved_today": 0, "desktop_read": True,
            "max_tokens": 16000,
        }
        assert reply.json()["requests"] == 0 and reply.json()["recent"] == []
        worker.tick()
        assert client.get(path).json()["readiness"]["reserved_today"] == 1
        store.review(asset["id"], {"expected_revision": asset["revision"], "status": "excluded"}, "op", "operator")
        assert not client.get(path).json()["readiness"]["has_material"]
        assert len(model.calls) == 1


def test_source_redirect_and_old_version_hidden_before_worker_tick(system, tmp_path, monkeypatch):
    store, asset, model, w = system
    mid = generate(system)
    users = tmp_path / "viewer.json"
    users.write_text(
        json.dumps([{"username": "r", "role": "viewer", "password_hash": auth.password_hash("p")}])
    )
    monkeypatch.setenv("OMNISIGNAL_WORKBENCH_USERS_FILE", str(users))
    with TestClient(create_app(store.root, start_worker=False)) as client:
        client.post(BASE + "/session", json={"username": "r", "password": "p"})
        url = BASE + library.read(store, mid)["evidence"][0]["source_path"]
        assert client.get(url, follow_redirects=False).status_code == 303
        store.review(
            asset["id"], {"expected_revision": asset["revision"], "status": "excluded"}, "op", "operator"
        )
        assert client.get(url, follow_redirects=False).status_code == 404
        assert client.get(BASE + "/emergence/methods/" + mid + "?version=1").status_code == 404
        assert not client.get(BASE + "/emergence/methods?q=系列").json()["items"]


def test_explicit_evaluation_reassesses_suspended_method_without_an_automatic_loop(system):
    from omnisignal.workbench.emergence.recovery import evaluate

    store, _, provider, worker = system
    mid = generate(system)
    library.accept(store, feedback(mid), "desktop:test")
    provider.batch["candidates"] = [candidate(action="suspend", target="m1")]
    previous = worker.tick()
    assert job(store, previous)["status"] == "completed"
    assert library.search(store, "")["items"] == [] and worker.tick() is None
    event = evaluate(store, previous, "隔离测试中重评适用条件")
    revised = candidate(action="revise", target="m1")
    revised["applies_when"] = ["只在接触点完整时使用"]
    provider.batch["candidates"] = [revised]
    jid = worker.tick()
    assert json.loads(job(store, jid)["snapshot"])["experiment"] == {"parent_job": previous, "event": event}
    d = library.read(store, mid)
    assert d["version"] == 2 and d["applies_when"] == revised["applies_when"] and worker.tick() is None
