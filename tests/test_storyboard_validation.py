"""用假模型输出验证分镜校验和修复指令。"""

import json
import unittest
from copy import deepcopy
from decimal import Decimal
from unittest.mock import patch

from agent import build_repair_message, validate_storyboard
from schemas import Storyboard
from tests.storyboard_self_check import BICYCLE, TARGET_SECONDS


class StoryboardValidationTest(unittest.TestCase):
    def assert_invalid(self, raw, expected_issues):
        result = validate_storyboard(raw, TARGET_SECONDS)
        self.assertFalse(result.valid)
        self.assertIsNone(result.storyboard)
        self.assertCountEqual(
            [(issue["path"], issue["code"]) for issue in result.issues],
            expected_issues,
        )
        for issue in result.issues:
            self.assertEqual(set(issue), {"path", "code", "message"})
            self.assertTrue(issue["message"])

        repair_message = build_repair_message(result.issues)
        self.assertIn(json.dumps(result.issues, ensure_ascii=False), repair_message)
        self.assertIn("只返回修正后的完整分镜 JSON", repair_message)
        self.assertIn("目标时长", repair_message)

    def test_invalid_json(self):
        self.assert_invalid('{"title":', [("$", "json_invalid")])

    def test_json_fences_must_wrap_the_entire_response(self):
        raw = json.dumps(BICYCLE, ensure_ascii=False)
        fenced = f"```json\n{raw}\n```"
        for response in (
            f"以下是分镜：\n{fenced}",
            f"{fenced}\n{fenced}",
            f"```json\n{raw}",
            f"```python\n{raw}\n```",
        ):
            with self.subTest(response=response):
                self.assert_invalid(response, [("$", "json_invalid")])

    def test_fenced_json_still_checks_business_rules(self):
        raw = json.dumps(dict(BICYCLE, total_seconds=TARGET_SECONDS + 1))
        self.assert_invalid(
            f"```json\r\n{raw}\r\n```",
            [("total_seconds", "duration_mismatch")],
        )

    def test_field_errors(self):
        payload = deepcopy(BICYCLE)
        del payload["title"]
        payload["shots"][0]["seconds"] = "6"
        self.assert_invalid(
            json.dumps(payload, ensure_ascii=False),
            [("title", "missing"), ("shots.0.seconds", "int_type")],
        )

    def test_business_errors(self):
        payload = deepcopy(BICYCLE)
        payload["total_seconds"] = TARGET_SECONDS + 1
        payload["shots"][0]["narration"] *= 2
        payload["shots"][1]["shot"] = 4
        self.assert_invalid(
            json.dumps(payload, ensure_ascii=False),
            [
                ("total_seconds", "duration_mismatch"),
                ("shots.0.narration", "narration_too_fast"),
                ("shots.1.shot", "shot_out_of_sequence"),
            ],
        )

    def test_narration_limit_rounds_down_and_counts_trimmed_text(self):
        shot = {"shot": 1, "seconds": 3, "visual": "自行车转弯", "narration": ""}
        payload = {"title": "自行车", "style": BICYCLE["style"], "total_seconds": 3, "shots": [shot]}

        shot["narration"] = "  " + "字" * 10 + "\n"
        self.assertTrue(validate_storyboard(json.dumps(payload), 3).valid)

        shot["narration"] = "  " + "字" * 17 + "。\n"
        result = validate_storyboard(json.dumps(payload), 3)
        expected_message = "本镜 3 秒最多 10 字（含标点），当前 18 字，需删 8 字，不要改 seconds"
        self.assertEqual(result.issues, [{
            "path": "shots.0.narration",
            "code": "narration_too_fast",
            "message": expected_message,
        }])
        self.assertIn(expected_message, build_repair_message(result.issues))

    def test_decimal_rate_does_not_lose_a_character_to_binary_rounding(self):
        shot = {"shot": 1, "seconds": 10, "visual": "自行车转弯", "narration": "字" * 43}
        payload = {"title": "自行车", "style": BICYCLE["style"], "total_seconds": 10, "shots": [shot]}

        with patch("schemas.MAX_NARRATION_RATE", Decimal("4.3")):
            self.assertTrue(validate_storyboard(json.dumps(payload), 10).valid)
            shot["narration"] += "。"
            result = validate_storyboard(json.dumps(payload), 10)
        self.assertIn("最多 43 字（含标点），当前 44 字，需删 1 字", result.issues[0]["message"])

    def test_valid_storyboard(self):
        raw = json.dumps(BICYCLE, ensure_ascii=False)
        result = validate_storyboard(raw, TARGET_SECONDS)
        self.assertTrue(result.valid)
        self.assertEqual(result.issues, [])
        self.assertIsInstance(result.storyboard, Storyboard)
        self.assertEqual(result.storyboard.model_dump(), BICYCLE)

    def test_style_must_be_present_and_non_empty(self):
        payload = dict(BICYCLE)
        del payload["style"]
        self.assert_invalid(json.dumps(payload), [("style", "missing")])
        payload["style"] = "  "
        self.assert_invalid(json.dumps(payload), [("style", "string_too_short")])

    def test_shot_source_defaults_to_image_and_limits_diagram_count(self):
        payload = deepcopy(BICYCLE)
        payload["shots"][0].pop("source")
        self.assertEqual(validate_storyboard(json.dumps(payload), TARGET_SECONDS).storyboard.shots[0].source, "image")
        payload["shots"][0]["source"] = "other"
        self.assert_invalid(json.dumps(payload), [("shots.0.source", "literal_error")])
        for shot in payload["shots"]:
            shot["source"] = "diagram"
        self.assert_invalid(json.dumps(payload), [("shots", "too_many_diagrams")])

    def test_invalid_target_is_a_caller_error(self):
        raw = json.dumps(BICYCLE, ensure_ascii=False)
        with self.assertRaises(TypeError):
            validate_storyboard(raw, 0)

    def test_invalid_target_takes_precedence_over_invalid_json(self):
        with self.assertRaises(TypeError):
            validate_storyboard('{"title":', 0)
