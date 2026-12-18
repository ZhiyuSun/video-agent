import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

from pydantic import ValidationError

from render.animation import generate_animation
from render.browser import AnimationRejected, parse_body, validate_motion
from render.theme import AnimationTheme
from render.timeline import Timeline, prepare_timeline, timeline_rows
from tools.ffmpeg import FFmpeg, MediaInfo, SubtitleCue


WARM_THEME = {
    "colors": {"paper": "#f7edda", "ink": "#382516", "guide": "#d9bfa0", "fill": "#ddbb85",
               "line": "#805843", "accent": "#ba4a22", "muted": "#725944", "accent2": "#427550"},
    "font": "serif", "style": "暖色线描，红色表示力，绿色表示支撑",
}


class AnimationTest(unittest.TestCase):
    def test_complete_render_declaration_is_a_supported_code_form(self):
        source = 'function render(t) { return "<circle cx=\\"20\\" cy=\\"20\\" r=\\"10\\"/>"; }'
        self.assertEqual(parse_body(source), source)
        with_helper = "const x = 20;\n" + source
        self.assertEqual(parse_body(with_helper), with_helper)

    def test_theme_rejects_css_and_unreadable_text(self):
        for field, value in (("paper", "url(https://example.invalid/a)"), ("ink", WARM_THEME["colors"]["paper"])):
            with self.subTest(field=field):
                invalid = {**WARM_THEME, "colors": {**WARM_THEME["colors"], field: value}}
                with self.assertRaises(ValidationError):
                    AnimationTheme.model_validate(invalid)
        self.assertEqual(AnimationTheme.model_validate(WARM_THEME).model_dump(exclude_none=True), WARM_THEME)

    def test_full_timeline_uses_all_six_sentences_and_planned_duration(self):
        with tempfile.TemporaryDirectory() as scratch:
            run = Path(scratch)
            voices = {"shots": [
                {"shot": i, "status": "success", "narration": f"第{i}句。", "storyboard_seconds": 5,
                 "subtitles": [{"text": f"第{i}句。", "start_ms": 0, "end_ms": 2500}]}
                for i in range(1, 7)
            ]}
            (run / "voice.json").write_text(json.dumps(voices))
            renderer = FFmpeg(run)
            with patch.object(renderer, "probe", return_value=MediaInfo(Decimal(3), False, True)):
                timeline = prepare_timeline(renderer)
            self.assertEqual(len(timeline.lines), 6)
            self.assertEqual(timeline.duration, Decimal(30))
            self.assertEqual(timeline_rows(timeline)[-1]["start"], 25)
            self.assertEqual(timeline_rows(timeline)[-1]["end"], 27.5)
            self.assertEqual(timeline_rows(timeline)[-1]["scene_end"], 30)

    def test_frame_validation_collects_distinct_content_errors_for_repair(self):
        page = Mock()
        first = "超出每帧文字预算：小字=[水面,冰]"
        second = "超出每帧文字预算：小字=[晶格,空隙]"
        page.frame.side_effect = [
            AnimationRejected(f"t=0.000 秒页面错误：{first}"),
            AnimationRejected(f"t=0.500 秒页面错误：{second}"),
            AnimationRejected(f"t=0.967 秒页面错误：{second}"),
        ]
        with self.assertRaises(AnimationRejected) as caught:
            validate_motion(page, Decimal(1))
        self.assertIn(first, str(caught.exception))
        self.assertIn(second, str(caught.exception))
        self.assertEqual(str(caught.exception).count(second), 1)

    def test_validation_feedback_and_two_repairs(self):
        lines = tuple(SubtitleCue(f"句 {i}", Decimal(i), Decimal(i + 1)) for i in range(3))
        storyboard = {"theme": WARM_THEME, "lines": [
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
            self.assertIn(WARM_THEME["colors"]["accent"], model.call_args_list[1].args[0][1]["content"])
            self.assertIn(WARM_THEME["colors"]["accent"], model.call_args_list[3].args[0][1]["content"])
            self.assertIn("Math.random", model.call_args_list[2].args[0][-1]["content"])
            self.assertIn("Date.now", model.call_args_list[3].args[0][-1]["content"])
            trace = [json.loads(line) for line in (run / "trace.jsonl").read_text().splitlines()]
            validations = [row for row in trace if row["name"] == "animation.validate"]
            self.assertEqual([row["status"] for row in validations], ["error"] * 3)
            self.assertEqual([row["attributes"]["phase"] for row in validations], ["static"] * 3)
            saved = json.loads((run / "animation-storyboard.json").read_text())
            self.assertEqual(saved["theme"], WARM_THEME)
            plan = next(row for row in trace if row["name"] == "animation.storyboard")
            self.assertEqual(saved["theme_sha256"], plan["attributes"]["theme_sha256"])
            self.assertFalse((run / "knowledge-animation.mp4").exists())
