import json
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from omnisignal.workbench.emergence.exploration import ExplorationQwen, explore, parse
from omnisignal.workbench.emergence.model import ProviderError
from omnisignal.workbench.emergence.research_schedule import next_round


@pytest.fixture
def sample():
    snapshot = {
        "prompt": {"trigger": "review", "materials": [{"known": "在角落放小标记"}]},
        "observations": {"o1.1": {"text": "三条平行线"}, "o2.1": {"text": "边角留有半圆形缺口"}},
    }
    data = {
        "question": {"ref": "o2.1", "text": "缺口能充当页码吗？", "missing": "缺口 重复"},
        "idea": {"cue": "半圆形缺口", "bridge": "像翻页时的指槽", "move": "每页下移一个缺口",
                 "test": "画四页缩略图", "failure": "顺序无法辨认"},
    }
    return snapshot, data


def test_speculation_is_never_a_method(sample):
    snapshot, data = sample
    result = parse(json.dumps(data), snapshot)
    assert result["idea"]["status"] == "speculative"
    assert result["idea"]["ref"] == "o2.1"
    assert result["candidates"] == []


@pytest.mark.parametrize("bad", [{"cue": "三条平行线"}, {"test": ""}, {"failure": None},
                                 {"move": "在角落放小标记"}, {"bridge": "https://example.org"}])
def test_keep_question_even_when_idea_is_unusable(sample, bad):
    snapshot, data = sample
    data["idea"].update(bad)
    result = parse(json.dumps(data), snapshot)
    assert not result["idea"] and result["idea_rejected"]
    assert result["question"] == data["question"]


def test_counterexample_must_link_to_new_work(sample):
    snapshot, _ = sample
    snapshot["prompt"]["trigger"] = "revisit"
    review = dict(ref="o2.1", cue="半圆形缺口", verdict="challenge", reason="重复后也可能像装订孔")
    assert parse(json.dumps(review), snapshot)["verdict"] == "challenge"
    for bad in [dict(ref="o1.1", cue="三条平行线"), dict(verdict="confirmed")]:
        with pytest.raises(ValueError):
            parse(json.dumps({**review, **bad}), snapshot)


def test_transport_error_keeps_category_without_message(monkeypatch, sample):
    snapshot, _ = sample
    monkeypatch.setenv("OMNISIGNAL_WORKBENCH_MODEL_API_KEY", "test")
    monkeypatch.setenv("OMNISIGNAL_EMERGENCE_TEXT_AUTHORIZED", "true")
    provider = ExplorationQwen(SimpleNamespace(endpoint="https://example.org", model="qwen-test",
                                               max_tokens=500, read_timeout=10))
    client = Mock(side_effect=httpx.ReadTimeout("private message"))
    monkeypatch.setattr(httpx, "Client", client)
    state, receipt, thought = explore(provider, snapshot, "one")
    assert state == "unknown" and thought is None and client.call_count == 1
    assert receipt["transport"] == "ReadTimeout" and "private" not in str(receipt)


def test_preserve_http_status_and_usage(sample):
    snapshot, _ = sample
    provider = Mock()
    provider.run.side_effect = ProviderError("provider_http_503", True)
    state, receipt, _ = explore(provider, snapshot, "one")
    assert state == "unknown" and receipt["error_code"] == "provider_http_503"
    provider.run.side_effect = None
    for response, expected in [({}, "format_failed"), ({"finish_reason": "length"}, "token_limit")]:
        provider.run.return_value = ("", dict(response, usage={"total_tokens": 11}))
        state, receipt, thought = explore(provider, snapshot, "two")
        assert state == expected and not thought and receipt["usage"]["total_tokens"] == 11


def slot(rows, timestamp, **kwargs):
    return next_round(rows, timestamp, due=12, max_rounds=3, max_calls=5, **kwargs)


def test_skip_uncertain_compare_and_orphaned_ask_without_replay():
    rows = [dict(phase="ask", state="complete", started=0), dict(phase="compare", state="unknown", started=10)]
    assert slot(rows, 309) is None
    assert slot(rows, 310) == 2
    assert slot(rows, 310, spacing=1800) is None
    rows.append(dict(phase="ask", state="reserved", started=310))
    assert slot(rows, 909) is None
    assert slot(rows, 910) == 3
    rows.append(dict(phase="ask", state="complete", started=910))
    assert slot(rows, 9999) is None
    assert slot(rows[:2] + rows[1:2] * 3, 9999) is None


def test_authorization_failure_stops_day_only():
    assert slot([dict(phase="ask", state="provider_http_403", started=0)], 7200) is None
    assert slot([], 0) == 1

def test_grounded_excerpt_comes_from_source_and_ignores_invented_modifiers(sample):
    snapshot, data = sample
    data["idea"]["cue"] = "发光的半圆形缺口"
    result = parse(json.dumps(data), snapshot)
    assert result["idea"]["quote"] == snapshot["observations"]["o2.1"]["text"]
    assert "发光" not in json.dumps(result, ensure_ascii=False)
    data["idea"]["cue"] = "发光的画面"
    snapshot["observations"]["o2.1"]["text"] += "的画面"
    assert parse(json.dumps(data), snapshot)["idea"] is None
