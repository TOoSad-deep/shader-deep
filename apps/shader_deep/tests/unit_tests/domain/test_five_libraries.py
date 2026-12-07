from __future__ import annotations

import unittest

from pydantic import ValidationError

from shader_deep.domain.five_libraries import (
    Alternative,
    Element,
    ExplorationSubmission,
    Feature,
    Issue,
    LibraryValidationError,
    Mechanism,
    MechanismRef,
    Participant,
    Relation,
    Sketch,
    parse_references,
    validate_exploration,
    validate_libraries,
)
from shader_deep.domain.five_libraries.validation import exploration_library


def target() -> Element:
    return Element(id="E1", name="圆形", region="中央主体", feature_ids=())


def report() -> ExplorationSubmission:
    return ExplorationSubmission(
        features=(Feature(id="F1", description="圆形轮廓", mechanism_refs=(MechanismRef(id="M1"),)),),
        relations=(),
        mechanisms=(Mechanism(id="M1", name="距离场", method="计算坐标到中心的距离, 输出遮罩"),),
        sketches=(Sketch(id="S1", element_id="E1", name="分层", default={"F1": ("M1",)}, composition="沿 [[F1]] 构建遮罩"),),
        open_questions=(Issue(refs=("F1",), description="[[F1]] 的边缘柔度不确定"),),
    )


