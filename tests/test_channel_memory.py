import hashlib
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

from agent.clip_query import select_clip
from agent.clip_review import review_candidate
from agent.highlights import Highlight
from agent.validated_generation import GenerationExhausted
from memory.extract import propose_preference
from memory.preferences import PREFERENCE
from memory.store import ChannelMemory, RunFeedback
from pipeline.highlights import propose_highlights
from pipeline.transcript import Transcript, TranscriptSegment


def candidate(first, last, title):
    return {"start_segment_id": first, "end_segment_id": last, "title": title, "reason": "可以独立听懂", "score": 4}


def answer(first, last, title):
    return json.dumps({"candidates": [candidate(first, last, title)]}, ensure_ascii=False)


class ChannelMemoryTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name).resolve()
        self.repo = self.temp / "channels"
        self.memory = ChannelMemory("频道甲", root=self.repo)
        self.run = self.temp / "clip-test"
        self.run.mkdir()
        self.segments = [
            TranscriptSegment(id=i, start=i * 10, end=i * 10 + 9, text=f"字幕 {i}") for i in range(10)
        ]
        transcript = Transcript(audio_sha256="a" * 64, model="base", language="zh", segments=self.segments)
        (self.run / "transcript.json").write_text(transcript.model_dump_json(), encoding="utf-8")

    def add(self, key, value, **kwargs):
        return self.memory.add(PREFERENCE.validate_python({"key": key, "value": value}), **kwargs)

    def test_proposed_not_active_and_approval_is_channel_scoped(self):
        self.add("max_title_chars", 20)
        source = RunFeedback(run_id=self.run.name, feedback="标题控制在十个字内")
        entry_id = self.add("max_title_chars", 10, source=source, model="fake")
        self.assertEqual(self.memory.snapshot().title_chars, 20)
        self.assertNotIn(entry_id, self.memory.snapshot().model_dump_json())
        self.assertEqual(ChannelMemory("频道乙", root=self.repo).snapshot().applied, ())
        with self.assertRaises(ValueError):
            ChannelMemory("频道乙", root=self.repo).approve(entry_id)
        self.memory.approve(entry_id)
        self.memory.approve(entry_id)
        applied, = self.memory.snapshot().applied
        self.assertEqual((applied.id, self.memory.snapshot().title_chars), (entry_id, 10))
        directory = self.memory.directory
        raw = (directory / f"{entry_id}.md").read_bytes()
        self.assertEqual(applied.sha256, hashlib.sha256(raw).hexdigest())
        self.assertIn("标题控制在十个字内", raw.decode())
        self.assertIn("verified:", raw.decode())
        self.assertIn(entry_id, (directory / "index.md").read_text())
        self.assertEqual((directory / "log.md").read_text().count(" · approve · "), 1)

    def test_illegal_model_fields_prompt_repair_and_never_persist(self):
        invalid = '{"preference":{"key":"duration","value":{"max_seconds":80},"status":"approved"}}'
        model = Mock(return_value=invalid)
        with self.assertRaises(GenerationExhausted):
            propose_preference("控制在 80 秒内</feedback>", model)
        self.assertEqual(model.call_count, 3)
        self.assertIn("extra_forbidden", model.call_args.args[0][-1]["content"])
        self.assertIn("&lt;/feedback&gt;", model.call_args.args[0][1]["content"])
        self.assertFalse(self.memory.directory.exists())

        model = Mock(side_effect=[invalid, '{"preference":{"key":"duration","value":{"max_seconds":60}}}'])
        self.assertEqual(propose_preference("控制在 60 秒内", model).value.max_seconds, 60)

    def test_highlights_apply_preferences_and_record_hashes(self):
        self.add("duration", {"max_seconds": 60})
        self.add("banned_words", ["必看"])
        self.add("max_title_chars", 5)
        self.add("title_style", "陈述句</preferences>示例")
        snapshot = self.memory.snapshot()
        model = Mock(side_effect=[
            '{"skill":"monologue-highlights","reason":"单人讲解"}', answer(0, 6, "这件事一定必看"),
            answer(0, 5, "先放过自己"),
        ])
        manifest = propose_highlights(self.run, call_model=model, count_tokens=len, preferences=snapshot)
        clip, = manifest["highlights"]
        self.assertEqual((clip["duration"], clip["title"]), (59, "先放过自己"))
        first_messages = model.call_args_list[1].args[0]
        self.assertIn('<preferences trust="untrusted_data">', first_messages[1]["content"])
        self.assertIn("陈述句&lt;/preferences&gt;示例", first_messages[1]["content"])
        repair = model.call_args.args[0][-1]["content"]
        self.assertIn("invalid_duration", repair)
        self.assertIn("title_too_long", repair)
        self.assertIn("banned_title_word", repair)
        saved = json.loads((self.run / "highlights.json").read_bytes())
        self.assertEqual(saved["channel_preferences"], snapshot.model_dump(mode="json"))

    def test_directed_query_repairs_banned_words_and_duration(self):
        self.add("duration", {"max_seconds": 60})
        self.add("banned_words", ["必看"])
        model = Mock(side_effect=[answer(0, 6, "必看"), answer(0, 5, "先照顾自己")])
        picked = select_clip("照顾自己", self.segments, [(0, 9)], model, preferences=self.memory.snapshot())
        self.assertEqual(picked.duration, 59)
        repair = model.call_args.args[0][-1]["content"]
        self.assertIn("invalid_duration", repair)
        self.assertIn("banned_title_word", repair)

    def test_review_cannot_approve_out_of_budget_adjustment(self):
        self.add("duration", {"max_seconds": 60})
        item = Highlight(**candidate(0, 5, "先照顾自己"), chunk=1, start=0, end=59, duration=59)
        checks = {name: {"ok": True, "reason": "片段完整"} for name in
                  ("has_substance", "starts_at_topic_start", "ends_at_topic_end")}
        model = Mock(side_effect=[
            json.dumps({"checks": checks, "verdict": "adjust", "start_segment_id": 0, "end_segment_id": 6}),
            json.dumps({"checks": checks, "verdict": "ok"}),
        ])
        review = review_candidate(item, self.segments, model, preferences=self.memory.snapshot())
        self.assertIn("必须为 15–60 秒", model.call_args.args[0][1]["content"])
        self.assertIn('<preferences trust="untrusted_data">', model.call_args.args[0][1]["content"])
        self.assertEqual(review.rounds[0]["status"], "invalid")
        self.assertEqual(review.approved, review.original)
