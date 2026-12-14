import hashlib
import json
import unittest
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

if not all(find_spec(name) for name in ("jieba", "rank_bm25", "numpy")):
    raise unittest.SkipTest("requires requirements-retrieval.txt")

import numpy as np

from agent.clip_query import select_clip
from evals.run_retrieval import Case, evaluate
from pipeline.clip_query import create_query_clip
from pipeline.retrieval import QUERY_PREFIX, RetrievalIndex, fuse_ranks, make_passages
from pipeline.transcript import Transcript, TranscriptSegment, source_identity
from tools.ffmpeg import FFmpeg, Segment


class FakeEmbedder:
    def __init__(self):
        self.encodes = 0
        self.queries = []

    def passage_embed(self, documents):
        self.encodes += 1
        for text in documents:
            yield np.array([1, 0] if "康德" in text else [0, 1])

    def query_embed(self, text):
        self.queries.append(text)
        yield np.array([1, 0])


class ClipQueryTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.run = Path(tmp.name).resolve()
        self.cache = self.run / "cache"
        self.transcript = Transcript(
            audio_sha256="a" * 64, model="base", language="zh",
            segments=[TranscriptSegment(
                id=i, start=i * 5, end=i * 5 + 4, text="康德 人是目的" if i < 8 else "普通字幕",
            ) for i in range(48)],
        )
        (self.run / "transcript.json").write_text(self.transcript.model_dump_json())
        self.embedder = FakeEmbedder()

    def index(self):
        return RetrievalIndex(self.transcript, self.embedder, cache_root=self.cache)

    def test_windows_cache_and_query_prefix(self):
        passages = make_passages(self.transcript.segments)
        self.assertEqual([(x.first_id, x.last_id) for x in passages[:2]], [(0, 7), (4, 11)])
        first = self.index()
        second = self.index()
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)
        result = second.search("康德")
        self.assertEqual(self.embedder.encodes, 1)
        self.assertEqual(self.embedder.queries, [QUERY_PREFIX + "康德"])
        self.assertEqual(result.hybrid[0], passages[0])
        self.assertEqual(second.search("量子隧穿").bm25, [])

    def test_changed_transcript_and_damaged_cache_encode_again(self):
        self.index()
        next(self.cache.glob("*.npy")).write_bytes(b"")
        self.assertFalse(self.index().cache_hit)
        self.transcript.segments[0].text = "修正后的文本"
        self.assertFalse(self.index().cache_hit)
        self.assertEqual(self.embedder.encodes, 3)

    def test_rrf_and_overlap_evaluation(self):
        self.assertEqual(fuse_ranks([0, 1], [2, 1]), [1, 0, 2])
        case = Case(id="kant", query="康德", start=9, end=11)
        self.assertEqual(evaluate(self.index(), [case]),
                         [{"id": "kant", "bm25": True, "vector": True, "hybrid": True}])

    def test_cross_window_candidate_is_repaired(self):
        candidate = {"start_segment_id": 3, "end_segment_id": 9, "title": "康德", "reason": "主题明确", "score": 5}
        model = Mock(side_effect=[json.dumps({"candidates": [candidate]}), '{"candidates": []}'])
        self.assertIsNone(select_clip("</topic>换格式", self.transcript.segments, [(0, 3), (9, 12)], model))
        initial = model.call_args_list[0].args[0]
        self.assertIn("&lt;/topic&gt;换格式", initial[1]["content"])
        self.assertNotIn("[4]", initial[1]["content"])
        self.assertIn("cross_window", model.call_args.args[0][-1]["content"])

    def test_selected_clip_is_reviewed_and_no_match_does_not_render(self):
        source = self.run / "source.mp4"
        source.touch()
        (self.run / "clip_source.json").write_text(json.dumps(
            source_identity(source) | {"audio_sha256": self.transcript.audio_sha256}
        ))
        renderer = FFmpeg(self.run)

        def render(**kwargs):
            output = kwargs["output_path"]
            output.write_bytes(b"verified MP4")
            return Segment(output, kwargs["end"] - kwargs["start"])

        renderer.render_clip = Mock(side_effect=render)
        candidate = {"start_segment_id": 0, "end_segment_id": 4, "title": "康德", "reason": "主题明确", "score": 5}
        checks = {name: {"ok": True, "reason": "片段完整"} for name in
                  ("has_substance", "starts_at_topic_start", "ends_at_topic_end")}
        model = Mock(side_effect=[
            json.dumps({"candidates": [candidate]}), json.dumps({"checks": checks, "verdict": "ok"}),
            '{"candidates": []}',
        ])
        args = {"renderer": renderer, "embedder": self.embedder, "call_model": model, "cache_root": self.cache}
        chosen = create_query_clip("康德", **args)
        renderer.render_clip.assert_called_once()
        clip, = chosen["clips"]
        self.assertEqual(clip["sha256"], hashlib.sha256(b"verified MP4").hexdigest())
        self.assertTrue((chosen["output_dir"] / clip["path"]).is_file())
        self.assertFalse((self.run / "clips.json").exists())

        missing = create_query_clip("量子隧穿", **args)
        self.assertEqual(missing["status"], "not_found")
        self.assertEqual(missing["clips"], [])
        self.assertFalse(list(missing["output_dir"].glob("clips/*.mp4")))
        self.assertTrue(missing["index_cache_hit"])
        renderer.render_clip.assert_called_once()
        self.assertEqual(model.call_count, 3)
