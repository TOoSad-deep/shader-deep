"""检验旧版本只读、原件迁移、提交中断和跨阶段策略隔离."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from shader_deep.infrastructure.configuration import template_reuse_pilot_enabled
from shader_deep.infrastructure.storage.snapshots import write_snapshot
from shader_deep.infrastructure.storage.vista import publish_history_json, publish_image
from shader_deep.workflows.optimization_workflow import (
    GateADecision,
    advance_workflow,
    migrate_workflow,
    read_committed_workflow,
    read_workflow,
    workflow_actions,
)
from shader_deep.workflows.optimization_workflow.stages import _Context
from shader_deep.workflows.optimization_workflow.storage import _save
from tests.unit_tests.fixtures.gate_decision import approved
from tests.unit_tests.workflows import test_optimization_workflow as fixture


class WorkflowCommitTests(TestCase):
    def setUp(self) -> None:
        self.fixture = fixture.OptimizationWorkflowTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.path = self.root / "workflow.json"

    def _legacy(self, **changes: object) -> str:
        # 用旧版实际字段构造原始字节, 不经过新版模型重存.
        png = self.fixture.reference.read_bytes()
        (self.root / "reference.png").write_bytes(png)
        record = publish_image(self.root / "vista", label="reference", png=png)
        history = publish_history_json(
            self.root,
            {
                "reference": record,
                "phase": "gate_a",
                "round": 0,
                "best_candidate": None,
                "manual_best_candidate": None,
                "current_candidate": None,
                "candidates": [],
                "attempts": [],
                "reason": None,
                "previous": None,
            },
        )
        self.path.write_bytes(
            json.dumps(
                {
                    "schema_version": "shader_workflow_v1",
                    "revision": 7,
                    "directory": str(self.root),
                    "phase": "gate_a",
                    "reference_sha256": hashlib.sha256(png).hexdigest(),
                    "request": "复现参考图",
                    "width": 32,
                    "height": 24,
                    "vista_reference_record": record,
                    "vista_history_record": history,
                    "remaining_model_calls": 5,
                    **changes,
                }
            ).encode()
        )
        return hashlib.sha256(self.path.read_bytes()).hexdigest()

    def test_old_bytes_read_only_until_independently_pinned(self) -> None:
        digest = self._legacy()
        state = read_workflow(self.root)
        self.assertFalse(workflow_actions(state))
        with self.assertRaisesRegex(ValueError, "旧版"):
            advance_workflow(self.root, approved(state, GateADecision(action="archive")))
        with self.assertRaisesRegex(ValueError, "独立摘要"):
            migrate_workflow(self.root, expected_revision=7, expected_sha256="0" * 64, template_reuse_pilot=True)
        self.assertEqual(hashlib.sha256(self.path.read_bytes()).hexdigest(), digest)
        migrated = migrate_workflow(self.root, expected_revision=7, expected_sha256=digest, template_reuse_pilot=True)
        self.assertEqual((migrated.migrated_from, migrated.revision, migrated.remaining_model_calls), (digest, 8, 5))
        self.assertEqual(read_workflow(self.root), migrated)
        self.assertEqual(json.loads(self.path.read_bytes())["schema_version"], "shader_workflow_v2")
        self.assertEqual(hashlib.sha256((self.root / "workflow-previous.json").read_bytes()).hexdigest(), digest)
        self.assertEqual(advance_workflow(self.root, approved(migrated, GateADecision(action="archive"))).phase, "blocked")

    def test_unsettled_v1_cannot_become_writable_or_regain_budget(self) -> None:
        for condition in ({"inflight": "generation"}, {"unconfirmed_requests": 1, "request_attempts": 1}):
            with self.subTest(condition=condition):
                digest = self._legacy(**condition)
                with self.assertRaisesRegex(ValueError, "未结算"):
                    migrate_workflow(self.root, expected_revision=7, expected_sha256=digest, template_reuse_pilot=False)
                self.assertFalse((self.root / "workflow-head.json").exists())
                self.assertEqual(hashlib.sha256(self.path.read_bytes()).hexdigest(), digest)

    def test_stale_complete_snapshot_rejected_even_when_its_history_is_valid(self) -> None:
        initial = self.fixture.generate_one()
        root = Path(initial.directory)
        old = (root / "workflow.json").read_bytes()
        current = _Context(initial).update(remaining_model_calls=1)
        self.assertEqual(read_committed_workflow(root), current)
        (root / "workflow.json").write_bytes(old)
        with self.assertRaisesRegex(ValueError, "最新提交"):
            read_workflow(root)
        with self.assertRaisesRegex(ValueError, "最新提交"):
            _Context(initial).update(remaining_model_calls=2)
        with self.assertRaisesRegex(ValueError, "最后提交"):
            read_committed_workflow(root)

    def test_interrupted_publication_exposes_only_prior_commit_and_never_sends(self) -> None:
        for point in ("workflow.json", "workflow-head.json"):
            with self.subTest(point=point):
                state = self.fixture.generate_one()
                root = Path(state.directory)

                def interrupt(path: Path, value: object, *, point: str = point) -> None:
                    if path.name == point:
                        msg = "模拟替换中断"
                        raise OSError(msg)
                    write_snapshot(path, value)

                with patch("shader_deep.workflows.optimization_workflow.storage.write_snapshot", side_effect=interrupt), self.assertRaises(OSError):
                    _Context(state).update(reason="未提交", remaining_model_calls=0, phase="blocked")
                self.assertEqual(read_committed_workflow(root), state)
                with self.assertRaisesRegex(ValueError, "未结算"):
                    read_workflow(root)
                with self.assertRaisesRegex(ValueError, "未结算"):
                    _save(state.model_copy(update={"revision": state.revision + 1}))

    def test_pilot_is_frozen_for_request_and_isolated_after_restart(self) -> None:
        with patch.dict(os.environ, {"SHADER_DEEP_TEMPLATE_REUSE_PILOT": "1"}):
            state = self.fixture.generate_one()
        with patch.dict(os.environ, {"SHADER_DEEP_TEMPLATE_REUSE_PILOT": "0"}):
            context = _Context(read_workflow(Path(state.directory)))
            self.assertTrue(context.invoke("analysis", 1, lambda _: template_reuse_pilot_enabled(), lambda *_: 1))
            self.assertFalse(template_reuse_pilot_enabled())
            with self.assertRaisesRegex(ValueError, "冻结"):
                context.update(template_reuse_pilot=False)
            self.assertTrue(read_workflow(Path(state.directory)).template_reuse_pilot)
