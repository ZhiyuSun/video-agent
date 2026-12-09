import json
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from schemas import Storyboard
from tools.definition import ExecutionContext, ToolCall, ToolError, call_tool
from tools.ffmpeg import FFmpegError
from tools.image import GeneratedImage, ImageMetadata, ImageToolError
from tools.media import GENERATE_SHOT_IMAGE, MEDIA_TOOLS, VOICE_ID
from tools.tts import GeneratedSpeech, TTSToolError, VoiceMetadata


class ToolCallingTests(TestCase):
    def setUp(self):
        run_dir = Path(self.enterContext(TemporaryDirectory())).resolve()
        storyboard = Storyboard.model_validate({
            "title": "自行车", "total_seconds": 4,
            "shots": [
                {"shot": number, "narration": "骑车。", "visual": "自行车", "seconds": 2}
                for number in (1, 2)
            ],
        }, context={"target_seconds": 4})
        self.ctx = ExecutionContext(run_id=run_dir.name, run_dir=run_dir, storyboard=storyboard)
        self.handler = Mock(return_value={"path": "images/shot_02.png", "cost": 0.025, "currency": "CNY"})
        self.tool = replace(GENERATE_SHOT_IMAGE, handler=self.handler)
        self.tools = {self.tool.name: self.tool}

    def invoke_image(self, arguments='{"shot": 2, "prompt": "自行车"}'):
        return call_tool(self.tools, ToolCall("call-1", self.tool.name, arguments), self.ctx)

    def assert_error(self, result, code, *, retryable=False):
        self.assertEqual(result["tool_call_id"], "call-1")
        self.assertTrue(result["is_error"])
        error = ToolError.model_validate(json.loads(result["content"])["error"])
        self.assertEqual(error.code, code)
        self.assertIs(error.retryable, retryable)
        return error

    def test_rejects_invalid_input_before_calling_handler(self):
        for arguments in (
            '{"shot": 2, "prompt": "图", "run_id": "other"}',
            '{"shot": 2, "prompt": "图", "path": "../other/shot.png"}',
            '{"shot": "2", "prompt": "图"}',
            '{"shot": true, "prompt": "图"}',
            '{"shot": 3, "prompt": "图"}',
            '{"shot": 0, "prompt": "图"}',
            '{"shot": 2, "prompt": " "}',
            '{"shot": 2',
        ):
            with self.subTest(arguments=arguments):
                self.assert_error(self.invoke_image(arguments), "INVALID_ARGUMENT")
                self.handler.assert_not_called()

    def test_unknown_tool(self):
        result = call_tool(self.tools, ToolCall("call-1", "unknown", "{}"), self.ctx)
        self.assert_error(result, "TOOL_NOT_FOUND")
        self.handler.assert_not_called()

    def test_invalid_arguments_identify_each_field_without_echoing_values(self):
        result = self.invoke_image('{"shot": "private-shot-value", "prompt": "图", "run_id": "private-run-value"}')
        error = self.assert_error(result, "INVALID_ARGUMENT")
        issues = {tuple(issue.path): issue.message for issue in error.issues}
        self.assertEqual(issues, {
            ("shot",): "Input should be a valid integer",
            ("run_id",): "Extra inputs are not permitted",
        })
        self.assertNotIn("private-shot-value", result["content"])
        self.assertNotIn("private-run-value", result["content"])
        self.handler.assert_not_called()

    def test_invalid_json_reports_root_and_range_error_keeps_its_message(self):
        malformed = self.assert_error(self.invoke_image('{"shot": 2'), "INVALID_ARGUMENT")
        self.assertEqual(malformed.issues[0].path, [])
        self.assertIn("Invalid JSON", malformed.issues[0].message)
        outside = self.assert_error(self.invoke_image('{"shot": 3, "prompt": "图"}'), "INVALID_ARGUMENT")
        self.assertEqual(outside.message, "镜头编号必须在 1 到 2 之间")
        self.handler.assert_not_called()

    def test_output_is_validated_and_serialized(self):
        result = self.invoke_image()
        self.assertEqual(result, {
            "tool_call_id": "call-1", "is_error": False,
            "content": '{"path":"images/shot_02.png","cost":0.025,"currency":"CNY"}',
        })
        self.assertIs(self.handler.call_args.args[1], self.ctx)
        for invalid in (
            {"path": "../other.png", "cost": None, "currency": None},
            {"path": "/tmp/shot.png", "cost": None, "currency": None},
            {"path": "shot.png", "cost": "0.025", "currency": "CNY"},
            {"path": "shot.png", "cost": None, "currency": None, "trace_id": "internal"},
        ):
            with self.subTest(invalid=invalid):
                self.handler.return_value = invalid
                self.assert_error(self.invoke_image(), "INVALID_OUTPUT")

    def test_handler_bug_propagates_unchanged(self):
        bug = KeyError("bug")
        self.handler.side_effect = bug
        with self.assertRaises(KeyError) as caught:
            self.invoke_image()
        self.assertIs(caught.exception, bug)

    def test_only_explicit_business_rate_limits_are_retryable(self):
        for exc, code, retryable in (
            (ImageToolError(code="rate_limited", provider_code=1002), "RATE_LIMITED", True),
            (TTSToolError(code="rate_limited", provider_code=1039), "RATE_LIMITED", True),
            (ImageToolError(code="rate_limited", http_status=429), "RATE_LIMITED", False),
            (TTSToolError(code="timeout", provider_code=1001), "TIMEOUT", False),
            (ImageToolError(code="network"), "NETWORK", False),
            (ImageToolError(code="download_failed"), "DOWNLOAD_FAILED", False),
            (FFmpegError("internal absolute path"), "RENDER_FAILED", False),
        ):
            with self.subTest(code=code, retryable=retryable):
                self.handler.reset_mock()
                self.handler.side_effect = exc
                result = self.invoke_image()
                self.assert_error(result, code, retryable=retryable)
                self.assertNotIn("internal absolute path", result["content"])
                self.handler.assert_called_once()

    def test_model_tool_schema_excludes_runtime_fields(self):
        fields = {
            "generate_shot_image": {"shot", "prompt"},
            "synthesize_shot_voice": {"shot", "text"},
            "render_video": set(),
        }
        for name, tool in MEDIA_TOOLS.items():
            with self.subTest(name=name):
                definition = tool.to_model_tool()
                self.assertEqual(definition["type"], "function")
                function = definition["function"]
                self.assertEqual(function["name"], name)
                self.assertEqual(set(function), {"name", "description", "parameters"})
                self.assertEqual(set(function["parameters"]["properties"]), fields[name])
                self.assertIs(function["parameters"]["additionalProperties"], False)
                self.assertIs(tool.output_model.model_json_schema()["additionalProperties"], False)
                self.assertIs(tool.error_model.model_json_schema()["additionalProperties"], False)

        self.assert_error(call_tool(
            MEDIA_TOOLS, ToolCall("call-1", "render_video", '{"path": "final.mp4"}'), self.ctx,
        ), "INVALID_ARGUMENT")

    def test_real_handlers_only_use_paths_and_settings_from_context(self):
        image_client = Mock()
        image_client.generate.return_value = GeneratedImage(
            b"png", ImageMetadata("image-01", 2, "internal-trace", 0.025, "CNY"),
        )
        voice_client = Mock()
        voice_client.synthesize.return_value = GeneratedSpeech(
            b"mp3", VoiceMetadata("tts", "internal-trace", 1900, 7, 0.0014, "CNY"),
        )
        ctx = replace(self.ctx, image_client=image_client, voice_client=voice_client)
        for name, arguments in (
            ("generate_shot_image", '{"shot": 2, "prompt": "改画面"}'),
            ("synthesize_shot_voice", '{"shot": 2, "text": "改旁白。"}'),
        ):
            result = call_tool(MEDIA_TOOLS, ToolCall("call-1", name, arguments), ctx)
            self.assertFalse(result["is_error"])
            self.assertNotIn("internal-trace", result["content"])
        image_client.generate.assert_called_once_with("改画面", seed=2)
        voice_client.synthesize.assert_called_once_with("改旁白。", voice_id=VOICE_ID)
        self.assertEqual((ctx.run_dir / "images/shot_02.png").read_bytes(), b"png")
        self.assertEqual((ctx.run_dir / "audio/shot_02.mp3").read_bytes(), b"mp3")
        self.assertFalse((ctx.run_dir / "audio/shot_01.mp3").exists())

    def test_symlink_outside_context_is_rejected_before_request(self):
        external = Path(self.enterContext(TemporaryDirectory()))
        (self.ctx.run_dir / "images").symlink_to(external, target_is_directory=True)
        ctx = replace(self.ctx, image_client=Mock())
        result = call_tool(MEDIA_TOOLS, ToolCall(
            "call-1", "generate_shot_image", '{"shot": 2, "prompt": "自行车"}',
        ), ctx)
        self.assert_error(result, "INVALID_RUN_PATH")
        ctx.image_client.generate.assert_not_called()
