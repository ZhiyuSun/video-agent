import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

from render.animation import _review_loop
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

    def test_best_version_selected_after_three_independent_reviews(self):
        theme = AnimationTheme.model_validate({
            "colors": {"paper": "#19151f", "ink": "#f7dfb8", "guide": "#574665", "fill": "#493a61",
                       "line": "#9a83c3", "accent": "#e5ad55", "muted": "#c0a9ce"},
            "font": "sans", "style": "暗底宇宙示意",
        })
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            scratch = run / "scratch"
            scratch.mkdir()
            def pack(root, *, round_number, **kwargs):
                path = root / "review" / f"r{round_number}"
                path.mkdir(parents=True)
                return []
            with (patch("render.animation._generate_checked_code", side_effect=["one", "two", "three"]) as code,
                  patch("render.animation.build_review_pack", side_effect=pack) as packs,
                  patch("render.animation.review_animation", side_effect=[
                      AnimationReview.model_validate(decision(5)), AnimationReview.model_validate(decision(6)),
                      AnimationReview.model_validate(decision(4)),
                  ]) as review):
                with span("test", run_dir=run):
                    directory, body = _review_loop(
                        renderer=FFmpeg(run), scratch=scratch, model=Mock(), reviewer=Mock(),
                        messages=[], rows=[], storyboard={"lines": []}, duration=Decimal(1), theme=theme,
                    )
                self.assertEqual((directory.name, body), ("r2", "two"))
                self.assertEqual(review.call_count, 3)
                self.assertNotIn("body", review.call_args.kwargs)
                self.assertNotIn("previous_scores", review.call_args.kwargs)
                self.assertIn("review_issues", code.call_args_list[1].args[1][-1]["content"])
                self.assertTrue(all(call.kwargs["theme"] is theme for call in code.call_args_list))
                self.assertTrue(all(call.kwargs["theme"] is theme for call in packs.call_args_list))
                report = json.loads((run / "animation-review.json").read_text())
                self.assertEqual(report["selected_round"], 2)
                self.assertEqual(report["stop_reason"], "max_rounds")
                self.assertEqual(len(report["below_threshold"]), 4)
