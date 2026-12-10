from copy import deepcopy

import pytest

from omnisignal.workbench.review import evidence_blocker, review_blocker
from omnisignal.workbench.store import Conflict
from omnisignal.workbench.suggestion_contract import _CLASSIFIED_RESULT, validated_result
from omnisignal.knowledge.taxonomy import TAXONOMY
from test_workbench_auto_editorial import SUGGESTION, setup


@pytest.mark.parametrize(("caveat", "expected"), [
    ("包装材质可能是纸", None),
    ("包装材质可能是纸，但无法确认是否属于广告", "uncertain_subject_or_classification"),
    ("无法识别图片主体", "uncertain_subject_or_classification"),
    ("纸张可能是品牌叙事的象征", "uncertain_decision_evidence"),
])
def test_uncertainty_depends_on_field_and_independent_evidence(caveat, expected):
    clean = deepcopy(SUGGESTION)
    clean["reason"] += caveat
    assert evidence_blocker(clean, clean["taxonomy"], {}, legacy=True) == expected


def test_material_caveat_cannot_stand_in_for_classification_and_brand_needs_independent_evidence():
    clean = deepcopy(SUGGESTION)
    clean["taxonomy"]["note"] = "包装材质可能是纸"
    assert evidence_blocker(clean, clean["taxonomy"], {}, legacy=True) == "uncertain_classification_evidence"
    clean["brand"] = clean["ocr_text"] = "Example"
    assert evidence_blocker(clean, clean["taxonomy"], {}, legacy=False) is None
    assert evidence_blocker(clean, clean["taxonomy"], {"brand": "Different"}, legacy=False) == "brand_evidence_conflict"
    clean["ocr_text"] = ""
    assert evidence_blocker(clean, clean["taxonomy"], {}, legacy=False) == "brand_evidence_unknown"
    assert evidence_blocker(clean, clean["taxonomy"], {"title": "Example 包装设计"}, legacy=False) is None


def test_classified_schema_publishes_same_enum_and_required_fields_as_validator():
    schema = _CLASSIFIED_RESULT.json_schema()
    assert "taxonomy" in schema["required"]
    for group in ("industry", "medium", "task"):
        assert schema["$defs"]["SuggestionTags"]["properties"][group]["items"]["enum"] == list(TAXONOMY[group])
    bad = deepcopy(SUGGESTION)
    bad["taxonomy"]["tags"]["industry"] = ["not-in-vocabulary"]
    with pytest.raises(Conflict) as exc:
        validated_result(bad, require_taxonomy=True)
    assert review_blocker(exc.value, "other") == "result.taxonomy.tags.industry[].enum_invalid"
    assert review_blocker(Conflict("private unrecognized content"), "other") == "other"


def test_shadow_conflict_does_not_block_live_acceptance(setup):
    from test_workbench_auto_editorial import asset, complete
    import json
    store, analysis, auto, provider, _ = setup
    item = asset(store)
    provider.output["brand"] = "Example"
    complete(store, analysis, auto, item)
    assert auto.tick()["reviewed"] == 1
    auto.tick()
    with store.db() as db:
        logs = db.execute("select details from audit where action='review_evidence_shadow_v1' and entity=?", (item["id"],)).fetchall()
    assert len(logs) == 1 and provider.calls == 1
    assert json.loads(logs[0][0])["shadow_evidence_blocker"] == "brand_evidence_unknown"


def test_material_exception_is_only_observed_and_historical_decision_is_sticky(setup):
    import json
    from test_workbench_auto_editorial import asset, complete
    store, analysis, auto, provider, _ = setup
    item = asset(store)
    provider.output["reason"] += "包装材质可能是纸。"
    complete(store, analysis, auto, item)
    for _ in range(2):
        assert auto.tick()["blocked_reasons"]["uncertainty_in_reason"] == 1
    with store.db() as db:
        rows = db.execute("select details from audit where entity=? and action='review_evidence_shadow_v1'", (item["id"],)).fetchall()
    assert len(rows) == 1 and json.loads(rows[0][0])["shadow_evidence_blocker"] is None
    assert store.asset(item["id"])["status"] == "pending" and provider.calls == 1
