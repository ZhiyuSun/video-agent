import io
import json
import tarfile
from collections import deque
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import httpx

from pipeline.voice import main
from tools.tts import MiniMaxTTSTool

MP3 = b"ID3\x04\x00\x00"


def _json(**data):
    return httpx.Response(200, json={"base_resp": {"status_code": 0}, **data})


def _tar(*, subtitles=None):
    output = io.BytesIO()
    files = [("../../escape.mp3", MP3), ("../../escape.extra", b'{"audio_length":2664}')]
    if subtitles is not None:
        files.append(("../../escape.titles", json.dumps(subtitles).encode()))
    with tarfile.open(fileobj=output, mode="w") as archive:
        # 供应商的文件名不参与本地路径计算。
        for name, body in files:
            member = tarfile.TarInfo(name)
            member.size = len(body)
            archive.addfile(member, io.BytesIO(body))
    return httpx.Response(200, content=output.getvalue(), headers={"content-type": "application/x-tar"})


class VoiceTaskTests(TestCase):
    def setUp(self):
        self.run_dir = Path(self.enterContext(TemporaryDirectory()))
        (self.run_dir / "storyboard.json").write_text(json.dumps({
            "title": "自行车", "style": "蓝灰色线描，柔和侧光，主体居中。", "total_seconds": 3,
            "shots": [{"shot": 1, "visual": "自行车", "narration": "自行车平稳前行。", "seconds": 3}],
        }), encoding="utf-8")
        self.calls = []

    def run_voice(self, responses, *flags, limit=1):
        responses = deque(responses)

        def handle(request):
            self.calls.append((request.method, request.url.path, dict(request.url.params)))
            if request.method == "POST":
                self.assertEqual(self.tasks()[-1]["status"], "submitting")
            response = responses.popleft()
            if isinstance(response, BaseException):
                raise response
            return response

        client = httpx.Client(transport=httpx.MockTransport(handle))
        tool = MiniMaxTTSTool(client=client, api_key="test-key")
        with (
            patch("pipeline.voice.httpx.Client", return_value=client),
            patch("pipeline.voice.MiniMaxTTSTool.from_env", return_value=tool),
            patch("sys.stderr", new_callable=io.StringIO),
            patch("sys.stdout", new_callable=io.StringIO) as out,
        ):
            status = main([str(self.run_dir), "--no-cache", "--paid-call-limit", str(limit), *flags])
        self.assertFalse(responses)
        return status, out.getvalue()

    def tasks(self):
        return json.loads((self.run_dir / "voice_tasks.json").read_text())["1"]

    def audit(self):
        return [json.loads(line) for line in (self.run_dir / "tool_calls.jsonl").read_text().splitlines()]

    def test_interrupt_after_submit_resumes_at_cap_without_another_post(self):
        status, output = self.run_voice([_json(task_id="17", usage_characters=15), KeyboardInterrupt()])
        self.assertEqual(status, 130)
        self.assertIn("已提交配音 task_id=17", output)
        self.assertEqual(self.tasks()[0]["status"], "submitted")
        status, output = self.run_voice([_json(task_id=17, status="sUcCeSs", file_id=19), _tar()])
        self.assertEqual(status, 0)
        self.assertIn("恢复查询配音 task_id=17", output)
        self.assertEqual(self.calls, [
            ("POST", "/v1/t2a_async_v2", {}),
            ("GET", "/v1/query/t2a_async_query_v2", {"task_id": "17"}),
            ("GET", "/v1/query/t2a_async_query_v2", {"task_id": "17"}),
            ("GET", "/v1/files/retrieve_content", {"file_id": "19"}),
        ])
        self.assertEqual(sum(bool(row.get("paid_slot_reserved")) for row in self.audit()), 1)
        self.assertEqual((self.run_dir / "audio/shot_01.mp3").read_bytes(), MP3)
        self.assertEqual(self.tasks()[0]["status"], "succeeded")
        voice = json.loads((self.run_dir / "voice.json").read_text())["shots"][0]
        self.assertEqual((voice["audio_length_ms"], voice["usage_characters"], voice["cost"]), (2664, 15, 0.003))

    def test_async_tar_timestamps_are_recorded_and_bad_timestamps_are_optional(self):
        subtitles = [
            {"text": "自行车", "time_begin": 100, "time_end": 1430},
            {"text": "平稳前行。", "time_begin": 1500, "time_end": 2600},
        ]
        response = _tar(subtitles=subtitles)
        status, _ = self.run_voice([_json(task_id=17), _json(status="success", file_id=19), response])
        self.assertEqual(status, 0)
        voice = json.loads((self.run_dir / "voice.json").read_text())["shots"][0]
        self.assertEqual(voice["subtitles"], [
            {"text": "自行车", "start_ms": 100, "end_ms": 1430},
            {"text": "平稳前行。", "start_ms": 1500, "end_ms": 2600},
        ])
        with httpx.Client(transport=httpx.MockTransport(lambda _: _tar(subtitles=list(reversed(subtitles))))) as client:
            result = MiniMaxTTSTool(client=client, api_key="test-key").download(20)
        self.assertEqual(result.content, MP3)
        self.assertEqual(result.subtitles, ())

    def test_submitting_without_task_id_is_unknown_on_reopen(self):
        self.assertEqual(self.run_voice([KeyboardInterrupt()])[0], 130)
        self.assertEqual(self.tasks()[0]["status"], "submitting")
        status, output = self.run_voice([])
        self.assertEqual(status, 1)
        self.assertIn("提交结果未知", output)
        self.assertIn("--resubmit-unknown", output)
        self.assertEqual(self.tasks()[0]["status"], "unknown")
        self.assertEqual(len(self.calls), 1)

    def test_completed_shot_performs_no_provider_calls_on_reopen(self):
        self.assertEqual(self.run_voice([_json(task_id=17), _json(status="success", file_id=19), _tar()])[0], 0)
        before = list(self.calls)
        self.assertEqual(self.run_voice([], limit=0)[0], 0)
        self.assertEqual(self.calls, before)
        self.assertEqual(len(self.tasks()), 1)

    def test_expired_task_or_download_retains_old_submit_and_passes_gate_again(self):
        for expired in (
            [_json(status="expired")],
            [_json(status="success", file_id=19), httpx.Response(410)],
            [_json(status="success", file_id=19), httpx.Response(200, json={
                "base_resp": {"status_code": 1000, "status_msg": "Download link expired"},
            })],
        ):
            with self.subTest(expired=expired):
                for file in ("voice_tasks.json", "voice.json", "tool_calls.jsonl"):
                    (self.run_dir / file).unlink(missing_ok=True)
                self.calls.clear()
                self.run_voice([_json(task_id=17), KeyboardInterrupt()])
                second = [_json(task_id=21), _json(status="success", file_id=23), _tar()]
                self.assertEqual(self.run_voice(expired + second, limit=2)[0], 0)
                self.assertEqual([(job["task_id"], job["status"], job["error_code"]) for job in self.tasks()], [
                    (17, "failed", "voice_task_expired"), (21, "succeeded", None),
                ])
                self.assertEqual(sum(bool(row.get("paid_slot_reserved")) for row in self.audit()), 2)

    def test_confirmed_unknown_still_requires_paid_quota(self):
        self.run_voice([KeyboardInterrupt()])
        self.assertEqual(self.run_voice([], "--resubmit-unknown")[0], 1)
        self.assertEqual(self.tasks()[0]["status"], "unknown")
        self.assertEqual(self.audit()[-1]["error_code"], "APPROVAL_REQUIRED")
        self.assertEqual(self.run_voice([
            _json(task_id=21), _json(status="success", file_id=23), _tar(),
        ], "--resubmit-unknown", limit=2)[0], 0)
        self.assertEqual([task["status"] for task in self.tasks()], ["unknown", "succeeded"])

    def test_read_failure_after_acceptance_does_not_release_paid_slot(self):
        status, _ = self.run_voice([_json(task_id=17), httpx.Response(401)])
        self.assertEqual(status, 1)
        self.assertEqual(self.tasks()[0]["status"], "submitted")
        self.assertEqual(self.audit()[-1]["error_code"], "AUTHENTICATION")
        self.assertIs(self.audit()[-1]["paid_slot_released"], False)
