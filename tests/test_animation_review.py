import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

from render.animation import _review_loop
from render.animation_agent import AnimationStoryboard
from render.review import AnimationReview, review_animation
from render.review_pack import ReviewImage, boundary_times, sentence_times
from render.theme import AnimationTheme
from runtime.trace import span
from tools.ffmpeg import FFmpeg


def decision(score: int) -> dict:
    return {"scores": {"accuracy": score, "clarity": score, "motion": score, "transitions": score},
            "issues": [{"line_id": 0, "time": 0.5, "region": "中央", "problem": "结构不清楚", "fix": "画清楚边界"}]}


class AnimationReviewTest(unittest.TestCase):
    def test_pack_times(self):
        self.assertEqual(sentence_times(Decimal("0.2"), Decimal("1.3")),
                         [Decimal("0.2"), Decimal("0.7"), Decimal("1.2")])
        self.assertEqual(len(boundary_times(Decimal(2), Decimal(4))), 13)

    def test_missing_time_repairs_and_review_context_contains_no_code(self):
        invalid = decision(6)
        del invalid["issues"][0]["time"]
        model = Mock(side_effect=[json.dumps(invalid), json.dumps(decision(6))])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            image = root / "line.jpg"
            image.write_bytes(b"fixture")
            with span("test", run_dir=root):
                result = review_animation(lines=[{"id": 0, "start": 0, "end": 2, "text": "例句"}],
                                          storyboard={"lines": []}, images=[ReviewImage(image, "句 ID 0")],
                                          model=model)
            self.assertEqual(result.issues[0].time, 0.5)
            second = model.call_args_list[1].args[0]
            self.assertIn("issues.0.time", second[-1]["content"])
            self.assertEqual(second[1]["content"][-1]["type"], "image_url")

    def test_agent_revises_code_and_storyboard_then_accepts_previous_version(self):
        theme = AnimationTheme.model_validate({
            "colors": {"paper": "#19151f", "ink": "#f7dfb8", "guide": "#574665", "fill": "#493a61",
                       "line": "#9a83c3", "accent": "#e5ad55", "muted": "#c0a9ce"},
            "font": "sans", "style": "暗底宇宙示意",
        })
        storyboard = AnimationStoryboard.model_validate({"theme": theme, "lines": [
            {"id": 0, "takeaway": "原理", "action": "圆形移动", "large_text": "", "small_text": ""},
            {"id": 1, "takeaway": "对比", "action": "两圆比较", "large_text": "", "small_text": ""},
        ]})
        rows = [{"id": i, "text": f"第{i}句", "start": i, "end": i + 1} for i in range(2)]
        model = Mock(side_effect=[
            json.dumps({"tool": "revise_code", "arguments": {"line_ids": [0], "instruction": "画清楚边界"}, "reason": "代码问题"}),
            json.dumps({"tool": "revise_storyboard", "arguments": {"line_id": 0, "takeaway": "解释原因", "action": "展示结构变化",
                        "large_text": "结构", "small_text": ""}, "reason": "分镜问题"}),
            json.dumps({"tool": "accept", "arguments": {"round": 2, "reason": "第二版更好"}, "reason": "第三版变差"}),
        ])
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            def pack(root, *, round_number, **kwargs):
                path = root / "review" / f"r{round_number}"
                path.mkdir(parents=True)
                return []
            with (patch("render.animation._generate_checked_code", side_effect=["one-code", "two-code", "three-code"]) as code,
                  patch("render.animation.build_review_pack", side_effect=pack) as packs,
                  patch("render.animation.review_animation", side_effect=[
                      AnimationReview.model_validate(decision(5)), AnimationReview.model_validate(decision(6)),
                      AnimationReview.model_validate(decision(4)),
                  ]) as review):
                with span("test", run_dir=run):
                    chosen = _review_loop(renderer=FFmpeg(run), model=model, reviewer=Mock(), skill="skill",
                                          rows=rows, storyboard=storyboard, duration=Decimal(2))
                self.assertEqual((chosen.number, chosen.body), (2, "two-code"))
                self.assertEqual(chosen.storyboard, storyboard)
                self.assertEqual(review.call_count, 3)
                self.assertNotIn("body", review.call_args.kwargs)
                self.assertNotIn("previous_scores", review.call_args.kwargs)
                self.assertIn("review_issues", code.call_args_list[1].args[1][-1]["content"])
                self.assertIn("展示结构变化", code.call_args_list[2].args[1][1]["content"])
                self.assertEqual(review.call_args.kwargs["storyboard"]["lines"][1], storyboard.lines[1].model_dump())
                self.assertTrue(all(call.kwargs["theme"] is storyboard.theme for call in code.call_args_list))
                self.assertTrue(all(call.kwargs["theme"] is storyboard.theme for call in packs.call_args_list))
                for call in model.call_args_list:
                    messages = call.args[0]
                    self.assertNotIn("two-code", str(messages))
                    self.assertNotIn("image_url", str(messages))
                report = json.loads((run / "animation-review.json").read_text())
                self.assertEqual(report["selected_round"], 2)
                self.assertEqual(report["stop_reason"], "accepted")
                self.assertEqual([d["tool"] for d in report["decisions"]], ["revise_code", "revise_storyboard", "accept"])
                self.assertEqual(len(report["below_threshold"]), 4)
                logs = [json.loads(line) for line in (run / "tool_calls.jsonl").read_text().splitlines()]
                self.assertEqual([r["name"] for r in logs if r["type"] == "execution"],
                                 ["revise_code", "revise_storyboard", "accept"])

    def test_budget_and_invalid_actions_are_rejected_before_revision(self):
        from render.animation_agent import ReviewedVersion, run_rework

        theme = AnimationTheme.model_validate({
            "colors": {"paper": "#ffffff", "ink": "#111111", "guide": "#cccccc", "fill": "#dddddd",
                       "line": "#444444", "accent": "#994422", "muted": "#666666"},
            "font": "sans", "style": "线描",
        })
        plan = AnimationStoryboard.model_validate({"theme": theme, "lines": [
            {"id": i, "takeaway": "原理", "action": "圆形移动", "large_text": "", "small_text": ""}
            for i in range(2)
        ]})
        rows = [{"id": i, "text": f"第{i}句"} for i in range(2)]

        def version(number, score=6, storyboard=plan):
            result = AnimationReview.model_validate(decision(score))
            return ReviewedVersion(number, storyboard, f"body-{number}", result,
                                   {"round": number, "status": "reviewed", **result.model_dump()})

        def code(line_ids):
            return json.dumps({"tool": "revise_code", "arguments": {"line_ids": line_ids, "instruction": "调整"}, "reason": "修改"})

        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            revise = Mock(side_effect=lambda number, plan, body, feedback: version(number, storyboard=plan))
            model = Mock(side_effect=[code([0]), code([0]), code([0, 1]), code([1])])
            with span("test", run_dir=run):
                chosen = run_rework(run=run, initial=version(1), rows=rows, model=model, review_version=revise)
            self.assertEqual(revise.call_count, 3)
            self.assertEqual(model.call_count, 4)
            self.assertEqual(chosen.number, 1)
            self.assertIn("已经执行两次", model.call_args.args[0][-1]["content"])
            record = json.loads((run / "animation-review.json").read_text())
            self.assertEqual(record["stop_reason"], "max_revisions")
            self.assertEqual(record["decisions"][2]["result"]["error"]["code"], "INVALID_ARGUMENT")
            self.assertEqual(record["decisions"][-1]["source"], "host")
            logs = [json.loads(line) for line in (run / "tool_calls.jsonl").read_text().splitlines()]
            rejected = [r for r in logs if r.get("error_code") == "INVALID_ARGUMENT" and r["type"] == "execution"]
            self.assertEqual(rejected[0]["stage"], "prepare")

        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            revise = Mock()
            invalid = json.dumps({"tool": "revise_storyboard", "arguments": {"line_id": 0, "narration": "不能改旁白",
                                 "takeaway": "原理", "action": "改变", "large_text": "", "small_text": ""}, "reason": "修改"})
            model = Mock(side_effect=[invalid, code([8])])
            with span("test", run_dir=run):
                chosen = run_rework(run=run, initial=version(1), rows=rows, model=model, review_version=revise)
            revise.assert_not_called()
            self.assertEqual(chosen.number, 1)
            record = json.loads((run / "animation-review.json").read_text())
            self.assertEqual(record["stop_reason"], "decision_errors")
            self.assertIn("narration", model.call_args.args[0][-1]["content"])

        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            model, revise = Mock(), Mock()
            with span("test", run_dir=run):
                chosen = run_rework(run=run, initial=version(1, 7), rows=rows, model=model, review_version=revise)
            model.assert_not_called()
            revise.assert_not_called()
            self.assertEqual(chosen.number, 1)
            record = json.loads((run / "animation-review.json").read_text())
            self.assertEqual(record["stop_reason"], "passed")
            self.assertEqual(record["decisions"][0]["tool"], "accept")

        with tempfile.TemporaryDirectory() as tmp:
            from render.browser import AnimationRejected

            run = Path(tmp)
            model = Mock(side_effect=[code([0]), code([0])])
            revise = Mock(side_effect=AnimationRejected("SVG 校验未通过"))
            with span("test", run_dir=run):
                chosen = run_rework(run=run, initial=version(1), rows=rows, model=model, review_version=revise)
            self.assertEqual(chosen.number, 1)
            self.assertEqual(revise.call_count, 2)
            record = json.loads((run / "animation-review.json").read_text())
            self.assertEqual(record["stop_reason"], "decision_errors")
            self.assertEqual([r["status"] for r in record["rounds"]], ["reviewed", "rework_failed", "rework_failed"])
            self.assertIn("SVG 校验未通过", model.call_args.args[0][-1]["content"])
