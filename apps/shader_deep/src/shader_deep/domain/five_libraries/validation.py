"""五库结构与引用规则; 不将校验等同于视觉或机制正确."""

from __future__ import annotations

from typing import TYPE_CHECKING

from shader_deep.domain.five_libraries.references import fail, parse_references

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from shader_deep.domain.five_libraries.models import FiveLibraries, FrozenModel, Selections, Sketch

KINDS = ("elements", "features", "relations", "mechanisms", "sketches")
TEXT_FIELDS = {"name", "region", "description", "method", "conditions", "composition", "reason", "role"}


def object_index(library: FiveLibraries) -> dict[str, str]:
    """建立真正对象类型索引, 拒绝跨库同名."""
    # 类型来自所属库, 不由 F/M 等 ID 前缀推断; 来源可以使用自定义本地 ID.
    index: dict[str, str] = {}
    for kind in KINDS:
        for item in getattr(library, kind):
            if item.id in index:
                fail(f"{kind}.{item.id}", item.id, "包内对象 ID 重复")
            index[item.id] = kind
    return index


def _unique(ids: Sequence[str], field: str) -> None:
    if len(set(ids)) != len(ids):
        fail(field, ids, "引用不得重复")


def _ref(ref: str, kinds: set[str], index: Mapping[str, str], field: str) -> None:
    if index.get(ref) not in kinds:
        fail(field, ref, f"引用不存在或类型错误; 要求 {sorted(kinds)}")


def _texts(value: object, index: Mapping[str, str], field: str, key: str = "") -> None:
    if isinstance(value, str) and key in TEXT_FIELDS:
        parse_references(value, index, field=field)
    elif isinstance(value, dict):
        for child_key, child in value.items():
            _texts(child, index, f"{field}.{child_key}", str(child_key))
    elif isinstance(value, (tuple, list)):
        for number, child in enumerate(value):
            _texts(child, index, f"{field}[{number}]", key)


def _model_texts(model: FrozenModel, index: Mapping[str, str], field: str) -> None:
    _texts(model.model_dump(), index, field)


def _selections(choices: Selections, library: FiveLibraries, field: str) -> None:
    candidates = {item.id: {ref.id for ref in item.mechanism_refs} for item in (*library.features, *library.relations)}
    for target, mechanisms in choices.items():
        if target not in candidates:
            fail(field, target, "选择目标必须是已有特征或关系")
        if not mechanisms:
            fail(field, target, "共同采用的机制不能为空")
        _unique(mechanisms, f"{field}.{target}")
        # 机制存在还不够, 必须已被该观察列为候选, 才能在草图中采用.
        if not set(mechanisms) <= candidates[target]:
            fail(field, mechanisms, f"选择超出 {target} 的候选机制")


def _sketch(sketch: Sketch, library: FiveLibraries, target_id: str) -> None:
    field = f"sketches.{sketch.id}"
    if sketch.element_id != target_id:
        fail(field, sketch.element_id, "草图必须针对本轮目标元素")
    _selections(sketch.default, library, f"{field}.default")
    _composition(sketch.composition, sketch.default, library, f"{field}.composition")
    for number, alternative in enumerate(sketch.alternatives or ()):
        alt_field = f"{field}.alternatives[{number}]"
        if not alternative.choices or not alternative.choices.keys() <= sketch.default.keys():
            fail(alt_field, alternative.choices, "备选必须非空并且只替换默认目标")
        _selections(alternative.choices, library, f"{alt_field}.choices")
        # 局部备选覆盖对应目标的整组机制, 其余目标继承默认选择; 组织说明须与生效组合一致.
        effective = {**sketch.default, **alternative.choices}
        composition = alternative.composition or sketch.composition
        _composition(composition, effective, library, f"{alt_field}.composition")


def _composition(composition: str, choices: Selections, library: FiveLibraries, field: str) -> None:
    index = object_index(library)
    refs = parse_references(composition, index, field=field)
    selected = {mechanism for mechanisms in choices.values() for mechanism in mechanisms}
    if any(index[ref] == "mechanisms" and ref not in selected for ref in refs):
        fail(field, composition, "组织说明引用了未采用机制; 请提供有效 composition")


def _consumers(library: FiveLibraries, index: Mapping[str, str]) -> None:
    for item in (*library.features, *library.relations):
        field = f"{index[item.id]}.{item.id}.mechanism_refs"
        _unique(tuple(ref.id for ref in item.mechanism_refs), field)
        for ref in item.mechanism_refs:
            _ref(ref.id, {"mechanisms"}, index, field)
    for relation in library.relations:
        field = f"relations.{relation.id}.participants"
        _unique(tuple(part.ref for part in relation.participants), field)
        for part in relation.participants:
            _ref(part.ref, {"elements", "features"}, index, field)


def _mechanisms(library: FiveLibraries, index: Mapping[str, str]) -> None:
    for mechanism in library.mechanisms:
        for number, text in enumerate((mechanism.method, *(mechanism.conditions or ()))):
            field = f"mechanisms.{mechanism.id}.method_or_conditions[{number}]"
            refs = parse_references(text, index, field=field)
            if any(index[ref] != "mechanisms" for ref in refs):
                fail(field, text, "可复用机制不能绑定本图消费者")


def validate_libraries(library: FiveLibraries, target_element_id: str) -> None:
    """校验完整快照的身份、候选关联、草图选择和正文.

    Args:
        library: 历史报告包中的五库快照.
        target_element_id: 本轮固定目标.

    Raises:
        LibraryValidationError: 引用或结构不符合字段契约.
    """
    index = object_index(library)
    _ref(target_element_id, {"elements"}, index, "target_element_id")
    for element in library.elements:
        _unique(element.feature_ids, f"elements.{element.id}.feature_ids")
        for ref in element.feature_ids:
            _ref(ref, {"features"}, index, f"elements.{element.id}.feature_ids")
    _consumers(library, index)
    _mechanisms(library, index)
    for kind in KINDS:
        for item in getattr(library, kind):
            _model_texts(item, index, f"{kind}.{item.id}")
    for sketch in library.sketches:
        _sketch(sketch, library, target_element_id)
