import hashlib
import json
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from schemas import Storyboard
from pydantic import Field

from toolkit.definition import ExecutionContext, ToolCall, ToolError
from toolkit.media import GENERATE_SHOT_IMAGE, MEDIA_TOOLS, VOICE_ID, GenerateShotImageInput, start_media_run
from toolkit.registry import ToolRegistry, ToolSnapshotError
from toolkit.runtime import ToolRuntime
from tools.ffmpeg import FFmpegError
from tools.image import GeneratedImage, ImageMetadata, ImageToolError
from tools.tts import GeneratedSpeech, TTSToolError, VoiceMetadata


class ToolCallingTests(TestCase):
    def setUp(self):
        run_dir = Path(self.enterContext(TemporaryDirectory())).resolve()
        storyboard = Storyboard.model_validate({
            "title": "自行车", "style": "蓝灰色线描，柔和侧光，主体居中。", "total_seconds": 4,
            "shots": [
                {"shot": number, "narration": "骑车。", "visual": "自行车", "seconds": 2}
                for number in (1, 2)
            ],
        }, context={"target_seconds": 4})
        self.ctx = ExecutionContext(run_id=run_dir.name, run_dir=run_dir, storyboard=storyboard)
        self.handler = Mock(return_value={
            "path": "images/shot_02.png", "cost": 0.025, "currency": "CNY", "cached": False,
        })
        self.tool = replace(GENERATE_SHOT_IMAGE, handler=self.handler)
        self.registry = ToolRegistry()
        self.registry.register(self.tool)
        self.disabled = set()
        self.runtime = ToolRuntime(disabled=self.disabled, paid_call_limit=20)

    def snapshot(self):
        return self.registry.snapshot({self.tool.name: self.tool.version}, run_dir=self.ctx.run_dir)

    def records(self, kind="execution"):
        path = self.ctx.run_dir / "tool_calls.jsonl"
        rows = map(json.loads, path.read_text(encoding="utf-8").splitlines())
        return [row for row in rows if row["type"] == kind]

    def invoke_image(self, arguments='{"shot": 2, "prompt": "自行车"}'):
        return self.runtime.invoke(self.snapshot(), ToolCall("call-1", self.tool.name, arguments), self.ctx)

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
        records = self.records()
        self.assertEqual(len(records), 8)
        self.assertTrue(all(
            row["stage"] == "prepare" and row["status"] == "skipped" and row["error_code"] == "INVALID_ARGUMENT"
            and row["version"] == 1
            for row in records
        ))

    def test_unknown_tool(self):
        # 注册中的新工具未出现在此 run 已固定的快照里。
        snapshot = self.snapshot()
        self.registry.register(replace(self.tool, name="another_tool"))
        result = self.runtime.invoke(snapshot, ToolCall("call-1", "another_tool", "{}"), self.ctx)
        self.assert_error(result, "TOOL_NOT_FOUND")
        self.handler.assert_not_called()
        row, = self.records()
        self.assertEqual((row["stage"], row["status"], row["version"], row["error_code"]),
                         ("prepare", "skipped", None, "TOOL_NOT_FOUND"))

    def test_disabling_a_tool_rejects_an_existing_snapshot(self):
        snapshot = self.snapshot()
        call = ToolCall("call-1", self.tool.name, '{"shot": 1, "prompt": "自行车"}')
        self.disabled.add(self.tool.name)
        self.assert_error(self.runtime.invoke(snapshot, call, self.ctx), "TOOL_DISABLED")
        self.handler.assert_not_called()
        row, = self.records()
        self.assertEqual((row["stage"], row["status"], row["version"], row["error_code"]),
                         ("prepare", "skipped", 1, "TOOL_DISABLED"))
        self.disabled.clear()
        self.assertFalse(self.runtime.invoke(snapshot, call, self.ctx)["is_error"])
        self.handler.assert_called_once()
        self.assertEqual(len(self.records()), 2)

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
            "content": '{"path":"images/shot_02.png","cost":0.025,"currency":"CNY","cached":false}',
        })
        self.assertIs(self.handler.call_args.args[1], self.ctx)
        for invalid in (
            {"path": "../other.png", "cost": None, "currency": None},
            {"path": "/tmp/shot.png", "cost": None, "currency": None},
            {"path": "shot.png", "cost": "0.025", "currency": "CNY"},
            {"path": "shot.png", "cost": None, "currency": None, "trace_id": "internal"},
        ):
            with self.subTest(invalid=invalid):
                self.handler.return_value = {"cached": False, **invalid}
                self.assert_error(self.invoke_image(), "INVALID_OUTPUT")
        for row in self.records()[1:]:
            self.assertEqual((row["stage"], row["status"], row["error_code"]),
                             ("execute", "failed", "INVALID_OUTPUT"))

    def test_handler_bug_propagates_unchanged(self):
        bug = KeyError("bug")
        self.handler.side_effect = bug
        with self.assertRaises(KeyError) as caught:
            self.invoke_image()
        self.assertIs(caught.exception, bug)
        row, = self.records()
        self.assertEqual((row["stage"], row["status"], row["error_code"]),
                         ("execute", "failed", "UNEXPECTED_ERROR"))

    def test_success_and_known_failure_are_logged_with_parameter_hashes(self):
        arguments = ('{"shot":1,"prompt":"第一镜的素材"}', '{"shot":2,"prompt":"第二镜的素材"}')
        self.assertFalse(self.invoke_image(arguments[0])["is_error"])
        self.handler.side_effect = ImageToolError(code="timeout")
        self.assert_error(self.invoke_image(arguments[1]), "TIMEOUT")
        success, failure = self.records()
        for row, raw in zip((success, failure), arguments, strict=True):
            self.assertEqual(row["tool_call_id"], "call-1")
            self.assertEqual(row["name"], "generate_shot_image")
            self.assertEqual(row["version"], 1)
            self.assertEqual(row["stage"], "execute")
            self.assertGreaterEqual(row["elapsed_ms"], 0)
            self.assertEqual(row["arguments_sha256"], hashlib.sha256(raw.encode("utf-8")).hexdigest())
            self.assertNotIn(json.loads(raw)["prompt"], json.dumps(row, ensure_ascii=False))
        self.assertEqual((success["status"], success["error_code"]), ("success", None))
        self.assertEqual((failure["status"], failure["error_code"]), ("failed", "TIMEOUT"))

    def test_only_explicit_business_rate_limits_are_retryable(self):
        for exc, code, retryable in (
            (ImageToolError(code="rate_limited", provider_code=1002), "RATE_LIMITED", True),
            (TTSToolError(code="rate_limited", provider_code=1039), "RATE_LIMITED", True),
            (ImageToolError(code="rate_limited", http_status=429), "RATE_LIMITED", False),
            (ImageToolError(code="timeout"), "TIMEOUT", False),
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

        runtime, snapshot = start_media_run(self.ctx.run_dir)
        self.assert_error(runtime.invoke(
            snapshot, ToolCall("call-1", "render_video", '{"path": "final.mp4"}'), self.ctx,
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
        runtime, snapshot = start_media_run(ctx.run_dir)
        for name, arguments in (
            ("generate_shot_image", '{"shot": 2, "prompt": "改画面"}'),
            ("synthesize_shot_voice", '{"shot": 2, "text": "改旁白。"}'),
        ):
            result = runtime.invoke(snapshot, ToolCall("call-1", name, arguments), ctx)
            self.assertFalse(result["is_error"])
            self.assertNotIn("internal-trace", result["content"])
        image_client.generate.assert_called_once_with(f"{ctx.storyboard.style}\n改画面\n画面中不要出现任何文字。", seed=1)
        voice_client.synthesize.assert_called_once_with("改旁白。", voice_id=VOICE_ID)
        self.assertEqual((ctx.run_dir / "images/shot_02.png").read_bytes(), b"png")
        self.assertEqual((ctx.run_dir / "audio/shot_02.mp3").read_bytes(), b"mp3")
        self.assertFalse((ctx.run_dir / "audio/shot_01.mp3").exists())

    def test_symlink_outside_context_is_rejected_before_request(self):
        external = Path(self.enterContext(TemporaryDirectory()))
        (self.ctx.run_dir / "images").symlink_to(external, target_is_directory=True)
        ctx = replace(self.ctx, image_client=Mock())
        runtime, snapshot = start_media_run(ctx.run_dir)
        result = runtime.invoke(snapshot, ToolCall(
            "call-1", "generate_shot_image", '{"shot": 2, "prompt": "自行车"}',
        ), ctx)
        self.assert_error(result, "INVALID_RUN_PATH")
        ctx.image_client.generate.assert_not_called()

    def test_registry_rejects_duplicate_name_and_version(self):
        with self.assertRaises(ValueError):
            self.registry.register(replace(self.tool, description="同名同版本"))

    def test_snapshot_is_fixed_per_run_and_has_verified_schema_hash(self):
        snapshot = self.snapshot()
        with self.assertRaises(TypeError):
            snapshot.tools[self.tool.name] = self.tool

        class RevisedInput(GenerateShotImageInput):
            style: str = Field(description="新增画风")

        revised = replace(self.tool, version=2, input_model=RevisedInput)
        self.registry.register(revised)
        self.assertIs(snapshot.tools[self.tool.name], self.tool)
        reopen = self.registry.snapshot({self.tool.name: 2}, run_dir=self.ctx.run_dir)
        self.assertIs(reopen.tools[self.tool.name], self.tool)
        self.assertEqual(snapshot.provider_tools(), reopen.provider_tools())
        legacy_path = self.ctx.run_dir / "tools.json"
        legacy_manifest = json.loads(legacy_path.read_text(encoding="utf-8"))
        schema = json.dumps(self.tool.input_model.model_json_schema(), ensure_ascii=False,
                            sort_keys=True, separators=(",", ":"))
        self.assertEqual(legacy_manifest, {"tools": [{
            "name": self.tool.name, "version": 1,
            "input_schema_sha256": hashlib.sha256(schema.encode("utf-8")).hexdigest(),
        }]})

        next_run = Path(self.enterContext(TemporaryDirectory()))
        next_snapshot = self.registry.snapshot({self.tool.name: 2}, run_dir=next_run)
        self.assertIs(next_snapshot.tools[self.tool.name], revised)
        new_manifest = json.loads((next_run / "tools.json").read_text(encoding="utf-8"))
        self.assertEqual(new_manifest["tools"][0]["version"], 2)
        self.assertNotEqual(legacy_manifest["tools"][0]["input_schema_sha256"],
                            new_manifest["tools"][0]["input_schema_sha256"])

        drifted_registry = ToolRegistry()
        drifted_registry.register(replace(revised, version=1))
        with self.assertRaises(ToolSnapshotError):
            drifted_registry.snapshot({self.tool.name: 1}, run_dir=self.ctx.run_dir)
