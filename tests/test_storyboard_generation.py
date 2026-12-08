"""用假模型测试分镜生成与修复循环。"""

import json
import unittest
from unittest.mock import Mock

from agent import (
    StoryboardGenerationError,
    build_repair_message,
    generate_storyboard,
    validate_storyboard,
)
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
        original_output = INVALID_RAW + " " * 2100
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

    def test_exhausts_repairs_and_keeps_each_attempt(self):
        outputs = [INVALID_RAW, "{}", '{"title": ""}']
        call_model = Mock(side_effect=outputs)

        with self.assertRaises(StoryboardGenerationError) as caught:
            generate_storyboard(TOPIC, TARGET_SECONDS, call_model)

        self.assertEqual(call_model.call_count, 3)
        attempts = caught.exception.attempts
        self.assertEqual([attempt.attempt for attempt in attempts], [1, 2, 3])
        self.assertEqual([attempt.raw_output for attempt in attempts], outputs)
        self.assertEqual(
            [attempt.issues for attempt in attempts],
            [validate_storyboard(raw, TARGET_SECONDS).issues for raw in outputs],
        )

    def test_zero_repairs_still_calls_model_once(self):
        call_model = Mock(return_value=INVALID_RAW)

        with self.assertRaises(StoryboardGenerationError) as caught:
            generate_storyboard(TOPIC, TARGET_SECONDS, call_model, max_repairs=0)

        call_model.assert_called_once()
        self.assertEqual(len(caught.exception.attempts), 1)

    def test_fenced_json_needs_no_repair(self):
        call_model = Mock(return_value=f" \n```json\n{VALID_RAW}\n```\n ")

        result = generate_storyboard(TOPIC, TARGET_SECONDS, call_model)

        self.assertEqual(result.model_dump(), BICYCLE)
        call_model.assert_called_once()

    def test_invalid_target_does_not_call_model(self):
        call_model = Mock()
        with self.assertRaises(TypeError):
            generate_storyboard(TOPIC, 0, call_model)
        call_model.assert_not_called()
