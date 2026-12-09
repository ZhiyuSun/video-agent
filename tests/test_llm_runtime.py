"""通过模拟 HTTP 响应验证模型调用的错误边界。"""

import json
import os
import unittest
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import partial
from unittest.mock import patch

import httpx
from openai import OpenAI

from llm_types import Message
from runtime.llm import ModelCallError, OpenAIChatModel, call_model
from runtime.retry import call_with_retry


CONFIG = {
    "LLM_BASE_URL": "https://llm.example.test",
    "LLM_API_KEY": "fake-api-key",
    "LLM_MODEL": "test-model",
}
MESSAGES: list[Message] = [{"role": "user", "content": "写一份分镜"}]
DEEPSEEK_USAGE = {
    "prompt_tokens": 100, "prompt_cache_hit_tokens": 40, "prompt_cache_miss_tokens": 60,
    "completion_tokens": 20, "total_tokens": 120, "completion_tokens_details": {"reasoning_tokens": 5},
}


def chat_response(content="{}", *, finish_reason="stop", usage=None):
    choice = {"finish_reason": finish_reason, "message": {"role": "assistant", "content": content}}
    body = {"choices": [choice]}
    if usage is not None:
        body["usage"] = usage
    return 200, body, {}


@contextmanager
def mock_transport(outputs, *, deadline=60.0, config=CONFIG, request_seconds=0.0):
    responses = iter(outputs)
    requests = []
    waits = []
    now = 0.0

    def sleep(seconds):
        nonlocal now
        waits.append(seconds)
        now += seconds

    def respond(request):
        nonlocal now
        requests.append(request)
        now += request_seconds
        response = next(responses)
        if isinstance(response, type) and issubclass(response, httpx.RequestError):
            raise response("test failure", request=request)
        status, data, headers = response
        return httpx.Response(status, json=data, headers=headers)

    def client(**kwargs):
        return OpenAI(**kwargs, http_client=httpx.Client(transport=httpx.MockTransport(respond)))

    with (
        patch.dict(os.environ, config, clear=True),
        patch("runtime.llm.OpenAI", side_effect=client),
        patch("runtime.llm.sleep", side_effect=sleep),
        patch("runtime.llm.monotonic", side_effect=lambda: now),
        patch("runtime.llm.CALL_TIMEOUT_SECONDS", deadline),
    ):
        yield OpenAIChatModel(), requests, waits


