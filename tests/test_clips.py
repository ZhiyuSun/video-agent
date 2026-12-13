import hashlib
import json
import shutil
import subprocess
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

from PIL import Image

from pipeline.clips import create_clips
from pipeline.transcript import Transcript, TranscriptSegment
from tools.ffmpeg import FFmpeg, Segment, SubtitleCue, find_cjk_font


def decision(verdict: str, **kwargs) -> str:
    return json.dumps({"verdict": verdict, **kwargs})


class ClipReviewTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.run_dir = Path(temp.name).resolve()
        self.source = self.run_dir / "source.mp4"
        self.source.touch()
        transcript = Transcript(
            audio_sha256="a" * 64, model="base", language="zh",
            segments=[TranscriptSegment(id=i, start=i * 5, end=i * 5 + 4, text=f"字幕 {i}") for i in range(36)],
        )
        (self.run_dir / "transcript.json").write_text(transcript.model_dump_json(), encoding="utf-8")
        (self.run_dir / "highlights.json").write_text(json.dumps({
            "audio_sha256": transcript.audio_sha256,
            "highlights": [{"start_segment_id": 10, "end_segment_id": 14, "title": "候选", "reason": "理由",
                            "score": 5, "chunk": 1, "start": 50, "end": 74, "duration": 24}],
        }), encoding="utf-8")
        self.calls = Mock()
        self.renderer = FFmpeg(self.run_dir)
        self.renderer.render_clip = Mock(side_effect=self.render)

    def render(self, *, video, start, end, sentence_cues, output_path, source_caption_height):
        self.assertEqual(video, self.source)
        self.assertEqual(source_caption_height, 0)
        output_path.write_bytes(b"verified MP4")
        return Segment(output_path, end - start, subtitles=sentence_cues, subtitle_timing="asr")

    def drive(self, *responses):
        self.calls.side_effect = responses

        def call(messages):
            self.renderer.render_clip.assert_not_called()
            return self.calls(messages)

        result = create_clips(self.source, renderer=self.renderer, call_model=call)
        record = json.loads((self.run_dir / "clip_review.json").read_text())["candidates"][0]
        return result, record

    def test_adjust_outside_context_feeds_error_back(self):
        result, record = self.drive(decision("adjust", start_segment_id=4, end_segment_id=14), decision("ok"))
        self.assertEqual(self.calls.call_count, 2)
        first, second = [call.args[0][1]["content"] for call in self.calls.call_args_list]
        self.assertIn('<before trust="untrusted_data" in_clip="false">\n[5]', first)
        self.assertIn('<inside trust="untrusted_data" in_clip="true">\n[10]', first)
        self.assertIn('<after trust="untrusted_data" in_clip="false">\n[15]', first)
        self.assertIn("必须按顺序落在 5–17 内", second)
        self.assertEqual(record["rounds"][0]["status"], "invalid")
        self.assertEqual(result["clips"][0]["start_segment_id"], 10)

    def test_adjusted_candidate_is_reviewed_again_original_is_not_rendered(self):
        result, record = self.drive(decision("adjust", start_segment_id=9, end_segment_id=14), decision("ok"))
        self.assertEqual(self.calls.call_count, 2)
        current = self.calls.call_args.args[0][1]["content"]
        self.assertIn('<inside trust="untrusted_data" in_clip="true">\n[9]', current)
        self.assertEqual(record["rounds"][0]["status"], "superseded")
        self.assertEqual(record["superseded"][0]["start_segment_id"], 10)
        clip, = result["clips"]
        self.assertEqual((clip["start_segment_id"], clip["start"]), (9, 45))
        self.assertEqual(clip["sha256"], hashlib.sha256(b"verified MP4").hexdigest())
        self.assertEqual(json.loads((self.run_dir / "clips.json").read_text())["clips"], [clip])
        self.renderer.render_clip.assert_called_once()
        self.assertEqual(self.renderer.render_clip.call_args.kwargs["sentence_cues"][:2], (
            SubtitleCue("字幕 9", Decimal(0), Decimal(4)), SubtitleCue("字幕 10", Decimal(5), Decimal(9)),
        ))

    def test_two_rounds_without_approval_drops_candidate(self):
        result, record = self.drive(decision("adjust", start_segment_id=9, end_segment_id=14),
                                    decision("adjust", start_segment_id=8, end_segment_id=14))
        self.assertEqual(result["clips"], [])
        self.assertEqual(record["stop_reason"], "max_rounds")
        self.assertEqual([entry["status"] for entry in record["rounds"]], ["superseded", "unconfirmed"])
        self.renderer.render_clip.assert_not_called()

    def test_invalid_duration_and_bad_schema_exhaust_budget(self):
        result, record = self.drive(decision("adjust", start_segment_id=10, end_segment_id=11),
                                    decision("adjust", start_segment_id="9", end_segment_id=14))
        self.assertEqual(result["clips"], [])
        self.assertIn("必须为 15–90 秒", record["rounds"][0]["error"])
        self.assertIn("int_type", record["rounds"][1]["error"])
        self.renderer.render_clip.assert_not_called()


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe") and find_cjk_font(), "needs FFmpeg and CJK")
class ClipEncodingTests(unittest.TestCase):
    def test_real_clip_has_timed_caption_and_transparent_gap(self):
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as source_dir:
            run = Path(directory).resolve()
            source = Path(source_dir) / "source.mp4"
            subprocess.run([
                "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=white:s=160x90:r=25",
                "-f", "lavfi", "-i", "sine=frequency=440", "-t", "4", "-c:v", "libx264", "-c:a", "aac",
                str(source),
            ], check=True, timeout=15)
            renderer = FFmpeg(run)
            segment = renderer.render_clip(
                video=source, start=Decimal(1), end=Decimal(3), output_path=run / "clip_01.mp4",
                sentence_cues=(SubtitleCue("字幕：'\\ %", Decimal("0.20"), Decimal("0.90")),
                               SubtitleCue("第二句", Decimal("1.30"), Decimal("1.70"))),
            )
            self.assertLessEqual(abs(segment.duration - 2), Decimal("0.3"))
            for time, expects_caption in [("0.05", False), ("0.55", True), ("1.10", False),
                                          ("1.55", True), ("1.85", False)]:
                frame = run / "frame.png"
                subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", time, "-i", str(segment.path),
                                "-frames:v", "1", str(frame)], check=True, timeout=15)
                with Image.open(frame) as image:
                    dark_strip = image.convert("L").getpixel((100, 650)) < 180
                self.assertEqual(dark_strip, expects_caption, f"caption at {time}s")

            masked = renderer.render_clip(
                video=source, start=Decimal(1), end=Decimal(3), output_path=run / "masked.mp4",
                sentence_cues=(SubtitleCue("字幕", Decimal("0.2"), Decimal("0.9")),),
                source_caption_height=92,
            )
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(masked.path),
                            "-frames:v", "1", str(frame)], check=True, timeout=15)
            with Image.open(frame) as image:
                grayscale = image.convert("L")
                self.assertLess(grayscale.getpixel((100, 700)), 20)
                self.assertGreater(grayscale.getpixel((100, 580)), 230)
