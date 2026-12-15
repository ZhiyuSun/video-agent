import json
import tempfile
import unittest
from pathlib import Path

from runtime.trace import span


class SpanTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.run_dir = Path(directory.name)

    def records(self):
        return list(map(json.loads, (self.run_dir / "trace.jsonl").read_text().splitlines()))

    def test_span_links_to_parent(self):
        with span("review", run_dir=self.run_dir):
            with span("review.candidate", candidate=1):
                with span("model.call"):
                    pass
        leaf, child, root = self.records()
        self.assertIsNone(root["parent_id"])
        self.assertEqual(child["parent_id"], root["span_id"])
        self.assertEqual(leaf["parent_id"], child["span_id"])
        self.assertEqual({record["trace_id"] for record in (root, child, leaf)}, {self.run_dir.name})

    def test_exception_records_error_and_propagates(self):
        error = RuntimeError("failed")
        with self.assertRaises(RuntimeError) as raised:
            with span("render", run_dir=self.run_dir):
                raise error
        self.assertIs(raised.exception, error)
        with span("transcribe", run_dir=self.run_dir):
            pass
        failed, next_root = self.records()
        self.assertEqual(failed["status"], "error")
        self.assertEqual(failed["attributes"]["error_type"], "RuntimeError")
        self.assertIsNone(next_root["parent_id"])
