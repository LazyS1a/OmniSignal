from copy import deepcopy

import pytest

from omnisignal.workbench.review import evidence_blocker, review_blocker
from omnisignal.workbench.store import Conflict
from omnisignal.workbench.suggestion_contract import _CLASSIFIED_RESULT, validated_result
from omnisignal.knowledge.taxonomy import TAXONOMY
from test_workbench_auto_editorial import SUGGESTION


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
    assert evidence_blocker(clean, clean["taxonomy"], {}, legacy=False) == "unsupported_brand_identity"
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

