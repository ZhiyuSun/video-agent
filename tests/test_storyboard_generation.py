"""用假模型测试分镜生成与修复循环。"""

import json
import unittest
from copy import deepcopy
from unittest.mock import Mock

from agent import (
    StoryboardGenerationError,
    build_repair_message,
    generate_storyboard,
    validate_storyboard,
)
from agent.generation import StoryboardModelCallError
from llm_types import ModelCallError
from tests.storyboard_self_check import BICYCLE, TARGET_SECONDS


TOPIC = BICYCLE["title"]
VALID_RAW = json.dumps(BICYCLE, ensure_ascii=False)
INVALID_RAW = '{"title":'


class StoryboardGenerationTest(unittest.TestCase):
    def test_succeeds_on_first_call(self):
        call_model = Mock(return_value=VALID_RAW)

        result = generate_storyboard(TOPIC, TARGET_SECONDS, call_model)

        self.assertEqual(result.model_dump(), BICYCLE)
        call_model.assert_called_once()
        messages = call_model.call_args.args[0]
        self.assertEqual([message["role"] for message in messages], ["system", "user"])
        self.assertIn(TOPIC, messages[1]["content"])
        self.assertIn(f"{TARGET_SECONDS} 秒", messages[1]["content"])

    def test_repairs_after_first_failure(self):
        original_output = INVALID_RAW
        call_model = Mock(side_effect=[original_output, VALID_RAW])

        result = generate_storyboard(TOPIC, TARGET_SECONDS, call_model)

        self.assertEqual(result.model_dump(), BICYCLE)
        self.assertEqual(call_model.call_count, 2)
        first, second = [call.args[0] for call in call_model.call_args_list]
        self.assertEqual(len(first), 2)
        issues = validate_storyboard(original_output, TARGET_SECONDS).issues
        self.assertEqual(
            second,
            first + [
                {"role": "assistant", "content": original_output},
                {"role": "user", "content": build_repair_message(issues)},
            ],
        )
        self.assertIn("json_invalid", second[-1]["content"])

    def test_undefined_character_reference_is_returned_for_repair(self):
        invalid = deepcopy(BICYCLE)
        invalid["shots"][0]["characters"] = ["骑手"]
        repaired = dict(invalid, cast=[{"name": "骑手", "appearance": "短发，蓝灰色外套。"}])
        call_model = Mock(side_effect=[json.dumps(invalid), json.dumps(repaired)])
        result = generate_storyboard(TOPIC, TARGET_SECONDS, call_model)
        repair = call_model.call_args.args[0][-1]["content"]
        self.assertIn("shots.0.characters.0", repair)
        self.assertIn("unknown_character", repair)
        self.assertEqual(result.characters_for(result.shots[0]), result.cast)

    def test_exhausts_repairs_and_keeps_each_attempt(self):
        outputs = [INVALID_RAW, "{}", '{"title": ""}']
        call_model = Mock(side_effect=outputs)

        with self.assertRaises(StoryboardGenerationError) as caught:
            generate_storyboard(TOPIC, TARGET_SECONDS, call_model)

        self.assertEqual(call_model.call_count, 3)
        attempts = caught.exception.attempts
        self.assertEqual([attempt.attempt for attempt in attempts], [1, 2, 3])
        self.assertEqual([attempt.output_preview for attempt in attempts], outputs)
        self.assertEqual(
            [attempt.issues for attempt in attempts],
            [validate_storyboard(raw, TARGET_SECONDS).issues for raw in outputs],
        )

    def test_second_call_error_keeps_the_first_validation_attempt(self):
        model_error = ModelCallError("请求超时", code="timeout", retryable=True)
        call_model = Mock(side_effect=[INVALID_RAW, model_error])

        with self.assertRaises(StoryboardModelCallError) as caught:
            generate_storyboard(TOPIC, TARGET_SECONDS, call_model)

        self.assertEqual(call_model.call_count, 2)
        self.assertIs(caught.exception.model_error, model_error)
        self.assertEqual(caught.exception.code, "timeout")
        self.assertTrue(caught.exception.retryable)
        attempts = caught.exception.attempts
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0].attempt, 1)
        self.assertEqual(attempts[0].output_preview, INVALID_RAW)
        self.assertEqual([issue["code"] for issue in attempts[0].issues], ["json_invalid"])

    def test_long_output_has_separate_limits_for_repair_and_attempt(self):
        raw = INVALID_RAW + "中" * 100_000 + "输出结尾"
        call_model = Mock(side_effect=[raw, INVALID_RAW])

        with self.assertRaises(StoryboardGenerationError) as caught:
            generate_storyboard(TOPIC, TARGET_SECONDS, call_model, max_repairs=1)

        assistant_content = call_model.call_args.args[0][-2]["content"]
        attempt = caught.exception.attempts[0]
        self.assertEqual(attempt.output_length, len(raw))
        self.assertEqual(len(assistant_content), 2000)
        self.assertEqual(len(attempt.output_preview), 500)
        for preview in (assistant_content, attempt.output_preview):
            self.assertTrue(preview.startswith(INVALID_RAW))
            self.assertTrue(preview.endswith("输出结尾"))
            self.assertIn("[中间内容已省略]", preview)

    def test_long_paths_and_many_issues_do_not_expand_repair_history(self):
        extra_fields = {f"extra_{index}_" + "字" * 1000: True for index in range(12)}
        raw = json.dumps({**BICYCLE, **extra_fields}, ensure_ascii=False)
        call_model = Mock(side_effect=[raw, INVALID_RAW])

        with self.assertRaises(StoryboardGenerationError) as caught:
            generate_storyboard(TOPIC, TARGET_SECONDS, call_model, max_repairs=1)

        attempt = caught.exception.attempts[0]
        self.assertEqual(attempt.issue_count, 12)
        self.assertEqual(len(attempt.issues), 8)
        self.assertTrue(all(len(issue["path"]) <= 200 for issue in attempt.issues))
        repair_message = call_model.call_args.args[0][-1]["content"]
        self.assertIn("仅列出 12 条错误中的前 8 条", repair_message)
        self.assertNotIn("字" * 1000, repair_message)

    def test_zero_repairs_still_calls_model_once(self):
        call_model = Mock(return_value=INVALID_RAW)

        with self.assertRaises(StoryboardGenerationError) as caught:
            generate_storyboard(TOPIC, TARGET_SECONDS, call_model, max_repairs=0)

        call_model.assert_called_once()
        self.assertEqual(len(caught.exception.attempts), 1)

    def test_fenced_json_needs_no_repair(self):
        for language in ("json", ""):
            with self.subTest(language=language):
                call_model = Mock(return_value=f" \n```{language}\n{VALID_RAW}\n```\n ")

                result = generate_storyboard(TOPIC, TARGET_SECONDS, call_model)

                self.assertEqual(result.model_dump(), BICYCLE)
                call_model.assert_called_once()

    def test_invalid_target_does_not_call_model(self):
        call_model = Mock()
        with self.assertRaises(TypeError):
            generate_storyboard(TOPIC, 0, call_model)
        call_model.assert_not_called()
