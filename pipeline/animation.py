"""从主题生成旁白、配音和知识动画，供 CLI 和网页 worker 共用。"""

import argparse
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from agent.validated_generation import GenerationCallFailed, GenerationExhausted
from llm_types import ModelCallError
from pipeline.voice import generate_voice_only
from render.animation import generate_animation
from runtime.gateway import ModelGateway
from runtime.redaction import run_redactor
from runtime.storyboard_run import run_storyboard
from tools.ffmpeg import FFmpegError, Segment
from tools.minimax import MiniMaxError

MIN_ANIMATION_SECONDS = 15
MAX_ANIMATION_SECONDS = 40


class AnimationPipelineError(Exception):
    pass


def produce_animation(
    topic: str, seconds: int, *, run_dir: Path | None = None, report: Callable[[str], None] = lambda _: None,
    sync_voice: bool = False, thinking: Literal["enabled", "disabled"] = "disabled",
) -> Segment:
    if not MIN_ANIMATION_SECONDS <= seconds <= MAX_ANIMATION_SECONDS:
        raise AnimationPipelineError("知识动画时长必须为 15–40 秒")
    report("storyboarding")
    result = run_storyboard(topic, seconds, thinking="enabled", run_dir=run_dir, prompt_version="animation-v1")
    if result.status != "success" or result.storyboard is None:
        raise AnimationPipelineError(f"分镜生成失败（{result.status}）")
    report("voice")
    if not generate_voice_only(result.run_dir, paid_call_limit=len(result.storyboard.shots), sync_voice=sync_voice,
                               storyboard=result.storyboard):
        raise AnimationPipelineError("配音失败，请查看配音记录")
    return generate_animation(result.run_dir, model=ModelGateway("knowledge_animation", thinking=thinking),
                              reviewer=ModelGateway("animation_review", thinking=thinking), report=report)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("topic")
    parser.add_argument("--seconds", type=int, required=True)
    parser.add_argument("--run-dir", type=Path)
    parser.add_argument("--sync-voice", action="store_true")
    parser.add_argument("--thinking", choices=("enabled", "disabled"), default="disabled")
    args = parser.parse_args(argv)
    try:
        segment = produce_animation(args.topic, args.seconds, run_dir=args.run_dir, sync_voice=args.sync_voice,
                                    thinking=args.thinking, report=lambda stage: print(stage, flush=True))
    except (AnimationPipelineError, FFmpegError, MiniMaxError, ModelCallError, GenerationCallFailed,
            GenerationExhausted, OSError) as exc:
        parser.exit(1, f"{run_redactor()(str(exc))}\n")
    print(f"{segment.path} | {segment.duration:.3f} 秒")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
