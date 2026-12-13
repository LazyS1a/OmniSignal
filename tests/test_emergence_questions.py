"""Real storage, editorial events, job reservation, API and mocked model replies."""
from dataclasses import replace
import json
from threading import Event

import httpx
import pytest
from fastapi.testclient import TestClient

from omnisignal.workbench import auth
from omnisignal.workbench.app import BASE, create_app
from omnisignal.workbench.emergence import library, questions
from omnisignal.workbench.emergence.model import Qwen, REVISIT_VERSION, REVISIT_PROMPT
from omnisignal.workbench.emergence.worker import InvalidResult, Worker, validate
from omnisignal.workbench.review import apply_automated_review
from omnisignal.workbench.store import Store
from test_emergence import candidate, discovery, job, system
from test_workbench_design_skills import completed, envelope
from test_workbench_local_agent_leases import image


def ask():
    return {"reason": "正面图不足以判断", "candidates": [], "question": {
        "ref": "o1.1", "text": "遮挡主色后，如何靠轮廓分辨口味？", "missing": "货架遮挡后的轮廓",
    }}


def add(store, first, number=2, *, related=True):
    asset = store.import_asset({
        "source_id": "potw", "title": f"合成货架图 {number}",
        "source_url": f"https://example.invalid/fixture-{number}",
    }, image(number))
    asset = store.review(asset["id"], {
        "expected_revision": asset["revision"], "permissions": first["permissions"], "permission_note": "自制测试",
    }, "test", "admin")
    output = envelope()
    if related:
        output["result"]["design"]["composition"] = f"第{number}排货架遮挡下部，顶部露出切角轮廓。"
    *_, task, _ = completed((store, asset), output)
    return apply_automated_review(store, asset["id"], asset["revision"], task["id"])


def read(store, desktop=False):
    with store.db() as db:
        return list(questions.recent(db, desktop=desktop))


def remove(store, asset):
    store.review(asset["id"], {"expected_revision": asset["revision"], "status": "excluded"}, "op", "operator")


def test_restart_new_evidence_short_protocol_and_exact_two_sources(system, monkeypatch):
    store, first, _, worker = system
    monkeypatch.setenv("OMNISIGNAL_EMERGENCE_API_KEY", "fixture")
    monkeypatch.setenv("OMNISIGNAL_EMERGENCE_TEXT_AUTHORIZED", "true")
    calls = []

    def respond(request):
        prompt, message = json.loads(request.content)["messages"]
        data = json.loads(message["content"])
        calls.append(data["trigger"])
        if data["trigger"] == "review":
            reply = ask()
        else:
            assert prompt["content"] == REVISIT_PROMPT
            assert data["question"]["text"] == ask()["question"]["text"]
            original = next(m for m in data["materials"] if m["selection"] == "original")
            assert original["observations"][0]["ref"] == data["question"]["ref"]
            new = next(m for m in data["materials"] if m["selection"] == "new_evidence")
            reply = discovery()
            reply["candidates"][0].update(ref=data["question"]["ref"], new_ref=new["observations"][1]["ref"])
        return httpx.Response(200, json={"model": "qwen-test", "choices": [{"message": {
            "content": json.dumps(reply, ensure_ascii=False)}}]})

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(**kw, transport=httpx.MockTransport(respond)))
    origin = Worker(store, worker.config).tick()
    assert job(store, origin)["outputs"] == 0
    question, = read(store)
    assert question["state"] == "waiting" and question["origin"] == origin
    restarted = Worker(Store(store.root), worker.config)
    assert restarted.tick() is None
    other = add(store, first)
    answer = job(store, restarted.tick())
    assert json.loads(answer["config"])["prompt"] == REVISIT_VERSION
    assert answer["outputs"] == 1
    item, = read(store, desktop=True)
    assert item["id"] == question["id"] and item["state"] == "proposed"
    assert "轮廓" in item["last"]["matches"]
    assert "job" not in item["last"] and "origin" not in item
    doc = library.read(store, item["answer"]["method_id"])
    assert doc["validation"] == "hypothesis"
    assert [e["asset_id"] for e in doc["evidence"]] == [first["id"], other["id"]]
    assert restarted.tick() is None and calls == ["review", "revisit"]
    remove(store, other)
    redacted, = read(store, desktop=True)
    assert not redacted["last"] and not redacted["answer"]
    model = system[2]
    restarted.provider = model
    restarted.tick()  # Reassess the remaining dependencies after withdrawal.
    add(store, first, 3)
    restarted.tick()
    assert model.calls[-1][0]["trigger"] == "revisit"
    remove(store, first)
    assert read(store) == []


