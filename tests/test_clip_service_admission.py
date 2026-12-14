import tempfile
import unittest
from decimal import Decimal
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch

if find_spec("fastapi") is None:
    raise unittest.SkipTest("requires requirements-service.txt")

from fastapi.testclient import TestClient

from service.app import create_app
from tools.ffmpeg import MediaInfo


class ClipServiceAdmissionTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(folder)
        self.client = self.enterContext(TestClient(create_app(
            runs_root=self.root, invite_codes=("friend-first", "friend-second"), process=lambda *_: [],
        )))
        self.probe = self.enterContext(patch("service.admission.FFmpeg.probe",
                                              return_value=MediaInfo(Decimal(1800), True, True)))
        self.headers = {
            "Content-Type": "application/octet-stream",
            "X-Invite-Code": "friend-first",
            "X-Own-Content": "true",
        }

    def upload(self, headers=None, content=b"video"):
        return self.client.post("/runs", headers=self.headers if headers is None else headers, content=content)

    def test_invalid_invite_and_missing_consent_are_rejected_before_probe(self):
        self.assertEqual(self.upload(self.headers | {"X-Invite-Code": "wrong"}).status_code, 403)
        self.assertEqual(self.upload(self.headers | {"X-Own-Content": "false"}).status_code, 422)
        self.probe.assert_not_called()
        self.assertEqual(list(self.root.glob("web-*")), [])

    def test_upload_limit_checks_body_even_without_content_length(self):
        with patch("service.admission.MAX_UPLOAD_BYTES", 5):
            self.assertEqual(self.upload(content=b"123456").status_code, 413)
            self.assertEqual(self.upload(content=iter([b"123", b"456"])).status_code, 413)
        self.probe.assert_not_called()
        self.assertEqual(list(self.root.glob(".clip-upload-*")), [])

    def test_duration_and_missing_audio_do_not_consume_quota(self):
        self.probe.side_effect = [
            MediaInfo(Decimal("1800.01"), True, True), MediaInfo(Decimal(20), True, False),
            *[MediaInfo(Decimal(1800), True, True)] * 3,
        ]
        self.assertEqual(self.upload().status_code, 422)
        self.assertEqual(self.upload().status_code, 422)
        self.assertEqual([self.upload().status_code for _ in range(3)], [202, 202, 202])

    def test_daily_quota_is_separate_per_invite_and_rejects_before_probe(self):
        self.assertEqual([self.upload().status_code for _ in range(3)], [202, 202, 202])
        self.assertEqual(self.upload().status_code, 429)
        self.assertEqual(self.probe.call_count, 3)
        self.assertEqual(self.upload(self.headers | {"X-Invite-Code": "friend-second"}).status_code, 202)
