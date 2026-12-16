"""对整图会话的实际工具资格、硬锁、回选和保留原稿进行无网络回归."""

from __future__ import annotations

import base64
import hashlib
import io
import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from shader_deep.agents.generation.tools.session import RenderSession
from shader_deep.domain.shader_parameters import ParameterSpec
from shader_deep.domain.tasks import CandidateRecord
from shader_deep.domain.visual_review import PixelRegion
from shader_deep.domain.visual_revision import RevisionLock, RevisionPolicy, RevisionTarget
from shader_deep.infrastructure.storage.planning_package import read_planning_package
from shader_deep.optimization import OptimizationResult
from shader_deep.optimization.uniforms import TurningPoint
from shader_deep.workflows.generation_from_planning import _prepare_planning_generation, run_generation_from_planning
from shader_deep.workflows.optimization_workflow.contracts import WorkflowState
from shader_deep.workflows.optimization_workflow.stages import _Context
from tests.unit_tests.agents.test_context import BASE_CODE
from tests.unit_tests.agents.test_generation_memory import finishable, memory_images, memory_receipts
from tests.unit_tests.fixtures._generation_fixture import GenerationFixture, task_payloads
from tests.unit_tests.fixtures._planning_fixture import planning_report

_REGION = PixelRegion(left=0, top=0, right=4, bottom=4)
_OTHER = PixelRegion(left=10, top=0, right=14, bottom=4)
_UNIFORM = "uniform float uX;\n" + BASE_CODE.replace("0.25", "uX")
_SPEC = ParameterSpec(name="uX", type="float", min=0.0, max=1.0, default=0.25, target_ref="R9")


def _preview(*xs: int) -> bytes:
    with io.BytesIO() as result, Image.new("RGBA", (32, 24), (64, 64, 64, 255)) as image:
        for x in xs:
            image.putpixel((x, 0), (128, 64, 64, 255))
        image.save(result, "PNG")
        return result.getvalue()


def _change(session: RenderSession, parent: str, before: str = "0.25", after: str = "0.5") -> dict[str, object]:
    return json.loads(session.patch_shader(parent, "R9", _REGION, before, after, "调整交叠区亮度"))


def _present(session: RenderSession, candidate: str) -> None:
    """工具层夹具模拟刚完成的对照请求, 完整请求另以拦截模型验证."""
    session.presented.add(candidate)
    session.comparison_request = session.model_calls
    session.current_comparisons = {candidate: session.verifications[candidate].evidence.digests}


def _finish(session: RenderSession, candidate: str) -> dict[str, object]:
    return json.loads(session.finish_shader(candidate, "目标已修好", remaining_targets=[]))


