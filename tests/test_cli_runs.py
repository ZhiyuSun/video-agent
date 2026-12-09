"""验证 CLI 的运行记录、耗时以及失败时保留的校验记录。"""

import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from hashlib import sha256
from io import StringIO
from itertools import count
from pathlib import Path
from unittest.mock import patch

import cli
from runtime.llm import OpenAIChatModel
from tests.storyboard_self_check import BICYCLE, TARGET_SECONDS
from tests.test_llm_runtime import mock_transport, chat_response


CONFIG = {
    "LLM_BASE_URL": "https://llm.example.test",
    "LLM_MODEL": "test-model",
    "LLM_API_KEY": "secret-test-key",
}
TOPIC = "为什么自行车骑起来不会倒？"
INVALID_REPLY = '{"title":'


class CLIRunTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(directory.name)

    def run_cli(self, config, topic=TOPIC, *, extra_args=()):
        args = ["cli.py", topic, "--seconds", str(TARGET_SECONDS), *extra_args]
        with (
            patch.dict(os.environ, config, clear=True),
            patch.object(sys, "argv", args),
            patch("cli.perf_counter", side_effect=count()),
            redirect_stdout(StringIO()),
            redirect_stderr(StringIO()),
        ):
            exit_code = cli.main()
        run_dir, = Path("runs").iterdir()
        run = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        return exit_code, run_dir, run

    def assert_run(self, run, status, rounds, model=CONFIG["LLM_MODEL"]):
        self.assertEqual(run["status"], status)
        self.assertEqual(run["target_seconds"], TARGET_SECONDS)
        self.assertEqual(run["model"], model)
        self.assertEqual(run["prompt_version"], "v1")
        self.assertRegex(run["prompt_fingerprint"], r"^[0-9a-f]{64}$")
        self.assertTrue(run["started_at"].endswith("+00:00"))
        self.assertEqual(run["duration_seconds"], 2 * rounds + 1)
        self.assertEqual(run["round_count"], rounds)
        self.assertEqual(run["round_durations_seconds"], [1.0] * rounds)
        self.assertEqual(len(run["round_transport"]), rounds)

    def assert_transport(self, run, expected):
        self.assertEqual(
            [{name: round_[name] for name in ("attempt_count", "error_codes", "wait_seconds")}
             for round_ in run["round_transport"]],
            expected,
        )

    def test_success_records_first_failure_and_successful_call_timing(self):
        too_fast = deepcopy(BICYCLE)
        too_fast["shots"][0]["narration"] *= 2
        outputs = [json.dumps(too_fast), json.dumps(BICYCLE)]
        with patch.object(OpenAIChatModel, "__call__", side_effect=outputs) as call_model:
            exit_code, run_dir, run = self.run_cli(CONFIG, extra_args=("--thinking", "disabled"))

        self.assertEqual(exit_code, 0)
        self.assertEqual(run["topic"], TOPIC)
        self.assert_run(run, "success", 2)
        first_messages = call_model.call_args_list[0].args[0]
        serialized = json.dumps(first_messages, ensure_ascii=False, separators=(",", ":"))
        self.assertEqual(run["prompt_fingerprint"], sha256(serialized.encode("utf-8")).hexdigest())
        self.assertNotIn("error_type", run)
        self.assertEqual(run["request_parameters"], {"thinking": {"type": "disabled"}})
        self.assertEqual(json.loads((run_dir / "storyboard.json").read_text(encoding="utf-8")), BICYCLE)
        attempts = json.loads((run_dir / "attempts.json").read_text(encoding="utf-8"))
        self.assertEqual([attempt["attempt"] for attempt in attempts], [1])
        self.assertEqual(attempts[0]["error_codes"], ["narration_too_fast"])

    def test_first_call_success_writes_empty_attempts(self):
        with patch.object(OpenAIChatModel, "__call__", return_value=json.dumps(BICYCLE)):
            exit_code, run_dir, run = self.run_cli(CONFIG)

        self.assertEqual(exit_code, 0)
        self.assert_run(run, "success", 1)
        self.assertEqual(run["request_parameters"], {"thinking": None})
        self.assertEqual(json.loads((run_dir / "attempts.json").read_text(encoding="utf-8")), [])

    def test_repair_exhausted_writes_attempts_and_run(self):
        with patch.object(OpenAIChatModel, "__call__", return_value=INVALID_REPLY):
            exit_code, run_dir, run = self.run_cli(CONFIG)

        self.assertEqual(exit_code, 1)
        self.assert_run(run, "repair_exhausted", 3)
        self.assertEqual(run["last_round_error_codes"], ["json_invalid"])
        attempts = json.loads((run_dir / "attempts.json").read_text(encoding="utf-8"))
        self.assertEqual([attempt["attempt"] for attempt in attempts], [1, 2, 3])

    def test_second_call_failure_keeps_first_attempt_and_redacts_api_key(self):
        key = CONFIG["LLM_API_KEY"]
        outputs = [chat_response(key), (401, {"error": {"message": key}}, {})]
        with mock_transport(outputs) as (_, requests, waits):
            exit_code, run_dir, run = self.run_cli(CONFIG, topic=f"{TOPIC} {key}")

        self.assertEqual(exit_code, 1)
        self.assert_run(run, "model_call_failed", 2)
        self.assertEqual(run["error_type"], "authentication")
        self.assertEqual(len(requests), 2)
        self.assertEqual(waits, [])
        self.assert_transport(run, [
            {"attempt_count": 1, "error_codes": [None], "wait_seconds": 0.0},
            {"attempt_count": 1, "error_codes": ["authentication"], "wait_seconds": 0.0},
        ])
        self.assertNotIn(key, (run_dir / "run.json").read_text(encoding="utf-8"))
        attempts = json.loads((run_dir / "attempts.json").read_text(encoding="utf-8"))
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0]["attempt"], 1)
        self.assertEqual(attempts[0]["issues"][0]["code"], "json_invalid")
        self.assertEqual(attempts[0]["output_preview"], "[已隐藏]")

    def test_missing_configuration_records_failed_first_call(self):
        exit_code, run_dir, run = self.run_cli({})

        self.assertEqual(exit_code, 1)
        self.assert_run(run, "model_call_failed", 1, model=None)
        self.assertEqual(run["error_type"], "config_missing")
        self.assert_transport(run, [{"attempt_count": 0, "error_codes": [], "wait_seconds": 0.0}])
        self.assertEqual(json.loads((run_dir / "attempts.json").read_text(encoding="utf-8")), [])

    def test_transport_retries_have_a_separate_budget_per_generation_round(self):
        outputs = [
            (429, {}, {"Retry-After": "2"}), chat_response(INVALID_REPLY),
            (503, {}, {}), chat_response(json.dumps(BICYCLE)),
        ]
        with mock_transport(outputs) as (_, requests, waits):
            exit_code, run_dir, run = self.run_cli(CONFIG)

        self.assertEqual(exit_code, 0)
        self.assert_run(run, "success", 2)
        self.assertEqual([len(json.loads(request.content)["messages"]) for request in requests], [2, 2, 4, 4])
        self.assertEqual(waits, [2.0, 1.0])
        self.assert_transport(run, [
            {"attempt_count": 2, "error_codes": ["rate_limited", None], "wait_seconds": 2.0},
            {"attempt_count": 2, "error_codes": ["overloaded", None], "wait_seconds": 1.0},
        ])
        attempts = json.loads((run_dir / "attempts.json").read_text(encoding="utf-8"))
        self.assertEqual([attempt["error_codes"] for attempt in attempts], [["json_invalid"]])

    def test_unexpected_error_propagates_without_model_failure_record(self):
        with patch.object(OpenAIChatModel, "__call__", side_effect=ValueError("代码问题")):
            with self.assertRaisesRegex(ValueError, "代码问题"):
                self.run_cli(CONFIG)
        self.assertFalse(Path("runs").exists())
