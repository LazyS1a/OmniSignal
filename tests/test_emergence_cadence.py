from pathlib import Path

import pytest


@pytest.fixture
def policy(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import emergence_cadence

    return emergence_cadence


@pytest.mark.parametrize("mode,count,archive,first", [
    ("dev", 8, 3, 548), ("daily", 4, 1, 613), ("quiet", 3, 0, 703),
])
def test_workday(policy, mode, count, archive, first):
    day = policy.sample(mode)
    assert len(day) == count
    assert len(policy.sample(mode, "archive")) == archive
    assert not policy.sample(mode, "empty")
    assert next(j.minute for j in day if j.kind == "review") == first
    assert [j.minute for j in day if j.kind == "failure"] == [672]
    assert sum(len(j.inputs) for j in day if j.kind == "review") == 5


def test_deadline_and_independent_questions(policy):
    events = [policy.Review(t, "a", str(t)) for t in (480, 484, 488, 492, 495)]
    events += [policy.Review(481, "b", "x"), policy.Review(484, "b", "x")]
    jobs = policy.replay(policy.PRESETS["dev"], reversed(events))
    assert [(j.question, j.minute, len(j.inputs)) for j in jobs] == [
        ("b", 486, 1), ("a", 495, 4), ("a", 500, 1)
    ]


def test_no_unbounded_or_duplicate_comparisons(policy):
    pairs = [("q", ("one", "one")), ("q", ("a", "b")), ("q", ("b", "a"))]
    failures = [policy.Review(600, "m1", "app")] * 2
    jobs = policy.replay(policy.PRESETS["dev"], failures=failures, comparisons=pairs)
    assert [(j.minute, j.kind) for j in jobs] == [(600, "failure"), (600, "compare")]


def test_window_end_excluded(policy):
    events = [policy.Review(1195, "q", "one")]
    assert not policy.replay(policy.PRESETS["dev"], reviews=events)
    assert policy.replay(policy.PRESETS["dev"], reviews=events, end=1201)[0].minute == 1200
