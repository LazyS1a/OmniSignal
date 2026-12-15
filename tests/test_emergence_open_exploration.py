import json
import re
from unittest.mock import Mock

import pytest

from omnisignal.workbench.emergence import open_exploration as open_ideas
from omnisignal.workbench.emergence.model import ProviderError

MATERIALS = [
    dict(obs=[("a", "页边有半圆形缺口"), ("b", "文字占一行")], medium=["book"], known="按页裁切"),
    dict(obs=[("c", "封面有交错的弧线"), ("d", "书脊上有金色圆点")], medium=["book"], known="同色叠印"),
]
ANSWER = dict(cue="半圆形缺口", move="沿页边把缺口逐页放大", bridge="想起月相的盈亏",
              question="缺口能指示阅读进度吗？", missing="月相 裁切", test="画四页缩略图", failure="分不清先后顺序")


def read(snapshot, **changes):
    return open_ideas.parse(json.dumps({**ANSWER, **changes}), snapshot)


def test_no_example_answers_or_model_visible_position_labels():
    provider = object.__new__(open_ideas.OpenQwen)
    orders, choices, positions = set(), set(), set()
    for seed in range(24):
        snap = open_ideas.prepare(MATERIALS, seed)
        result = read(snap, ref="o2.1")
        assert result["idea"]["ref"] == result["question"]["ref"] == "o1.1"
        assert result["idea"]["status"] == "speculative" and result["candidates"] == []
        assert result["idea"]["quote"] == ANSWER["cue"]
        positions.add((result["idea"]["material_position"], result["idea"]["observation_position"]))
        review = open_ideas.prepare([MATERIALS[1]], seed, question=result["question"], idea=result["idea"])
        for current in (snap, review):
            system = provider._system_prompt(current["prompt"])
            assert not re.search(r"o\d+\.\d+", system + json.dumps(current["prompt"]))
            assert all(word not in system for word in ("extend", "challenge", "unrelated"))
        orders.add(snap["prompt"]["materials"][0]["known"])
        choices.add(tuple(review["prompt"]["verdict_options"]))
    assert len(orders) == 2 and len(choices) == 6 and len(positions) == 4


@pytest.mark.parametrize("cue,kind", [("褶皱", "unmatched"), (None, "missing"), ("画面", "missing"),
                                      ("书脊上有金色圆点但消失了", "unmatched")])
def test_unmatched_idea_is_saved_separately_without_false_evidence(cue, kind):
    result = read(open_ideas.prepare(MATERIALS, 1), cue=cue)
    assert result["question"]["ref"] is None
    idea = result["idea"]
    assert idea["status"] == "draft" and idea["evidence"] == kind
    assert idea["move"] == ANSWER["move"] and "ref" not in idea and "quote" not in idea
    assert result["candidates"] == []


def test_ambiguous_and_incomplete_are_not_ready():
    snap = open_ideas.prepare(MATERIALS + MATERIALS, 3)
    result = read(snap, question=None, test=None, failure=["bad"])
    assert result["question"] is None
    assert result["idea"]["evidence"] == "ambiguous"
    assert set(result["idea"]["needs"]) == {"test", "failure", "evidence"}
    assert read(snap, move="按页裁切")["idea"]["status"] == "draft"
    assert read(snap, move=None)["idea"] is None


def test_ignore_untrusted_fields_and_recover_fenced_json():
    snap = open_ideas.prepare(MATERIALS, 2)
    nested = {"question": {"text": ANSWER["question"]}, "idea": {"move": ANSWER["move"]}}
    result = open_ideas.parse("```json\n" + json.dumps(nested) + "\n```", snap)
    assert result["idea"]["status"] == "draft" and result["question"]["text"]
    result = read(snap, move="https://example.invalid/", candidates=[ANSWER], secret="discard")
    assert result["question"] and not result["idea"] and not result["candidates"]
    assert "discard" not in str(result)


@pytest.mark.parametrize("verdict", ["extend", "challenge", "unrelated", "confirmed", None])
def test_review_can_disagree_or_abstain_and_never_borrows_prior_observations(verdict):
    ask = read(open_ideas.prepare(MATERIALS, 2))
    review = open_ideas.prepare([MATERIALS[1]], 3, question=ask["question"], idea=ask["idea"])
    result = read(review, verdict=verdict, reason="新线条可作为刻度", next_move="用弧线连续计数")
    assert result["verdict"] == (verdict if verdict in ("extend", "challenge", "unrelated") else "unclassified")
    assert result["evidence"] == "unmatched" and "quote" not in result and not result["candidates"]
    assert read(review, cue="交错的弧线", verdict=verdict, reason="弧线有刻度感")["evidence"] == "linked"


def test_no_silent_retry_or_raw_error_leak():
    snap = open_ideas.prepare(MATERIALS, 42)
    provider = Mock()
    provider.run.side_effect = [
        ProviderError("provider_http_504", True),
        ("", {"finish_reason": "length", "usage": {"total_tokens": 21}}),
        ("private", {"usage": {"total_tokens": 22}}),
        ("{}", {}),
    ]
    for index, expected in enumerate(("unknown", "token_limit", "format_failed", "format_failed")):
        state, receipt, result = open_ideas.explore(provider, snap, str(index))
        assert state == expected and result is None and "private" not in str(receipt)
        assert receipt["protocol"] == "ideas-v3"
        if index in (1, 2):
            assert receipt["usage"]["total_tokens"] == 20 + index
        if index in (2, 3):
            assert receipt["format_error"] == ("invalid_json" if index == 2 else "no_usable_content")
    assert provider.run.call_count == 4
