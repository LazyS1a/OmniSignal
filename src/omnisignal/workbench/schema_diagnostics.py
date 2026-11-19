"""Allowlisted schema failure metadata, never model values or exception details."""
from __future__ import annotations

import json

from .suggestion_contract import DESIGN_FIELDS, GROUPS, RESULT_FIELDS, SuggestionError, validated_result

# These strings are application-owned validator messages. Unknown messages and
# dynamic KeyError/TypeError text must never cross into the stored diagnostic.
_MESSAGES = {
    "模型返回字段不完整或包含不支持字段": ("result_fields", "result"),
    "模型返回缺少逐图分类": ("taxonomy_missing", "result.taxonomy"),
    "模型返回缺少八项设计分析": ("design_missing", "result.design"),
    "模型返回的设计分析字段无效": ("design_fields", "result.design"),
    "模型返回的广告分类无效": ("purposes_invalid", "result.purposes"),
    "模型返回的素材类型无效": ("kind_invalid", "result.kind"),
    "模型返回文字无效或过长": ("result_text_invalid", "result"),
    "模型返回缺少判断依据": ("reason_missing", "result.reason"),
    "广告建议缺少传播目的": ("advertisement_purpose_missing", "result.purposes"),
    "模型分类必须且仅包含 tags 和 note": ("taxonomy_fields", "result.taxonomy"),
    "模型分类分组无效": ("taxonomy_groups", "result.taxonomy.tags"),
    "模型分类不在当前字典中或包含重复标签": ("taxonomy_labels", "result.taxonomy.tags"),
    "模型分类需要逐图依据": ("taxonomy_evidence", "result.taxonomy.note"),
    "专项分析响应必须为对象": ("envelope_type", "response"),
    "专项分析响应缺少结果或详情": ("envelope_fields", "response"),
    "专项分析结果字段缺失或包含额外字段": ("result_fields", "result"),
    "专项分析详情必须为对象": ("details_type", "details"),
    "专项分析详情字段无效": ("details_fields", "details"),
    "专项分析规则无效": ("profile_invalid", "details.profile"),
    "专项分析文字无效": ("details_text_invalid", "details"),
    "专项分析列表无效": ("details_list_invalid", "details"),
    "专项分析需五项图像观察": ("observations_count", "details.observations"),
    "图像观察字段无效": ("observation_fields", "details.observations[]"),
    "精简图像观察字段无效": ("compact_observation_fields", "details.observations[]"),
    "图像观察标识无效": ("observation_id", "details.observations[].id"),
    "图像观察维度无效": ("observation_field", "details.observations[].field"),
    "观察与旧协议投影不一致": ("observation_projection", "details.observations[].text"),
    "来源陈述字段无效": ("source_statement_fields", "details.source_statements[]"),
    "来源引文不在当前来源资料内": ("source_quote_unbound", "details.source_statements[].source_quote"),
    "专项分析需三项分析推断": ("inferences_count", "details.inferences"),
    "分析推断字段无效": ("inference_fields", "details.inferences[]"),
    "精简分析推断字段无效": ("compact_inference_fields", "details.inferences[]"),
    "分析推断维度无效": ("inference_field", "details.inferences[].field"),
    "推断与旧协议投影不一致": ("inference_projection", "details.inferences[].text"),
    "专项分析引用缺失或指向不存在的观察": ("evidence_reference", "details.evidence_ids"),
    "灵感卡字段无效": ("card_fields", "details.inspiration_card"),
    "精简灵感卡字段无效": ("compact_card_fields", "details.inspiration_card"),
    "灵感卡与分析依据不一致": ("card_projection", "details.inspiration_card"),
    "内容自查字段无效": ("self_check_fields", "details.self_check[]"),
}
_FALLBACKS = {
    "response": ("response_shape_invalid", "response"),
    "result": ("result_validation_failed", "result"),
    "details": ("details_validation_failed", "details"),
}
_ALLOWED = set(_MESSAGES.values()) | set(_FALLBACKS.values())