class LLMRuntimeTest(unittest.TestCase):
    def test_usage_and_cost_are_unknown_when_response_has_no_usage(self):
        with mock_transport([chat_response()], config=dict(CONFIG, LLM_MODEL="deepseek-flash")) as (model, _, _):
            self.assertEqual(model(MESSAGES), "{}")

        attempt, = model.last_billing
        self.assertIsNone(attempt.usage)
        self.assertIsNone(attempt.cost_usd)

    def test_deepseek_fields_and_request_time_determine_cost(self):
        before_peak = datetime(2026, 12, 7, 0, 59, 59, tzinfo=timezone.utc)
        peak = datetime(2026, 12, 7, 1, 0, tzinfo=timezone.utc)
        usage = dict(DEEPSEEK_USAGE, prompt_tokens_details={"cached_tokens": 0})
        times = iter([before_peak, peak])
        with mock_transport(
            [(503, {}, {}), chat_response(usage=usage)], config=dict(CONFIG, LLM_MODEL="deepseek-flash"),
        ):
            model = OpenAIChatModel(utc_clock=lambda: next(times))
            self.assertEqual(model(MESSAGES), "{}")

        failed, succeeded = model.last_billing
        self.assertEqual(failed.requested_at_utc, before_peak.isoformat())
        self.assertIsNone(failed.cost_usd)
        self.assertEqual(succeeded.requested_at_utc, peak.isoformat())
        self.assertEqual((succeeded.usage.hit, succeeded.usage.miss, succeeded.usage.output, succeeded.usage.reasoning),
                         (40, 60, 20, 5))
        self.assertEqual(succeeded.cost_usd, 0.00004224)

    def test_truncated_response_retains_reported_usage(self):
        response = chat_response(finish_reason="length", usage=DEEPSEEK_USAGE)
        with mock_transport([response], config=dict(CONFIG, LLM_MODEL="deepseek-flash")):
            model = OpenAIChatModel(utc_clock=lambda: datetime(2026, 12, 7, tzinfo=timezone.utc))
            with self.assertRaises(ModelCallError) as caught:
                model(MESSAGES)

        self.assertEqual(caught.exception.code, "truncated")
        attempt, = model.last_billing
        self.assertEqual(attempt.cost_usd, 0.00002112)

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
                    with self.assertRaisesRegex(ModelCallError, missing) as caught:
                        call_model(MESSAGES)
                    client.assert_not_called()
                    self.assertEqual(caught.exception.code, "config_missing")
                    self.assertFalse(caught.exception.retryable)

    def test_length_raises_even_if_content_can_be_parsed_as_json(self):
        with mock_transport([chat_response(finish_reason="length")]) as (model, requests, waits):
            with self.assertRaisesRegex(ModelCallError, "finish_reason=length") as caught:
                model(MESSAGES)
            self.assertEqual(caught.exception.code, "truncated")
            self.assertFalse(caught.exception.retryable)
            self.assertEqual(len(requests), 1)
            self.assertEqual(waits, [])
            self.assertEqual(model.last_transport.error_codes, ["truncated"])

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
        self.assertEqual(caught.exception.code, "insufficient_balance")
        self.assertEqual(caught.exception.status_code, 402)
        self.assertFalse(caught.exception.retryable)

    def test_rate_limit_then_success(self):
        with mock_transport([(429, {}, {}), chat_response()]) as (model, requests, waits):
            self.assertEqual(model(MESSAGES), "{}")
            self.assertEqual(len(requests), 2)
            self.assertEqual(waits, [1.0])
            self.assertEqual(requests[0].content, requests[1].content)
            self.assertEqual(model.last_transport.attempt_count, 2)
            self.assertEqual(model.last_transport.error_codes, ["rate_limited", None])
            self.assertEqual(model.last_transport.wait_seconds, 1.0)

    def test_non_retryable_http_codes_only_send_one_request(self):
        for status, code in [(400, "invalid_request"), (401, "authentication"), (422, "invalid_request")]:
            with self.subTest(status=status), mock_transport([(status, {}, {})]) as (model, requests, waits):
                with self.assertRaises(ModelCallError) as caught:
                    model(MESSAGES)
                self.assertEqual(caught.exception.code, code)
                self.assertEqual(caught.exception.status_code, status)
                self.assertFalse(caught.exception.retryable)
                self.assertEqual(len(requests), 1)
                self.assertEqual(waits, [])

    def test_overload_exhausts_three_attempts(self):
        with mock_transport([(503, {}, {})] * 3) as (model, requests, waits):
            with self.assertRaises(ModelCallError) as caught:
                model(MESSAGES)
            self.assertEqual(caught.exception.code, "overloaded")
            self.assertEqual(caught.exception.status_code, 503)
            self.assertTrue(caught.exception.retryable)
            self.assertEqual(len(requests), 3)
            self.assertEqual(waits, [1.0, 2.0])
            self.assertEqual(model.last_transport.error_codes, ["overloaded"] * 3)
            self.assertEqual(model.last_transport.wait_seconds, 3.0)

    def test_retry_after_is_used_within_cap(self):
        outputs = [(429, {}, {"Retry-After": "4"}), (503, {}, {"Retry-After": "8"}), chat_response()]
        with mock_transport(outputs) as (model, requests, waits):
            self.assertEqual(model(MESSAGES), "{}")
            self.assertEqual(waits, [4.0, 8.0])
            self.assertEqual(model.last_transport.wait_seconds, 12.0)
            self.assertEqual([request.extensions["timeout"]["read"] for request in requests], [60.0, 56.0, 48.0])

    def test_retry_after_over_cap_abandons_retry(self):
        outputs = [(429, {}, {"Retry-After": "30"}), chat_response()]
        with mock_transport(outputs) as (model, requests, waits):
            with self.assertRaises(ModelCallError) as caught:
                model(MESSAGES)
            self.assertEqual(caught.exception.code, "rate_limited")
            self.assertEqual(caught.exception.status_code, 429)
            self.assertEqual(caught.exception.retry_after, 30.0)
            self.assertEqual(len(requests), 1)
            self.assertEqual(waits, [])
            self.assertEqual(model.last_transport.attempt_count, 1)
            self.assertEqual(model.last_transport.error_codes, ["rate_limited"])
            self.assertEqual(model.last_transport.wait_seconds, 0.0)

    def test_retry_after_ms_takes_precedence_and_invalid_value_falls_back(self):
        for milliseconds, expected_wait in [("2500", 2.5), ("invalid", 4.0)]:
            headers = {"retry-after-ms": milliseconds, "Retry-After": "4"}
            with self.subTest(milliseconds=milliseconds), mock_transport(
                [(429, {}, headers), chat_response()],
            ) as (model, requests, waits):
                self.assertEqual(model(MESSAGES), "{}")
                self.assertEqual(len(requests), 2)
                self.assertEqual(waits, [expected_wait])

    def test_retry_after_http_date(self):
        outputs = [(429, {}, {"Retry-After": "Tue, 08 Dec 2026 00:00:03 GMT"}), chat_response()]
        with (
            mock_transport(outputs) as (model, _, waits),
            patch("runtime.llm.datetime", wraps=datetime) as calendar_clock,
        ):
            calendar_clock.now.return_value = datetime(2026, 12, 8, tzinfo=timezone.utc)
            self.assertEqual(model(MESSAGES), "{}")
            self.assertEqual(waits, [3.0])

    def test_wait_that_leaves_no_time_is_skipped(self):
        for deadline in (2.0, 3.0):
            with self.subTest(deadline=deadline), mock_transport(
                [(503, {}, {"Retry-After": "3"})], deadline=deadline,
            ) as (model, requests, waits):
                with self.assertRaises(ModelCallError) as caught:
                    model(MESSAGES)
                self.assertEqual(caught.exception.code, "overloaded")
                self.assertEqual(len(requests), 1)
                self.assertEqual(waits, [])
                self.assertEqual(model.last_transport.wait_seconds, 0.0)

    def test_http_and_sdk_timeout_are_classified_separately_from_network_failure(self):
        for failure, code in [(httpx.ReadTimeout, "timeout"), (httpx.ConnectError, "network"), ((504, {}, {}), "timeout")]:
            with self.subTest(failure=failure), mock_transport([failure, chat_response()]) as (model, requests, _):
                self.assertEqual(model(MESSAGES), "{}")
                self.assertEqual(len(requests), 2)
                self.assertEqual(model.last_transport.error_codes, [code, None])

    def test_malformed_response_is_not_retried(self):
        for data in ({}, {"choices": []}, {"choices": [None]}, {"choices": [{"finish_reason": "stop"}]}):
            with self.subTest(data=data), mock_transport([(200, data, {})]) as (model, requests, waits):
                with self.assertRaises(ModelCallError) as caught:
                    model(MESSAGES)
                self.assertEqual(caught.exception.code, "invalid_response")
                self.assertFalse(caught.exception.retryable)
                self.assertEqual(len(requests), 1)
                self.assertEqual(waits, [])

    def test_unexpected_type_error_propagates_from_op(self):
        bug = TypeError("代码问题")

        def fail():
            raise bug

        with patch("runtime.llm.sleep") as sleep, self.assertRaises(TypeError) as caught:
            call_with_retry(fail, max_attempts=3, base_delay=1, max_delay=8, total_deadline=60, sleep=sleep)
        self.assertIs(caught.exception, bug)
        sleep.assert_not_called()


if __name__ == "__main__":
    unittest.main()
