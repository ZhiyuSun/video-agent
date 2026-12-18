import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

from render.animation import generate_animation
from render.browser import AnimationRejected
from render.timeline import Timeline
from tools.ffmpeg import SubtitleCue


class AnimationTest(unittest.TestCase):
    def test_validation_feedback_and_two_repairs(self):
        lines = tuple(SubtitleCue(f"句 {i}", Decimal(i), Decimal(i + 1)) for i in range(3))
        storyboard = {"lines": [
            {"id": i, "takeaway": "原理", "action": "圆形向右移动", "large_text": "", "small_text": ""}
            for i in range(3)
        ]}
        model = Mock(side_effect=[json.dumps(storyboard), "return Math.random();",
                                  "return Date.now();", "return fetch('https://example.invalid');"])
        with tempfile.TemporaryDirectory() as scratch:
            run = Path(scratch)
            with (
                patch("render.animation.prepare_timeline", return_value=Timeline(lines, [])),
                patch("render.animation.FFmpeg.check_requirements"),
            ):
                with self.assertRaisesRegex(AnimationRejected, "fetch"):
                    generate_animation(run, count=3, model=model)
            self.assertEqual(model.call_count, 4)
            self.assertIn("Math.random", model.call_args_list[2].args[0][-1]["content"])
            self.assertIn("Date.now", model.call_args_list[3].args[0][-1]["content"])
            trace = [json.loads(line) for line in (run / "trace.jsonl").read_text().splitlines()]
            validations = [row for row in trace if row["name"] == "animation.validate"]
            self.assertEqual([row["status"] for row in validations], ["error"] * 3)
            self.assertEqual([row["attributes"]["phase"] for row in validations], ["static"] * 3)
            self.assertFalse((run / "knowledge-animation.mp4").exists())
