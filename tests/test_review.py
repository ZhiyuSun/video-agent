import json
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from agent.loop_guard import LoopGuard
from llm_types import ModelCallError
from pipeline.review import review_run
from schemas import Storyboard
from toolkit.definition import ExecutionContext
from toolkit.media import start_media_run
from tools.ffmpeg import FFmpeg
from tools.image import GeneratedImage, ImageMetadata
from tools.tts import DownloadedVoice, GeneratedSpeech, TTSToolError, VoiceMetadata, VoiceQuery, VoiceSubmission


def _rewrite(text, shot=1, *, action="rewrite_narration"):
    field = "narration" if action == "rewrite_narration" else "prompt"
    return dict(verdict="redo", action=action, shot=shot, reason="修正内容", **{field: text})


class ReviewTests(TestCase):
    def setUp(self):
        self.run_dir = Path(self.enterContext(TemporaryDirectory()))
        data = {
            "title": "骑车",
            "total_seconds": 8,
            "shots": [
                {"shot": 1, "seconds": 4, "narration": "自行车靠陀螺效应保持平衡。", "visual": "转动的车轮"},
                {"shot": 2, "seconds": 4, "narration": "骑手调整车把。", "visual": "车把特写"},
            ],
        }
        self.original = json.dumps(data, ensure_ascii=False)
        (self.run_dir / "storyboard.json").write_text(self.original)
        self.voice = Mock()
        self.voice.synthesize.return_value = GeneratedSpeech(
            b"mp3", VoiceMetadata("tts", "trace", 1000, 10, 0.002, "CNY"),
        )
        self.image = Mock()
        self.image.generate.return_value = GeneratedImage(b"png", ImageMetadata("image-01", 1, "trace"))
        self.ctx = ExecutionContext(
            run_id=self.run_dir.name, run_dir=self.run_dir,
            storyboard=Storyboard.model_validate(data, context={"target_seconds": 8}),
            voice_client=self.voice, image_client=self.image, renderer=FFmpeg(self.run_dir),
        )
        self.observations = []
        self.system_prompts = []
        self.query_counts_at_model_call = []
        self.render = self.enterContext(patch("toolkit.media.render_run", return_value={
            "path": "final.mp4", "actual_duration_seconds": 8.0, "sha256": "a" * 64,
        }))

    def run_script(self, *decisions, limit=None):
        script = iter(decisions)

        def call_model(messages):
            self.query_counts_at_model_call.append(self.voice.query.call_count)
            self.system_prompts.append(messages[0]["content"])
            self.observations.append(json.loads(messages[-1]["content"].split("\n", 2)[1]))
            verdict = next(script)
            if isinstance(verdict, Exception):
                raise verdict
            return verdict if isinstance(verdict, str) else json.dumps(verdict, ensure_ascii=False)

        runtime, snapshot = start_media_run(self.run_dir, paid_call_limit=limit)
        result = review_run(self.ctx, runtime=runtime, snapshot=snapshot, call_model=call_model)
        self.assertEqual(json.loads((self.run_dir / "review.json").read_text()), result)
        self.assertEqual((self.run_dir / "storyboard.json").read_text(), self.original)
        self.render.assert_called_once()
        return result

    def test_redo_once_then_pass_and_render_the_updated_storyboard(self):
        text = "骑手通过转向保持平衡。"
        report = self.run_script(_rewrite(text), {"verdict": "pass"})
        self.assertEqual(report["stop_reason"], "passed")
        self.voice.synthesize.assert_called_once()
        self.image.generate.assert_not_called()
        for prompt in self.system_prompts:
            self.assertIn("根据标题和开头确定视频要回答的问题", prompt)
            self.assertIn("用返工补上关键原因、机制或可观察的过程", prompt)
            self.assertIn("只有全片和逐镜检查都通过才返回 pass", prompt)
        self.assertEqual([shot["shot"] for shot in self.observations[1]["shots"]], [1, 2])
        self.assertEqual(self.observations[1]["shots"][0]["narration"], text)
        self.assertEqual(self.observations[1]["history"][0]["execution"]["status"], "success")
        self.assertEqual(self.render.call_args.args[0].shots[0].narration, text)
        revised = json.loads((self.run_dir / "storyboard.reviewed.json").read_text())
        self.assertEqual(revised["shots"][0]["narration"], text)
        self.assertEqual(revised["shots"][1]["narration"], "骑手调整车把。")

    def test_third_rewrite_for_same_shot_is_blocked_before_runtime(self):
        report = self.run_script(*[_rewrite(f"第{index}版旁白。") for index in range(1, 4)])
        self.assertEqual(report["stop_reason"], "repeated_action")
        self.assertEqual(self.voice.synthesize.call_count, 2)
        self.assertEqual([item["action"] for item in report["rounds"]], ["allowed", "allowed", "blocked"])
        rows = [json.loads(line) for line in (self.run_dir / "tool_calls.jsonl").read_text().splitlines()]
        self.assertEqual(sum(row["name"] == "synthesize_shot_voice" and row["type"] == "decision" for row in rows), 2)
        self.assertEqual(self.render.call_args.args[0].shots[0].narration, "第2版旁白。")

    def test_fourth_round_may_execute_before_exhausting_budget(self):
        report = self.run_script(
            _rewrite("新版旁白。"), _rewrite("新版旁白。", shot=2),
            _rewrite("前轮转向", action="rewrite_visual"), _rewrite("双手扶把", shot=2, action="rewrite_visual"),
        )
        self.assertEqual(report["stop_reason"], "max_rounds")
        self.assertEqual(len(report["rounds"]), 4)
        self.assertEqual(self.voice.synthesize.call_count, 2)
        self.assertEqual(self.image.generate.call_count, 2)

    def test_bad_json_strict_shot_and_out_of_range_are_fed_back_and_consume_rounds(self):
        report = self.run_script("{not json", _rewrite("新版。", shot="2"),
                                 _rewrite("新版。", shot=3), {"verdict": "pass", "extra": 1})
        self.assertEqual(report["stop_reason"], "max_rounds")
        self.assertTrue(all(row["execution"]["status"] == "invalid_decision" for row in report["rounds"]))
        self.assertEqual(self.observations[1]["history"][0]["execution"]["issues"][0]["code"], "json_invalid")
        self.assertEqual(self.observations[3]["history"][-1]["execution"]["error_code"], "shot_out_of_range")
        self.voice.synthesize.assert_not_called()
        self.image.generate.assert_not_called()

    def test_tool_failure_is_observed_without_committing_the_rewrite(self):
        self.voice.synthesize.side_effect = TTSToolError(code="timeout")
        report = self.run_script(_rewrite("一条新旁白。"), {"verdict": "pass"})
        self.assertEqual(report["stop_reason"], "passed")
        self.assertEqual(self.observations[1]["shots"][0]["narration"], self.ctx.storyboard.shots[0].narration)
        self.assertEqual(self.observations[1]["history"][0]["execution"]["error_code"], "TIMEOUT")

    def test_approval_required_stops_without_invoking_provider(self):
        report = self.run_script(_rewrite("一条新旁白。"), limit=0)
        self.assertEqual(report["stop_reason"], "approval_required")
        self.assertEqual(report["rounds"][0]["execution"]["error_code"], "APPROVAL_REQUIRED")
        self.voice.synthesize.assert_not_called()

    def enable_async_voice(self):
        self.ctx = replace(self.ctx, async_voice=True, voice_progress=Mock())
        self.voice.endpoint = "https://api.minimaxi.com"
        self.voice.submit.return_value = VoiceSubmission(73, "trace", 10, 0.002, "CNY")

    def test_reopen_queries_the_original_task_before_model_and_blocks_changed_narration(self):
        self.enable_async_voice()
        self.voice.query.side_effect = TTSToolError(code="timeout")
        decision = _rewrite("一条新旁白。")
        previous = self.run_script(decision, {"verdict": "pass"})
        self.render.reset_mock()
        report = self.run_script(
            _rewrite("另一条旁白。"), _rewrite("另一幅画面。", action="rewrite_visual"), {"verdict": "pass"},
        )
        self.voice.submit.assert_called_once()
        self.image.generate.assert_not_called()
        self.assertEqual(self.voice.submit.call_args.args, (decision["narration"],))
        self.assertEqual([call.args for call in self.voice.query.call_args_list], [(73,), (73,)])
        self.assertEqual(self.query_counts_at_model_call, [0, 1, 2, 2, 2])
        self.assertEqual(report["previous_reviews"], [previous])
        self.assertEqual(report["recoveries"][0]["decision"], decision)
        self.assertEqual(report["recoveries"][0]["execution"]["error_code"], "TIMEOUT")
        self.assertEqual(report["rounds"][0]["action"], "blocked")
        self.assertEqual(report["rounds"][0]["execution"]["error_code"], "VOICE_TASK_PENDING")
        self.assertEqual(report["rounds"][1]["execution"]["error_code"], "VOICE_TASK_PENDING")
        self.assertEqual(self.observations[-1]["history"][0]["execution"]["error_code"], "VOICE_TASK_PENDING")
        self.assertEqual([row["round"] for row in report["rounds"]], [1, 2, 3])
        audit = [json.loads(line) for line in (self.run_dir / "tool_calls.jsonl").read_text().splitlines()]
        self.assertEqual(sum(row.get("paid_slot_reserved") is True for row in audit), 1)

    def test_interrupted_voice_recovery_updates_storyboard_before_the_first_model_call(self):
        self.enable_async_voice()
        self.voice.query.side_effect = [KeyboardInterrupt(), VoiceQuery("success", 78)]
        self.voice.download.return_value = DownloadedVoice(b"mp3", 1000)
        decision = _rewrite("骑手转向保持平衡。")
        with self.assertRaises(KeyboardInterrupt):
            self.run_script(decision)
        checkpoint = json.loads((self.run_dir / "review.json").read_text())
        self.assertEqual(checkpoint["inflight_voice"], decision)
        report = self.run_script({"verdict": "pass"})
        self.assertEqual(self.observations[-1]["shots"][0]["narration"], decision["narration"])
        self.assertEqual(self.observations[-1]["pending_voice_shots"], [])
        self.assertEqual(report["recoveries"][0]["task_id"], 73)
        self.assertEqual(report["recoveries"][0]["execution"]["status"], "success")
        self.assertEqual(len(report["rounds"]), 1)
        self.voice.submit.assert_called_once()
        self.voice.download.assert_called_once_with(78)

    def test_model_error_is_recorded(self):
        report = self.run_script(ModelCallError("请求失败", code="network", retryable=True))
        self.assertEqual(report["stop_reason"], "model_error")
        self.assertEqual(report["rounds"][0]["execution"]["error_code"], "network")
        self.voice.synthesize.assert_not_called()

    def test_stop_reason_is_sticky(self):
        guard = LoopGuard()
        self.assertEqual(guard.start_round(), 1)
        guard.stop("model_error")
        guard.stop("passed")
        self.assertEqual(guard.stop_reason, "model_error")
        self.assertIsNone(guard.start_round())
        self.assertFalse(guard.allow_action("rewrite_visual", 1))
