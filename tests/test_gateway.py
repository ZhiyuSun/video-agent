"""用模拟 HTTP 验证网关路由、错误合同和共享时限。"""

import json
import unittest
from datetime import datetime, timezone
from typing import get_args
from unittest.mock import patch

from llm_types import Message, ModelCallError, ModelCallErrorCode
from runtime.gateway import ModelGateway, _FALLBACK_BY_CODE
from runtime.llm import OpenAIChatModel
from tests.test_llm_runtime import CONFIG, DEEPSEEK_USAGE, MESSAGES, chat_response, mock_transport


FALLBACK_CONFIG = dict(CONFIG, LLM_FALLBACK_MODEL="backup-model")
OVERLOADED = (503, {}, {})
IMAGE_MESSAGES: list[Message] = [{"role": "user", "content": [
    {"type": "text", "text": "审查实际画面"},
    {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
]}]


class GatewayTest(unittest.TestCase):
    def assert_request_models(self, requests, models):
        self.assertEqual(len(requests), len(models))
        self.assertEqual([json.loads(request.content)["model"] for request in requests], models)

    def test_policy_covers_every_error_code(self):
        self.assertEqual(set(_FALLBACK_BY_CODE), set(get_args(ModelCallErrorCode)))

    def test_image_request_skips_text_only_backup(self):
        config = dict(FALLBACK_CONFIG, LLM_SUPPORTS_VISION="true")
        with mock_transport([OVERLOADED] * 3, config=config) as (_, requests, _):
            gateway = ModelGateway("storyboard")
            with self.assertRaises(ModelCallError) as caught:
                gateway(IMAGE_MESSAGES)
        self.assertEqual(caught.exception.code, "overloaded")
        self.assert_request_models(requests, ["test-model"] * 3)
        self.assertEqual([json.loads(request.content)["messages"] for request in requests], [IMAGE_MESSAGES] * 3)

    def test_image_request_can_use_vision_backup(self):
        config = dict(FALLBACK_CONFIG, LLM_SUPPORTS_VISION="1", LLM_FALLBACK_SUPPORTS_VISION="1")
        with mock_transport([OVERLOADED] * 3 + [chat_response()], config=config) as (_, requests, _):
            gateway = ModelGateway("storyboard")
            self.assertEqual(gateway(IMAGE_MESSAGES), "{}")
        self.assert_request_models(requests, ["test-model"] * 3 + ["backup-model"])
        self.assertEqual(gateway.last_transport.served_route, 2)

    def test_image_request_needs_at_least_one_vision_route(self):
        with mock_transport([], config=FALLBACK_CONFIG) as (_, requests, _):
            gateway = ModelGateway("storyboard")
            with self.assertRaises(ModelCallError) as caught:
                gateway(IMAGE_MESSAGES)
        self.assertEqual(caught.exception.code, "config_invalid")
        self.assertEqual(requests, [])

    def test_fallback_after_primary_retries_uses_only_remaining_time(self):
        config = dict(FALLBACK_CONFIG, LLM_FALLBACK_BASE_URL="https://backup.example.test", LLM_FALLBACK_API_KEY="alt-key")
        responses = [OVERLOADED] * 3 + [chat_response("backup reply")]
        with mock_transport(responses, config=config, deadline=12, request_seconds=2) as (_, requests, waits):
            gateway = ModelGateway("storyboard", thinking="disabled")
            self.assertEqual(gateway(MESSAGES), "backup reply")

        self.assertEqual(waits, [1.0, 2.0])
        self.assertEqual([request.url.host for request in requests], ["llm.example.test"] * 3 + ["backup.example.test"])
        self.assertEqual([request.extensions["timeout"]["read"] for request in requests], [12, 9, 5, 3])
        self.assert_request_models(requests, ["test-model"] * 3 + ["backup-model"])
        payloads = [json.loads(request.content) for request in requests]
        for payload in payloads:
            self.assertEqual(payload["messages"], MESSAGES)
            self.assertEqual(payload["thinking"], {"type": "disabled"})
        self.assertEqual(requests[-1].headers["Authorization"], "Bearer alt-key")
        self.assertEqual(gateway.redact("fake-api-key alt-key"), "[已隐藏] [已隐藏]")
        stats = gateway.last_transport
        self.assertEqual(stats.served_model, "backup-model")
        self.assertEqual(stats.served_route, 2)
        self.assertEqual(stats.attempt_count, 4)
        self.assertEqual(stats.error_codes, ["overloaded"] * 3 + [None])
        self.assertEqual([(route.error_type, route.wait_seconds) for route in stats.routes], [("overloaded", 3.0), (None, 0.0)])

    def test_primary_success_never_contacts_backup(self):
        status, body, headers = chat_response()
        reply = (status, dict(body, model="test-model-revision"), headers)
        with mock_transport([OVERLOADED, reply], config=FALLBACK_CONFIG) as (_, requests, waits):
            gateway = ModelGateway("storyboard")
            self.assertEqual(gateway(MESSAGES), "{}")
        self.assert_request_models(requests, ["test-model"] * 2)
        self.assertEqual(waits, [1.0])
        self.assertEqual(gateway.last_transport.served_route, 1)
        self.assertEqual(gateway.last_transport.served_model, "test-model-revision")
        self.assertEqual(len(gateway.last_transport.routes), 1)

    def test_overall_deadline_limits_primary_and_backup(self):
        responses = [(429, {}, {"Retry-After": "30"}), chat_response("backup reply")]
        with mock_transport(responses, config=FALLBACK_CONFIG, request_seconds=2) as (_, requests, waits):
            gateway = ModelGateway("storyboard")
            self.assertEqual(gateway(MESSAGES, deadline=5), "backup reply")

        self.assert_request_models(requests, ["test-model", "backup-model"])
        self.assertEqual([request.extensions["timeout"]["read"] for request in requests], [5, 3])
        self.assertEqual(waits, [])

    def test_configuration_account_and_request_errors_never_switch(self):
        for response, code in [
            ((400, {}, {}), "invalid_request"), ((401, {}, {}), "authentication"),
            ((402, {}, {}), "insufficient_balance"), (chat_response(finish_reason="length"), "truncated"),
        ]:
            with self.subTest(code=code), mock_transport([response], config=FALLBACK_CONFIG) as (_, requests, waits):
                gateway = ModelGateway("storyboard")
                with self.assertRaises(ModelCallError) as caught:
                    gateway(MESSAGES)
                self.assertEqual(caught.exception.code, code)
                self.assert_request_models(requests, ["test-model"])
                self.assertEqual(waits, [])
                self.assertEqual(len(gateway.last_transport.routes), 1)

        configs = [(dict(FALLBACK_CONFIG, LLM_API_KEY=""), "config_missing"),
                   (dict(FALLBACK_CONFIG, LLM_BASE_URL="invalid"), "config_invalid")]
        for config, code in configs:
            with self.subTest(code=code), mock_transport([], config=config) as (_, requests, _):
                gateway = ModelGateway("storyboard")
                with self.assertRaises(ModelCallError) as caught:
                    gateway(MESSAGES)
                self.assertEqual(caught.exception.code, code)
                self.assertEqual(requests, [])
                self.assertEqual([route.error_type for route in gateway.last_transport.routes], [code])

    def test_retry_after_above_cap_switches_without_waiting_or_repeating_primary(self):
        responses = [(429, {}, {"Retry-After": "30"}), chat_response("backup reply")]
        with mock_transport(responses, config=FALLBACK_CONFIG) as (_, requests, waits):
            gateway = ModelGateway("storyboard")
            self.assertEqual(gateway(MESSAGES), "backup reply")

        self.assert_request_models(requests, ["test-model", "backup-model"])
        self.assertEqual(waits, [])
        self.assertEqual(gateway.last_transport.wait_seconds, 0.0)
        self.assertEqual(gateway.last_transport.error_codes, ["rate_limited", None])
        self.assertEqual(gateway.last_transport.served_route, 2)

    def test_both_routes_exhaust_retries_and_expose_backup_error(self):
        responses = [OVERLOADED] * 3 + [(504, {}, {})] * 3
        with mock_transport(responses, config=FALLBACK_CONFIG) as (_, requests, waits):
            gateway = ModelGateway("storyboard")
            with self.assertRaises(ModelCallError) as caught:
                gateway(MESSAGES)

        self.assert_request_models(requests, ["test-model"] * 3 + ["backup-model"] * 3)
        self.assertEqual(waits, [1.0, 2.0, 1.0, 2.0])
        self.assertEqual(caught.exception.code, "timeout")
        self.assertEqual(caught.exception.status_code, 504)
        self.assertEqual([route.error_codes for route in gateway.last_transport.routes], [["overloaded"] * 3, ["timeout"] * 3])
        self.assertIsNone(gateway.last_transport.served_route)

    def test_unconfigured_backup_preserves_single_route_behavior(self):
        with mock_transport([OVERLOADED, chat_response()]) as (_, requests, waits):
            gateway = ModelGateway("storyboard")
            self.assertEqual(gateway(MESSAGES), "{}")
        self.assert_request_models(requests, ["test-model"] * 2)
        self.assertEqual(waits, [1.0])
        self.assertEqual(gateway.last_transport.error_codes, ["overloaded", None])

        with mock_transport([OVERLOADED] * 3) as (_, requests, waits):
            gateway = ModelGateway("storyboard")
            with self.assertRaises(ModelCallError) as caught:
                gateway(MESSAGES)
        self.assert_request_models(requests, ["test-model"] * 3)
        self.assertEqual(waits, [1.0, 2.0])
        self.assertEqual(caught.exception.code, "overloaded")
        self.assertEqual(len(gateway.last_transport.routes), 1)

    def test_expired_deadline_does_not_start_backup(self):
        with mock_transport(
            [OVERLOADED], config=FALLBACK_CONFIG, deadline=3, request_seconds=3,
        ) as (_, requests, waits):
            gateway = ModelGateway("storyboard")
            with self.assertRaises(ModelCallError) as caught:
                gateway(MESSAGES)
        self.assertEqual(caught.exception.code, "overloaded")
        self.assert_request_models(requests, ["test-model"])
        self.assertEqual(waits, [])
        self.assertEqual(len(gateway.last_transport.routes), 1)

    def test_successful_response_is_used_after_deadline(self):
        config = dict(FALLBACK_CONFIG, LLM_MODEL="deepseek-flash")
        with mock_transport(
            [chat_response("completed reply", usage=DEEPSEEK_USAGE)], config=config, deadline=3, request_seconds=4,
        ) as (_, requests, waits), patch("runtime.llm._utc_now", return_value=datetime(2026, 12, 7, tzinfo=timezone.utc)):
            gateway = ModelGateway("storyboard")
            self.assertEqual(gateway(MESSAGES), "completed reply")

        self.assert_request_models(requests, ["deepseek-flash"])
        self.assertEqual(requests[0].extensions["timeout"]["read"], 3)
        self.assertEqual(waits, [])
        self.assertEqual(gateway.last_transport.error_codes, [None])
        self.assertEqual(gateway.last_transport.served_route, 1)
        attempt, = gateway.last_transport.routes[0].billing_attempts
        self.assertEqual(attempt.cost_usd, 0.00002112)

    def test_fallback_charges_requested_backup_model_price(self):
        config = dict(CONFIG, LLM_MODEL="deepseek-flash", LLM_FALLBACK_MODEL="deepseek-v4-pro")
        status, body, headers = chat_response(usage=DEEPSEEK_USAGE)
        responses = [OVERLOADED] * 3 + [(status, dict(body, model="provider-pro-revision"), headers)]
        with mock_transport(responses, config=config) as (_, requests, _), patch(
            "runtime.llm._utc_now", return_value=datetime(2026, 12, 7, tzinfo=timezone.utc),
        ):
            gateway = ModelGateway("storyboard")
            self.assertEqual(gateway(MESSAGES), "{}")

        self.assert_request_models(requests, ["deepseek-flash"] * 3 + ["deepseek-v4-pro"])
        primary, backup = gateway.last_transport.routes
        self.assertEqual([attempt.cost_usd for attempt in primary.billing_attempts], [None] * 3)
        attempt, = backup.billing_attempts
        self.assertEqual(attempt.model, "deepseek-v4-pro")
        self.assertEqual(attempt.cost_usd, 0.00008008)

    def test_backup_never_sleeps_past_shared_deadline(self):
        responses = [OVERLOADED] * 3 + [(504, {}, {})]
        with mock_transport(
            responses, config=FALLBACK_CONFIG, deadline=12, request_seconds=2,
        ) as (_, requests, waits):
            gateway = ModelGateway("storyboard")
            with self.assertRaises(ModelCallError) as caught:
                gateway(MESSAGES)

        self.assertEqual(len(requests), 4)
        self.assertEqual(waits, [1.0, 2.0])
        self.assertEqual(caught.exception.code, "timeout")
        self.assertEqual(caught.exception.status_code, 504)
        self.assertIsNone(gateway.last_transport.served_model)
        self.assertEqual([route.error_codes for route in gateway.last_transport.routes], [["overloaded"] * 3, ["timeout"]])

    def test_programming_error_propagates_without_switching(self):
        bug = TypeError("代码错误")
        with patch.dict("os.environ", FALLBACK_CONFIG, clear=True), patch.object(
            OpenAIChatModel, "__call__", side_effect=bug,
        ) as call:
            with self.assertRaises(TypeError) as caught:
                ModelGateway("storyboard")(MESSAGES)
        self.assertIs(caught.exception, bug)
        call.assert_called_once()
