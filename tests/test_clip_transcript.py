import json
import subprocess
import sys
import time
import wave
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from pydantic import ValidationError

from pipeline.transcript import Transcript, transcribe_run
from tools.asr import SpeechSpan
from tools.ffmpeg import FFmpeg


class FakeRenderer(FFmpeg):
    def __init__(self, run_dir):
        super().__init__(run_dir)
        self.seeks = []

    def extract_clip_audio(self, video, output_path):
        with wave.open(str(output_path), "wb") as stream:
            stream.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            stream.writeframes(b"\x00\x00" * 16000 * 10)

    def seek_clip_audio(self, audio, output_path, *, start):
        self.seeks.append(start)
        output_path.touch()


class ClipTranscriptTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.video = self.root / "input.mp4"
        self.video.touch()
        self.cache = self.root / "cache"
        self.run = self.root / "clip"
        self.run.mkdir()

    def run_asr(self, transcriber, *, run=None, model="base", language="zh"):
        return transcribe_run(self.video, renderer=FakeRenderer(run or self.run), model=model, language=language,
                              cache_root=self.cache, transcribe=transcriber)

    def test_cache_hits_in_the_same_run_and_a_different_run_without_asr(self):
        first = Mock(return_value=[SpeechSpan(0.2, 1.3, "第一句。")])
        transcript = self.run_asr(first)
        first.assert_called_once()
        another = self.root / "another"
        another.mkdir()
        should_not_call = Mock(side_effect=AssertionError("不应调用 ASR"))
        for run in (self.run, another):
            self.assertEqual(self.run_asr(should_not_call, run=run), transcript)
            self.assertIn("asr.cache_hit", (run / "events.jsonl").read_text())
        should_not_call.assert_not_called()

    def test_changing_the_model_or_language_misses_cache(self):
        transcriber = Mock(return_value=[SpeechSpan(0.2, 1.3, "文字。")])
        self.run_asr(transcriber)
        self.run_asr(transcriber, model="small")
        self.run_asr(transcriber, language="en")
        self.assertEqual(transcriber.call_count, 3)

    def test_chinese_output_is_simplified_without_changing_cached_text_or_timestamps(self):
        original = SpeechSpan(0.2, 1.3, "歡迎回來我的頻道。")
        self.run_asr(Mock(return_value=[original]))
        cache_file, = self.cache.glob("*.json")
        self.assertEqual(Transcript.model_validate_json(cache_file.read_bytes()).segments[0].text, original.text)
        transcriber = Mock(side_effect=AssertionError("不应重跑 ASR"))
        result = self.run_asr(transcriber)
        self.assertEqual(result.segments[0].model_dump(),
                         {"id": 0, "start": 0.2, "end": 1.3, "text": "欢迎回来我的频道。"})
        transcriber.assert_not_called()
        english = self.run_asr(Mock(return_value=[original]), language="en")
        self.assertEqual(english.segments[0].text, original.text)

    def test_hard_kill_resumes_after_last_complete_line(self):
        child = """
import sys
import time
from pathlib import Path
from tests.test_clip_transcript import FakeRenderer
from pipeline.transcript import transcribe_run
from tools.asr import SpeechSpan

root = Path(sys.argv[1])
def transcribe(audio, **kwargs):
    yield SpeechSpan(0.4, 2.5, '第一句。')
    (root / 'ready').touch()
    time.sleep(60)

transcribe_run(root / 'input.mp4', renderer=FakeRenderer(root / 'clip'), model='base',
               language='zh', cache_root=root / 'cache', transcribe=transcribe)
"""
        with subprocess.Popen([sys.executable, "-c", child, str(self.root)]) as proc:
            try:
                deadline = time.monotonic() + 10
                while not (self.root / "ready").exists() and proc.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue((self.root / "ready").exists())
            finally:
                proc.kill()
                proc.wait()
        partial = self.run / "transcript.partial.jsonl"
        with partial.open("ab") as stream:
            stream.write(b'{"id":1,"text":"\xe5')
        renderer = FakeRenderer(self.run)
        next_spans = Mock(return_value=[SpeechSpan(0, 1.8, "第二句。"), SpeechSpan(1.7, 3, "第三句。")])
        result = transcribe_run(self.video, renderer=renderer, model="base", language="zh",
                               cache_root=self.cache, transcribe=next_spans)
        self.assertEqual(renderer.seeks, [2.5])
        self.assertEqual(next_spans.call_args.args[0].name, "audio.remaining.wav")
        self.assertEqual([(s.id, s.start, s.end) for s in result.segments],
                         [(0, 0.4, 2.5), (1, 2.5, 4.3), (2, 4.3, 5.5)])
        self.assertEqual(len(partial.read_text().splitlines()), 3)
        events = [json.loads(line) for line in (self.run / "events.jsonl").read_text().splitlines()]
        self.assertEqual([event["seq"] for event in events], list(range(len(events))))
        resume, = [event for event in events if event["type"] == "asr.resumed"]
        self.assertEqual(resume["data"], {"offset": 2.5, "next_id": 1})

    def test_schema_rejects_invalid_segment_bounds_ids_or_overlap(self):
        identity = {"audio_sha256": "0" * 64, "model": "base", "language": "zh"}
        row = {"id": 0, "start": 1.0, "end": 2.0, "text": "一句。"}
        for rows in ([dict(row, end=1.0)], [dict(row, id=1)], [row, dict(row, id=1, start=1.9)]):
            with self.subTest(rows=rows), self.assertRaises(ValidationError):
                Transcript.model_validate(dict(identity, segments=rows))
