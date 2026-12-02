"""确保模型、服务地址和凭据来自同一配置组."""

from __future__ import annotations

import os
from unittest import TestCase
from unittest.mock import patch

from shader_deep.infrastructure.llm.client import build_model, workflow_role_output_limit

LEGACY = {"MICU_MODEL": "legacy-fixture", "MICU_BASE_URL": "https://legacy.invalid/v1", "MICU_API_KEY": "legacy-fixture-key"}
DEEPSEEK = {"DS_MICU_MODEL": "deepseek-fixture", "DS_MICU_BASE_URL": "https://deepseek.invalid/v1", "DS_MICU_API_KEY": "ds-fixture-key"}
OPENROUTER = {
    "OPENROUTER_MODEL": "openrouter-fixture",
    "OPENROUTER_BASE_URL": "https://openrouter.ai/api/v1",
    "OPENROUTER_API_KEY": "router-fixture-key",
}


class ModelConfigTests(TestCase):
    def test_glm_flash_reserves_output_for_tools_unless_effort_is_explicit(self) -> None:
        for setting, expected in (("", "low"), ("high", "high"), ("max", "max")):
            environment = {**OPENROUTER, "OPENROUTER_MODEL": "z-ai/glm-5.3-flash", "OPENROUTER_REASONING_EFFORT": setting}
            with self.subTest(setting=setting), patch.dict(os.environ, environment, clear=True):
                self.assertEqual(build_model().extra_body["reasoning"], {"effort": expected})

    def test_workflow_role_uses_the_injected_model_and_its_explicit_output_limit(self) -> None:
        with patch.dict(os.environ, OPENROUTER, clear=True):
            other = build_model()
        requested = other.model_copy(update={"model_name": "z-ai/glm-5.3-flash", "max_tokens": 90_000})
        self.assertEqual(workflow_role_output_limit(131_072, requested), 90_000)
        bounded = requested.model_copy(update={"extra_body": {"max_tokens": 120_000}, "model_kwargs": {"max_completion_tokens": 80_000}})
        self.assertEqual(workflow_role_output_limit(131_072, bounded), 80_000)
        self.assertEqual(workflow_role_output_limit(131_072, other), 131_072)

    def test_invalid_openrouter_provider_sort_fails_before_request(self) -> None:
        with (
            patch.dict(os.environ, {**OPENROUTER, "OPENROUTER_PROVIDER_SORT": "unexpected"}, clear=True),
            self.assertRaisesRegex(ValueError, "OPENROUTER_PROVIDER_SORT"),
        ):
            build_model()

    def test_invalid_openrouter_reasoning_effort_fails_before_request(self) -> None:
        with (
            patch.dict(os.environ, {**OPENROUTER, "OPENROUTER_REASONING_EFFORT": "unexpected"}, clear=True),
            self.assertRaisesRegex(ValueError, "OPENROUTER_REASONING_EFFORT"),
        ):
            build_model()

    def test_openrouter_group_takes_priority_without_mixing_credentials(self) -> None:
        with patch.dict(os.environ, {**LEGACY, **DEEPSEEK, **OPENROUTER}, clear=True):
            model = build_model()
        self.assertEqual(model.model_name, OPENROUTER["OPENROUTER_MODEL"])
        self.assertEqual(model.openai_api_base, OPENROUTER["OPENROUTER_BASE_URL"])
        self.assertEqual(model.openai_api_key.get_secret_value(), OPENROUTER["OPENROUTER_API_KEY"])
        self.assertFalse(model.use_responses_api)
        self.assertEqual(model.extra_body, {"provider": {"require_parameters": True}})

    def test_incomplete_openrouter_group_does_not_borrow_another_key(self) -> None:
        with (
            patch.dict(os.environ, {**DEEPSEEK, **OPENROUTER, "OPENROUTER_API_KEY": ""}, clear=True),
            self.assertRaisesRegex(ValueError, "OPENROUTER_API_KEY"),
        ):
            build_model()

    def test_empty_openrouter_placeholders_preserve_deepseek_selection(self) -> None:
        with patch.dict(os.environ, {**DEEPSEEK, **dict.fromkeys(OPENROUTER, " ")}, clear=True):
            model = build_model()
        self.assertEqual(model.model_name, DEEPSEEK["DS_MICU_MODEL"])

    def test_deepseek_group_is_default_when_both_are_configured(self) -> None:
        with patch.dict(os.environ, {**LEGACY, **DEEPSEEK}, clear=True):
            model = build_model()
        self.assertEqual(model.model_name, DEEPSEEK["DS_MICU_MODEL"])
        self.assertEqual(model.openai_api_base, DEEPSEEK["DS_MICU_BASE_URL"])
        self.assertEqual(model.openai_api_key.get_secret_value(), DEEPSEEK["DS_MICU_API_KEY"])

    def test_legacy_group_remains_supported(self) -> None:
        with patch.dict(os.environ, LEGACY, clear=True):
            model = build_model()
        self.assertEqual(model.model_name, LEGACY["MICU_MODEL"])
        self.assertEqual(model.openai_api_key.get_secret_value(), LEGACY["MICU_API_KEY"])

    def test_incomplete_deepseek_group_does_not_borrow_legacy_key(self) -> None:
        environment = {**LEGACY, **DEEPSEEK, "DS_MICU_API_KEY": ""}
        with patch.dict(os.environ, environment, clear=True), self.assertRaisesRegex(ValueError, "DS_MICU_API_KEY"):
            build_model()

    def test_empty_deepseek_placeholders_allow_legacy_configuration(self) -> None:
        with patch.dict(os.environ, {**LEGACY, **dict.fromkeys(DEEPSEEK, " ")}, clear=True):
            model = build_model()
        self.assertEqual(model.model_name, LEGACY["MICU_MODEL"])