# Paths are application constants: never concatenate an untrusted key or index.
_FIELD_PATHS = frozenset(
    ["result", "result.design", "result.taxonomy", "result.taxonomy.tags", "result.taxonomy.note"]
    + ["result." + field for field in RESULT_FIELDS]
    + ["result.design." + field for field in DESIGN_FIELDS]
    + ["result.taxonomy.tags." + group for group in GROUPS]
)
_OBJECT_PATHS = frozenset(("result", "result.design", "result.taxonomy", "result.taxonomy.tags"))
_TEXT_PATHS = frozenset(["result." + field for field in ("reason", "description", "ocr_text", "brand")]
    + ["result.design." + field for field in DESIGN_FIELDS] + ["result.taxonomy.note"])
_LIST_PATHS = frozenset(["result.purposes"] + ["result.taxonomy.tags." + group for group in GROUPS])
_ITEM_PATHS = frozenset(path + "[]" for path in _LIST_PATHS)
_ALLOWED |= (
    {("field_missing", path) for path in _FIELD_PATHS - {"result"}}
    | {("field_type", path) for path in _FIELD_PATHS | _ITEM_PATHS}
    | {("unexpected_fields", path) for path in _OBJECT_PATHS}
    | {("length_exceeded", path) for path in _TEXT_PATHS | _LIST_PATHS}
    | {("enum_invalid", path) for path in _ITEM_PATHS | {"result.kind"}}
    | {("duplicate_values", path) for path in _LIST_PATHS}
    | {("blank_text", path) for path in {"result.reason", "result.taxonomy.note"}}
    | {("business_constraint", "result.purposes")}
)


def legacy_result_diagnostic(value, *, require_taxonomy=False):
    """Read a caught failure or validate an offline sample with the same contract."""
    if isinstance(value, SuggestionError):
        return safe_diagnostic(value.diagnostic)
    try:
        validated_result(value, require_taxonomy=require_taxonomy)
    except SuggestionError as error:
        return safe_diagnostic(error.diagnostic)
    return None


def schema_diagnostic(error=None, *, stage="result"):
    # Only exact fixed application messages may supply a more specific code.
    pair = _MESSAGES.get(str(error)) if error is not None else None
    code, path = pair or _FALLBACKS.get(stage, _FALLBACKS["result"])
    return {"code": code, "path": path}


_EXPECTED_TYPES = {**{path: "object" for path in _OBJECT_PATHS},
                   **{path: "array" for path in _LIST_PATHS},
                   **{path: "string" for path in _TEXT_PATHS | _ITEM_PATHS | {"result.kind"}}}
_JSON_TYPES = frozenset(("object", "array", "string", "null", "boolean", "number", "other"))


def _json_type(value):
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    for cls, name in ((str, "string"), (dict, "object"), (list, "array"), (int, "number"), (float, "number")):
        if isinstance(value, cls):
            return name
    return "other"


def with_type_diagnostic(issue, result):
    """Enrich a known failure with static types only; never retain model values."""
    safe = safe_diagnostic(issue)
    if safe is None or safe["code"] != "field_type" or safe["path"] not in _EXPECTED_TYPES:
        return issue
    path = safe["path"]
    value = result
    for key in path.removesuffix("[]").split(".")[1:]:
        if not isinstance(value, dict) or key not in value:
            return safe
        value = value[key]
    if path.endswith("[]"):
        if not isinstance(value, list):
            return safe
        values = [item for item in value if not isinstance(item, str)]
        if not values:
            return safe
        value = values[0]
    actual = _json_type(value)
    expected = _EXPECTED_TYPES[path]
    if actual == expected:
        return safe
    return {"code": safe["code"], "path": path, "expected_type": expected, "actual_type": actual}


def safe_diagnostic(value):
    """Validate both writes and reads; legacy/unknown/malformed metadata is null."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, TypeError, RecursionError):
            return None
    if not isinstance(value, dict) or set(value) not in ({"code", "path"}, {"code", "path", "expected_type", "actual_type"}):
        return None
    if not all(isinstance(value[k], str) for k in ("code", "path")):
        return None
    if (value["code"], value["path"]) not in _ALLOWED:
        return None
    if "expected_type" in value:
        if (value["code"] != "field_type" or not isinstance(value["actual_type"], str)
                or not isinstance(value["expected_type"], str)
                or value["expected_type"] != _EXPECTED_TYPES.get(value["path"])
                or value["actual_type"] not in _JSON_TYPES
                or value["actual_type"] == value["expected_type"]):
            return None
    return dict(value)
