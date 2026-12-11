import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

import httpx

from schemas import Storyboard
from toolkit.cache import MediaCache
from toolkit.definition import ExecutionContext, ToolCall
from toolkit.media import GENERATE_SHOT_IMAGE, MEDIA_TOOLS, start_media_run
from tools.ffmpeg import FFmpeg, FFmpegError
from tools.image import GeneratedImage, ImageMetadata, ImageToolError, MiniMaxImageTool
from tools.tts import GeneratedSpeech, VoiceMetadata


class ToolGovernanceTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        run = root / "run"
        run.mkdir()
        storyboard = Storyboard.model_validate({
            "title": "自行车", "style": "蓝灰色线描，柔和侧光，主体居中。", "total_seconds": 2,
            "shots": [{"shot": 1, "visual": "自行车", "narration": "骑车。", "seconds": 2}],
        }, context={"target_seconds": 2})
        image = Mock()
        image.generate.return_value = GeneratedImage(b"image", ImageMetadata("image-01", 1, "trace", 0.025, "CNY"))
        self.ctx = ExecutionContext(
            run_id=run.name, run_dir=run, storyboard=storyboard, image_client=image,
            media_cache=MediaCache(root / "cache"),
        )

    def invoke(self, name, args, *, limit=None, ctx=None):
        ctx = self.ctx if ctx is None else ctx
        runtime, snapshot = start_media_run(ctx.run_dir, paid_call_limit=limit, approved_by="local-operator")
        reply = runtime.invoke(snapshot, ToolCall("same-id", name, json.dumps(args)), ctx)
        return json.loads(reply["content"])

    def image(self, prompt="自行车", **kwargs):
        return self.invoke("generate_shot_image", {"shot": 1, "prompt": prompt}, **kwargs)

    def audit(self):
        path = self.ctx.run_dir / "tool_calls.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def test_paid_limit_rejects_before_handler_and_operator_can_resume(self):
        self.assertFalse(self.image(limit=1)["cached"])
        handler = Mock(side_effect=AssertionError("handler must not run"))
        blocked_tool = replace(GENERATE_SHOT_IMAGE, handler=handler)
        with patch.dict(MEDIA_TOOLS, {blocked_tool.name: blocked_tool}):
            self.assertEqual(self.image("另一幅图", limit=1)["error"]["code"], "APPROVAL_REQUIRED")
        handler.assert_not_called()
        self.ctx.image_client.generate.assert_called_once()
        allowed, success, denied, skipped = self.audit()
        self.assertEqual((allowed["type"], allowed["decision"], allowed["approved_by"]),
                         ("decision", "allow", "local-operator"))
        self.assertEqual(allowed["invocation_id"], success["invocation_id"])
        self.assertNotEqual(allowed["invocation_id"], denied["invocation_id"])
        self.assertEqual(denied["invocation_id"], skipped["invocation_id"])
        self.assertEqual(
            (denied["decision"], denied["reason"], denied["paid_calls_used"], denied["paid_call_limit"]),
            ("confirm", "paid_limit_reached", 1, 1),
        )
        self.assertEqual((skipped["type"], skipped["stage"], skipped["status"]), ("execution", "prepare", "skipped"))
        self.assertFalse(self.image("另一幅图", limit=2)["cached"])
        self.assertEqual(self.ctx.image_client.generate.call_count, 2)

    def test_cache_hit_is_allowed_at_limit_without_using_another_slot(self):
        self.assertFalse(self.image(limit=1)["cached"])
        hit = self.image(limit=1)
        self.assertTrue(hit["cached"])
        self.assertEqual(hit["cost"], 0)
        self.ctx.image_client.generate.assert_called_once()
        self.assertEqual(self.image("换画面", limit=1)["error"]["code"], "APPROVAL_REQUIRED")
        _, _, decision, _, denied, _ = self.audit()
        self.assertEqual(decision["reason"], "cache_hit")
        self.assertFalse(decision["paid_slot_reserved"])
        self.assertEqual(denied["paid_calls_used"], 1)

    def test_default_budget_counts_across_runtime_instances(self):
        self.assertFalse(self.image("第一次")["cached"])
        self.assertFalse(self.image("第二次")["cached"])
        self.assertEqual(self.image("第三次")["error"]["code"], "APPROVAL_REQUIRED")
        self.assertEqual(self.ctx.image_client.generate.call_count, 2)
        self.assertEqual(self.audit()[-2]["limit_source"], "default")

    def test_simultaneous_invocations_share_the_last_slot(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda prompt: self.image(prompt, limit=1), ("第一幅", "第二幅")))
        self.ctx.image_client.generate.assert_called_once()
        self.assertEqual(sum(result.get("error", {}).get("code") == "APPROVAL_REQUIRED" for result in results), 1)

    def test_paid_timeout_overrides_retryable_and_keeps_unknown_charge_reserved(self):
        class IncorrectlyRetryable(ImageToolError):
            retryable = True

        self.ctx.image_client.generate.side_effect = IncorrectlyRetryable(code="timeout")
        error = self.image(limit=1)["error"]
        self.assertEqual(error["code"], "TIMEOUT")
        self.assertFalse(error["retryable"])
        self.assertFalse(self.audit()[-1]["paid_slot_released"])
        self.assertEqual(self.image(limit=1)["error"]["code"], "APPROVAL_REQUIRED")
        self.ctx.image_client.generate.assert_called_once()

    def test_explicit_business_rejection_releases_reserved_slot(self):
        client = self.ctx.image_client.generate
        client.side_effect = ImageToolError(code="rate_limited", provider_code=1002)
        self.assertTrue(self.image(limit=1)["error"]["retryable"])
        self.assertTrue(self.audit()[-1]["paid_slot_released"])
        client.side_effect = None
        self.assertFalse(self.image(limit=1)["cached"])

    def test_disabled_env_blocks_render_in_an_existing_snapshot(self):
        runtime, snapshot = start_media_run(self.ctx.run_dir)
        with patch.dict("os.environ", VIDEO_AGENT_DISABLED_TOOLS=" unknown, render_video "):
            reply = runtime.invoke(snapshot, ToolCall("render", "render_video", "{}"), self.ctx)
        self.assertEqual(json.loads(reply["content"])["error"]["code"], "TOOL_DISABLED")
        decision, execution = self.audit()
        self.assertEqual((decision["decision"], execution["status"]), ("deny", "skipped"))

    def test_keys_in_prompt_and_provider_error_do_not_reach_run_files(self):
        minimax_key = 'fake-minimax-"key'
        llm_key = "fake-llm-key"

        def reject(request):
            self.assertEqual(request.headers["Authorization"], f"Bearer {minimax_key}")
            self.assertNotIn(llm_key, json.loads(request.content)["prompt"])
            return httpx.Response(200, json={
                "id": f"trace-{minimax_key}",
                "base_resp": {"status_code": 1026, "status_msg": f"Bearer {minimax_key} / {llm_key}"},
            })

        with (
            patch.dict("os.environ", MINIMAX_API_KEY=minimax_key, LLM_API_KEY=llm_key),
            httpx.Client(transport=httpx.MockTransport(reject)) as client,
        ):
            voice = Mock()
            voice.synthesize.return_value = GeneratedSpeech(
                b"audio", VoiceMetadata("tts", f"trace-{llm_key}", 1800, 6, 0.0012, "CNY"),
            )
            renderer = FFmpeg(self.ctx.run_dir)
            ctx = replace(
                self.ctx, image_client=MiniMaxImageTool.from_env(client=client), voice_client=voice, renderer=renderer,
            )
            error = self.image(f"素材 {llm_key} {minimax_key}", ctx=ctx)["error"]
            self.assertEqual(error["code"], "CONTENT_SENSITIVE")
            self.invoke("synthesize_shot_voice", {"shot": 1, "text": f"旁白 {llm_key}"}, ctx=ctx)
            with patch.object(renderer, "probe", side_effect=FFmpegError(f"无音频 {llm_key}")):
                self.assertEqual(self.invoke("render_video", {}, ctx=ctx)["error"]["code"], "RENDER_FAILED")
            self.invoke(f"unknown-{llm_key}", {}, ctx=ctx)

        image_record, = json.loads((self.ctx.run_dir / "images.json").read_text())["shots"]
        self.assertEqual(image_record["trace_id"], "trace-[已隐藏]")
        self.assertEqual(image_record["prompt"], f"{self.ctx.storyboard.style}\n素材 [已隐藏] [已隐藏]\n画面中不要出现任何文字。")
        render_record = json.loads((self.ctx.run_dir / "render.json").read_text())
        self.assertEqual(render_record["error_code"], "verify_failed")
        self.assertEqual(self.audit()[-2]["name"], "unknown-[已隐藏]")
        for file in self.ctx.run_dir.rglob("*"):
            if file.is_file():
                raw = file.read_bytes()
                self.assertNotIn(llm_key.encode(), raw, file)
                self.assertNotIn(minimax_key.encode(), raw, file)
                self.assertNotIn(json.dumps(minimax_key)[1:-1].encode(), raw, file)
