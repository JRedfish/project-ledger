"""llm.py 的离线测试：不联网、不读真实配置。

真实调用另做人工验证（见 README / 对话记录），测试只覆盖配置解析、
错误处理和 JSON 抽取，这样 CI 里不会花钱也不会因为断网失败。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict
from unittest import mock

from ledger import llm

SAMPLE_CONFIG = """\
# 顶部注释
model:
  # 注释行
  default: "deepseek-flash"
  provider: "deepseek"
  base_url: https://api.deepseek.com
  api_mode: chat_completions
  key_env: TEST_API_KEY

  # 更深一层的结构不该被读成 model 的键
  fallback:
    default: "should-not-leak"
    provider: "nope"

tools:
  enabled: true
"""


def write_config(home: Path, text: str = SAMPLE_CONFIG) -> None:
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text(text, encoding="utf-8")


class ConfigParsingTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name) / "hermes-home"
        write_config(self.home)
        (self.home / ".env").write_text("TEST_API_KEY=from-dotenv\n", encoding="utf-8")

    def test_reads_only_the_model_block(self):
        values = llm._read_model_block(self.home / "config.yaml")
        self.assertEqual(values["default"], "deepseek-flash")
        self.assertEqual(values["base_url"], "https://api.deepseek.com")
        self.assertNotIn("should-not-leak", values.values())
        self.assertNotIn("enabled", values)

    def test_builds_endpoint_from_base_url(self):
        settings = llm.load_model_config(home=self.home, environ={})
        self.assertEqual(settings.model, "deepseek-flash")
        self.assertEqual(settings.endpoint, "https://api.deepseek.com/chat/completions")

    def test_process_env_wins_over_dotenv(self):
        settings = llm.load_model_config(
            home=self.home, environ={"TEST_API_KEY": "from-process"}
        )
        self.assertEqual(settings.api_key, "from-process")

    def test_dotenv_is_the_fallback(self):
        settings = llm.load_model_config(home=self.home, environ={})
        self.assertEqual(settings.api_key, "from-dotenv")

    def test_missing_key_in_both_places_raises(self):
        (self.home / ".env").unlink()
        with self.assertRaises(llm.LLMError) as caught:
            llm.load_model_config(home=self.home, environ={})
        self.assertIn("TEST_API_KEY", str(caught.exception))

    def test_missing_config_key_names_what_is_missing(self):
        write_config(self.home, "model:\n  default: x\n")
        with self.assertRaises(llm.LLMError) as caught:
            llm.load_model_config(home=self.home, environ={})
        message = str(caught.exception)
        self.assertIn("provider", message)
        self.assertIn("base_url", message)

    def test_unsupported_api_mode_raises(self):
        write_config(self.home, SAMPLE_CONFIG.replace("chat_completions", "anthropic_messages"))
        with self.assertRaises(llm.LLMError) as caught:
            llm.load_model_config(home=self.home, environ={})
        self.assertIn("anthropic_messages", str(caught.exception))

    def test_missing_config_file_raises(self):
        with self.assertRaises(llm.LLMError):
            llm.load_model_config(home=Path(self._tmp.name) / "nope", environ={})


class CompleteTest(unittest.TestCase):
    def setUp(self):
        self.config = llm.ModelConfig(
            model="test-model",
            provider="test",
            base_url="https://example.invalid",
            api_mode="chat_completions",
            key_env="TEST_API_KEY",
            api_key="secret",
        )

    def test_sends_expected_payload_and_returns_text(self):
        captured: Dict[str, Any] = {}

        def fake_post(url, payload, api_key, timeout):
            captured.update(url=url, payload=payload, api_key=api_key)
            return {"choices": [{"message": {"content": "回答"}}]}

        with mock.patch.object(llm, "_post_json", side_effect=fake_post):
            text = llm.complete("问题", system="你是助手", config=self.config)

        self.assertEqual(text, "回答")
        self.assertEqual(captured["url"], "https://example.invalid/chat/completions")
        self.assertEqual(captured["api_key"], "secret")
        self.assertEqual(captured["payload"]["model"], "test-model")
        self.assertEqual(
            captured["payload"]["messages"],
            [
                {"role": "system", "content": "你是助手"},
                {"role": "user", "content": "问题"},
            ],
        )

    def test_rejects_empty_prompt(self):
        with self.assertRaises(ValueError):
            llm.complete("   ", config=self.config)

    def test_unexpected_response_shape_raises(self):
        with mock.patch.object(llm, "_post_json", return_value={"unexpected": True}):
            with self.assertRaises(llm.LLMError):
                llm.complete("问题", config=self.config)

    def test_empty_content_with_reasoning_explains_the_cause(self):
        response = {
            "choices": [
                {"message": {"content": "", "reasoning_content": "思考了很久" * 20}}
            ]
        }
        with mock.patch.object(llm, "_post_json", return_value=response):
            with self.assertRaises(llm.LLMError) as caught:
                llm.complete("问题", max_tokens=200, config=self.config)
        message = str(caught.exception)
        self.assertIn("推理", message)
        self.assertIn("max_tokens=200", message)


class ExtractJsonTest(unittest.TestCase):
    def test_plain_json(self):
        self.assertEqual(llm.extract_json('{"a": 1}'), {"a": 1})

    def test_fenced_json(self):
        self.assertEqual(llm.extract_json('```json\n{"a": 1}\n```'), {"a": 1})

    def test_prose_around_json(self):
        text = '好的，结果如下：\n{"slug": "beijing-housing", "confidence": 0.9}\n希望有帮助。'
        self.assertEqual(
            llm.extract_json(text),
            {"slug": "beijing-housing", "confidence": 0.9},
        )

    def test_array_is_accepted(self):
        self.assertEqual(llm.extract_json("结果是 [1, 2, 3]"), [1, 2, 3])

    def test_no_json_raises(self):
        with self.assertRaises(llm.LLMError):
            llm.extract_json("我不知道")

    def test_truncated_json_raises(self):
        with self.assertRaises(llm.LLMError):
            llm.extract_json('{"a": 1')


if __name__ == "__main__":
    unittest.main()
