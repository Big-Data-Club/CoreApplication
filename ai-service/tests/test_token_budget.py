"""Pure-stdlib tests for the provider-independent token budget helpers."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import unittest
import copy


_PATH = Path(__file__).resolve().parents[1] / "app/core/llm_gateway/token_budget.py"
_SPEC = importlib.util.spec_from_file_location("token_budget_under_test", _PATH)
assert _SPEC and _SPEC.loader
budget = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(budget)


class TokenBudgetTests(unittest.TestCase):
    def test_inline_images_are_visual_allowances_not_base64_text(self) -> None:
        messages = [{"role": "user", "content": [
            {"type": "text", "text": "Describe the figure."},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * 3_000_000}},
        ]}]
        original = copy.deepcopy(messages)
        tokens = budget.estimate_request_tokens(messages)
        assert 4096 <= tokens < 4500
        assert messages == original
        messages[0]["content"][1]["image_url"]["url"] = "https://example.test/frame.png"
        assert budget.estimate_request_tokens(messages) == tokens

    def test_multiple_images_and_long_text_still_consume_budget(self) -> None:
        image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
        two_images = [{"role": "user", "content": [image, image]}]
        assert budget.estimate_request_tokens(two_images) > 8192
        prose = [{"role": "user", "content": "data:image/png;base64," + "A" * 100_000}]
        assert budget.estimate_request_tokens(prose) > 40_000
        with_text = [{"role": "user", "content": [image, {"type": "text", "text": "x" * 30_000}]}]
        assert budget.estimate_request_tokens(with_text) > 12_000

    def test_large_source_is_split_without_losing_characters(self) -> None:
        source = ("Khái niệm quan trọng trong bài học. " * 900) + "KẾT THÚC"
        batches = budget.pack_by_token_budget([source], max_tokens=500)
        reconstructed = "".join(part for batch in batches for part in batch)

        self.assertGreater(len(batches), 1)
        self.assertEqual(reconstructed, source)
        self.assertTrue(all(
            budget.estimate_tokens(part) <= 500
            for batch in batches for part in batch
        ))

    def test_message_estimate_includes_structured_content(self) -> None:
        messages = [{
            "role": "user",
            "content": [{"type": "text", "text": "Nội dung"}],
        }]
        self.assertGreater(budget.estimate_messages_tokens(messages), 1)

    def test_request_estimate_includes_tool_schemas_and_tool_metadata(self) -> None:
        messages = [{
            "role": "tool",
            "content": "Kết quả tìm kiếm",
            "tool_call_id": "call_" + ("x" * 100),
        }]
        with_tools = budget.estimate_request_tokens(messages, {
            "tools": [{
                "type": "function",
                "function": {
                    "name": "search_course_materials",
                    "parameters": {"description": "x" * 4000},
                },
            }],
            "tool_choice": "auto",
        })

        self.assertGreater(with_tools, budget.estimate_messages_tokens(messages) + 1000)


if __name__ == "__main__":
    unittest.main()
