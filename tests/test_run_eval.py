"""通过假模型验证评测汇总和单次运行产物。"""

import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from evals.run_eval import load_cases, main, run_eval
from runtime.llm import OpenAIChatModel
from tests.test_cli_runs import CONFIG
from tests.test_llm_runtime import DEEPSEEK_USAGE, chat_response, mock_transport


def storyboard_output(seconds: int, narration: str = "水" * 22) -> str:
    return json.dumps({
        "title": "样例",
        "style": "蓝灰色线描，柔和侧光，主体居中。",
        "total_seconds": seconds,
        "shots": [{"shot": 1, "narration": narration, "visual": "特写", "seconds": seconds}],
    })


class RunEvalTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(directory.name)

    def read_summary(self):
        path, = Path("runs").glob("eval-*/summary.json")
        return json.loads(path.read_text(encoding="utf-8"))

    def test_repeat_cli_summarizes_three_outcomes_with_real_run_artifacts(self):
        cases = load_cases()
        self.assertEqual([case.seconds for case in cases], [20, 8, 36])
        valid = chat_response(storyboard_output(20, "水" * 60))
        invalid = chat_response("not json")
        overloaded = (503, {}, {})
        timeout = (504, {}, {})
        responses = [
            valid, invalid, valid,
            *([invalid] * 6),
            *([overloaded] * 3), *([timeout] * 3),
        ]
        stdout = StringIO()
        with (
            mock_transport(responses) as (_, requests, waits),
            patch.dict(os.environ, CONFIG, clear=True),
            patch.object(sys, "argv", ["run_eval", "--repeat", "2", "--thinking", "disabled"]),
            redirect_stdout(stdout),
        ):
            self.assertEqual(main(), 0)

        report = self.read_summary()
        self.assertTrue(report["completed"])
        self.assertIsNone(report["abort_code"])
        self.assertEqual(report["repeat"], 2)
        self.assertEqual(report["thinking"], "disabled")
        self.assertEqual(report["model"], CONFIG["LLM_MODEL"])
        self.assertEqual(report["prompt_version"], "v2")
        self.assertEqual(len(requests), 15)
        self.assertEqual(waits, [1.0, 2.0, 1.0, 2.0])
        fields = ("scored", "passed", "failed", "first_round_passed", "average_repair_rounds", "execution_failures")
        self.assertEqual(
            [tuple(case[field] for field in fields) for case in report["cases"]],
            [(2, 2, 0, 1, 0.5, 0), (2, 0, 2, 0, 2.0, 0), (0, 0, 0, 0, None, 2)],
        )
        self.assertIn("通过 2/2 | 首轮通过 1/2 | 首轮过校验 1/2 | 平均修复轮数 0.50 | 执行失败 0", stdout.getvalue())
        self.assertIn("通过 0/0 | 首轮通过 0/0 | 首轮过校验 0/0 | 平均修复轮数 — | 执行失败 2", stdout.getvalue())

        trials = report["trials"]
        self.assertEqual([trial["case_id"] for trial in trials], [case.id for case in cases for _ in range(2)])
        self.assertEqual([trial["trial"] for trial in trials], [1, 2] * 3)
        self.assertEqual(
            [trial["outcome"] for trial in trials],
            ["passed", "passed", "failed", "failed", "execution_failed", "execution_failed"],
        )
        self.assertEqual(len({trial["run_dir"] for trial in trials}), 6)
        for trial in trials:
            run_dir = Path(trial["run_dir"])
            run = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
            self.assertEqual(run["status"], trial["status"])
            self.assertEqual(run["round_count"], trial["repair_rounds"] + 1)
            self.assertEqual(run["request_parameters"], {"thinking": {"type": "disabled"}})
            self.assertEqual(run["model"], trial["model"])
            self.assertEqual(run["prompt_version"], trial["prompt_version"])
            self.assertEqual(run["prompt_fingerprint"], trial["prompt_fingerprint"])
            self.assertRegex(trial["prompt_fingerprint"], r"^[0-9a-f]{64}$")
        self.assertEqual(trials[1]["round_error_codes"], [["json_invalid"], []])
        self.assertEqual(trials[2]["round_error_codes"], [["json_invalid"]] * 3)
        self.assertEqual(trials[4]["round_error_codes"], [["overloaded"]])
        self.assertEqual(trials[5]["round_error_codes"], [["timeout"]])
        self.assertIsNone(trials[4]["narration_fill"])
        self.assertEqual(report["cost"]["total"], {"known_cost_usd": 0, "unknown_cost_calls": len(requests)})
        self.assertIsNone(report["cost_per_pass_usd"])
        self.assertEqual(report["cost_per_pass_lower_bound_usd"], 0)

    def test_batch_reports_cost_per_pass_lower_bound_after_unknown_cost_retry(self):
        case = load_cases()[1]
        config = dict(CONFIG, LLM_MODEL="deepseek-flash")
        responses = [(429, {}, {}), chat_response(storyboard_output(case.seconds), usage=DEEPSEEK_USAGE)]
        with (
            mock_transport(responses, config=config),
            patch("runtime.llm._utc_now", return_value=datetime(2026, 12, 7, tzinfo=timezone.utc)),
            redirect_stdout(StringIO()),
        ):
            run_eval([case], repeat=1, thinking=None)

        report = self.read_summary()
        self.assertEqual(report["cases"][0]["passed"], 1)
        self.assertEqual(report["cost"]["total"], {"known_cost_usd": 0.00002112, "unknown_cost_calls": 1})
        self.assertIsNone(report["cost_per_pass_usd"])
        self.assertEqual(report["cost_per_pass_lower_bound_usd"], 0.00002112)

    def test_cost_sums_initial_and_two_repair_rounds_and_divides_batch_by_passes(self):
        case = load_cases()[1]
        invalid = chat_response("not json", usage=DEEPSEEK_USAGE)
        valid = chat_response(storyboard_output(case.seconds), usage=DEEPSEEK_USAGE)
        underfilled = chat_response(storyboard_output(case.seconds, "水"), usage=DEEPSEEK_USAGE)
        config = dict(CONFIG, LLM_MODEL="deepseek-flash")
        with (
            mock_transport([invalid, invalid, valid, underfilled], config=config),
            patch("runtime.llm._utc_now", return_value=datetime(2026, 12, 7, tzinfo=timezone.utc)),
            redirect_stdout(StringIO()),
        ):
            run_eval([case], repeat=2, thinking=None)

        report = self.read_summary()
        passed, failed = report["trials"]
        self.assertEqual([passed["outcome"], failed["outcome"]], ["passed", "failed"])
        self.assertEqual(passed["repair_rounds"], 2)
        self.assertAlmostEqual(report["cost"]["total"]["known_cost_usd"], 0.00008448)
        self.assertEqual(report["cost"]["total"]["unknown_cost_calls"], 0)
        self.assertAlmostEqual(report["cost_per_pass_usd"], 0.00008448)
        self.assertEqual(report["cost_per_pass_lower_bound_usd"], report["cost_per_pass_usd"])
        run = json.loads((Path(passed["run_dir"]) / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(run["cost"], passed["cost"])
        self.assertAlmostEqual(run["cost"]["total"]["known_cost_usd"], 0.00006336)
        self.assertAlmostEqual(run["cost"]["first_round"]["known_cost_usd"], 0.00002112)
        self.assertAlmostEqual(run["cost"]["repair_rounds"]["known_cost_usd"], 0.00004224)
        self.assertEqual(run["usage"], {"hit": 120, "miss": 180, "output": 60, "reasoning": 15})
        for round_ in run["round_transport"]:
            self.assertEqual(round_["cost"], {"known_cost_usd": 0.00002112, "unknown_cost_calls": 0})
            attempt, = round_["routes"][0]["billing_attempts"]
            self.assertEqual(attempt["usage"], {"hit": 40, "miss": 60, "output": 20, "reasoning": 5})
            self.assertEqual(round_["usage"], attempt["usage"])

    def test_success_below_fill_threshold_fails_the_evaluation(self):
        case = load_cases()[1]
        responses = [chat_response(storyboard_output(case.seconds, "水")), *([(503, {}, {})] * 3)]
        with (
            mock_transport(responses),
            redirect_stdout(StringIO()),
        ):
            run_eval([case], repeat=2, thinking=None)

        report = self.read_summary()
        trial = report["trials"][0]
        self.assertEqual(trial["status"], "success")
        self.assertEqual(trial["outcome"], "failed")
        self.assertEqual(trial["narration_fill"], {
            "narration_chars": 1,
            "max_chars": 27,
            "fill_ratio": 1 / 27,
            "min_ratio": case.min_narration_fill,
            "passed": False,
        })
        summary = report["cases"][0]
        self.assertEqual(summary["scored"], 1)
        self.assertEqual(summary["passed"], 0)
        self.assertIsNone(report["cost_per_pass_usd"])
        self.assertIsNone(report["cost_per_pass_lower_bound_usd"])
        self.assertEqual(summary["first_round_passed"], 0)
        self.assertEqual(summary["first_round_validated"], 1)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["execution_failures"], 1)

    def test_records_both_serving_models_when_repair_switches_route(self):
        case = load_cases()[1]
        config = dict(CONFIG, LLM_FALLBACK_MODEL="backup-model")
        responses = [chat_response("not json"), *([(503, {}, {})] * 3), chat_response(storyboard_output(case.seconds))]
        with mock_transport(responses, config=config), redirect_stdout(StringIO()):
            run_eval([case], repeat=1, thinking=None)

        trial, = self.read_summary()["trials"]
        self.assertEqual(trial["outcome"], "passed")
        self.assertEqual(trial["model"], CONFIG["LLM_MODEL"])
        self.assertEqual(trial["served_model"], "backup-model")
        self.assertEqual(trial["round_served_models"], [CONFIG["LLM_MODEL"], "backup-model"])
        run = json.loads((Path(trial["run_dir"]) / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(run["served_model"], "backup-model")
        self.assertEqual([round_["served_route"] for round_ in run["round_transport"]], [1, 2])
        self.assertEqual([route["error_codes"] for route in run["round_transport"][1]["routes"]], [
            ["overloaded"] * 3, [None],
        ])

    def test_backup_authentication_error_aborts_batch(self):
        config = dict(CONFIG, LLM_FALLBACK_MODEL="backup-model")
        responses = [(503, {}, {})] * 3 + [(401, {}, {})]
        with (
            mock_transport(responses, config=config) as (_, requests, _),
            patch.object(sys, "argv", ["run_eval", "--repeat", "3"]),
            redirect_stderr(StringIO()),
        ):
            self.assertEqual(main(), 1)

        self.assertEqual(len(requests), 4)
        report = self.read_summary()
        self.assertFalse(report["completed"])
        self.assertEqual(report["abort_code"], "authentication")
        trial, = report["trials"]
        self.assertEqual(trial["round_error_codes"], [["authentication"]])
        self.assertIsNone(trial["served_model"])
        run = json.loads((Path(trial["run_dir"]) / "run.json").read_text(encoding="utf-8"))
        self.assertEqual([route["error_type"] for route in run["round_transport"][0]["routes"]], [
            "overloaded", "authentication",
        ])

    def test_missing_api_key_aborts_batch_and_exits_nonzero(self):
        config = {key: value for key, value in CONFIG.items() if key != "LLM_API_KEY"}
        stdout, stderr = StringIO(), StringIO()
        with (
            mock_transport([]) as (_, requests, waits),
            patch.dict(os.environ, config, clear=True),
            patch.object(sys, "argv", ["run_eval", "--repeat", "3"]),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            self.assertEqual(main(), 1)

        self.assertEqual(requests, [])
        self.assertEqual(waits, [])
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("config_missing", stderr.getvalue())
        self.assertIn("LLM_API_KEY", stderr.getvalue())
        report = self.read_summary()
        self.assertFalse(report["completed"])
        self.assertEqual(report["abort_code"], "config_missing")
        self.assertEqual(report["model"], CONFIG["LLM_MODEL"])
        self.assertEqual(report["prompt_version"], "v2")
        trial, = report["trials"]
        self.assertEqual(trial["outcome"], "execution_failed")
        self.assertEqual(trial["round_error_codes"], [["config_missing"]])
        self.assertRegex(trial["prompt_fingerprint"], r"^[0-9a-f]{64}$")
        self.assertEqual([case["execution_failures"] for case in report["cases"]], [1, 0, 0])

    def test_other_fatal_model_errors_abort_before_next_trial(self):
        cases = load_cases()
        for config, responses, code in [
            (dict(CONFIG, LLM_BASE_URL="invalid"), [], "config_invalid"),
            (CONFIG, [(401, {}, {})], "authentication"),
            (CONFIG, [(402, {}, {})], "insufficient_balance"),
        ]:
            with self.subTest(code=code), tempfile.TemporaryDirectory() as directory:
                cwd = Path.cwd()
                os.chdir(directory)
                try:
                    with (
                        mock_transport(responses) as (_, requests, waits),
                        patch.dict(os.environ, config, clear=True),
                        patch.object(sys, "argv", ["run_eval", "--repeat", "3"]),
                        redirect_stderr(StringIO()),
                    ):
                        self.assertEqual(main(), 1)
                    self.assertEqual(len(requests), len(responses))
                    self.assertEqual(waits, [])
                    report = self.read_summary()
                    self.assertEqual(report["abort_code"], code)
                    self.assertFalse(report["completed"])
                    self.assertEqual(len(report["trials"]), 1)
                    self.assertEqual(report["trials"][0]["case_id"], cases[0].id)
                finally:
                    os.chdir(cwd)

    def test_unexpected_exception_aborts_and_saves_completed_trials(self):
        case = load_cases()[1]
        replies = [storyboard_output(case.seconds), TypeError("评测代码错误")]
        with patch.object(OpenAIChatModel, "__call__", side_effect=replies) as model:
            with self.assertRaisesRegex(TypeError, "评测代码错误"):
                run_eval([case], repeat=3, thinking=None)

        self.assertEqual(model.call_count, 2)
        report = self.read_summary()
        self.assertFalse(report["completed"])
        trial, = report["trials"]
        self.assertEqual(trial["outcome"], "passed")
        self.assertTrue((Path(trial["run_dir"]) / "storyboard.json").is_file())
        self.assertEqual(report["cases"][0]["execution_failures"], 0)
