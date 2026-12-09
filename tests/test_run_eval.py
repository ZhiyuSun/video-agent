"""通过假模型验证评测汇总和单次运行产物。"""

import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from evals.run_eval import load_cases, main, run_eval
from runtime.llm import OpenAIChatModel
from tests.test_cli_runs import CONFIG
from tests.test_llm_runtime import chat_response, mock_transport


def storyboard_output(seconds: int, narration: str = "水" * 22) -> str:
    return json.dumps({
        "title": "样例",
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
        unavailable = (401, {}, {})
        responses = [
            valid, invalid, valid,
            *([invalid] * 6),
            unavailable, unavailable,
        ]
        stdout = StringIO()
        with (
            patch.dict(os.environ, CONFIG, clear=True),
            patch.object(sys, "argv", ["run_eval", "--repeat", "2", "--thinking", "disabled"]),
            mock_transport(responses) as (_, requests, waits),
            redirect_stdout(stdout),
        ):
            main()

        report = self.read_summary()
        self.assertTrue(report["completed"])
        self.assertEqual(report["repeat"], 2)
        self.assertEqual(report["thinking"], "disabled")
        self.assertEqual(len(requests), 11)
        self.assertEqual(waits, [])
        fields = ("scored", "passed", "failed", "first_round_passed", "average_repair_rounds", "execution_failures")
        self.assertEqual(
            [tuple(case[field] for field in fields) for case in report["cases"]],
            [(2, 2, 0, 1, 0.5, 0), (2, 0, 2, 0, 2.0, 0), (0, 0, 0, 0, None, 2)],
        )
        self.assertIn("通过 2/2 | 首轮通过 1/2 | 平均修复轮数 0.50 | 执行失败 0", stdout.getvalue())
        self.assertIn("通过 0/0 | 首轮通过 0/0 | 平均修复轮数 — | 执行失败 2", stdout.getvalue())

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
        self.assertEqual(trials[1]["round_error_codes"], [["json_invalid"], []])
        self.assertEqual(trials[2]["round_error_codes"], [["json_invalid"]] * 3)
        self.assertEqual(trials[4]["round_error_codes"], [["authentication"]])
        self.assertIsNone(trials[4]["narration_fill"])

    def test_success_below_fill_threshold_fails_the_evaluation(self):
        case = load_cases()[1]
        responses = [chat_response(storyboard_output(case.seconds, "水")), (401, {}, {})]
        with (
            patch.dict(os.environ, CONFIG, clear=True),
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
            "max_chars": 36,
            "fill_ratio": 1 / 36,
            "min_ratio": case.min_narration_fill,
            "passed": False,
        })
        summary = report["cases"][0]
        self.assertEqual(summary["scored"], 1)
        self.assertEqual(summary["passed"], 0)
        self.assertEqual(summary["first_round_passed"], 0)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["execution_failures"], 1)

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
