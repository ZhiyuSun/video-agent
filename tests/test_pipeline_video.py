import hashlib
import json
import shutil
import subprocess
from decimal import Decimal
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import Mock, patch

from PIL import Image, ImageFont

from pipeline import render, video
from pipeline.artifacts import read_storyboard
from toolkit.definition import ExecutionContext
from toolkit.media import start_media_run
from toolkit.runtime import ToolRuntime
from tools.ffmpeg import FPS, FFmpeg, FFmpegError, find_cjk_font
from tools.image import GeneratedImage, ImageMetadata, ImageToolError
from tools.tts import GeneratedSpeech, TTSToolError, VoiceMetadata

SPECIAL_TEXT = "图: ' \\ %{pts}"


def _storyboard(run_dir, narrations=("骑车。",)):
    shots = [
        {"shot": index, "visual": "自行车", "narration": narration, "seconds": 2}
        for index, narration in enumerate(narrations, start=1)
    ]
    data = {"title": "自行车", "total_seconds": 2 * len(shots), "shots": shots}
    (run_dir / "storyboard.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return read_storyboard(run_dir)


def _probe_json(duration, *streams):
    return json.dumps({
        "format": {"duration": str(duration)},
        "streams": [{"codec_type": kind} for kind in streams],
    })


class PipelineRenderTests(TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.run_dir = self.temp / "run"
        self.run_dir.mkdir()
        self.storyboard = _storyboard(self.run_dir)
        self.commands = []
        self.audio_duration = "1.750"
        self.final_probe = _probe_json("2.021", "video", "audio")
        self.renderer = FFmpeg(self.run_dir, runner=self.runner)

    def runner(self, argv, **kwargs):
        self.assertIsInstance(argv, list)
        self.assertFalse(kwargs.get("shell", False))
        self.assertGreater(kwargs["timeout"], 0)
        self.commands.append(argv)
        if argv[0] == "ffprobe":
            stdout = _probe_json(self.audio_duration, "audio") if argv[-1].endswith(".mp3") else self.final_probe
        else:
            Path(argv[-1]).write_bytes(b"test media")
            stdout = ""
        return subprocess.CompletedProcess(argv, 0, stdout, "")

    def render_with_fake_runner(self):
        with patch.object(self.renderer, "_subtitle_font"), patch("tools.ffmpeg._subtitle_png"):
            return render.render_run(self.storyboard, renderer=self.renderer)

    def test_subtitle_data_is_not_interpolated_and_commands_are_argv(self):
        folder = self.run_dir / "assets with spaces: ' %"
        folder.mkdir()
        with patch.object(self.renderer, "_subtitle_font"), patch("tools.ffmpeg._subtitle_png") as subtitle_png:
            self.renderer.render_segment(
                image_path=folder / "image%.png", audio_path=folder / "audio.mp3",
                duration=Decimal("3.21"), subtitle=SPECIAL_TEXT, output_path=self.run_dir / "shot_01.mp4",
            )
        argv, = self.commands
        expression = argv[argv.index("-filter_complex") + 1]
        self.assertEqual(subtitle_png.call_args.args, (SPECIAL_TEXT,))
        self.assertNotIn(SPECIAL_TEXT, " ".join(argv))
        self.assertNotIn("%{pts}", expression)
        self.assertNotIn(str(folder), expression)
        self.assertIn(str(folder / "image%.png"), argv)
        self.assertIn("scale=5120:2880", expression)
        self.assertIn(f":d=81:s=1280x720:fps={FPS}", expression)
        self.assertEqual(argv[argv.index("-af") + 1], "apad")
        self.assertEqual(argv[argv.index("-t") + 1], "3.24")

    def test_output_outside_run_is_rejected_before_invoking_ffmpeg(self):
        outside = self.temp / "other"
        outside.mkdir()
        link = self.run_dir / "redirect"
        link.symlink_to(outside, target_is_directory=True)
        for output in (self.run_dir / "../x.mp4", link / "x.mp4"):
            with self.subTest(output=output), self.assertRaises(FFmpegError):
                self.renderer.render_segment(
                    image_path=self.run_dir / "shot.png", audio_path=self.run_dir / "shot.mp3",
                    duration=Decimal(2), subtitle=SPECIAL_TEXT, output_path=output,
                )
        self.assertEqual(self.commands, [])
        self.assertEqual(list(outside.iterdir()), [])

    def test_longer_storyboard_duration_is_used(self):
        result = self.render_with_fake_runner()
        shot, = result["shots"]
        self.assertEqual(shot["target_seconds"], 2)
        self.assertEqual(shot["render_seconds"], 2)
        self.assertEqual(result["expected_duration_seconds"], 2)

    def test_longer_audio_duration_is_used_and_rounded_up_to_a_frame(self):
        self.audio_duration = "2.512"
        self.final_probe = _probe_json("2.541", "video", "audio")
        result = self.render_with_fake_runner()
        shot, = result["shots"]
        self.assertEqual(shot["target_seconds"], 2.512)
        self.assertEqual(shot["render_seconds"], 2.52)
        self.assertEqual(result["expected_duration_seconds"], 2.52)

    def test_ffmpeg_exit_zero_does_not_mark_a_bad_final_successful(self):
        for duration, streams in (("2.0", ("video",)), ("2.0", ("audio",)), ("2.301", ("video", "audio"))):
            with self.subTest(duration=duration, streams=streams):
                self.final_probe = _probe_json(duration, *streams)
                marker = self.run_dir / "render.json"
                marker.write_text('{"status":"success"}', encoding="utf-8")
                with self.assertRaises(FFmpegError):
                    self.render_with_fake_runner()
                self.assertFalse(marker.exists())
                self.assertFalse((self.run_dir / "final.mp4").exists())
                self.assertEqual(self.commands[-1][0], "ffprobe")

    def test_verified_video_publishes_hash_and_duration(self):
        result = self.render_with_fake_runner()
        final = self.run_dir / "final.mp4"
        marker = json.loads((self.run_dir / "render.json").read_text(encoding="utf-8"))
        self.assertEqual(result, marker)
        self.assertEqual(marker["status"], "success")
        self.assertEqual(marker["actual_duration_seconds"], 2.021)
        self.assertEqual(marker["sha256"], hashlib.sha256(final.read_bytes()).hexdigest())

    def test_rerender_uses_narration_from_saved_voice(self):
        for status in ("success", "cached"):
            with self.subTest(status=status):
                (self.run_dir / "voice.json").write_text(
                    json.dumps({"shots": [{"shot": 1, "status": status, "narration": "换一句旁白。"}]}),
                    encoding="utf-8",
                )
                with patch.object(self.renderer, "_subtitle_font"), patch("tools.ffmpeg._subtitle_png") as subtitle:
                    render.render_run(self.storyboard, renderer=self.renderer)
                self.assertEqual(subtitle.call_args.args[0], "换一句旁白。")


class VideoCommandTests(TestCase):
    def test_no_cache_regenerates_without_replacing_existing_cached_media(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        run_dir = root / "run"
        run_dir.mkdir()
        _storyboard(run_dir)
        image_client = Mock()
        first_image = GeneratedImage(b"original png", ImageMetadata("image-01", 1, "image-id", 0.025, "CNY"))
        image_client.generate.side_effect = [first_image, GeneratedImage(b"fresh png", first_image.metadata)]
        voice_client = Mock()
        first_voice = GeneratedSpeech(b"original mp3", VoiceMetadata("tts", "voice-id", 1900, 3, 0.0006, "CNY"))
        voice_client.synthesize.side_effect = [first_voice, GeneratedSpeech(b"fresh mp3", first_voice.metadata)]
        render_run = Mock(return_value={
            "actual_duration_seconds": 2.0, "path": "final.mp4", "sha256": "a" * 64,
        })
        with (
            patch("toolkit.cache.CACHE_ROOT", root / "cache"),
            patch("pipeline.video.FFmpeg.check_requirements"),
            patch("pipeline.video.MiniMaxImageTool.from_env", return_value=image_client),
            patch("pipeline.video.MiniMaxTTSTool.from_env", return_value=voice_client),
            patch("toolkit.media.render_run", render_run),
            patch("sys.stdout", new_callable=StringIO),
        ):
            self.assertEqual(video.main([str(run_dir)]), 0)
            self.assertEqual(video.main([str(run_dir), "--no-cache"]), 0)
            self.assertEqual((run_dir / "images/shot_01.png").read_bytes(), b"fresh png")
            self.assertEqual((run_dir / "audio/shot_01.mp3").read_bytes(), b"fresh mp3")
            self.assertEqual(video.main([str(run_dir)]), 0)

        self.assertEqual((run_dir / "images/shot_01.png").read_bytes(), first_image.content)
        self.assertEqual((run_dir / "audio/shot_01.mp3").read_bytes(), first_voice.content)
        self.assertEqual(image_client.generate.call_count, 2)
        self.assertEqual(voice_client.synthesize.call_count, 2)
        self.assertEqual(render_run.call_count, 3)

    def test_stages_run_in_order_and_stop_at_first_failure(self):
        for failing_stage in ("generate_shot_image", "synthesize_shot_voice", "render_video", None):
            with self.subTest(failing_stage=failing_stage), TemporaryDirectory() as directory:
                run_dir = Path(directory)
                _storyboard(run_dir)
                marker = run_dir / "render.json"
                marker.write_text('{"status":"success"}', encoding="utf-8")
                image_client = Mock()
                image_client.generate.return_value = GeneratedImage(b"png", ImageMetadata("image-01", 1, "img"))
                if failing_stage == "generate_shot_image":
                    image_client.generate.side_effect = ImageToolError(code="no_image")
                voice_client = Mock()
                voice_client.synthesize.return_value = GeneratedSpeech(
                    b"mp3", VoiceMetadata("tts", "tts-id", 1900, 3, None, None),
                )
                if failing_stage == "synthesize_shot_voice":
                    voice_client.synthesize.side_effect = TTSToolError(code="invalid_characters")
                render_run = Mock(return_value={
                    "actual_duration_seconds": 2.0, "path": "final.mp4", "sha256": "a" * 64,
                })
                if failing_stage == "render_video":
                    render_run.side_effect = FFmpegError("无音频")
                with (
                    patch("pipeline.video.FFmpeg.check_requirements"),
                    patch("pipeline.video.MiniMaxImageTool.from_env", return_value=image_client),
                    patch("pipeline.video.MiniMaxTTSTool.from_env", return_value=voice_client),
                    patch.object(ToolRuntime, "invoke", autospec=True, side_effect=ToolRuntime.invoke) as calls,
                    patch("toolkit.media.render_run", render_run),
                    patch("sys.stdout", new_callable=StringIO),
                    patch("sys.stderr", new_callable=StringIO),
                ):
                    status = video.main([directory, "--no-cache"])

                expected = ["generate_shot_image", "synthesize_shot_voice", "render_video"]
                if failing_stage:
                    expected = expected[: expected.index(failing_stage) + 1]
                    self.assertFalse(marker.exists())
                self.assertEqual([call.args[2].name for call in calls.call_args_list], expected)
                runtime, snapshot, _, ctx = calls.call_args_list[0].args
                for call in calls.call_args_list:
                    self.assertIs(call.args[0], runtime)
                    self.assertIs(call.args[1], snapshot)
                    self.assertIs(call.args[3], ctx)
                records = [
                    json.loads(line)
                    for line in (run_dir / "tool_calls.jsonl").read_text(encoding="utf-8").splitlines()
                ]
                self.assertEqual([record["name"] for record in records], expected)
                tools = json.loads((run_dir / "tools.json").read_text(encoding="utf-8"))["tools"]
                self.assertEqual({(tool["name"], tool["version"]) for tool in tools}, {
                    ("generate_shot_image", 1), ("synthesize_shot_voice", 1), ("render_video", 1),
                })
                self.assertEqual(status, int(failing_stage is not None))


@skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要 FFmpeg 和 ffprobe")
class FFmpegIntegrationTests(TestCase):
    def test_render_and_probe_a_real_two_shot_video(self):
        font = find_cjk_font()
        narration = "字幕验证。" if font else "Caption."
        with TemporaryDirectory() as directory:
            run_dir = Path(directory).resolve()
            storyboard = _storyboard(run_dir, (narration, narration))
            (run_dir / "images").mkdir()
            (run_dir / "audio").mkdir()
            image_path = run_dir / "images/shot_01.png"
            audio_path = run_dir / "audio/shot_01.mp3"
            with Image.new("RGB", (48, 32), "#774455") as image:
                image.save(image_path)
            subprocess.run([
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
                "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono",
                "-t", "0.35", "-c:a", "libmp3lame", str(audio_path),
            ], check=True, capture_output=True, timeout=10)
            shutil.copyfile(image_path, run_dir / "images/shot_02.png")
            shutil.copyfile(audio_path, run_dir / "audio/shot_02.mp3")

            renderer = FFmpeg(run_dir, font_path=font)
            ctx = ExecutionContext(run_id=run_dir.name, run_dir=run_dir, storyboard=storyboard, renderer=renderer)
            runtime, snapshot = start_media_run(run_dir)
            if font:
                reply = render.call_render_video(ctx, runtime=runtime, snapshot=snapshot)
            else:
                # 没装 CJK 字体的环境仍用内置英文字体跑完整的真实 FFmpeg 路径。
                default_font = ImageFont.load_default()
                with (
                    patch.object(renderer, "_subtitle_font", return_value=Path("Pillow embedded font")),
                    patch("tools.ffmpeg.ImageFont.truetype", return_value=default_font),
                ):
                    reply = render.call_render_video(ctx, runtime=runtime, snapshot=snapshot)

            self.assertFalse(reply["is_error"], reply["content"])
            final = run_dir / "final.mp4"
            info = renderer.probe(final)
            self.assertTrue(info.has_video and info.has_audio)
            self.assertLessEqual(abs(float(info.duration) - 4), 0.3)
            self.assertEqual(json.loads(reply["content"]), {
                "path": "final.mp4",
                "actual_duration_seconds": float(info.duration),
                "sha256": hashlib.sha256(final.read_bytes()).hexdigest(),
            })
            manifest = json.loads((run_dir / "render.json").read_text(encoding="utf-8"))
            self.assertEqual(len(manifest["shots"]), 2)
            self.assertEqual(manifest["expected_duration_seconds"], 4)