class FiveLibrariesTests(unittest.TestCase):
    def test_required_text_rejects_blank_scope_and_name_without_trimming(self) -> None:
        for field in ("id", "name", "region"):
            for blank in ("", " ", "\t\n", "\u3000"):
                with self.subTest(field=field, blank=blank), self.assertRaises(ValidationError):
                    Element.model_validate({**target().model_dump(), field: blank})
        element = target().model_copy(update={"name": " 圆形 ", "region": " 中央主体 "})
        validated = Element.model_validate(element.model_dump())
        self.assertEqual(validated.name, " 圆形 ")
        self.assertEqual(validated.region, " 中央主体 ")
        with self.assertRaises(ValidationError):
            Feature(id="F1", description="\n  ", mechanism_refs=())

    def test_no_sketch_minimum_is_introduced(self) -> None:
        submission = report().model_copy(update={"sketches": ()})
        validate_exploration(submission, target())
        library = exploration_library(submission, target())
        self.assertEqual(library.sketches, ())

    def test_empty_candidates_need_a_gap(self) -> None:
        submission = report().model_copy(update={"features": (Feature(id="F1", description="边缘", mechanism_refs=()),), "sketches": ()})
        with self.assertRaisesRegex(LibraryValidationError, "对应缺口"):
            validate_exploration(submission, target())
        validate_exploration(submission.model_copy(update={"gaps": (Issue(refs=("F1",), description="未找到方法"),)}), target())

    def test_unknown_marker_and_unmarked_id_have_field_context(self) -> None:
        for composition in ("使用 [[F9]]", "沿 F1 裁切", "使用 [[]]", "[[F1\n]]", "[[ F1 ]]", "[[[[F1]]]]"):
            with self.subTest(composition=composition):
                sketch = report().sketches[0].model_copy(update={"composition": composition})
                with self.assertRaises(LibraryValidationError) as caught:
                    validate_exploration(report().model_copy(update={"sketches": (sketch,)}), target())
                self.assertIn("composition", caught.exception.field)
                self.assertEqual(caught.exception.text, composition)

    def test_reference_types_are_from_index(self) -> None:
        submission = ExplorationSubmission(
            features=(Feature(id="observation", description="边缘", mechanism_refs=(MechanismRef(id="F1"),)),),
            relations=(),
            mechanisms=(Mechanism(id="F1", name="方法", method="输出遮罩"),),
            sketches=(Sketch(id="plan", element_id="E1", name="方案", default={"observation": ("F1",)}, composition="沿 [[observation]] 裁切"),),
        )
        validate_exploration(submission, target())
        library = exploration_library(submission, target())
        self.assertEqual(library.sketches[0].default, {"observation": ("F1",)})

    def test_mechanism_cannot_bind_consumer(self) -> None:
        method = report().mechanisms[0].model_copy(update={"method": "实现 [[F1]]"})
        with self.assertRaisesRegex(LibraryValidationError, "消费者"):
            validate_exploration(report().model_copy(update={"mechanisms": (method,)}), target())

    def test_duplicate_ids_across_libraries_rejected(self) -> None:
        submission = report().model_copy(
            update={"features": (report().features[0].model_copy(update={"id": "M1"}),), "sketches": (), "open_questions": ()}
        )
        with self.assertRaisesRegex(LibraryValidationError, "ID 重复"):
            validate_exploration(submission, target())

    def test_invalid_selection_is_not_allowed_by_existence_alone(self) -> None:
        library = exploration_library(report(), target())
        unrelated = Mechanism(id="M2", name="高斯", method="缩放坐标后做高斯衰减")
        library = library.model_copy(update={"mechanisms": (*library.mechanisms, unrelated)})
        sketch = library.sketches[0].model_copy(update={"default": {"F1": ("M2",)}})
        with self.assertRaisesRegex(LibraryValidationError, "候选机制"):
            validate_libraries(library.model_copy(update={"sketches": (sketch,)}), "E1")

    def test_markers_preserve_whitespace_and_case_identity(self) -> None:
        self.assertEqual(parse_references("[[F1]]", {"F1": "features"}, field="body"), ("F1",))
        with self.assertRaisesRegex(LibraryValidationError, "精确匹配"):
            parse_references("[[f1]]", {"F1": "features"}, field="body")

    def test_alternative_cannot_inherit_organization_of_removed_mechanism(self) -> None:
        original = report()
        feature = original.features[0].model_copy(update={"mechanism_refs": (MechanismRef(id="M1"), MechanismRef(id="M2"))})
        mechanism = Mechanism(id="M2", name="高斯", method="缩放坐标后做高斯衰减")
        alternative = Alternative(choices={"F1": ("M2",)}, reason="边缘未知")
        sketch = original.sketches[0].model_copy(update={"composition": "使用 [[M1]] 构造 [[F1]]", "alternatives": (alternative,)})
        submission = original.model_copy(update={"features": (feature,), "mechanisms": (*original.mechanisms, mechanism), "sketches": (sketch,)})
        with self.assertRaisesRegex(LibraryValidationError, "未采用机制"):
            validate_exploration(submission, target())

    def test_existing_sketch_missing_own_observation_requires_gap(self) -> None:
        original = report()
        other = original.features[0].model_copy(update={"id": "F2", "description": "颜色"})
        submission = original.model_copy(update={"features": (*original.features, other)})
        with self.assertRaisesRegex(LibraryValidationError, "未覆盖本来源观察目标"):
            validate_exploration(submission, target())
        for refs in (("F2",), ("S1",), ()):
            with self.subTest(refs=refs):
                recorded = submission.model_copy(update={"gaps": (Issue(refs=refs, description="本方案尚未实现颜色目标"),)})
                validate_exploration(recorded, target())
        unrelated = submission.model_copy(update={"gaps": (Issue(refs=("F1",), description="轮廓参数未定"),)})
        with self.assertRaisesRegex(LibraryValidationError, "未覆盖本来源观察目标"):
            validate_exploration(unrelated, target())

    def test_existing_sketch_missing_own_relation_requires_gap(self) -> None:
        original = report()
        relation = Relation(
            id="R1",
            participants=(Participant(ref="E1"), Participant(ref="F1")),
            description="主体由轮廓限定",
            mechanism_refs=(MechanismRef(id="M1"),),
        )
        submission = original.model_copy(update={"relations": (relation,)})
        with self.assertRaisesRegex(LibraryValidationError, "未覆盖本来源观察目标"):
            validate_exploration(submission, target())
        validate_exploration(submission.model_copy(update={"gaps": (Issue(refs=("R1",), description="方案中关系尚未组织"),)}), target())


if __name__ == "__main__":
    unittest.main()
