import os
from argparse import Namespace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from scripts.template_reuse_pilot import (
    NEUTRAL,
    _bind_input,
    _bind_planning_pair,
    _case,
    _locked_snapshot,
    _model_fingerprint,
    _tree_digest,
    _write_json,
)


class TemplateReusePilotTest(TestCase):
    def test_neutral_and_original_modes_bind_same_reference_with_distinct_prompts(self) -> None:
        for case in ("T-C2-15", "T-C4-15"):
            with self.subTest(case=case):
                neutral_image, neutral_request = _case(Namespace(png=None, case=case, prompt="neutral"))
                original_image, original_request = _case(Namespace(png=None, case=case, prompt="original"))
                self.assertEqual(neutral_image, original_image)
                self.assertEqual(neutral_request, NEUTRAL)
                self.assertNotEqual(neutral_request, original_request)

    def test_repeat_preserves_original_input_and_rejects_changed_request(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "src"
            source.mkdir()
            (source / "rule.md").write_text("rule 1")
            _bind_input(root, source, b"reference", NEUTRAL)
            manifest = (root / "input.json").read_bytes()
            _bind_input(root, source, b"reference", NEUTRAL)
            with self.assertRaises(ValueError):
                _bind_input(root, source, b"reference", "different request")
            self.assertEqual((root / "input.json").read_bytes(), manifest)

    def test_modified_rule_cannot_resume_frozen_snapshot(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            snapshot = root / "source/pilot"
            source = snapshot / "apps/shader_deep/src"
            source.mkdir(parents=True)
            rule = source / "rule.md"
            rule.write_text("rule 1")
            _write_json(snapshot / "identity.json", {"source_sha256": _tree_digest(source)})
            self.assertEqual(_locked_snapshot(root, "pilot"), source)
            rule.write_text("rule 2")
            with self.assertRaises(ValueError):
                _locked_snapshot(root, "pilot")

    def test_planning_pair_rejects_a_different_observation_digest(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            binding = {"observation_sha256": "one", "request": "same request", "time": 0.0}
            _bind_planning_pair(root, 1, binding)
            _bind_planning_pair(root, 1, binding)
            with self.assertRaises(ValueError):
                _bind_planning_pair(root, 1, {**binding, "observation_sha256": "two"})

    def test_model_fingerprint_detects_inference_changes_but_ignores_credentials(self) -> None:
        with patch.dict(os.environ, {"OPENROUTER_BASE_URL": "https://example.test/v1", "OPENROUTER_REASONING_EFFORT": "low"}):
            baseline = _model_fingerprint("OPENROUTER")
            with patch.dict(os.environ, {"OPENROUTER_BASE_URL": "https://anonymous:placeholder@example.test/v1?token=placeholder"}):
                self.assertEqual(_model_fingerprint("OPENROUTER"), baseline)
            with patch.dict(os.environ, {"OPENROUTER_BASE_URL": "https://example.test/proxy"}):
                self.assertNotEqual(_model_fingerprint("OPENROUTER"), baseline)
            with patch.dict(os.environ, {"OPENROUTER_REASONING_EFFORT": "high"}):
                self.assertNotEqual(_model_fingerprint("OPENROUTER"), baseline)
