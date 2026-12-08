"""通过模拟 HTTP 响应验证模型调用的错误边界。"""

import json
import os
import unittest
from functools import partial
from unittest.mock import patch

import httpx
from openai import OpenAI

from llm_types import Message
from runtime.llm import ModelCallError, OpenAIChatModel, call_model


CONFIG = {
    "LLM_BASE_URL": "https://llm.example.test",
    "LLM_API_KEY": "fake-api-key",
    "LLM_MODEL": "test-model",
}
MESSAGES: list[Message] = [{"role": "user", "content": "写一份分镜"}]


class LLMRuntimeTest(unittest.TestCase):
    def call_with_response(self, status_code: int, body: dict, *, thinking=None) -> str:
        def respond(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.method, "POST")
            self.assertEqual(request.url.path, "/chat/completions")
            payload = json.loads(request.content)
            if thinking is None:
                self.assertNotIn("thinking", payload)
            else:
                self.assertEqual(payload["thinking"], {"type": thinking})
            return httpx.Response(status_code, json=body)

        with httpx.Client(transport=httpx.MockTransport(respond)) as http_client:
            # 保留 SDK 的状态码与响应解析逻辑，只替换真实网络请求。
            with (
                patch("runtime.llm.OpenAI", side_effect=partial(OpenAI, http_client=http_client)),
                patch.dict(os.environ, CONFIG, clear=True),
            ):
                model = call_model if thinking is None else OpenAIChatModel(thinking=thinking)
                return model(MESSAGES)

    def test_sends_explicit_thinking_setting(self):
        choice = {"finish_reason": "stop", "message": {"role": "assistant", "content": "{}"}}
        for thinking in ("enabled", "disabled"):
            with self.subTest(thinking=thinking):
                self.assertEqual(self.call_with_response(200, {"choices": [choice]}, thinking=thinking), "{}")

    def test_missing_environment_variable_fails_before_creating_client(self):
        for missing in CONFIG:
            with self.subTest(missing=missing):
                config = CONFIG.copy()
                del config[missing]
                with patch.dict(os.environ, config, clear=True), patch("runtime.llm.OpenAI") as client:
                    with self.assertRaisesRegex(ModelCallError, missing):
                        call_model(MESSAGES)
                    client.assert_not_called()

    def test_length_raises_even_if_content_can_be_parsed_as_json(self):
        choice = {"finish_reason": "length", "message": {"role": "assistant", "content": "{}"}}

        with self.assertRaisesRegex(ModelCallError, "finish_reason=length"):
            self.call_with_response(200, {"choices": [choice]})

    def test_blank_content_is_returned_unchanged(self):
        for content in ("", " \t\n "):
            with self.subTest(content=content):
                choice = {"finish_reason": "stop", "message": {"role": "assistant", "content": content}}
                self.assertEqual(self.call_with_response(200, {"choices": [choice]}), content)

    def test_http_4xx_becomes_model_call_error_with_redacted_detail(self):
        body = {"error": {"message": f"Insufficient Balance for {CONFIG['LLM_API_KEY']}"}}

        with self.assertRaisesRegex(ModelCallError, "HTTP 402.*Insufficient Balance") as caught:
            self.call_with_response(402, body)
        self.assertNotIn(CONFIG["LLM_API_KEY"], str(caught.exception))


if __name__ == "__main__":
    unittest.main()
