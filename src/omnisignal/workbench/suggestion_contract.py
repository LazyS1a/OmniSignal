"""Strict model-suggestion wire contract, shared by acceptance and diagnostics."""
from typing import Annotated, NotRequired, TypedDict

from pydantic import AfterValidator, ConfigDict, Field, TypeAdapter, ValidationError, WithJsonSchema, with_config
from pydantic_core import PydanticCustomError

from omnisignal.knowledge.taxonomy import TAXONOMY
from .store import Conflict


STRICT = ConfigDict(strict=True, extra="forbid")
DesignText = Annotated[str, Field(max_length=1500)]


@with_config(STRICT)
class Design(TypedDict):
    palette: DesignText
    typography: DesignText
    composition: DesignText
    hierarchy: DesignText
    imagery: DesignText
    reusable_ideas: DesignText
    applicability: DesignText
    limitations: DesignText


def _choice(allowed):
    def validate(item):
        if item not in allowed:
            raise PydanticCustomError("enum_invalid", "unknown choice")
        return item

    return Annotated[str, AfterValidator(validate), WithJsonSchema({"type": "string", "enum": list(allowed)})]


def _choices(allowed, *, ordered=False):
    def unique(items):
        if len(set(items)) != len(items):
            raise PydanticCustomError("duplicate_values", "duplicate choice")
        return items if ordered else sorted(items)

    return Annotated[list[_choice(allowed)], Field(max_length=len(allowed)), AfterValidator(unique)]


def _nonblank(text):
    if not text.strip():
        raise PydanticCustomError("blank_text", "blank text")
    return text


def _note(text):
    text = _nonblank(text).strip()
    if len(text) > 2000:
        raise PydanticCustomError("length_exceeded", "note too long")
    return text


@with_config(STRICT)
class SuggestionTags(TypedDict):
    industry: _choices(TAXONOMY["industry"])
    medium: _choices(TAXONOMY["medium"])
    task: _choices(TAXONOMY["task"])


@with_config(STRICT)
class SuggestionTaxonomy(TypedDict):
    tags: SuggestionTags
    note: Annotated[str, AfterValidator(_note)]


@with_config(STRICT)
class _ResultFields(TypedDict):
    design: Design
    purposes: _choices(("brand", "conversion"), ordered=True)
    kind: _choice(("advertisement", "reference", "uncertain"))
    reason: Annotated[str, Field(max_length=2000), AfterValidator(_nonblank)]
    description: Annotated[str, Field(max_length=6000)]
    ocr_text: Annotated[str, Field(max_length=10000)]
    brand: Annotated[str, Field(max_length=200)]


class Suggestion(_ResultFields):
    taxonomy: NotRequired[SuggestionTaxonomy]


class _ClassifiedSuggestion(_ResultFields):
    taxonomy: SuggestionTaxonomy


_TAXONOMY = TypeAdapter(SuggestionTaxonomy)
_RESULT = TypeAdapter(Suggestion)
_CLASSIFIED_RESULT = TypeAdapter(_ClassifiedSuggestion)
DESIGN_FIELDS = tuple(Design.__annotations__)
RESULT_FIELDS = tuple(Suggestion.__annotations__)
GROUPS = tuple(SuggestionTags.__annotations__)
_PATHS = {
    (): "result",
    **{(key,): "result." + key for key in RESULT_FIELDS},
    **{("design", key): "result.design." + key for key in DESIGN_FIELDS},
    **{("taxonomy", key): "result.taxonomy." + key for key in SuggestionTaxonomy.__annotations__},
    **{("taxonomy", "tags", key): "result.taxonomy.tags." + key for key in GROUPS},
}
_ERROR_CODES = {
    "missing": "field_missing", "extra_forbidden": "unexpected_fields",
    "string_too_long": "length_exceeded", "too_long": "length_exceeded",
    "blank_text": "blank_text", "enum_invalid": "enum_invalid", "duplicate_values": "duplicate_values",
    "length_exceeded": "length_exceeded",
}

