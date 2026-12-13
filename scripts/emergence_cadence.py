"""Offline policy experiment. No worker, database, API keys or model calls.

All times are local minutes from midnight. Each review is already authorized,
substantive, bound to a visible observation, and grouped by design question.
Each comparison is an explicit, untried question with its own frozen inputs.
The replay measures eligibility time, never provider latency or creative quality.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Rhythm:
    quiet_minutes: int
    max_wait_minutes: int
    revisit_minutes: int


PRESETS = {
    "dev": Rhythm(5, 15, 120),
    "daily": Rhythm(30, 90, 360),
    "quiet": Rhythm(120, 240, 1440),
}


@dataclass(frozen=True)
class Review:
    minute: int
    question: str
    evidence: str


@dataclass(frozen=True)
class Opportunity:
    minute: int
    kind: str
    question: str
    inputs: tuple[str, ...]


def replay(rhythm, reviews=(), failures=(), comparisons=(), *, start=480, end=1200):
    """Replay immutable fixtures, using a half-open time window [start, end).

    A real service would persist pending groups and recheck authorization on
    dispatch. This pure function can be rerun with a longer window.
    """
    if not 0 < rhythm.quiet_minutes <= rhythm.max_wait_minutes or rhythm.revisit_minutes <= 0:
        raise ValueError("invalid rhythm")
    pending, seen, jobs = {}, set(), []

    def flush(question):
        due, inputs = pending.pop(question)
        if due < end:
            jobs.append(Opportunity(due, "review", question, tuple(inputs)))

    for event in sorted(reviews, key=lambda e: e.minute):
        key = (event.question, event.evidence)
        if not start <= event.minute < end or key in seen:
            continue
        seen.add(key)
        if event.question in pending and pending[event.question][0] <= event.minute:
            flush(event.question)
        if event.question not in pending:
            pending[event.question] = (event.minute, {})
        _, inputs = pending[event.question]
        inputs[event.evidence] = event.minute
        due = min(next(iter(inputs.values())) + rhythm.max_wait_minutes, event.minute + rhythm.quiet_minutes)
        pending[event.question] = (due, inputs)
    for question in list(pending):
        flush(question)

    # Same application and method version are one counterexample in this fixture.
    seen.clear()
    for failure in sorted(failures, key=lambda e: e.minute):
        key = (failure.question, failure.evidence)
        if start <= failure.minute < end and key not in seen:
            seen.add(key)
            jobs.append(Opportunity(failure.minute, "failure", failure.question, (failure.evidence,)))

    # Revisit only the finite queue of explicitly proposed comparisons. No
    # scheduled call exists once that queue is exhausted.
    unique = dict.fromkeys((q, tuple(sorted(set(refs)))) for q, refs in comparisons)
    slots = range(start + rhythm.revisit_minutes, end, rhythm.revisit_minutes)
    ready = ((q, refs) for q, refs in unique if len(refs) >= 2)
    jobs.extend(Opportunity(t, "compare", q, refs) for t, (q, refs) in zip(slots, ready))
    priority = {"failure": 0, "review": 1, "compare": 2}
    return sorted(jobs, key=lambda job: (job.minute, priority[job.kind]))


def sample(mode, scenario="busy"):
    """Synthetic day. Comparison refs stand for independent source groups."""
    if scenario not in ("busy", "archive", "empty"):
        raise ValueError("invalid scenario")
    reviews = [
        Review(540, "口味区分", "四色罐并排"),
        Review(543, "口味区分", "不同果形"),
        Review(554, "口味区分", "黑白标签"),
        Review(583, "口味区分", "货架遮住下半部"),
        Review(900, "节目排序", "折页展开前后"),
    ]
    failures = [Review(672, "横幅裁切", "旧版应用 A")]
    comparisons = [
        ("票根与地图", ("撕口", "路径")),
        ("书脊与片头", ("拼接", "切镜")),
        ("菜单与导视", ("分栏", "分岔")),
    ]
    return replay(
        PRESETS[mode],
        reviews if scenario == "busy" else (),
        failures if scenario == "busy" else (),
        comparisons if scenario != "empty" else (),
    )


if __name__ == "__main__":
    for mode in PRESETS:
        print(mode)
        for job in sample(mode):
            print(f"  {job.minute//60:02}:{job.minute%60:02}", job.kind, job.question, *job.inputs)
