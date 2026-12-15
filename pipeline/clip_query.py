"""按主题检索字幕，审查切点，然后导出一条带字幕的 MP4。"""

import argparse
import json
from dataclasses import asdict
from functools import partial
from pathlib import Path

from agent.clip_query import PROMPT_VERSION, select_clip
from agent.validated_generation import GenerationCallFailed, GenerationExhausted, RoundResult
from llm_types import ModelCall, ModelCallError
from memory.preferences import ChannelPreferences, NO_PREFERENCES
from memory.store import load_channel
from pipeline.clips import review_and_render
from pipeline.retrieval import EMBEDDING_MODEL, Embedder, Passage, RetrievalIndex, load_embedder
from pipeline.transcript import Transcript, source_identity
from runtime.events import RunEventLog, read_complete_jsonl
from runtime.gateway import ModelGateway
from runtime.trace import call_traced, span
from toolkit.artifacts import write_run_record
from toolkit.audit import open_audit
from toolkit.cache import CACHE_ROOT, cache_key
from tools.ffmpeg import FFmpeg, FFmpegError


def _source_video(binding_path: Path, transcript: Transcript, video: Path | None) -> Path:
    if video is not None:
        return video.expanduser().resolve(strict=True)
    try:
        binding = json.loads(binding_path.read_bytes())
    except FileNotFoundError:
        raise ValueError("旧转写目录未记录源视频，请用 --video 指定原始视频") from None
    path = Path(binding["path"])
    current = source_identity(path)
    if current | {"audio_sha256": transcript.audio_sha256} != binding:
        raise ValueError("记录的源视频或音轨已变化，请确认源视频后用 --video 指定")
    return path


def _windows(passages: list[Passage], count: int) -> list[tuple[int, int]]:
    windows: list[tuple[int, int]] = []
    for passage in sorted(passages, key=lambda item: item.first_id):
        first = max(0, passage.first_id - 5)
        last = min(count - 1, passage.last_id + 3)
        if windows and first <= windows[-1][1] + 1:
            first, previous_end = windows.pop()
            last = max(last, previous_end)
        windows.append((first, last))
    return windows


def create_query_clip(
    query: str, *, renderer: FFmpeg, embedder: Embedder, call_model: ModelCall, video: Path | None = None,
    cache_root: Path = CACHE_ROOT / "retrieval", source_caption_height: int = 0,
    preferences: ChannelPreferences = NO_PREFERENCES,
) -> dict:
    query = query.strip()
    if not query:
        raise ValueError("查询主题不能为空")

    def path(name: str) -> Path:
        return renderer.path_in_run(renderer.run_dir / name)

    event_path = path("events.jsonl")
    with open_audit(event_path) as stream:
        rows = read_complete_jsonl(event_path)
        seq = json.loads(rows[-1])["seq"] + 1 if rows else 0
        events = RunEventLog(stream, renderer.run_dir.name, start_seq=seq)
        transcript = Transcript.model_validate_json(path("transcript.json").read_bytes())
        source = _source_video(path("clip_source.json"), transcript, video)
        index = RetrievalIndex(transcript, embedder, cache_root=cache_root)
        passages = index.search(query).hybrid
        windows = _windows(passages, len(transcript.segments))
        output_dir = path(f"queries/{cache_key({'query': query})[:16]}")
        rounds: list[dict] = []

        def record_round(number: int, result: RoundResult) -> None:
            rounds.append({"round": number, **asdict(result)})

        try:
            with span("clip_query.selection", run_dir=renderer.run_dir, windows=windows):
                candidate = select_clip(query, transcript.segments, windows, partial(call_traced, call_model),
                                        on_round_end=record_round, preferences=preferences)
        except (GenerationCallFailed, GenerationExhausted):
            events.append("clip_query.selection_failed", {"rounds": rounds, "index_cache_hit": index.cache_hit})
            raise
        rendered = review_and_render(
            source, transcript, [candidate] if candidate is not None else [], renderer=renderer,
            call_model=call_model, output_dir=output_dir, source_caption_height=source_caption_height,
            preferences=preferences,
        )
        status = "not_found"
        if candidate is not None:
            status = "success" if rendered["clips"] else "dropped"
        result = {
            "query": query, "status": status, "prompt_version": PROMPT_VERSION, "embedding_model": EMBEDDING_MODEL,
            "audio_sha256": transcript.audio_sha256, "index_cache_hit": index.cache_hit,
            "channel_preferences": preferences.model_dump(mode="json"),
            "passages": [{key: value for key, value in asdict(item).items() if key != "text"} for item in passages],
            "windows": [{"start_segment_id": first, "end_segment_id": last} for first, last in windows],
            "selection_rounds": rounds,
            "candidate": candidate.model_dump() if candidate else None,
            "clips": rendered["clips"],
        }
        output_path = output_dir / "query.json"
        write_run_record(output_path, result)
        events.append("clip_query.finished", {
            "status": status, "index_cache_hit": index.cache_hit, "record": str(output_path.relative_to(renderer.run_dir)),
        })
        return result | {"output_dir": output_dir}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path)
    parser.add_argument("query", help="要切出的主题")
    parser.add_argument("--video", type=Path, help="旧转写目录可用此选项明确指定原始视频")
    parser.add_argument("--thinking", choices=("enabled", "disabled"), default="disabled")
    parser.add_argument("--channel", help="读取指定频道已批准的偏好")
    parser.add_argument("--font", type=Path)
    parser.add_argument("--source-caption-height", type=int, default=0)
    args = parser.parse_args(argv)
    try:
        renderer = FFmpeg(args.run_dir, font_path=args.font)
        renderer.check_requirements()
        result = create_query_clip(
            args.query, renderer=renderer, embedder=load_embedder(),
            call_model=ModelGateway("clip_query", thinking=args.thinking),
            video=args.video, source_caption_height=args.source_caption_height,
            preferences=load_channel(args.channel),
        )
    except (OSError, ValueError, RuntimeError, FFmpegError, ModelCallError) as exc:
        parser.exit(1, f"定向切片失败：{exc}\n")
    directory = result["output_dir"]
    if result["clips"]:
        print(directory / result["clips"][0]["path"])
    elif result["status"] == "dropped":
        print(f"候选未通过审片 → {directory / 'clip_review.json'}")
    else:
        print(f"没找到 → {directory / 'query.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
