import json
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import httpx
from PIL import Image

from pipeline.images import main
from tools.image import MiniMaxImageTool


CDN_URL = "https://cdn.example.test/shot.jpg"
PROMPT = "一辆自行车在空旷路面上平稳前行。"
STYLE = "蓝灰色线描，柔和侧光，主体居中。"
DIRECTED_PROMPT = f"{STYLE}\n{PROMPT}\n画面中不要出现任何文字。"


def _generated_response():
    return httpx.Response(200, json={
        "id": "trace-1",
        "base_resp": {"status_code": 0},
        "metadata": {"success_count": "1", "failed_count": "0"},
        "data": {"image_urls": [CDN_URL]},
    })


class PipelineImagesTests(TestCase):
    def setUp(self):
        self.run_dir = Path(self.enterContext(TemporaryDirectory()))
        storyboard = {
            "title": "自行车", "style": STYLE, "total_seconds": 3,
            "shots": [{"shot": 1, "visual": PROMPT, "narration": "稳稳前行。", "seconds": 3}],
        }
        (self.run_dir / "storyboard.json").write_text(json.dumps(storyboard), encoding="utf-8")
        self.requests = []
        self.delays = []

    def run_cli(self, handler, **tool_options):
        def track_request(request):
            self.requests.append(request)
            return handler(request)

        client = httpx.Client(transport=httpx.MockTransport(track_request))
        tool = MiniMaxImageTool(client=client, api_key="test-key", wait=self.delays.append, **tool_options)
        with (
            patch("pipeline.images.httpx.Client", return_value=client),
            patch("pipeline.images.MiniMaxImageTool.from_env", return_value=tool),
            patch("sys.stdout", new_callable=StringIO),
        ):
            exit_code = main([str(self.run_dir), "--no-cache"])
        manifest = json.loads((self.run_dir / "images.json").read_text(encoding="utf-8"))
        return exit_code, manifest["shots"][0]

    @staticmethod
    def jpeg_download():
        content = BytesIO()
        Image.new("RGB", (1280, 720), "red").save(content, format="JPEG")
        return httpx.Response(200, content=content.getvalue())

    def test_success_writes_png_and_complete_metadata(self):
        def handler(request):
            if request.method == "POST":
                self.assertEqual(str(request.url), "https://api.minimaxi.com/v1/image_generation")
                self.assertEqual(request.headers["Authorization"], "Bearer test-key")
                self.assertEqual(json.loads(request.content), {
                    "model": "image-01", "prompt": DIRECTED_PROMPT, "seed": 1, "n": 1,
                    "response_format": "url", "aspect_ratio": "16:9",
                })
                return _generated_response()
            self.assertEqual(str(request.url), CDN_URL)
            self.assertNotIn("Authorization", request.headers)
            return self.jpeg_download()

        exit_code, record = self.run_cli(handler)
        self.assertEqual(exit_code, 0)
        self.assertEqual([request.method for request in self.requests], ["POST", "GET"])
        self.assertEqual(record, {
            "shot": 1, "prompt": DIRECTED_PROMPT, "seed": 1, "model": "image-01",
            "trace_id": "trace-1", "cost": 0.025, "currency": "CNY", "status": "success",
            "path": "images/shot_01.png",
        })
        with Image.open(self.run_dir / record["path"]) as image:
            self.assertEqual(image.format, "PNG")
            self.assertEqual(image.size, (1280, 720))

    def test_diagram_shot_uses_the_code_generator_without_calling_the_image_provider(self):
        path = self.run_dir / "storyboard.json"
        data = json.loads(path.read_text())
        data["shots"][0]["source"] = "diagram"
        data["cast"] = [{"name": "骑手", "appearance": "蓝灰色上衣和白色头盔。"}]
        data["shots"][0]["characters"] = ["骑手"]
        path.write_text(json.dumps(data))
        sandbox_output = BytesIO()
        with Image.new("RGB", (1280, 720)) as image:
            image.save(sandbox_output, format="PNG")
        with (
            patch("pipeline.images.ModelGateway") as gateway,
            patch("pipeline.images.MiniMaxImageTool.from_env") as image_provider,
            patch("toolkit.diagram.render_diagram", return_value=sandbox_output.getvalue()) as execute,
        ):
            gateway.return_value.side_effect = lambda _: json.dumps({"code": "diagram code"})
            gateway.return_value.redact.side_effect = str
            self.assertEqual(main([str(self.run_dir), "--thinking", "disabled"]), 0)
        gateway.assert_called_once_with("storyboard", thinking="disabled")
        messages = gateway.return_value.call_args.args[0]
        material = json.loads(messages[1]["content"])["shot_material"]
        self.assertEqual(material["style"], STYLE)
        self.assertEqual(material["characters"], data["cast"])
        self.assertIn("底色、色板和线条质感", messages[0]["content"])
        image_provider.assert_not_called()
        execute.assert_called_once()
        manifest = json.loads((self.run_dir / "images.json").read_text())
        self.assertEqual(manifest["shots"][0]["source"], "diagram")

    def test_international_base_url_records_usd(self):
        def handler(request):
            if request.method == "POST":
                self.assertEqual(request.url.host, "api.minimax.io")
                return _generated_response()
            return self.jpeg_download()

        status, record = self.run_cli(handler, base_url="https://api.minimax.io/")
        self.assertEqual(status, 0)
        self.assertEqual((record["cost"], record["currency"]), (0.0035, "USD"))

    def test_unknown_base_url_has_no_price_or_currency(self):
        def handler(request):
            if request.method == "POST":
                return _generated_response()
            return self.jpeg_download()

        status, record = self.run_cli(handler, base_url="https://api.minimax.io.proxy.example")
        self.assertEqual(status, 0)
        self.assertIsNone(record["cost"])
        self.assertIsNone(record["currency"])

    def test_body_content_sensitive_error(self):
        status, record = self.run_cli(lambda request: httpx.Response(200, json={
            "id": "trace-2",
            "base_resp": {"status_code": 1026, "status_msg": "sensitive"},
        }))
        self.assertEqual(status, 1)
        self.assertEqual(record["status"], "failed")
        self.assertEqual(record["error_code"], "content_sensitive")
        self.assertEqual(record["provider_code"], 1026)
        self.assertEqual(record["trace_id"], "trace-2")
        self.assertIsNone(record["cost"])
        self.assertIsNone(record["currency"])
        self.assertEqual(len(self.requests), 1)

    def test_no_image_is_failure_without_empty_file(self):
        status, record = self.run_cli(lambda request: httpx.Response(200, json={
            "id": "trace-3",
            "base_resp": {"status_code": 0},
            "metadata": {"success_count": 0, "failed_count": 1},
        }))
        self.assertEqual(status, 1)
        self.assertEqual(record["error_code"], "no_image")
        self.assertIsNone(record["path"])
        self.assertEqual(list((self.run_dir / "images").iterdir()), [])
        self.assertEqual(len(self.requests), 1)

    def test_rate_limit_then_success_makes_two_paid_endpoint_requests(self):
        def handler(request):
            if len(self.requests) == 1:
                return httpx.Response(200, json={"base_resp": {"status_code": 1002}})
            if request.method == "POST":
                return _generated_response()
            return self.jpeg_download()

        status, record = self.run_cli(handler)
        self.assertEqual(status, 0)
        self.assertEqual(record["status"], "success")
        self.assertEqual([request.method for request in self.requests], ["POST", "POST", "GET"])
        self.assertEqual(self.requests[0].content, self.requests[1].content)
        self.assertEqual(self.delays, [1.0])

    def test_persistent_rate_limit_stops_after_three_attempts(self):
        status, record = self.run_cli(lambda request: httpx.Response(200, json={
            "base_resp": {"status_code": 1002},
        }))
        self.assertEqual(status, 1)
        self.assertEqual(record["error_code"], "rate_limited")
        self.assertEqual(len(self.requests), 3)
        self.assertEqual(self.delays, [1.0, 2.0])

    def test_timeout_sends_only_one_request(self):
        def handler(request):
            raise httpx.ReadTimeout("response timeout", request=request)

        status, record = self.run_cli(handler)
        self.assertEqual(status, 1)
        self.assertEqual(record["error_code"], "timeout")
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.delays, [])

    def test_network_disconnect_sends_only_one_request(self):
        def handler(request):
            raise httpx.ReadError("connection closed", request=request)

        status, record = self.run_cli(handler)
        self.assertEqual(status, 1)
        self.assertEqual(record["error_code"], "network")
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.delays, [])

    def test_download_failure_preserves_generation_cost_without_retrying_post(self):
        def handler(request):
            if request.method == "POST":
                return _generated_response()
            return httpx.Response(200, content=b"not an image")

        status, record = self.run_cli(handler)
        self.assertEqual(status, 1)
        self.assertEqual(record["error_code"], "download_failed")
        self.assertEqual(record["trace_id"], "trace-1")
        self.assertEqual((record["cost"], record["currency"]), (0.025, "CNY"))
        self.assertEqual([request.method for request in self.requests], ["POST", "GET"])
        self.assertEqual(list((self.run_dir / "images").iterdir()), [])
