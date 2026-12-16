import hashlib
import json
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from schemas import Storyboard
from toolkit.cache import MediaCache, cache_key
from toolkit.definition import ExecutionContext, ToolCall
from toolkit.media import start_media_run
from tools.image import GeneratedImage, ImageMetadata, ImageToolError, image_payload
from tools.tts import GeneratedSpeech, TTSToolError, VoiceMetadata, voice_payload


class MediaCacheTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        storyboard = Storyboard.model_validate({
            "title": "自行车", "style": "蓝灰色线描，柔和侧光，主体居中。", "total_seconds": 4,
            "shots": [
                {"shot": shot, "visual": "一辆自行车", "narration": "骑车。", "seconds": 2}
                for shot in (1, 2)
            ],
        }, context={"target_seconds": 4})
        image_client = Mock()
        image_client.generate.return_value = GeneratedImage(b"image", ImageMetadata("image-01", 1, "img", 0.025, "CNY"))
        voice_client = Mock()
        voice_client.synthesize.return_value = GeneratedSpeech(
            b"speech", VoiceMetadata("speech-2.8-turbo", "tts", 1950, 6, 0.0012, "CNY"),
        )
        run = self.root / "first"
        run.mkdir()
        self.ctx = ExecutionContext(
            run_id=run.name, run_dir=run, storyboard=storyboard,
            image_client=image_client, voice_client=voice_client, media_cache=MediaCache(self.root / "cache"),
        )

    def invoke(self, name, args, ctx=None):
        ctx = self.ctx if ctx is None else ctx
        runtime, snapshot = start_media_run(ctx.run_dir, paid_call_limit=20, approved_by="test")
        reply = runtime.invoke(snapshot, ToolCall("call-1", name, json.dumps(args)), ctx)
        return json.loads(reply["content"])

    def image(self, prompt="一辆自行车", *, shot=1, ctx=None):
        return self.invoke("generate_shot_image", {"shot": shot, "prompt": prompt}, ctx)

    def voice(self, *, ctx=None):
        return self.invoke("synthesize_shot_voice", {"shot": 1, "text": "骑车。"}, ctx)

    def test_images_and_voice_hit_in_another_run_and_keep_original_metadata(self):
        second_run = self.root / "second"
        second_run.mkdir()
        second = replace(self.ctx, run_id=second_run.name, run_dir=second_run)
        for kind, call, client_call, manifest, original_cost in (
            ("image", self.image, self.ctx.image_client.generate, "images.json", 0.025),
            ("voice", self.voice, self.ctx.voice_client.synthesize, "voice.json", 0.0012),
        ):
            with self.subTest(kind=kind):
                fresh = call()
                self.assertFalse(fresh["cached"])
                self.assertEqual(fresh["cost"], original_cost)
                client_call.assert_called_once()
                client_call.reset_mock()

                hit = call(ctx=second)
                client_call.assert_not_called()
                self.assertTrue(hit["cached"])
                self.assertEqual(hit["cost"], 0)
                self.assertEqual(hit["currency"], "CNY")
                first_bytes = (self.ctx.run_dir / fresh["path"]).read_bytes()
                self.assertEqual((second_run / hit["path"]).read_bytes(), first_bytes)
                original, = json.loads((self.ctx.run_dir / manifest).read_text())["shots"]
                record, = json.loads((second_run / manifest).read_text())["shots"]
                self.assertEqual(record, dict(original, status="cached", cost=0))
                entry_path, = (self.root / "cache" / kind).glob("*.json")
                entry = json.loads(entry_path.read_text())
                self.assertEqual(datetime.fromisoformat(entry["generated_at"]).utcoffset(), timedelta(0))
                self.assertEqual(entry["sha256"], hashlib.sha256(first_bytes).hexdigest())
                self.assertEqual(entry["metadata"]["trace_id"], record["trace_id"])
                self.assertEqual(entry["metadata"]["cost"], original_cost)
                self.assertEqual(entry["metadata"]["currency"], "CNY")
                if kind == "voice":
                    self.assertEqual(hit["duration_seconds"], 1.95)
                    self.assertEqual(entry["metadata"]["audio_length_ms"], 1950)

    def test_prompt_style_and_voice_changes_miss(self):
        changed_style = replace(self.ctx, storyboard=self.ctx.storyboard.model_copy(update={"style": "暖色木刻"}))
        for result in (self.image(), self.image("两辆自行车"), self.image(ctx=changed_style)):
            self.assertFalse(result["cached"])
        self.assertTrue(self.image(shot=2)["cached"])
        self.assertEqual(self.ctx.image_client.generate.call_count, 3)
        self.assertEqual({call.kwargs["seed"] for call in self.ctx.image_client.generate.call_args_list}, {1})
        with patch("toolkit.media.IMAGE_SEED", 10):
            self.assertFalse(self.image()["cached"])
            self.assertEqual(self.ctx.image_client.generate.call_args.kwargs["seed"], 10)
        self.assertFalse(self.voice()["cached"])
        with patch("toolkit.media.VOICE_ID", "different-voice"):
            self.assertFalse(self.voice()["cached"])
            self.ctx.voice_client.synthesize.assert_called_with("骑车。", voice_id="different-voice")
        self.assertEqual(self.ctx.voice_client.synthesize.call_count, 2)

    def test_scene_uses_only_its_cast_and_appearance_changes_cache_key(self):
        data = self.ctx.storyboard.model_dump()
        data["cast"] = [
            {"name": "孔子", "appearance": "花白长须，深蓝长袍。"},
            {"name": "店员", "appearance": "浅灰围裙。"},
        ]
        data["shots"][0]["characters"] = ["孔子"]
        ctx = replace(self.ctx, storyboard=Storyboard.model_validate(data, context={"target_seconds": 4}))

        self.assertFalse(self.image("孔子在教室里讲课", ctx=ctx)["cached"])
        prompt = ctx.image_client.generate.call_args.args[0]
        self.assertIn(f"全片画风：{ctx.storyboard.style}", prompt)
        self.assertIn("孔子：花白长须，深蓝长袍。", prompt)
        self.assertIn("本镜画面：孔子在教室里讲课", prompt)
        self.assertIn("印章、水印、标志或边框", prompt)
        self.assertNotIn("浅灰围裙", prompt)
        self.assertTrue(self.image("孔子在教室里讲课", ctx=ctx)["cached"])

        self.image("空教室", shot=2, ctx=ctx)
        self.assertNotIn("花白长须", ctx.image_client.generate.call_args.args[0])
        data["cast"][0]["appearance"] = "花白长须，赭色长袍。"
        updated = replace(ctx, storyboard=Storyboard.model_validate(data, context={"target_seconds": 4}))
        self.assertFalse(self.image("孔子在教室里讲课", ctx=updated)["cached"])
        self.assertIn("赭色长袍", ctx.image_client.generate.call_args.args[0])

    def test_corrupt_or_incomplete_entry_is_regenerated(self):
        self.image()
        folder = self.root / "cache" / "image"
        asset, = folder.glob("*.png")
        manifest, = folder.glob("*.json")
        for damage in (lambda: asset.write_bytes(b"tampered"), manifest.unlink,
                       lambda: manifest.write_bytes(b"invalid json"), asset.unlink):
            with self.subTest(damage=damage):
                damage()
                self.ctx.image_client.generate.reset_mock()
                self.assertFalse(self.image()["cached"])
                self.ctx.image_client.generate.assert_called_once()
                self.assertEqual(asset.read_bytes(), b"image")
                self.assertTrue(self.image()["cached"])
                self.ctx.image_client.generate.assert_called_once()

    def test_failed_generation_creates_no_entry_and_next_call_regenerates(self):
        for kind, call, client_call, error in (
            ("image", self.image, self.ctx.image_client.generate, ImageToolError(code="timeout")),
            ("voice", self.voice, self.ctx.voice_client.synthesize, TTSToolError(code="timeout")),
        ):
            with self.subTest(kind=kind):
                client_call.side_effect = error
                self.assertEqual(call()["error"]["code"], "TIMEOUT")
                self.assertEqual(list((self.root / "cache" / kind).glob("*")), [])
                client_call.side_effect = None
                self.assertFalse(call()["cached"])
                self.assertEqual(client_call.call_count, 2)

    def test_key_canonicalizes_all_payload_parameters_and_tracks_version(self):
        image = image_payload("一辆自行车", seed=1)
        voice = voice_payload("骑车。", voice_id="voice")
        self.assertEqual(cache_key(image), cache_key(dict(reversed(list(image.items())))))
        self.assertNotEqual(cache_key(image), cache_key(image_payload("一辆自行车", seed=1, width=720, height=720)))
        self.assertNotEqual(cache_key(image), cache_key(dict(image, model="other-model")))
        self.assertNotEqual(cache_key(voice), cache_key(dict(voice, audio_setting={"format": "wav"})))
        old_key = cache_key(image)
        with patch("toolkit.cache.CACHE_VERSION", 2):
            self.assertNotEqual(old_key, cache_key(image))