def test_no_answer_then_another_image_and_duplicate_event(system):
    store, first, model, worker = system
    model.batch = ask()
    worker.tick()
    model.batch = {"reason": "仍看不清", "candidates": []}
    other = add(store, first)
    assert job(store, worker.tick())["outputs"] == 0
    item, = read(store)
    assert item["state"] == "waiting" and item["last"]["reason"] == "仍看不清"
    with store.db() as db:
        db.execute("INSERT INTO em_events(kind,ref,revision) VALUES('review',?,?)",
                   (other["id"], other["revision"]))
    worker.tick()
    add(store, first, 3)
    worker.tick()
    assert [p["trigger"] for p, _ in model.calls] == ["review", "revisit", "revisit"]
    assert worker.tick() is None


def test_revisit_rejects_new_observation_presented_as_old_method(system):
    store, first, model, worker = system
    model.batch = ask()
    worker.tick()
    add(store, first)
    model.batch = {"reason": "未补足对照", "candidates": []}
    snap = json.loads(job(store, worker.tick())["snapshot"])
    new = next(m for m in snap["prompt"]["materials"] if m["selection"] == "new_evidence")
    reply = discovery()
    reply["candidates"][0].update(
        ref=snap["prompt"]["question"]["ref"],
        new_ref=new["observations"][1]["ref"], known_before=new["observations"][1]["text"],
    )
    with pytest.raises(InvalidResult):
        validate(json.dumps(reply), snap, protocol=REVISIT_VERSION)
    assert read(store)[0]["state"] == "waiting"


def test_desktop_translates_snapshot_aliases_without_guessing():
    snap = {"observations": {"o2.1": {"binding": {"asset": "a"}}, "o1.1": {"binding": {"asset": "b"}}},
            "revisit": {"new_asset": "b"}}
    assert questions.comparison_text("原问题 missing 要求对照，o2.1 与新图 o1.1 仍有差别。", snap) == (
        "原问题要求对照，原作 与新图 仍有差别。"
    )


def test_new_image_arrives_during_inference_even_if_batched(system):
    store, first, provider, worker = system
    provider.batch = ask()
    provider.hook = lambda: add(store, first)
    worker.tick()
    provider.hook = None
    with store.db() as db:
        db.execute("""INSERT INTO em_processed SELECT id,'live','batched',NULL FROM em_events
                      WHERE kind='review' AND ref!=?""", (first["id"],))
    provider.batch = {"reason": "线索不足", "candidates": []}
    assert worker.tick()
    assert provider.calls[-1][0]["trigger"] == "revisit"
    assert worker.tick() is None


def test_unrelated_image_title_does_not_wake_old_question(system):
    store, first, provider, worker = system
    provider.batch = ask()
    worker.tick()
    add(store, first, related=False)
    provider.batch = {"reason": "无问题", "candidates": []}
    worker.tick()
    assert provider.calls[-1][0]["trigger"] == "review"
    assert read(store)[0]["last"] is None and worker.tick() is None


def test_wake_waits_for_budget_then_runs_from_background_thread(system):
    store, first, provider, worker = system
    provider.batch = ask()
    worker.tick()
    add(store, first)
    blocked = Worker(store, replace(worker.config, daily=1), provider).tick()
    assert job(store, blocked)["reason"] == "daily_budget" and len(provider.calls) == 1
    assert read(store)[0]["state"] == "blocked"
    provider.batch = {"reason": "还缺少另一张对照", "candidates": []}
    started = Event()
    provider.hook = started.set
    worker.start()
    try:
        assert started.wait(5)
    finally:
        worker.stop()
    assert job(store, blocked)["status"] == "completed"
    assert provider.calls[-1][0]["trigger"] == "revisit"
    assert worker.tick() is None


@pytest.mark.parametrize("wrong", ["one", "old_only", "another_question"])
def test_revisit_needs_both_sources_and_cannot_self_trigger(system, wrong):
    store, first, provider, worker = system
    provider.batch = ask()
    worker.tick()
    add(store, first)
    provider.batch = {"reason": "无效候选", "candidates": [candidate()]}
    if wrong == "another_question":
        provider.batch = ask()
    elif wrong == "old_only":
        provider.batch["candidates"][0]["evidence_refs"].append({"ref": "o1.2", "claim": "同一张图"})
    assert job(store, worker.tick())["reason"] == "invalid_model_output"
    assert len(read(store)) == 1 and not library.search(store, "")["items"]
    assert worker.tick() is None


