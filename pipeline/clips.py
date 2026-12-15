"""先审查已有高光候选，再生成带字幕并验收过的 MP4。"""

import argparse
import hashlib
from dataclasses import asdict
from decimal import Decimal
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import BaseModel, ConfigDict, Field

from agent.clip_review import PROMPT_VERSION, Cut, review_candidate
from agent.highlights import Highlight
from llm_types import ModelCall, ModelCallError
from memory.preferences import ChannelPreferences, NO_PREFERENCES
from memory.store import load_channel
from pipeline.transcript import Transcript
from runtime.gateway import ModelGateway
from runtime.trace import call_traced, span
from toolkit.artifacts import write_run_record
from toolkit.audit import open_audit
from tools.ffmpeg import HEIGHT, FFmpeg, FFmpegError, SubtitleCue


class HighlightManifest(BaseModel):
    model_config = ConfigDict(strict=True)

    audio_sha256: str
    highlights: list[Highlight] = Field(max_length=5)
    channel_preferences: ChannelPreferences = NO_PREFERENCES


def _relative_cues(transcript: Transcript, cut: Cut) -> tuple[SubtitleCue, ...]:
    origin = Decimal(str(cut.start))
    return tuple(
        SubtitleCue(segment.text, Decimal(str(segment.start)) - origin, Decimal(str(segment.end)) - origin)
        for segment in transcript.segments[cut.start_segment_id:cut.end_segment_id + 1]
    )


def create_clips(
    video: Path, *, renderer: FFmpeg, call_model: ModelCall, source_caption_height: int = 0,
    preferences: ChannelPreferences | None = None,
) -> dict:
    run_dir = renderer.run_dir
    with open_audit(renderer.path_in_run(run_dir / "events.jsonl")):
        transcript = Transcript.model_validate_json(renderer.path_in_run(run_dir / "transcript.json").read_bytes())
        manifest = HighlightManifest.model_validate_json(renderer.path_in_run(run_dir / "highlights.json").read_bytes())
        if manifest.audio_sha256 != transcript.audio_sha256:
            raise ValueError("highlights.json 与 transcript.json 的音频哈希不匹配")
        return review_and_render(
            video, transcript, manifest.highlights, renderer=renderer, call_model=call_model,
            output_dir=run_dir, source_caption_height=source_caption_height,
            preferences=manifest.channel_preferences if preferences is None else preferences,
        )


def review_and_render(
    video: Path, transcript: Transcript, highlights: list[Highlight], *, renderer: FFmpeg,
    call_model: ModelCall, output_dir: Path, source_caption_height: int = 0,
    preferences: ChannelPreferences = NO_PREFERENCES,
) -> dict:
    """按 5-2 的审片契约验收候选，并将通过的切点交给同一渲染器。"""
    source = video.expanduser().resolve(strict=True)
    if not source.is_file():
        raise ValueError("源视频必须是本地普通文件")
    if not 0 <= source_caption_height < HEIGHT:
        raise ValueError(f"原字幕遮挡高度必须在 0–{HEIGHT - 1} 像素")

    def run_path(name: str) -> Path:
        return renderer.path_in_run(output_dir / name)

    if output_dir != renderer.run_dir:
        output_dir = renderer.path_in_run(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
    traced_model = partial(call_traced, call_model)
    with span("review", run_dir=renderer.run_dir, prompt_version=PROMPT_VERSION):
        approved: list[tuple[int, Highlight, Cut]] = []
        records: list[dict] = []
        for number, highlight in enumerate(highlights, start=1):
            with span("review.candidate", candidate=number, chunk=highlight.chunk,
                      first_id=highlight.start_segment_id, last_id=highlight.end_segment_id,
                      start=highlight.start, end=highlight.end) as candidate_span:
                review = review_candidate(highlight, transcript.segments, traced_model, preferences=preferences)
                candidate_span.update(rounds=review.rounds, stop_reason=review.stop_reason,
                                      approved=asdict(review.approved) if review.approved else None)
            records.append({"candidate": number, "title": highlight.title, **asdict(review),
                            "status": "approved" if review.approved else "dropped"})
            if review.approved:
                approved.append((number, highlight, review.approved))
        write_run_record(run_path("clip_review.json"), {
            "prompt_version": PROMPT_VERSION, "candidates": records,
            "channel_preferences": preferences.model_dump(mode="json"),
        })

    with span("render", run_dir=renderer.run_dir) as stage:
        output = {"source": source.name, "audio_sha256": transcript.audio_sha256,
                  "source_caption_height": source_caption_height, "clips": []}
        clip_dir = run_path("clips")
        clip_dir.mkdir(exist_ok=True)
        # 全部编码并验收通过后再发布。旧清单在换入新文件前撤下。
        with TemporaryDirectory(prefix=".clips-", dir=output_dir) as temporary:
            staged: list[tuple[Path, Path]] = []
            for index, (number, highlight, cut) in enumerate(
                sorted(approved, key=lambda item: (item[2].start, item[0])), start=1,
            ):
                name = f"clip_{index:02}.mp4"
                result = renderer.render_clip(
                    video=source, start=Decimal(str(cut.start)), end=Decimal(str(cut.end)),
                    sentence_cues=_relative_cues(transcript, cut), output_path=Path(temporary) / name,
                    source_caption_height=source_caption_height,
                )
                with result.path.open("rb") as stream:
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
                output["clips"].append({
                    "candidate": number, "title": highlight.title, **asdict(cut),
                    "path": f"clips/{name}", "expected_duration": cut.duration,
                    "actual_duration": float(result.duration), "sha256": digest,
                    "subtitle_timing": result.subtitle_timing,
                    "subtitle_count": len(result.subtitles),
                })
                staged.append((result.path, run_path(f"clips/{name}")))
            index_path = run_path("clips.json")
            index_path.unlink(missing_ok=True)
            for temporary_path, destination in staged:
                temporary_path.replace(destination)
            for index in range(len(staged) + 1, 6):
                (clip_dir / f"clip_{index:02}.mp4").unlink(missing_ok=True)
            write_run_record(index_path, output)
        stage["clips"] = output["clips"]
        return output


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path)
    parser.add_argument("video", type=Path, help="用于该 run 转写的原始视频")
    parser.add_argument("--thinking", choices=("enabled", "disabled"), default="disabled")
    parser.add_argument("--channel", help="使用该频道当前偏好。缺省沿用高光清单的偏好快照")
    parser.add_argument("--font", type=Path, help="用于烧录字幕的 CJK 字体")
    parser.add_argument("--source-caption-height", type=int, default=0,
                        help="源视频已有烧录字幕时，遮挡成片底部指定像素高度")
    args = parser.parse_args(argv)
    try:
        renderer = FFmpeg(args.run_dir, font_path=args.font)
        renderer.check_requirements()
        gateway = ModelGateway("clip_review", thinking=args.thinking)
        result = create_clips(args.video, renderer=renderer, call_model=gateway,
                              source_caption_height=args.source_caption_height,
                              preferences=load_channel(args.channel) if args.channel is not None else None)
    except (ValueError, FFmpegError, OSError, ModelCallError) as exc:
        parser.exit(1, f"切片失败：{exc}\n")
    print(f"验收通过 {len(result['clips'])} 条 MP4 → {renderer.run_dir / 'clips.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
