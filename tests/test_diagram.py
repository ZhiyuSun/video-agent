import json
import os
import subprocess
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import Mock, patch

from PIL import Image

from pipeline.artifacts import read_storyboard
from pipeline.diagram import DiagramGenerationError, generate_shot_diagram, main
from toolkit.definition import ExecutionContext, ToolCall
from toolkit.diagram import RENDER_SHOT_DIAGRAM, diagram_snapshot
from toolkit.media import start_media_run
from toolkit.runtime import ToolRuntime
from toolkit.sandbox import render_diagram


_PLOT = """\
import matplotlib.pyplot as plt
fig, ax = plt.subplots(figsize=(4, 2.25))
ax.annotate("", xy=(0.8, 0.7), xytext=(0.2, 0.3), arrowprops={"arrowstyle": "->"})
fig.savefig("out.png")
"""


@skipUnless(os.name == "posix", "绘图边界需要 POSIX")
class DiagramTests(TestCase):
    def setUp(self):
        self.run_dir = Path(self.enterContext(TemporaryDirectory())).resolve()
        (self.run_dir / "storyboard.json").write_text(json.dumps({
            "title": "自行车",
            "style": "蓝灰色线描，柔和侧光，主体居中。",
            "total_seconds": 8,
            "shots": [
                {"shot": 1, "seconds": 4, "narration": "前轮转向。", "visual": "转向箭头"},
                {"shot": 2, "seconds": 4, "narration": "车身回正。", "visual": "自行车侧视"},
            ],
        }, ensure_ascii=False), encoding="utf-8")
        self.ctx = ExecutionContext(
            run_id=self.run_dir.name, run_dir=self.run_dir, storyboard=read_storyboard(self.run_dir),
        )
        self.runtime = ToolRuntime(paid_call_limit=0)
        self.snapshot = diagram_snapshot(self.run_dir)

    def invoke(self, code: str):
        result = self.runtime.invoke(self.snapshot, ToolCall(
            "test", RENDER_SHOT_DIAGRAM.name, json.dumps({"shot": 1, "code": code}),
        ), self.ctx)
        return json.loads(result["content"])

    def audit(self):
        return [json.loads(line) for line in (self.run_dir / "tool_calls.jsonl").read_text().splitlines()]

    def test_valid_matplotlib_code_publishes_a_png_and_keeps_media_snapshot(self):
        start_media_run(self.run_dir)
        manifest = (self.run_dir / "tools.json").read_bytes()
        render_record = self.run_dir / "render.json"
        render_record.write_text('{"status":"success"}')
        result = self.invoke(_PLOT)
        image = self.run_dir / result["path"]
        with Image.open(image) as png:
            self.assertEqual((png.format, png.size), ("PNG", (400, 225)))
        self.assertEqual(result["sha256"], sha256(image.read_bytes()).hexdigest())
        shot = json.loads((self.run_dir / "images.json").read_text())["shots"][0]
        self.assertEqual((shot["source"], shot["cost"]), ("diagram", 0))
        self.assertFalse(render_record.exists())
        self.assertEqual((self.run_dir / "tools.json").read_bytes(), manifest)
        self.assertEqual(self.audit()[0]["risk"], "local_write")
        self.assertEqual(self.audit()[1]["status"], "success")
        self.assertEqual(list((self.run_dir / "sandbox").iterdir()), [])

    def test_infinite_loop_times_out_and_process_is_reaped(self):
        def short_render(code, *, sandbox_dir):
            return render_diagram(code, sandbox_dir=sandbox_dir, timeout=2)

        processes = []
        popen = subprocess.Popen

        def track(*args, **kwargs):
            process = popen(*args, **kwargs)
            processes.append(process)
            return process

        with patch("toolkit.diagram.render_diagram", side_effect=short_render):
            with patch("toolkit.sandbox.subprocess.Popen", side_effect=track):
                error = self.invoke("while True: pass")["error"]
        self.assertEqual((error["code"], error["retryable"]), ("TIMEOUT", True))
        self.assertEqual(len(processes), 1)
        with self.assertRaises(ProcessLookupError):
            os.kill(processes[0].pid, 0)
        self.assertEqual(list((self.run_dir / "sandbox").iterdir()), [])

    def test_child_environment_omits_api_keys(self):
        code = """\
import os
print(os.environ)
assert set(os.environ) <= {"PATH", "MPLBACKEND", "LC_CTYPE", "__CF_USER_TEXT_ENCODING"}
assert os.environ["MPLBACKEND"] == "Agg"
""" + _PLOT
        with patch.dict(os.environ, {
            "MINIMAX_API_KEY": "private-image", "LLM_API_KEY": "private-text",
            "LLM_FALLBACK_API_KEY": "private-fallback",
        }):
            self.assertIn("path", self.invoke(code))

    def test_syntax_error_diagnostic_is_bounded_and_second_attempt_succeeds(self):
        history = []
        bad_code = f'print("{"x" * 4500}") + ??'
        answers = iter([bad_code, _PLOT])

        def model(messages):
            history.append(list(messages))
            return json.dumps({"code": next(answers)})

        result = generate_shot_diagram(self.ctx, 1, call_model=model, runtime=self.runtime)
        self.assertTrue((self.run_dir / result.path).is_file())
        self.assertEqual(len(history), 2)
        feedback = json.loads(history[1][-1]["content"])
        self.assertEqual(feedback["error_code"], "DIAGRAM_FAILED")
        self.assertIn("SyntaxError", feedback["diagnostic"])
        self.assertEqual(len(feedback["diagnostic"]), 2000)
        self.assertEqual([line["status"] for line in self.audit() if line["type"] == "execution"],
                         ["failed", "success"])

    def test_invalid_png_does_not_replace_current_image_and_repairs_are_bounded(self):
        target = self.run_dir / "images/shot_01.png"
        target.parent.mkdir()
        with Image.new("RGB", (16, 9)) as image:
            image.save(target)
        original = target.read_bytes()
        model = Mock(return_value=json.dumps({"code": "open('out.png', 'wb').write(b'not a PNG')"}))
        with self.assertRaisesRegex(DiagramGenerationError, "已尝试 3 次.*DIAGRAM_FAILED"):
            generate_shot_diagram(self.ctx, 1, call_model=model, runtime=self.runtime)
        self.assertEqual(model.call_count, 3)
        self.assertEqual(target.read_bytes(), original)

    def test_cli_uses_the_reviewed_storyboard(self):
        revised = json.loads((self.run_dir / "storyboard.json").read_text())
        revised["shots"][0]["visual"] = "已审片的新画面描述"
        (self.run_dir / "storyboard.reviewed.json").write_text(json.dumps(revised))
        gateway = Mock(return_value=json.dumps({"code": _PLOT}))
        gateway.redact.side_effect = str
        with patch("pipeline.diagram.ModelGateway", return_value=gateway):
            self.assertEqual(main([str(self.run_dir), "--shot", "1"]), 0)
        material = json.loads(gateway.call_args.args[0][1]["content"])["shot_material"]
        self.assertEqual(material["visual"], "已审片的新画面描述")
