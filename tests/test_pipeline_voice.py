import json
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import httpx

from pipeline.voice import VOICE_ID, main
from tools.tts import MiniMaxTTSTool

TEXT = "自行车平稳前行。"
MOCK_AUDIO = b"ID3\x04\x00\x00"


def _response(*, status=2, audio=MOCK_AUDIO.hex(), usage=14, length_ms=3250):
    extra_info = {"audio_length": length_ms}
    if usage is not None:
        extra_info["usage_characters"] = usage
    return httpx.Response(200, json={
        "base_resp": {"status_code": 0},
        "data": {"status": status, "audio": audio},
        "extra_info": extra_info,
        "trace_id": "tts-trace-1",
    })


class PipelineVoiceTests(TestCase):
    def setUp(self):
        self.run_dir = Path(self.enterContext(TemporaryDirectory()))
        storyboard = {
            "title": "自行车", "style": "蓝灰色线描，柔和侧光，主体居中。", "total_seconds": 3,
            "shots": [{"shot": 1, "visual": "一辆自行车", "narration": TEXT, "seconds": 3}],
        }
        (self.run_dir / "storyboard.json").write_text(json.dumps(storyboard), encoding="utf-8")
        self.requests = []
        self.delays = []

    def run_cli(self, handler, **tool_options):
        self.requests.clear()
        self.delays.clear()

        def track_request(request):
            self.requests.append(request)
            return handler(request)

        client = httpx.Client(transport=httpx.MockTransport(track_request))
        tool = MiniMaxTTSTool(client=client, api_key="test-key", wait=self.delays.append, **tool_options)
        with (
            patch("pipeline.voice.httpx.Client", return_value=client),
            patch("pipeline.voice.MiniMaxTTSTool.from_env", return_value=tool),
            patch("sys.stdout", new_callable=StringIO),
        ):
            exit_code = main([str(self.run_dir), "--sync-voice", "--no-cache", "--paid-call-limit", "10"])
        manifest = json.loads((self.run_dir / "voice.json").read_text(encoding="utf-8"))
        return exit_code, manifest["shots"][0]

    def assert_single_failure(self, handler, code):
        status, record = self.run_cli(handler)
        self.assertEqual(status, 1)
        self.assertEqual(record["status"], "failed")
        self.assertEqual(record["error_code"], code)
        self.assertIsNone(record["path"])
        self.assertIsNone(record["actual_seconds"])
        self.assertIsNone(record["delta_seconds"])
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.delays, [])
        self.assertEqual(list((self.run_dir / "audio").iterdir()), [])
        return record

    def test_success_writes_mp3_and_actual_duration(self):
        def handler(request):
            self.assertEqual(str(request.url), "https://api.minimaxi.com/v1/t2a_v2")
            self.assertEqual(request.headers["Authorization"], "Bearer test-key")
            self.assertEqual(json.loads(request.content), {
                "model": "speech-2.8-turbo",
                "text": TEXT,
                "stream": False,
                "output_format": "hex",
                "voice_setting": {"voice_id": VOICE_ID},
                "audio_setting": {"format": "mp3"},
            })
            return _response()

        status, record = self.run_cli(handler)
        self.assertEqual(status, 0)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(record, {
            "shot": 1, "narration": TEXT, "voice_id": VOICE_ID, "status": "success",
            "path": "audio/shot_01.mp3", "model": "speech-2.8-turbo", "trace_id": "tts-trace-1",
            "storyboard_seconds": 3, "audio_length_ms": 3250, "actual_seconds": 3.25,
            "delta_seconds": 0.25, "usage_characters": 14, "cost": 0.0028, "currency": "CNY",
        })
        self.assertEqual((self.run_dir / record["path"]).read_bytes(), MOCK_AUDIO)

    def test_non_retryable_body_codes(self):
        for provider_code, expected in ((1042, "invalid_characters"), (1001, "timeout"), (2013, "invalid_request")):
            with self.subTest(provider_code=provider_code):
                record = self.assert_single_failure(
                    lambda request: httpx.Response(200, json={
                        "base_resp": {"status_code": provider_code},
                        "trace_id": "failed-request",
                    }),
                    expected,
                )
                self.assertEqual(record["provider_code"], provider_code)
                self.assertEqual(record["trace_id"], "failed-request")

    def test_rate_limited_then_success(self):
        for provider_code in (1002, 1039):
            with self.subTest(provider_code=provider_code):
                def handler(request):
                    if len(self.requests) == 1:
                        return httpx.Response(200, json={"base_resp": {"status_code": provider_code}})
                    return _response()

                status, record = self.run_cli(handler)
                self.assertEqual(status, 0)
                self.assertEqual(record["status"], "success")
                self.assertEqual(len(self.requests), 2)
                self.assertEqual(self.requests[0].content, self.requests[1].content)
                self.assertEqual(self.delays, [1.0])

    def test_persistent_rate_limit_stops_after_three_requests(self):
        status, record = self.run_cli(
            lambda request: httpx.Response(200, json={"base_resp": {"status_code": 1039}})
        )
        self.assertEqual(status, 1)
        self.assertEqual(record["error_code"], "rate_limited")
        self.assertEqual(len(self.requests), 3)
        self.assertEqual(self.delays, [1.0, 2.0])

    def test_transport_errors_are_not_retried(self):
        for error, code in ((httpx.ReadTimeout, "timeout"), (httpx.ReadError, "network")):
            with self.subTest(code=code):
                def handler(request):
                    raise error("interrupted", request=request)

                self.assert_single_failure(handler, code)

    def test_incomplete_status_empty_audio_and_malformed_metadata_are_invalid(self):
        for options in ({"status": 1}, {"audio": ""}, {"audio": "not hex"}, {"length_ms": None}):
            with self.subTest(options=options):
                self.assert_single_failure(lambda request: _response(**options), "invalid_response")

    def test_missing_usage_preserves_audio_without_estimated_cost(self):
        status, record = self.run_cli(lambda request: _response(usage=None))
        self.assertEqual(status, 0)
        self.assertTrue((self.run_dir / record["path"]).is_file())
        self.assertIsNone(record["usage_characters"])
        self.assertIsNone(record["cost"])
        self.assertIsNone(record["currency"])

    def test_international_and_unknown_site_pricing(self):
        sites = {
            "https://api.minimax.io": (0.00084, "USD"),
            "https://api.minimax.io.proxy.example": (None, None),
            "https://api.minimax.cn": (0.0028, "CNY"),
        }
        for base_url, expected in sites.items():
            with self.subTest(base_url=base_url):
                status, record = self.run_cli(lambda request: _response(), base_url=base_url)
                self.assertEqual(status, 0)
                self.assertEqual(record["usage_characters"], 14)
                self.assertEqual((record["cost"], record["currency"]), expected)
