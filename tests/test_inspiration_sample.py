import copy
import json

import pytest

from omnisignal.workbench.inspiration_sample import SAMPLE, distill, preview
from test_project_foundation_integration import BASE, env


def test_replay_decides_per_mechanism_and_remains_stable():
    report = preview()
    colour, fruit = report["methods"]
    assert [e["carrier"] for e in colour["evidence"]] == ["斜纹", "罐面底色"]
    assert [e["image_id"] for e in fruit["evidence"]] == ["island-range"]
    actions = [[c["action"] for c in row["changes"]] for row in report["decisions"]]
    assert actions == [["new"], ["strengthen", "new"], ["archive", "archive"], ["archive", "archive"], ["archive"]]
    assert report == preview(",".join(reversed(report["selected"])) + ",mave-range")
    assert preview("island-grape,island-pineapple")["methods"][0]["evidence"][1]["image_id"] == "island-pineapple"
    assert not preview("island-grape")["methods"]
    assert not preview("island-wordmark")["methods"]
    assert not preview("")["methods"]
    with pytest.raises(ValueError):
        preview("not-in-sample")


def test_only_selected_same_work_images_can_supply_missing_comparison():
    grape, pineapple = json.loads(SAMPLE.read_text(encoding="utf-8"))["images"][2:4]
    assert distill([grape, {**pineapple, "work": "another-work"}])[0] == []
    assert distill([grape, {**pineapple, "sha256": grape["sha256"]}])[0] == []
    assert distill([grape, {**pineapple, "anchor": "another-anchor"}])[0] == []
    methods, decisions = distill([grape, pineapple])
    assert all(change["evidence_ids"] == [grape["id"], pineapple["id"]] for change in decisions[0]["changes"])
    assert all(len(m["evidence"]) == 2 for m in methods)


def test_project_coverage_and_wording_do_not_change_novelty():
    images = json.loads(SAMPLE.read_text(encoding="utf-8"))["images"]
    partial_series = {**images[0], "coverage_state": "partial"}
    complete_sketch = {**images[-1], "coverage_state": "snapshot_complete"}
    paraphrase = {**partial_series, "id": "alternate", "sha256": "1" * 64, "observation": "另一角度的同一组斜纹罐。"}
    methods, decisions = distill([partial_series, paraphrase, complete_sketch])
    assert len(methods) == 1 and len(methods[0]["evidence"]) == 1
    assert [row["changes"][0]["action"] for row in decisions] == ["new", "archive", "archive"]
    # A failed or missing annotation is an error distinct from a successfully reviewed empty sketch.
    broken = copy.copy(complete_sketch)
    del broken["carriers"]
    with pytest.raises(KeyError):
        distill([broken])


def test_preview_api_is_read_only_and_available_with_reader_session(env):
    _, client, _ = env
    client.post(BASE + "/session", json={"username": "viewer", "password": "fixture-password"})
    path = BASE + "/inspiration-sample"
    result = client.get(path)
    assert result.status_code == 200 and result.json() == preview()
    assert client.get(path, params={"images": ""}).json()["selected"] == []
    assert client.get(path, params={"images": "unknown"}).status_code == 422
    client.cookies.clear()
    assert client.get(path).status_code == 401


def test_keyword_search_baseline_on_the_same_sample_titles(env):
    # Baseline exercises the real asset search over this pilot's metadata.
    # The local images are fixture bytes; only brand/title/OCR enter keyword search.
    from test_workbench_local_agent_leases import image

    app, _, _ = env
    store = app.state.store
    report = preview()
    for index, frame in enumerate(report["images"], start=1):
        work = report["works"][frame["work"]]
        store.import_asset({"title": frame["title"], "brand": work["title"], "source_url": work["url"]},
                           image(index), "fixture")
    assert store.list_assets(status="all", q="Island Sip")["total"] == 4
    assert store.list_assets(status="all", q=report["question"])["total"] == 0
