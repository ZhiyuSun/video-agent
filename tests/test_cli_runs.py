"""验证 CLI 的运行记录、耗时以及失败时保留的校验记录。"""

import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from datetime import datetime, timedelta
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
            patch("cli.monotonic", side_effect=count()),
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
        self.assertEqual(run["max_seconds"], 180)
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

    def assert_events(self, run_dir, event_types):
        content = (run_dir / "events.jsonl").read_text(encoding="utf-8")
        events = [json.loads(line) for line in content.splitlines()]
        self.assertTrue(content.endswith("\n"))
        self.assertEqual([event["type"] for event in events], event_types)
        self.assertEqual([event["seq"] for event in events], list(range(len(events))))
        for event in events:
            self.assertEqual(event["run_id"], run_dir.name)
            self.assertEqual(datetime.fromisoformat(event["ts"]).utcoffset(), timedelta(0))
        return [event["data"] for event in events]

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
        _, first, invalid, repair, valid, _ = self.assert_events(run_dir, [
            "run.started", "round.started", "round.finished", "round.started", "round.finished", "run.completed",
        ])
        self.assertEqual(first, {"round": 1, "phase": "initial"})
        self.assertEqual(invalid, {
            **first, "result": "invalid", "error_codes": ["narration_too_fast"],
            "duration_seconds": 1, "served_model": CONFIG["LLM_MODEL"],
        })
        self.assertEqual(repair, {"round": 2, "phase": "repair"})
        self.assertEqual(valid, {
            **repair, "result": "valid", "error_codes": [], "duration_seconds": 1, "served_model": CONFIG["LLM_MODEL"],
        })

    def test_first_call_success_writes_empty_attempts(self):
        def respond(messages, **kwargs):
            run_dir, = Path("runs").iterdir()
            self.assert_events(run_dir, ["run.started", "round.started"])
            self.assertFalse((run_dir / "run.json").exists())
            return json.dumps(BICYCLE)

        with patch.object(OpenAIChatModel, "__call__", side_effect=respond):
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
        events = self.assert_events(
            run_dir, ["run.started"] + ["round.started", "round.finished"] * 3 + ["run.failed"],
        )
        self.assertEqual([event["round"] for event in events[2:-1:2]], [1, 2, 3])
        self.assertEqual([event["result"] for event in events[2:-1:2]], ["invalid"] * 3)
        self.assertEqual(events[-1], {"reason": "repair_exhausted", "error_codes": ["json_invalid"]})

    def test_generation_deadline_prevents_repair_round(self):
        with patch.object(OpenAIChatModel, "__call__", return_value=INVALID_REPLY) as model:
            exit_code, run_dir, run = self.run_cli(CONFIG, extra_args=("--max-seconds", "3"))

        model.assert_called_once()
        self.assertEqual(exit_code, 1)
        self.assertEqual(run["max_seconds"], 3)
        self.assertEqual((run["status"], run["error_type"], run["round_count"]), ("timeout", "timeout", 1))
        self.assertEqual(len(run["round_transport"]), 1)
        attempts = json.loads((run_dir / "attempts.json").read_text(encoding="utf-8"))
        self.assertEqual([attempt["error_codes"] for attempt in attempts], [["json_invalid"]])
        _, _, _, failed = self.assert_events(run_dir, ["run.started", "round.started", "round.finished", "run.failed"])
        self.assertEqual(failed, {"reason": "timeout", "error_codes": ["timeout"]})

    def test_budget_expired_before_first_round_writes_run_without_calls(self):
        with patch.object(OpenAIChatModel, "__call__") as model:
            exit_code, run_dir, run = self.run_cli(CONFIG, extra_args=("--max-seconds", "1"))

        model.assert_not_called()
        self.assertEqual(exit_code, 1)
        self.assertEqual((run["status"], run["error_type"], run["round_count"]), ("timeout", "timeout", 0))
        self.assertEqual(run["round_transport"], [])
        self.assertIsNone(run["served_model"])
        self.assert_events(run_dir, ["run.started", "run.failed"])

    def test_second_call_failure_keeps_first_attempt_and_redacts_api_key(self):
        key = CONFIG["LLM_API_KEY"]
        status, body, headers = chat_response(key)
        outputs = [(status, dict(body, model=f"served-{key}"), headers), (401, {"error": {"message": key}}, {})]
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
        self.assertNotIn(key, (run_dir / "events.jsonl").read_text(encoding="utf-8"))
        _, _, invalid, _, failed, terminal = self.assert_events(run_dir, [
            "run.started", "round.started", "round.finished", "round.started", "round.finished", "run.failed",
        ])
        self.assertEqual(invalid["served_model"], "served-[已隐藏]")
        self.assertEqual(failed, {
            "round": 2, "phase": "repair", "result": "model_call_failed",
            "error_codes": ["authentication"], "duration_seconds": 1, "served_model": None,
        })
        self.assertEqual(terminal, {"reason": "model_call_failed", "error_codes": ["authentication"]})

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
        error = ValueError(f"代码问题 {CONFIG['LLM_API_KEY']}")
        with patch.object(OpenAIChatModel, "__call__", side_effect=error):
            with self.assertRaises(ValueError) as raised:
                self.run_cli(CONFIG)
        self.assertIs(raised.exception, error)
        run_dir, = Path("runs").iterdir()
        data = self.assert_events(run_dir, ["run.started", "round.started", "run.failed"])
        self.assertEqual(data[-1], {"reason": "unexpected_error", "error_class": "ValueError"})
        self.assertNotIn(CONFIG["LLM_API_KEY"], (run_dir / "events.jsonl").read_text(encoding="utf-8"))
        self.assertFalse((run_dir / "run.json").exists())

    def test_keyboard_interrupt_is_recorded_and_propagates(self):
        error = KeyboardInterrupt()
        with patch.object(OpenAIChatModel, "__call__", side_effect=error):
            with self.assertRaises(KeyboardInterrupt) as raised:
                self.run_cli(CONFIG)
        self.assertIs(raised.exception, error)
        run_dir, = Path("runs").iterdir()
        data = self.assert_events(run_dir, ["run.started", "round.started", "run.failed"])
        self.assertEqual(data[-1], {"reason": "interrupted"})
        self.assertFalse((run_dir / "run.json").exists())
