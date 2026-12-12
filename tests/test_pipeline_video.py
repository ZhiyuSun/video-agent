import hashlib
import json
import os
import shutil
import signal
import subprocess
from decimal import Decimal
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest import TestCase, skipUnless
from unittest.mock import Mock, patch

from PIL import Image, ImageFont

from pipeline import render, video
from pipeline.artifacts import read_storyboard
from toolkit.definition import ExecutionContext
from toolkit.media import start_media_run
from toolkit.runtime import ToolRuntime
from tools.ffmpeg import FPS, FFmpeg, FFmpegError, FFmpegTimeout, SubtitleCue, _caption_cues, find_cjk_font
from tools.image import GeneratedImage, ImageMetadata, ImageToolError
from tools.tts import GeneratedSpeech, TTSToolError, VoiceMetadata

SPECIAL_TEXT = "图: ' \\ %{pts}"


def _storyboard(run_dir, narrations=("骑车。",)):
    shots = [
        {"shot": index, "visual": "自行车", "narration": narration, "seconds": 2}
        for index, narration in enumerate(narrations, start=1)
    ]
    data = {"title": "自行车", "style": "蓝灰色线描，柔和侧光，主体居中。", "total_seconds": 2 * len(shots), "shots": shots}
    (run_dir / "storyboard.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return read_storyboard(run_dir)


def _probe_json(duration, *streams):
    return json.dumps({
        "format": {"duration": str(duration)},
        "streams": [{"codec_type": kind} for kind in streams],
    })


def _loudnorm_json(integrated="-inf"):
    return json.dumps({
        "input_i": integrated, "input_lra": "5.10", "input_tp": "-8.00",
        "input_thresh": "-32.10", "target_offset": "0.10",
    })


class PipelineRenderTests(TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.run_dir = self.temp / "run"
        self.run_dir.mkdir()
        self.storyboard = _storyboard(self.run_dir)
        self.commands = []
        self.timeouts = []
        self.now = 10.0
        self.audio_duration = "1.750"
        self.final_probe = _probe_json("2.021", "video", "audio")
        self.renderer = FFmpeg(self.run_dir, runner=self.runner, clock=lambda: self.now)
        font = ImageFont.load_default(size=40)
        self.enterContext(patch("tools.ffmpeg.ImageFont.truetype", return_value=font))

    def runner(self, argv, *, timeout):
        self.assertIsInstance(argv, list)
        self.assertGreater(timeout, 0)
        self.commands.append(argv)
        self.timeouts.append(timeout)
        if argv[0] == "ffprobe":
            stdout = _probe_json(self.audio_duration, "audio") if argv[-1].endswith(".mp3") else self.final_probe
        elif argv[-1] == "-":
            return subprocess.CompletedProcess(argv, 0, "", _loudnorm_json())
        else:
            Path(argv[-1]).write_bytes(b"test media")
            stdout = ""
        return subprocess.CompletedProcess(argv, 0, stdout, "")

    def render_with_fake_runner(self, **kwargs):
        with patch.object(self.renderer, "_subtitle_font"), patch("tools.ffmpeg._subtitle_png"):
            return render.render_run(self.storyboard, renderer=self.renderer, **kwargs)

    def assert_render_failure(self, *, code, stage, shot, elapsed=None):
        marker = json.loads((self.run_dir / "render.json").read_text(encoding="utf-8"))
        self.assertEqual(marker["status"], "failed")
        self.assertEqual(marker["error_code"], code)
        self.assertEqual(marker["stage"], stage)
        self.assertEqual(marker["shot"], shot)
        self.assertGreaterEqual(marker["elapsed_seconds"], 0)
        if elapsed is not None:
            self.assertEqual(marker["elapsed_seconds"], elapsed)
        self.assertFalse((self.run_dir / "final.mp4").exists())
        self.assertEqual(list(self.run_dir.glob(".final-*")), [])
        self.assertEqual(list(self.run_dir.glob(".shot-*")), [])
        self.assertEqual(list((self.run_dir / "segments").glob(".concat-*")), [])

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
        self.assertIn("enable='between(t,0.000000,3.210000)", expression)
        self.assertIn("fade=t=out:st=2.94:d=0.3", expression)
        self.assertEqual(argv[argv.index("-af") + 1], "afade=t=in:st=0:d=0.3,afade=t=out:st=2.91:d=0.3,apad")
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
        self.assertEqual(shot["subtitles"][-1]["end_seconds"], 1.75)

    def test_subtitles_prefer_timestamps_and_split_long_sentences_at_commas(self):
        font = Mock()
        font.getlength.side_effect = lambda text: len(text) * 40
        text = "字" * 18 + "，" + "句" * 17 + "。"
        cues, source = _caption_cues(text, Decimal(5), font, (
            SubtitleCue(text, Decimal("0.5"), Decimal(4)),
        ))
        self.assertEqual(source, "hybrid")
        self.assertEqual([cue.text for cue in cues], [text[:19], text[19:]])
        self.assertEqual((cues[0].start, cues[1].end), (Decimal("0.5"), Decimal(4)))
        self.assertEqual(cues[0].end, cues[1].start)
        provider = (SubtitleCue("水。", Decimal("0.1"), Decimal("0.6")),)
        self.assertEqual(_caption_cues("水。", Decimal(1), font, provider), (provider, "minimax"))
        cues, source = _caption_cues("一。两字？", Decimal(5), font, ())
        self.assertEqual(source, "estimated")
        self.assertEqual([(cue.start, cue.end) for cue in cues], [(Decimal(0), Decimal(2)), (Decimal(2), Decimal(5))])

    def test_motion_rotates_and_consecutive_diagrams_keep_distinct_gentle_cameras(self):
        self.storyboard = _storyboard(self.run_dir, ("骑车。",) * 6)
        (self.run_dir / "images.json").write_text(json.dumps({"shots": [
            {"shot": 5, "source": "diagram"}, {"shot": 6, "source": "diagram"},
        ]}))
        self.final_probe = _probe_json("12.021", "video", "audio")
        result = self.render_with_fake_runner()
        self.assertEqual([x["motion"] for x in result["shots"]],
                         ["push_in", "pull_out", "pan_left", "pan_right", "diagram_push_left", "diagram_push_right"])
        diagrams = [args[args.index("-filter_complex") + 1] for args in self.commands if "-filter_complex" in args][-2:]
        self.assertTrue(all("pad=5120:2880" in filters for filters in diagrams))
        self.assertIn("0.016*", diagrams[0])
        self.assertIn("0.030*", diagrams[1])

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
                (self.run_dir / "final.mp4").write_bytes(b"previous render")
                with self.assertRaises(FFmpegError):
                    self.render_with_fake_runner()
                self.assert_render_failure(code="verify_failed", stage="verify", shot=None)
                self.assertEqual(self.commands[-1][0], "ffprobe")

    def test_deadline_passes_remaining_time_and_prevents_second_shot_processes(self):
        self.storyboard = _storyboard(self.run_dir, ("骑车。", "骑车。"))

        def spend_budget(argv, *, timeout):
            result = self.runner(argv, timeout=timeout)
            self.now += 10 if argv[0] == "ffprobe" else 15
            return result

        self.renderer = FFmpeg(self.run_dir, runner=spend_budget, clock=lambda: self.now)
        with self.assertRaises(FFmpegTimeout):
            self.render_with_fake_runner(total_timeout=25)
        self.assertEqual([argv[0] for argv in self.commands], ["ffprobe", "ffmpeg"])
        self.assertEqual(self.timeouts, [15, 15])
        self.assert_render_failure(code="timeout", stage="shot_probe", shot=2, elapsed=25)

    def test_concat_command_error_removes_partial_output_and_records_failure(self):
        def break_concat(argv, *, timeout):
            result = self.runner(argv, timeout=timeout)
            if "concat" in argv:
                return subprocess.CompletedProcess(argv, 1, "", "failed after writing partial output")
            return result

        self.renderer = FFmpeg(self.run_dir, runner=break_concat)
        with self.assertRaises(FFmpegError):
            self.render_with_fake_runner()
        self.assert_render_failure(code="ffmpeg_failed", stage="concat", shot=None)

    def test_segment_timeout_is_retryable_at_runtime_and_records_failure(self):
        def timeout_during_encode(argv, *, timeout):
            result = self.runner(argv, timeout=timeout)
            if argv[0] == "ffmpeg":
                self.now += timeout
                raise subprocess.TimeoutExpired(argv, timeout)
            return result

        self.renderer = FFmpeg(self.run_dir, runner=timeout_during_encode, clock=lambda: self.now)
        ctx = ExecutionContext(
            run_id=self.run_dir.name, run_dir=self.run_dir, storyboard=self.storyboard, renderer=self.renderer,
        )
        runtime, snapshot = start_media_run(self.run_dir)
        with patch.object(self.renderer, "_subtitle_font"), patch("tools.ffmpeg._subtitle_png"):
            result = render.call_render_video(ctx, runtime=runtime, snapshot=snapshot)
        self.assertTrue(result["is_error"])
        error = json.loads(result["content"])["error"]
        self.assertEqual(error["code"], "TIMEOUT")
        self.assertIs(error["retryable"], True)
        self.assert_render_failure(code="timeout", stage="shot_render", shot=1, elapsed=120)

    def test_verified_video_publishes_hash_and_duration(self):
        result = self.render_with_fake_runner()
        final = self.run_dir / "final.mp4"
        marker = json.loads((self.run_dir / "render.json").read_text(encoding="utf-8"))
        self.assertEqual(result, marker)
        self.assertEqual(marker["status"], "success")
        self.assertEqual(marker["actual_duration_seconds"], 2.021)
        self.assertEqual(marker["sha256"], hashlib.sha256(final.read_bytes()).hexdigest())
        self.assertEqual(result["audio_master"], {"target_lufs": -14, "bgm": None})

    def test_music_gain_is_relative_to_the_narration_and_video_is_copied(self):
        music = self.run_dir / "music.wav"
        music.touch()
        measurements = iter(("-20.00", "-8.00", "-19.99"))

        def runner(argv, *, timeout):
            self.commands.append(argv)
            if argv[-1] == "-":
                return subprocess.CompletedProcess(argv, 0, "", _loudnorm_json(next(measurements)))
            return subprocess.CompletedProcess(argv, 0, "", "")

        renderer = FFmpeg(self.run_dir, bgm_path=music, runner=runner)
        result = renderer.master_audio(self.run_dir / "joined.mp4", output_path=self.run_dir / "final.mp4",
                                       duration=Decimal(5))
        self.assertEqual(result, {"target_lufs": -14, "bgm": {"path": "music.wav", "gain_db": -30.0}})
        narration, music, analysis, master = self.commands
        self.assertNotIn("-stream_loop", narration)
        self.assertEqual(music[music.index("-stream_loop") + 1], "-1")
        filters = master[master.index("-filter_complex") + 1]
        self.assertIn("volume=-30.00dB", filters)
        self.assertIn("amix=inputs=2:duration=first:normalize=0,loudnorm=I=-14", filters)
        self.assertIn("print_format=json", analysis[analysis.index("-filter_complex") + 1])
        self.assertIn("measured_I=-19.99", filters)
        self.assertEqual(master[master.index("-c:v") + 1], "copy")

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


@skipUnless(os.name == "posix" and shutil.which("sleep"), "需要 POSIX 进程组和 sleep")
class FFmpegTimeoutTests(TestCase):
    def test_timeout_kills_descendant_and_reaps_direct_child(self):
        run_dir = Path(self.enterContext(TemporaryDirectory()))
        pids_path = run_dir / "pids"
        fake_ffmpeg = run_dir / "ffmpeg"
        fake_ffmpeg.write_text(
            '#!/bin/sh\nsleep 60 &\nprintf "%s %s\\n" "$$" "$!" > "$1"\nwait\n', encoding="utf-8",
        )
        fake_ffmpeg.chmod(0o700)

        def clean_up_sleeper():
            if pids_path.exists():
                _, child = map(int, pids_path.read_text().split())
                try:
                    os.kill(child, signal.SIGKILL)
                except ProcessLookupError:
                    pass

        self.addCleanup(clean_up_sleeper)
        renderer = FFmpeg(run_dir)
        started = monotonic()
        with self.assertRaises(FFmpegTimeout):
            renderer._run([str(fake_ffmpeg), str(pids_path)], timeout=1)
        parent, child = map(int, pids_path.read_text().split())
        with self.assertRaises(ProcessLookupError):
            os.kill(parent, 0)
        limit = started + 2.9
        while monotonic() < limit:
            try:
                os.kill(child, 0)
                # 容器的 PID 1 可能暂时没回收孤儿。Z 已退出，无法继续执行。
                if Path(f"/proc/{child}/stat").read_text().split(") ", 1)[1].startswith("Z "):
                    break
            except ProcessLookupError:
                break
            except FileNotFoundError:
                pass
            sleep(0.01)
        else:
            self.fail("超时后孙进程仍在运行")
        self.assertLess(monotonic() - started, 3)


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
            patch("toolkit.media.getuser", return_value="test-operator"),
            patch("sys.stdout", new_callable=StringIO),
        ):
            self.assertEqual(video.main([str(run_dir), "--sync-voice"]), 0)
            self.assertEqual(video.main([str(run_dir), "--sync-voice", "--no-cache", "--paid-call-limit", "4"]), 0)
            self.assertEqual((run_dir / "images/shot_01.png").read_bytes(), b"fresh png")
            self.assertEqual((run_dir / "audio/shot_01.mp3").read_bytes(), b"fresh mp3")
            self.assertEqual(video.main([str(run_dir), "--sync-voice"]), 0)

        self.assertEqual((run_dir / "images/shot_01.png").read_bytes(), first_image.content)
        self.assertEqual((run_dir / "audio/shot_01.mp3").read_bytes(), first_voice.content)
        self.assertEqual(image_client.generate.call_count, 2)
        self.assertEqual(voice_client.synthesize.call_count, 2)
        self.assertEqual(render_run.call_count, 3)
        rows = map(json.loads, (run_dir / "tool_calls.jsonl").read_text().splitlines())
        overrides = [row for row in rows if row.get("paid_slot_reserved") and row["limit_source"] == "operator_override"]
        self.assertEqual([row["paid_calls_used"] for row in overrides], [2, 3])
        self.assertTrue(all(row["approved_by"] == "test-operator" for row in overrides))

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
                    status = video.main([directory, "--sync-voice", "--no-cache"])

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
                self.assertEqual(
                    [(record["name"], record["type"]) for record in records],
                    [(name, kind) for name in expected for kind in ("decision", "execution")],
                )
                tools = json.loads((run_dir / "tools.json").read_text(encoding="utf-8"))["tools"]
                self.assertEqual({(tool["name"], tool["version"]) for tool in tools}, {
                    ("generate_shot_image", 1), ("synthesize_shot_voice", 1), ("render_video", 1),
                })
                self.assertEqual(status, int(failing_stage is not None))


@skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要 FFmpeg 和 ffprobe")
class FFmpegIntegrationTests(TestCase):
    def test_render_and_probe_a_real_two_shot_video(self):
        font = find_cjk_font()
        narration = "冰。水？" if font else "A! B?"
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
            self.assertEqual(len(manifest["shots"][0]["subtitles"]), 2)