class RevisionToolTests(GenerationFixture):
    def setUp(self) -> None:
        super().setUp()
        self.options = replace(self.options, scoped_refinements=True, optimize_parameters=True, time=1.5, max_attempts=5, max_model_calls=8)
        self.report = planning_report(self.root)
        package = read_planning_package(self.report)
        code, preview = self.root / "old.glsl", self.root / "old.png"
        code.write_text(BASE_CODE)
        preview.write_bytes(_preview())
        self.previous = CandidateRecord(id="C1", task_id="G1", code_path=str(code), preview_path=str(preview))
        self.policy = RevisionPolicy(
            baseline_id="old:C1",
            native_id="C1",
            editable=True,
            width=32,
            height=24,
            time=1.5,
            code_sha256=hashlib.sha256(code.read_bytes()).hexdigest(),
            preview_sha256=hashlib.sha256(preview.read_bytes()).hexdigest(),
            planning_sha256=package.content_sha256,
            observation_sha256=package.source.observation_sha256,
            sketch_id="S1",
            targets=(
                RevisionTarget(
                    key="R9:E2:edge",
                    source_ref="R9",
                    member_id="E2",
                    approved_refs=("R9",),
                    eligible_parameters=("uX",),
                    reliable=True,
                    coverage="complete",
                    regions=(_REGION,),
                ),
            ),
        )
        self.lock = RevisionLock(
            candidate_id=self.policy.baseline_id, preview_sha256=self.policy.preview_sha256, preview_path=str(preview), region=_OTHER
        )
        self.render = self.enterContext(patch("shader_deep.agents.generation.tools.render.WebGL2Renderer")).return_value.render

    def _session(self, **changes: object) -> RenderSession:
        run = _prepare_planning_generation(
            self.report, "S1", options=self.options, revision_candidate=self.previous, revision_policy=self.policy.model_copy(update=changes)
        )
        session = self.enterContext(RenderSession(run.state, "G1", self.options, self.root, run_dir=run.run_dir, inputs=run.inputs))
        session.revision_presented_at = 1
        return session

    def test_old_snapshot_and_explicit_legacy_preserve_original_local_edit_and_tool_contracts(self) -> None:
        patch_round = 2

        def respond(request: dict[str, object]) -> dict[str, object]:
            tools = {entry["function"]["name"]: entry["function"] for entry in request["tools"]}
            self.assertNotIn("keep_baseline", tools)
            self.assertNotIn("rewrite_reason", tools["render_shader"]["parameters"]["properties"])
            self.assertNotIn("target_claims", tools["finish_shader"]["parameters"]["properties"])
            self.assertNotIn("cumulative", json.dumps(request, ensure_ascii=False))
            self.assertNotIn("modifiable_candidates", json.dumps(request, ensure_ascii=False))
            if len(self.requests) == 1:
                return self.call("render_shader", {"glsl_code": BASE_CODE})
            receipt = memory_receipts(request)[-1]
            if len(self.requests) == patch_round:
                return self.call(
                    "patch_shader",
                    {
                        "baseline_id": receipt["candidate_id"],
                        "target_ref": "R9",
                        "region": _REGION.model_dump(),
                        "old_text": "0.25",
                        "new_text": "0.5",
                        "expected_change": "检查色场",
                    },
                )
            self.assertIn(receipt["candidate_id"], finishable(request))
            return self.call("finish_shader", {"candidate_id": receipt["candidate_id"], "assessment": "本轮候选", "remaining_targets": []})

        self.response = respond
        self.render.return_value = _preview()
        initial = {
            "directory": str(self.root),
            "reference_sha256": "a" * 64,
            "width": 32,
            "height": 24,
            "time": 1.5,
            "request": "历史工作流",
            "remaining_model_calls": 10,
        }
        for fields in ({}, {"revision_mode": "legacy"}):
            with self.subTest(fields=fields):
                self.requests.clear()
                options = _Context(WorkflowState.model_validate({**initial, **fields})).generation_options(calls=5)
                outcome = run_generation_from_planning(self.report, sketch_id="S1", options=options, revision_candidate=self.previous)
                self.assertEqual((outcome.stop_reason, outcome.attempts), ("completed", 2))
                self.assertNotIn("revision_evidence", json.loads((outcome.run_dir / "run.json").read_bytes()))
        for mode in ("observe", "enforce"):
            options = _Context(WorkflowState.model_validate({**initial, "revision_mode": mode})).generation_options(calls=5)
            self.assertTrue(options.verify_revisions)

    def test_legacy_optimizer_retains_attempt_cost_for_a_scoped_unseen_parameterized_draft(self) -> None:
        options = replace(self.options, verify_revisions=False)
        run = _prepare_planning_generation(self.report, "S1", options=options)
        self.render.return_value = _preview()
        with RenderSession(run.state, "G1", options, self.root, run_dir=run.run_dir, inputs=run.inputs) as session:
            item = json.loads(session.render_shader(_UNIFORM, parameter_specs=[_SPEC]))
            rejected = json.loads(session.optimize_uniforms(item["candidate_id"], ["uX"], [_REGION]))
            self.assertEqual(rejected["status"], "optimization_error")
            self.assertEqual(session.attempts, 2)

    def test_verified_only_arm_compares_and_keeps_but_never_patches_the_prior_session(self) -> None:
        rewrite_round, patch_round = 2, 3
        old = self.policy.baseline_id
        policy = self.policy.model_copy(update={"allow_revision_patch": False})
        edit = {"target_ref": "R9", "region": _REGION.model_dump(), "old_text": "0.25", "new_text": "0.5", "expected_change": "核对交叠亮度"}

        def respond(request: dict[str, object]) -> dict[str, object]:
            approved = task_payloads(request)[0]["approved_revision"]
            self.assertFalse(approved["editable"])
            self.assertTrue(approved["can_keep_baseline"])
            self.assertFalse(approved["policy"]["allow_revision_patch"])
            if len(self.requests) == 1:
                return self.call("patch_shader", {**edit, "baseline_id": old})
            receipt = memory_receipts(request)[-1]
            if len(self.requests) == rewrite_round:
                self.assertEqual(receipt["status"], "invalid_patch")
                return self.call("render_shader", {"glsl_code": BASE_CODE, "rewrite_reason": "沿用整稿重建基线"})
            if len(self.requests) == patch_round:
                self.assertNotIn(receipt["candidate_id"], finishable(request))
                return self.call("patch_shader", {**edit, "baseline_id": receipt["candidate_id"]})
            self.assertIn(receipt["candidate_id"], finishable(request))
            return self.call("keep_baseline", {"baseline_id": old, "reason": "旧稿更自然"})

        self.response = respond
        for memory in (False, True):
            with self.subTest(memory=memory):
                self.requests.clear()
                self.render.side_effect = [_preview(), _preview(1)]
                outcome = run_generation_from_planning(
                    self.report,
                    sketch_id="S1",
                    options=replace(self.options, visual_memory=memory),
                    revision_candidate=self.previous,
                    revision_policy=policy,
                )
                self.assertEqual((outcome.stop_reason, outcome.attempts), ("keep_baseline", 2))
                snapshot = json.loads((outcome.run_dir / "run.json").read_bytes())
                first, second = snapshot["revision_evidence"].values()
                self.assertEqual((first["baseline_id"], first["effect"]), (old, "no_visual_effect"))
                self.assertEqual((second["baseline_id"], second["parent_id"]), (old, first["candidate_id"]))
                self.assertEqual(second["cumulative"]["changed_pixels"], 1)

    def test_keep_is_a_terminal_action_with_an_existing_finishable_new_draft(self) -> None:
        def respond(request: dict[str, object]) -> dict[str, object]:
            names = {entry["function"]["name"] for entry in request["tools"]}
            self.assertIn("keep_baseline", names)
            if len(self.requests) == 1:
                return self.call(
                    "patch_shader",
                    {
                        "baseline_id": self.policy.baseline_id,
                        "target_ref": "R9",
                        "region": _REGION.model_dump(),
                        "old_text": "0.25",
                        "new_text": "0.5",
                        "expected_change": "调整交叠区亮度",
                    },
                )
            self.assertEqual(len(finishable(request)), 1)
            return self.call("keep_baseline", {"baseline_id": self.policy.baseline_id, "reason": "原稿更自然"})

        self.response = respond
        self.render.return_value = _preview(1)
        for memory in (False, True):
            with self.subTest(memory=memory):
                self.requests.clear()
                outcome = run_generation_from_planning(
                    self.report,
                    sketch_id="S1",
                    options=replace(self.options, visual_memory=memory),
                    revision_candidate=self.previous,
                    revision_policy=self.policy,
                )
                self.assertEqual((outcome.stop_reason, outcome.keep_reason, outcome.attempts), ("keep_baseline", "原稿更自然", 1))
                self.assertIsNone(outcome.selected_candidate)
                saved = json.loads((outcome.run_dir / "run.json").read_bytes())
                self.assertEqual(saved["selection_check"]["baseline_id"], self.policy.baseline_id)
                self.assertEqual(saved["selection_check"]["compared_candidates"], list(outcome.state["candidates"]))

    def test_keep_rejects_unseen_wrong_or_empty_and_freezes_the_outcome(self) -> None:
        session = self._session()
        session.revision_presented_at = None
        old = self.policy.baseline_id
        self.assertEqual(json.loads(session.keep_baseline(old, "原稿更好"))["status"], "invalid_keep")
        session.revision_presented_at = 1
        self.assertEqual(json.loads(session.keep_baseline("wrong", "原稿更好"))["status"], "invalid_keep")
        self.assertEqual(json.loads(session.keep_baseline(old, "   "))["status"], "invalid_keep")
        self.assertEqual(json.loads(session.keep_baseline(old, "原稿更好"))["status"], "keep_baseline")
        self.assertEqual(_change(session, old)["status"], "already_finished")
        self.assertEqual(json.loads(session.render_shader(BASE_CODE))["status"], "already_finished")
        self.assertEqual(session.attempts, 0)
        self.render.assert_not_called()

    def test_blocked_first_render_does_not_force_patching_or_permit_optimization(self) -> None:
        session = self._session(locks=(self.lock,))
        self.render.side_effect = [_preview(1, 11), _preview(1)]
        self.assertEqual(json.loads(session.render_shader(_UNIFORM, parameter_specs=[_SPEC]))["status"], "rewrite_reason_required")
        first = json.loads(session.render_shader(_UNIFORM, parameter_specs=[_SPEC], rewrite_reason="声明可调参数"))
        bad = first["candidate_id"]
        self.assertEqual(first["revision_evidence"]["effect"], "lock_violation")
        _present(session, bad)
        self.assertEqual(_change(session, bad, "vec4(uX)", "vec4(uX*0.5)")["status"], "invalid_patch")
        self.assertEqual(json.loads(session.optimize_uniforms(bad, ["uX"], [_REGION]))["status"], "invalid_optimization")
        self.assertEqual(_finish(session, bad)["status"], "invalid_selection")
        self.assertFalse(session.modifiable_candidates(session.presented))
        good = json.loads(session.render_shader(_UNIFORM, parameter_specs=[_SPEC], rewrite_reason="修复越界"))["candidate_id"]
        self.assertEqual(_finish(session, good)["status"], "invalid_selection")
        self.assertEqual(json.loads(session.optimize_uniforms(good, ["uX"], [_REGION]))["status"], "invalid_optimization")
        self.assertEqual(json.loads(session.render_shader(BASE_CODE, rewrite_reason="再试一遍"))["status"], "use_scoped_edit")
        _present(session, good)
        self.assertEqual(_finish(session, good)["status"], "completed")
        self.assertEqual(session.attempts, 2)

    def test_whole_frame_or_only_target_unchanged_not_a_visual_result_even_with_empty_self_report(self) -> None:
        session = self._session()
        self.render.side_effect = [_preview(), _preview(28), _preview(1), _preview()]
        old = self.policy.baseline_id
        for effect in ("no_visual_effect", "no_target_effect"):
            item = _change(session, old)
            candidate = item["candidate_id"]
            _present(session, candidate)
            self.assertIn(candidate, session.modifiable_candidates(session.presented))
            self.assertNotIn(candidate, session.finishable_candidates(session.presented))
            self.assertEqual(_finish(session, candidate)["effect"], effect)
        changed = _change(session, old)["candidate_id"]
        _present(session, changed)
        back = _change(session, changed, "0.5", "0.25")
        self.assertEqual(back["revision_evidence"]["direct"]["changed_pixels"], 1)
        self.assertEqual(back["revision_evidence"]["cumulative"]["changed_pixels"], 0)
        _present(session, back["candidate_id"])
        self.assertEqual(_finish(session, back["candidate_id"])["status"], "invalid_selection")
        self.assertEqual(_finish(session, changed)["reason"], "comparison_required")
        _present(session, changed)
        self.assertEqual(_finish(session, changed)["status"], "completed")
        snapshot = json.loads((session.run_dir / "run.json").read_bytes())
        self.assertEqual(snapshot["revision_evidence"][changed]["baseline_id"], old)
        self.assertEqual(snapshot["revision_evidence"][back["candidate_id"]]["parent_id"], changed)
        self.assertEqual(snapshot["selection_attempts"][0]["assessment"], "目标已修好")

    def test_partial_progress_cannot_drop_a_known_pending_member(self) -> None:
        target = RevisionTarget(key="R9:E7:color", reliable=True, coverage="complete", regions=(_OTHER,))
        session = self._session(targets=(*self.policy.targets, target))
        self.render.return_value = _preview(11)
        self.assertEqual(_change(session, self.policy.baseline_id)["status"], "invalid_patch")
        self.assertEqual(session.attempts, 0)
        candidate = json.loads(session.patch_shader(self.policy.baseline_id, target.key, _OTHER, "0.25", "0.5", "修订色彩"))["candidate_id"]
        _present(session, candidate)
        self.assertNotIn(candidate, session.finishable_candidates(session.presented))
        self.assertEqual(_finish(session, candidate)["status"], "continue_refining")
        session.model_calls = session.options.resolved_max_model_calls - 1
        _present(session, candidate)
        self.assertIn(candidate, session.finishable_candidates(session.presented))
        claims = {"R9:E2:edge": "边缘已修复"}
        answer = json.loads(session.finish_shader(candidate, "已修复", remaining_targets=[], target_claims=claims))
        self.assertEqual(answer["status"], "completed")
        snapshot = json.loads((session.run_dir / "run.json").read_bytes())
        self.assertEqual(snapshot["selection_check"]["pending_targets"], ["R9:E2:edge"])
        self.assertEqual(snapshot["selection_check"]["target_claims"], claims)
        self.assertEqual(snapshot["selection_check"]["visual_verdict"], "unverified")
        self.assertEqual(snapshot["revision_evidence"][candidate]["cumulative"]["target_changed_pixels"], {"R9:E2:edge": 0, "R9:E7:color": 1})

    def test_missing_scope_allows_independent_review_and_changed_files_cannot_be_reselected(self) -> None:
        session = self._session(targets=(RevisionTarget(key="R9:E2:edge"),))
        self.render.return_value = _preview(11)
        candidate = _change(session, self.policy.baseline_id)["candidate_id"]
        _present(session, candidate)
        self.assertIn(candidate, session.finishable_candidates(session.presented))
        preview = Path(session.state["candidates"][candidate].preview_path)
        preview.write_bytes(_preview(3))
        self.assertEqual(_finish(session, candidate)["status"], "invalid_selection")
        self.assertNotIn(candidate, session.modifiable_candidates(session.presented))
        self.assertNotIn(candidate, session.finishable_candidates(session.presented))
        self.assertEqual(_change(session, candidate, "0.5", "0.6")["status"], "invalid_patch")

    def test_first_legal_frame_is_the_baseline_for_the_first_unbound_patch(self) -> None:
        run = _prepare_planning_generation(self.report, "S1", options=self.options)
        session = self.enterContext(RenderSession(run.state, "G1", self.options, self.root, run_dir=run.run_dir, inputs=run.inputs))
        self.assertNotIn("keep_baseline", {item.name for item in session.tools()})
        self.render.side_effect = [b"broken", _preview(), _preview()]
        invalid = json.loads(session.render_shader(BASE_CODE))
        self.assertFalse(invalid["revision_evidence"]["modifiable"])
        first = json.loads(session.render_shader(BASE_CODE))["candidate_id"]
        _present(session, first)
        second = _change(session, first)
        self.assertEqual(second["revision_evidence"]["baseline_id"], first)
        self.assertEqual(second["revision_evidence"]["parent_id"], first)
        _present(session, second["candidate_id"])
        self.assertEqual(_finish(session, second["candidate_id"])["effect"], "no_visual_effect")
        self.assertEqual(_finish(session, first)["status"], "completed")

    def test_optimizer_turning_points_and_winner_each_use_the_original_lock(self) -> None:
        session = self._session(locks=(self.lock,))
        self.render.return_value = _preview(1)
        parent = json.loads(session.render_shader(_UNIFORM, parameter_specs=[_SPEC], rewrite_reason="提取参数"))["candidate_id"]
        _present(session, parent)
        result = OptimizationResult(
            status="improved",
            uniforms={"uX": 0.8},
            start_error=0.7,
            end_error=0.1,
            best_observed_error=0.1,
            evaluations=10,
            boundary_parameters=(),
            rejected_trials=0,
            baseline_render=_preview(1),
            best_render=_preview(2, 11),
            turning_points=(
                TurningPoint(evaluation=3, error=0.25, uniforms={"uX": 0.5}, png=_preview(1, 11)),
                TurningPoint(evaluation=5, error=0.2, uniforms={"uX": 0.6}, png=_preview(2)),
            ),
        )
        with patch("shader_deep.agents.generation.tools.optimize.optimize_uniforms", return_value=result):
            winner = json.loads(session.optimize_uniforms(parent, ["uX"], [_REGION]))
        wrong, right = winner["optimization"]["turning_points"]
        for item in (winner, wrong):
            _present(session, item["candidate_id"])
            self.assertEqual(item["revision_evidence"]["effect"], "lock_violation")
            self.assertEqual(item["revision_evidence"]["parent_id"], parent)
            self.assertEqual(_finish(session, item["candidate_id"])["status"], "invalid_selection")
        self.assertEqual(_finish(session, right["candidate_id"])["status"], "invalid_selection")
        _present(session, right["candidate_id"])
        self.assertEqual(_finish(session, right["candidate_id"])["status"], "completed")

    def test_structural_equivalence_requires_the_predeclared_new_active_uniform(self) -> None:
        for purpose, output, expected in (
            ("extract_uniform:uX", _preview(), "completed"),
            ("extract_uniform:uY", _preview(), "invalid_selection"),
            ("extract_uniform:uX", _preview(1), "invalid_selection"),
        ):
            with self.subTest(purpose=purpose, expected=expected):
                session = self._session(intent="structure_only", structure_purpose=purpose)
                self.render.return_value = output
                item = json.loads(session.render_shader(_UNIFORM, parameter_specs=[_SPEC], rewrite_reason="提取参数"))
                _present(session, item["candidate_id"])
                self.assertEqual(_finish(session, item["candidate_id"])["status"], expected)

    def _check_crops(self, images: list[bytes]) -> None:
        crops = []
        for data in images:
            with Image.open(io.BytesIO(data)) as image:
                if image.size == (4, 4):
                    crops.append(image.convert("RGBA").getpixel((1, 0)))
        self.assertIn((64, 64, 64, 255), crops)
        self.assertIn((128, 64, 64, 255), crops)

    def test_recall_requires_baseline_and_specific_candidate_in_the_deciding_request(self) -> None:
        second, third, fourth, fifth = 2, 3, 4, 5
        first = {}
        old = self.policy.baseline_id
        for memory in (False, True):

            def respond(request: dict[str, object], *, use_memory: bool = memory) -> dict[str, object]:
                step = len(self.requests)
                images = [base64.b64decode(url.partition(",")[2]) for url in memory_images(request)]
                self.assertIn(_preview(), images)
                if step <= second:
                    if step == second:
                        first.update(memory_receipts(request)[-1])
                    return self.call(
                        "patch_shader",
                        {
                            "baseline_id": old,
                            "target_ref": self.policy.targets[0].key,
                            "region": _REGION.model_dump(),
                            "old_text": "0.25",
                            "new_text": f"0.{step}",
                            "expected_change": "调整亮度",
                        },
                    )
                candidate = first["candidate_id"]
                choose = self.call("finish_shader", {"candidate_id": candidate, "assessment": "选择第一张试稿", "remaining_targets": []})
                if step == third:
                    self.assertNotIn(candidate, finishable(request))
                    self.assertNotIn(_preview(1), images)
                    return self.call("list_materials", {"limit": 50}) if use_memory else choose
                if use_memory and step == fourth:
                    self.assertNotIn(candidate, finishable(request))
                    return choose
                if use_memory and step == fifth:
                    self.assertEqual(memory_receipts(request)[-1]["reason"], "comparison_required")
                    return self.call("read_materials", {"items": [{"id": first["preview_material_id"]}]})
                if not use_memory:
                    self.assertEqual(memory_receipts(request)[-1]["reason"], "comparison_required")
                self.assertIn(candidate, finishable(request))
                self.assertIn(_preview(1), images)
                self._check_crops(images)
                conditions = next(
                    json.loads(message["content"])
                    for message in request["messages"]
                    if message["role"] == "user" and isinstance(message["content"], str) and "current_revision_comparisons" in message["content"]
                )
                self.assertIn(old, conditions["candidate_pixel_comparisons"])
                actual = conditions["current_revision_comparisons"][candidate]
                self.assertEqual((actual["baseline_id"], actual["parent_id"]), (old, old))
                self.assertEqual(actual["cumulative"]["target_union_changed_pixels"], 1)
                self.assertEqual(actual["direct"]["bbox"], [1, 0, 2, 1])
                self.assertIn("alpha_mae", actual["candidate_error"]["targets"][self.policy.targets[0].key])
                return choose

            with self.subTest(memory=memory):
                self.requests.clear()
                first.clear()
                self.response = respond
                self.render.side_effect = [_preview(1), _preview(2)]
                result = run_generation_from_planning(
                    self.report,
                    sketch_id="S1",
                    options=replace(self.options, visual_memory=memory),
                    revision_candidate=self.previous,
                    revision_policy=self.policy,
                )
                self.assertEqual(result.selected_candidate.id, first["candidate_id"])
                saved = json.loads((result.run_dir / "run.json").read_bytes())
                self.assertEqual(saved["selection_check"]["comparison_request"], len(self.requests))
                provenance = saved["revision_evidence"][first["candidate_id"]]["provenance"]
                self.assertEqual(provenance["comparison_request"], len(self.requests))
                self.assertEqual(provenance["comparison_digests"], saved["selection_check"]["comparison_digests"])
                self.assertEqual(saved["selection_check"]["comparison_digests"]["candidate"], hashlib.sha256(_preview(1)).hexdigest())

    def test_locked_pending_goal_does_not_block_other_progress(self) -> None:
        target = RevisionTarget(key="R9:E7:color", reliable=True, coverage="complete", regions=(_OTHER,))
        for channels, expected in ((self.lock.channels, "completed"), (("a",), "continue_refining")):
            with self.subTest(channels=channels):
                session = self._session(targets=(*self.policy.targets, target), locks=(self.lock.model_copy(update={"channels": channels}),))
                self.render.return_value = _preview(1)
                candidate = json.loads(session.patch_shader(self.policy.baseline_id, self.policy.targets[0].key, _REGION, "0.25", "0.5", "调亮"))[
                    "candidate_id"
                ]
                _present(session, candidate)
                self.assertEqual(candidate in session.finishable_candidates(session.presented), expected == "completed")
                self.assertEqual(_finish(session, candidate)["status"], expected)
                self.assertEqual(session.selection_attempts[-1]["pending_targets"], [target.key])

    def test_unavailable_extraction_and_fully_locked_visual_edit_cost_nothing(self) -> None:
        for enabled, purpose in (
            (False, "extract_uniform:uX"),
            (True, "extract_uniform:iTime"),
            (True, "extract_uniform:float"),
            (True, "extract_uniform:bad-key"),
            (True, "未知目的"),
            (True, None),
        ):
            with self.subTest(purpose=purpose), self.assertRaises(ValueError):
                changes = (
                    {"intent": "structure_only", "structure_purpose": purpose}
                    if purpose
                    else {"locks": (self.lock.model_copy(update={"region": _REGION}),)}
                )
                run_generation_from_planning(
                    self.report,
                    sketch_id="S1",
                    options=replace(self.options, optimize_parameters=enabled),
                    revision_candidate=self.previous,
                    revision_policy=self.policy.model_copy(update=changes),
                )
        self.assertEqual(self.requests, [])
        self.render.assert_not_called()

    def test_extraction_rewrites_only_until_a_tunable_active_declaration_exists(self) -> None:
        session = self._session(intent="structure_only", structure_purpose="extract_uniform:uX")
        self.render.return_value = _preview()
        fixed = _SPEC.model_copy(update={"min": 0.25, "max": 0.25})
        for code, specs in ((BASE_CODE, []), (_UNIFORM.replace("uX", "uY"), [_SPEC.model_copy(update={"name": "uY"})]), (_UNIFORM, [fixed])):
            bad = json.loads(session.render_shader(code, parameter_specs=specs, rewrite_reason="提取"))
            self.assertEqual(bad["revision_evidence"]["effect"], "structure_unverified")
            self.assertTrue(session.needs_declaration)
        self.assertEqual(json.loads(session.render_shader(_UNIFORM, parameter_specs=[_SPEC]))["status"], "rewrite_reason_required")
        good = json.loads(session.render_shader(_UNIFORM, parameter_specs=[_SPEC], rewrite_reason="修复声明"))
        self.assertFalse(session.needs_declaration)
        self.assertEqual(json.loads(session.render_shader(_UNIFORM, parameter_specs=[_SPEC], rewrite_reason="重写"))["status"], "use_scoped_edit")
        _present(session, good["candidate_id"])
        self.assertEqual(_finish(session, good["candidate_id"])["status"], "completed")
        self.assertEqual(session.attempts, 4)

    def test_same_batch_reread_cannot_grant_selection_when_out_of_calls(self) -> None:
        first = {}
        last = 3

        def respond(request: dict[str, object]) -> dict[str, object]:
            if len(self.requests) < last:
                if self.requests[:-1]:
                    first.update(memory_receipts(request)[-1])
                return self.call(
                    "patch_shader",
                    {
                        "baseline_id": self.policy.baseline_id,
                        "target_ref": "R9",
                        "region": _REGION.model_dump(),
                        "old_text": "0.25",
                        "new_text": f"0.{len(self.requests)}",
                        "expected_change": "试改",
                    },
                )
            read = self.call("read_materials", {"items": [{"id": first["preview_material_id"]}]})
            choose = self.call("finish_shader", {"candidate_id": first["candidate_id"], "assessment": "选旧稿", "remaining_targets": []})
            read["tool_calls"].append({**choose["tool_calls"][0], "id": "select-after-read"})
            return read

        self.response = respond
        self.render.side_effect = [_preview(1), _preview(2)]
        outcome = run_generation_from_planning(
            self.report,
            sketch_id="S1",
            options=replace(self.options, visual_memory=True, max_model_calls=last),
            revision_candidate=self.previous,
            revision_policy=self.policy,
        )
        self.assertEqual(outcome.stop_reason, "model_limit")
        self.assertIsNone(outcome.selected_candidate)
        self.assertIsNone(outcome.keep_reason)
        snapshot = json.loads((outcome.run_dir / "run.json").read_bytes())
        self.assertEqual(snapshot["selection_attempts"][-1]["candidate_id"], first["candidate_id"])
        self.assertIsNone(snapshot["selection_attempts"][-1]["comparison_digests"])