# Historical reports prioritize missing core fields and unknown keys before
# descending into taxonomy, design and individual result fields. Pydantic may
# report several errors: choose by this contract, independent of JSON key order.
_CORE_FIELDS = tuple(k for k in RESULT_FIELDS if k not in ("design", "taxonomy"))
_FIELD_ORDER = {
    (): ("taxonomy", "design", *_CORE_FIELDS),
    ("taxonomy",): tuple(SuggestionTaxonomy.__annotations__),
    ("taxonomy", "tags"): GROUPS,
    ("design",): DESIGN_FIELDS,
}


def _issue_order(error, prefix):
    loc = prefix + error["loc"]
    kind = error["type"]
    if len(loc) == 1 and kind == "missing" and loc[0] in _CORE_FIELDS:
        return (0, _CORE_FIELDS.index(loc[0]))
    if len(loc) == 1 and kind == "extra_forbidden":
        return (1,)
    if loc == ("reason",) and kind == "blank_text":
        return (3,)
    order = [2]
    for index, field in enumerate(loc):
        parent = loc[:index]
        if index and index == len(loc) - 1 and kind in ("missing", "extra_forbidden"):
            order.append(0 if kind == "missing" else 1)
        else:
            order.append(2)
        fields = _FIELD_ORDER.get(parent, ())
        order.append(fields.index(field) if field in fields else len(fields))
    return tuple(order)


def _public_message(code, path):
    if path == "result" or (code == "field_missing" and path.count(".") == 1
                           and path not in ("result.taxonomy", "result.design")):
        return "模型返回字段不完整或包含不支持字段"
    if path == "result.taxonomy":
        return "模型返回缺少逐图分类" if code == "field_missing" else "模型分类必须且仅包含 tags 和 note"
    if path in ("result.taxonomy.tags", "result.taxonomy.note") and code == "field_missing":
        return "模型分类必须且仅包含 tags 和 note"
    if path == "result.taxonomy.note":
        return "模型分类需要逐图依据"
    if path.startswith("result.taxonomy.tags"):
        if path == "result.taxonomy.tags" or code == "field_missing":
            return "模型分类分组无效"
        return "模型分类不在当前字典中或包含重复标签"
    if path == "result.design" and code == "field_missing":
        return "模型返回缺少八项设计分析"
    if path.startswith("result.design"):
        return "模型返回的设计分析字段无效"
    if path.startswith("result.purposes"):
        return "广告建议缺少传播目的" if code == "business_constraint" else "模型返回的广告分类无效"
    if path == "result.kind":
        return "模型返回的素材类型无效"
    if path == "result.reason" and code == "blank_text":
        return "模型返回缺少判断依据"
    return "模型返回文字无效或过长"


class SuggestionError(Conflict):
    def __init__(self, code, path):
        self.diagnostic = {"code": code, "path": path}
        super().__init__(_public_message(code, path))


def _validate(adapter, value, prefix=()):
    try:
        return adapter.validate_python(value, strict=True)
    except ValidationError as exc:
        errors = exc.errors(include_input=False, include_context=False, include_url=False)
        error = min(errors, key=lambda item: _issue_order(item, prefix))
        location = prefix + error["loc"]
        kind = error["type"]
        # Reduce an unknown key to its known enclosing object. Do not put model
        # keys, literal values, exception messages or list indexes in a journal.
        item = bool(location) and isinstance(location[-1], int) and kind != "extra_forbidden"
        if kind == "extra_forbidden" or item:
            location = location[:-1]
        path = _PATHS.get(location, "result") + ("[]" if item else "")
        raise SuggestionError(_ERROR_CODES.get(kind, "field_type"), path) from None


def validated_suggestion_taxonomy(value):
    return _validate(_TAXONOMY, value, ("taxonomy",))


def validated_result(value, *, require_taxonomy=False):
    result = _validate(_CLASSIFIED_RESULT if require_taxonomy else _RESULT, value)
    if result["kind"] == "advertisement" and not result["purposes"]:
        raise SuggestionError("business_constraint", "result.purposes")
    return result
