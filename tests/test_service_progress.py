import json
import os
import unittest
from decimal import Decimal
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
from unittest.mock import patch

if find_spec("fastapi") is None:
    raise unittest.SkipTest("requires requirements-service.txt")

from fastapi.testclient import TestClient

from service.app import create_app, process_video
from service.jobs import read_progress
from tools.ffmpeg import MediaInfo


class VideoServiceProgressTests(unittest.TestCase):
    headers = {"X-Invite-Code": "friend-first"}

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch("service.admission.FFmpeg.probe", return_value=MediaInfo(Decimal(20), True, True)))
        self.enterContext(patch.dict(os.environ, {"MINIMAX_API_KEY": "fake-minimax"}))
        self.gate = Event()
        self.addCleanup(self.gate.set)

    def client(self, **options):
        return self.enterContext(TestClient(create_app(
            runs_root=self.root, invite_codes=("friend-first", "friend-second"), **options,
        )))

    def submit(self, client):
        response = client.post("/videos", json={"topic": "  自行车  ", "seconds": 50}, headers=self.headers)
        self.assertEqual(response.status_code, 202)
        return "/runs/" + response.json()["run_id"]

    def wait_for(self, client, path, stage):
        deadline = monotonic() + 4
        while monotonic() < deadline:
            status = client.get(path).json()
            if status["stage"] == stage:
                return status
            sleep(0.01)
        self.fail(f"未到达 {stage}，当前状态是 {status}")

    def events(self, client, path, last_id=None):
        headers = {} if last_id is None else {"Last-Event-ID": str(last_id)}
        response = client.get(path + "/events", headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/event-stream", response.headers["content-type"])
        self.assertEqual(response.headers["x-accel-buffering"], "no")
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        ids = [int(line[4:]) for line in response.text.splitlines() if line.startswith("id: ")]
        self.assertEqual(ids, [event["seq"] for event in events])
        return events

    def test_completed_video_replays_only_new_events_and_serves_video(self):
        calls = []

        def video(run_dir, report, *, topic, seconds):
            calls.append((topic, seconds))
            for stage in ("storyboarding", "images", "voice", "rendering"):
                report(stage)
            (run_dir / "final.mp4").write_bytes(b"video")
            return []

        client = self.client(video_process=video)
        path = self.submit(client)
        self.wait_for(client, path, "done")
        records = self.events(client, path)
        self.assertEqual([r["seq"] for r in records], list(range(6)))
        self.assertEqual([r["stage"] for r in records], ["queued", "storyboarding", "images", "voice", "rendering", "done"])
        self.assertEqual(self.events(client, path, 2), records[3:])
        self.assertEqual(self.events(client, path, 5), [])
        self.assertEqual(client.get(path + "/events", headers={"Last-Event-ID": "bad"}).status_code, 400)
        self.assertEqual(client.get(path + "/video", headers={"Range": "bytes=0-1"}).content, b"vi")
        self.assertEqual(calls, [("自行车", 50)])

    def test_animation_uses_same_queue_and_quota_and_serves_selected_media(self):
        calls = []
        def animation(run_dir, report, *, topic, seconds):
            calls.append((topic, seconds))
            for stage in ("storyboarding", "voice", "animation_code", "review", "render"):
                report(stage)
            (run_dir / "knowledge-animation.mp4").write_bytes(b"animation")
            return []

        with patch.dict(os.environ, {"LLM_SUPPORTS_VISION": "1"}):
            client = self.client(animation_process=animation, video_process=lambda *_, **__: [])
            for seconds in (14, 41):
                self.assertEqual(client.post("/animations", json={"topic": "杠杆", "seconds": seconds},
                                             headers=self.headers).status_code, 422)
            response = client.post("/animations", json={"topic": "杠杆", "seconds": 30}, headers=self.headers)
            self.assertEqual(response.status_code, 202)
            path = "/runs/" + response.json()["run_id"]
            self.wait_for(client, path, "done")
            records = self.events(client, path)
            self.assertEqual([row["stage"] for row in records],
                             ["queued", "storyboarding", "voice", "animation_code", "review", "render", "done"])
            self.assertTrue(all(row["kind"] == "animation" for row in records))
            self.assertEqual(client.get(path + "/video", headers={"Range": "bytes=0-2"}).content, b"ani")
            self.assertEqual(calls, [("杠杆", 30)])
            self.assertEqual(client.post("/videos", json={"topic": "自行车", "seconds": 20},
                                         headers=self.headers).status_code, 202)
            self.assertEqual(client.post("/animations", json={"topic": "杠杆", "seconds": 30},
                                         headers=self.headers).status_code, 202)
            self.assertEqual(client.post("/animations", json={"topic": "杠杆", "seconds": 30},
                                         headers=self.headers).status_code, 429)

    def test_web_pipeline_reuses_run_directory_and_sets_thinking_by_stage(self):
        storyboard = SimpleNamespace(shots=[object()])
        stages = []
        report = stages.append
        with (
            patch("service.app.run_storyboard", return_value=SimpleNamespace(status="success", storyboard=storyboard)) as plan,
            patch("service.app.generate_video") as generate,
            patch.dict(os.environ, {"VIDEO_AGENT_SYNC_VOICE": "1"}),
        ):
            self.assertEqual(process_video(self.root, report, topic="自行车", seconds=50), [])
        plan.assert_called_once_with("自行车", 50, thinking="enabled", run_dir=self.root)
        generate.assert_called_once_with(self.root, report=report, thinking="disabled", sync_voice=True)
        self.assertEqual(stages, ["storyboarding"])

    def test_active_and_queued_cancel_are_serial_and_check_owner(self):
        calls = []

        def video(run_dir, report, **_):
            calls.append(run_dir.name)
            report("storyboarding")
            report("images")
            (run_dir / "images").mkdir()
            (run_dir / "images" / "shot_01.png").touch()
            report("voice")
            if not self.gate.wait(4):
                raise RuntimeError("test timed out in voice")
            report("rendering")
            self.fail("the cancelled job rendered")

        client = self.client(video_process=video)
        running = self.submit(client)
        self.wait_for(client, running, "voice")
        queued = self.submit(client)
        try:
            self.assertEqual(client.get(queued).json()["stage"], "queued")
            self.assertEqual(client.post(running + "/cancel", headers={"X-Invite-Code": "friend-second"}).status_code, 403)
            self.assertEqual(client.post(queued + "/cancel", headers=self.headers).json()["stage"], "cancelled")
            accepted = client.post(running + "/cancel", headers=self.headers)
            self.assertEqual(accepted.json(), {"stage": "voice", "cancel_requested": True})
            self.assertEqual(client.get(running).json()["stage"], "voice")
        finally:
            self.gate.set()
        self.wait_for(client, running, "cancelled")
        self.assertEqual([r["stage"] for r in self.events(client, running, 2)], ["voice", "cancelled"])
        self.assertEqual([r["stage"] for r in self.events(client, queued)], ["queued", "cancelled"])
        run_dir = self.root / running.rsplit("/", 1)[1]
        self.assertTrue((run_dir / "images" / "shot_01.png").is_file())
        self.assertEqual(client.get(running + "/video").status_code, 404)
        self.assertEqual(client.post(running + "/cancel", headers=self.headers).json()["stage"], "cancelled")
        self.assertEqual(calls, [run_dir.name])

    def test_bad_topic_is_rejected_and_quota_is_shared_with_clips(self):
        client = self.client(process=lambda *_: [], video_process=lambda *_, **__: [])
        for data in ({"topic": " ", "seconds": 50}, {"topic": "a" * 201, "seconds": 50},
                     {"topic": "a", "seconds": "50"}, {"topic": "a", "seconds": 61}):
            self.assertEqual(client.post("/videos", json=data, headers=self.headers).status_code, 422)
        self.assertEqual(client.post("/videos", content=b" " * 8193,
                                     headers=self.headers | {"Content-Type": "application/json"}).status_code, 413)
        self.submit(client)
        clip_headers = self.headers | {"Content-Type": "application/octet-stream", "X-Own-Content": "true"}
        self.assertEqual(client.post("/runs", content=b"file", headers=clip_headers).status_code, 202)
        self.submit(client)
        self.assertEqual(client.post("/runs", content=b"file", headers=clip_headers).status_code, 429)

    def test_missing_minimax_configuration_does_not_create_or_charge_task(self):
        client = self.client(video_process=lambda *_, **__: [])
        with patch.dict(os.environ, {"MINIMAX_API_KEY": ""}):
            response = client.post("/videos", json={"topic": "自行车", "seconds": 50}, headers=self.headers)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(list(self.root.glob("web-*")), [])
        for _ in range(3):
            self.submit(client)

    def test_restart_replays_existing_history_and_repairs_torn_tail(self):
        run_dir = self.root / ("web-" + "a" * 32)
        run_dir.mkdir()
        (run_dir / "status.json").write_text(json.dumps({
            "run_id": run_dir.name, "stage": "voice", "error": None, "clips": [],
        }))
        (run_dir / "submission.json").write_text('{"kind":"video"}')
        (run_dir / "progress.jsonl").write_bytes(b'{"seq":0,"stage":"queued","kind":"video"}\n{"seq":1')
        client = self.client()
        path = "/runs/" + run_dir.name
        self.assertEqual(client.get(path).json()["stage"], "failed")
        self.assertEqual([r["stage"] for r in self.events(client, path, 0)], ["voice", "failed"])
        self.assertEqual([r["seq"] for r in read_progress(run_dir)], [0, 1, 2])
