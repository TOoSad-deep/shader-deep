"""验证试点回执通过真实聊天调用触发并只存指纹."""

from __future__ import annotations

import base64
import json
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.runnables import RunnableLambda

from scripts.template_reuse_receipts import capture_request_receipts
from shader_deep.agents.generation.context import _message as generation_message
from shader_deep.infrastructure.llm.messages import _message as planning_message

OBSERVATION = "a" * 64
PLANNING = "b" * 64
PNG = b"\x89PNG\r\n\x1a\nimage-bytes"
URL = "data:image/png;base64," + base64.b64encode(PNG).decode()
NOTES = ["private grouping text"]
SELECTED = {"composition": "private composition text"}


class RequestReceiptTests(TestCase):
    def test_inherits_and_records_only_real_request_fingerprints(self) -> None:
        planning = planning_message(
            {
                "scope": "whole_scene",
                "observation_sha256": OBSERVATION,
                "observations": {},
                "generation_constraints": {},
                "context_notes": NOTES,
                "user_request": "private user prompt",
            },
            URL,
        )
        body = {
            "kind": "generation_task_context",
            "planning_scheme": {
                "schema_version": "scene_planning_v1",
                "content_sha256": PLANNING,
                "observation_sha256": OBSERVATION,
                "selected": SELECTED,
            },
        }
        generation = generation_message(json.dumps(body), (), "task", {})
        model = FakeListChatModel(responses=["ok"])
        chain = RunnableLambda(model.invoke)
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "receipts.jsonl"
            with capture_request_receipts(path):
                reply = chain.invoke([planning, generation, HumanMessage(generation.content), AIMessage(planning.content)])
            model.invoke([planning, generation])
            content = path.read_text()
        self.assertEqual(reply.content, "ok")
        receipts = [json.loads(line) for line in content.splitlines()]
        self.assertEqual(
            [set(item) for item in receipts],
            [
                {"stage", "recorded_at", "observation_sha256", "context_notes_sha256", "reference_sha256"},
                {"stage", "recorded_at", "planning_sha256", "observation_sha256", "selected_sha256"},
            ],
        )
        self.assertEqual(receipts[0]["stage"], "planning")
        self.assertEqual(receipts[0]["observation_sha256"], OBSERVATION)
        self.assertEqual(receipts[0]["context_notes_sha256"], sha256(b'["private grouping text"]').hexdigest())
        self.assertEqual(receipts[0]["reference_sha256"], sha256(PNG).hexdigest())
        self.assertEqual(receipts[1]["stage"], "generation")
        self.assertEqual(receipts[1]["planning_sha256"], PLANNING)
        self.assertEqual(receipts[1]["observation_sha256"], OBSERVATION)
        self.assertEqual(receipts[1]["selected_sha256"], sha256(b'{"composition":"private composition text"}').hexdigest())
        for private in ("private grouping text", "private composition text", "private user prompt", URL):
            self.assertNotIn(private, content)

    def test_unrelated_calls_do_not_create_file(self) -> None:
        model = FakeListChatModel(responses=["ok"])
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "receipts.jsonl"
            with capture_request_receipts(path):
                model.invoke([HumanMessage("hello"), planning_message({"scope": "whole_scene", "observation_sha256": OBSERVATION}, URL)])
            self.assertFalse(path.exists())
