import io
import json
import unittest
from contextlib import redirect_stdout
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory

from evals.run_clip_eval import Span, main, score


def span(start: int | str, end: int | str) -> Span:
    return Span(Fraction(start), Fraction(end))


class ClipEvalTests(unittest.TestCase):
    def test_greedy_matching_prioritizes_higher_iou_and_counts_label_once(self):
        labels = {"a": span(0, 10), "b": span(4, 14), "c": span(30, 40)}
        report = score([span(1, 11), span(0, 10), span(30, 40), span(30, 39)], labels, [])

        self.assertEqual(report["matched_count"], 3)
        self.assertEqual(report["precision"], 0.75)
        self.assertEqual(report["recall"], 1.0)
        details = report["details"]
        self.assertEqual([row["nearest_label_id"] for row in details], ["a", "a", "c", "c"])
        self.assertEqual([row["matched_label_id"] for row in details], ["b", "a", "c", None])
        self.assertEqual((details[0]["start_delta_seconds"], details[0]["end_delta_seconds"]), (1, 1))

    def test_iou_equal_to_half_is_a_match(self):
        labels = {"a": span(0, 10)}
        report = score([span(0, 5)], labels, [])

        self.assertEqual(report["details"][0]["iou"], 0.5)
        self.assertEqual(report["details"][0]["matched_label_id"], "a")
        self.assertIsNone(score([span(0, "4.999")], labels, [])["details"][0]["matched_label_id"])

    def test_filler_overlap_must_exceed_thirty_percent(self):
        labels = {"a": span(30, 40)}
        fillers = [span("0.1", "0.4"), span(10, 14), span(12, 16)]
        report = score([span("0.1", "1.1"), span(10, 20)], labels, fillers)

        self.assertEqual(report["details"][0]["max_filler_overlap_ratio"], 0.3)
        self.assertEqual([row["filler_misclip"] for row in report["details"]], [False, True])
        self.assertEqual(report["filler_misclip_count"], 1)

    def test_cli_scores_both_manifests_and_writes_report(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            run = root / "runs" / "test"
            run.mkdir(parents=True)
            labels = root / "local-labels.json"
            labels.write_text(json.dumps({
                "highlights": [{"id": "a", "start": 0, "end": 10}, {"id": "b", "start": 30, "end": 40}],
                "filler_regions": [{"range": [20, 25]}],
            }), encoding="utf-8")
            (run / "highlights.json").write_text(
                '{"highlights":[{"start":0,"end":5},{"start":20,"end":25}]}', encoding="utf-8",
            )
            (run / "clips.json").write_text('{"clips":[]}', encoding="utf-8")

            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(main([str(run), "--labels", str(labels)]), 0)
            report = json.loads((run / "clip_eval.json").read_text(encoding="utf-8"))

        self.assertIn("| highlights | 50.0% (1/2) | 50.0% (1/2) | 100.0% (2/2) | 1 |", output.getvalue())
        self.assertEqual(report["clips"]["precision"], 0.0)
        self.assertEqual(report["clips"]["details"], [])
        self.assertEqual(report["highlights"]["filler_misclip_count"], 1)