def test_withdrawal_during_revisit_cannot_commit(system):
    store, first, provider, worker = system
    provider.batch = ask()
    worker.tick()
    add(store, first)
    provider.batch = {"reason": "不应可读", "candidates": []}
    provider.hook = lambda: remove(store, first)
    assert job(store, worker.tick())["status"] == "stale"
    assert not read(store)


@pytest.mark.parametrize("bad", ["bad_ref", "missing", "two"])
def test_reject_ungrounded_questions(system, bad):
    store, first, provider, worker = system
    provider.batch = ask()
    if bad == "bad_ref":
        provider.batch["question"]["ref"] = "o5.1"
    elif bad == "missing":
        provider.batch["question"]["missing"] = ""
    else:
        provider.batch["question"] = [provider.batch["question"]] * 2
    assert job(store, worker.tick())["reason"] == "invalid_model_output" and not read(store)


def test_question_service_is_read_only_and_lanes_stay_separate(system, tmp_path, monkeypatch):
    store, first, provider, worker = system
    users = tmp_path / "users.json"
    users.write_text(json.dumps([{"username": "op", "role": "operator", "password_hash": auth.password_hash("p")}]))
    monkeypatch.setenv("OMNISIGNAL_WORKBENCH_USERS_FILE", str(users))
    provider.batch = ask()
    Worker(store, replace(worker.config, lane="shadow"), provider).tick()
    path = BASE + "/emergence/questions"
    with TestClient(create_app(store.root, start_worker=False)) as client:
        assert client.get(path).status_code == 401
        client.post(BASE + "/session", json={"username": "op", "password": "p"})
        assert not client.get(path).json()["items"]
        assert client.get(BASE + "/emergence/runs").json()["questions"][0]["lane"] == "shadow"
        worker.tick()
        live, = client.get(path, params={"q": "轮廓"}).json()["items"]
        assert live["text"] == ask()["question"]["text"]
        assert not client.get(path, params={"q": "叶片"}).json()["items"]
        monkeypatch.setenv("OMNISIGNAL_EMERGENCE_DESKTOP_READ", "false")
        assert not client.get(path).json()["items"]
        assert len(provider.calls) == 2


def test_generic_colour_and_sharpness_alone_do_not_wake():
    assert not questions.overlap({"missing": "清晰的颜色变化"},
                                 {"observations": [{"text": "清晰的图案与文字颜色"}]},
                                 {"observations": {}})


@pytest.mark.parametrize("missing", [False, True])
def test_legacy_card_needs_explicit_current_supplement(tmp_path, monkeypatch, missing):
    from omnisignal.workbench.emergence.inputs import material
    from omnisignal.workbench.emergence.supplements import approve
    from omnisignal.workbench.store import Conflict, Store

    monkeypatch.setenv("OMNISIGNAL_WORKBENCH_MODEL_DAILY_REQUEST_LIMIT", "20")
    store = Store(tmp_path / "trial")
    asset = store.import_asset({"title": "测试包装", "source_url": "https://example.invalid/test"}, image(1))
    aid = asset["id"]
    design = {key: {"text": text, "kind": "visual_observation" if not missing and index < 5 else "analysis_inference"}
              for index, (key, text) in enumerate(envelope()["result"]["design"].items())}
    asset = store.review(aid, {"expected_revision": 1, "status": "accepted", "kind": "reference",
                              "permissions": {"analysis": "allowed", "display": "allowed", "export": "unknown"},
                              "permission_note": "自制测试", "reviewed_analysis": {
                                  "summary_zh": "绿色包装", "design": design}}, "editor", "admin")
    *_, task, _ = completed((store, asset))
    with store.db() as db:
        assert material(db, aid) is None
        digest = db.execute("SELECT details_sha256 FROM analysis_jobs WHERE id=?", (task["id"],)).fetchone()[0]
    args = store, aid, asset["revision"], task["id"]
    with pytest.raises(Conflict):
        approve(*args, "0" * 64, actor="test")
    assert approve(*args, digest, actor="test")
    assert not approve(*args, digest, actor="test")
    assert store.asset(aid)["reviewed_analysis"] == asset["reviewed_analysis"]
    with store.db() as db:
        assert material(db, aid)["binding"]["job"] == task["id"]
        db.execute("UPDATE analysis_details SET document='{}'")
        assert material(db, aid) is None
    remove(store, asset)
    with store.db() as db:
        assert not db.execute("SELECT * FROM em_supplements").fetchall()
        assert db.execute("SELECT count(*) FROM em_events WHERE kind='invalidated'").fetchone()[0] == 1
        assert material(db, aid) is None
