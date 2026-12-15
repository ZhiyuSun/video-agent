"""依次从分镜生成图片、配音和 MP4。"""

import argparse
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Literal

import httpx

from pipeline.artifacts import read_storyboard
from pipeline.options import add_bgm_option, add_paid_call_limit
from pipeline.images import generate_run_images
from pipeline.render import call_render_video
from pipeline.voice import add_voice_options, generate_run_voice, print_voice_progress
from toolkit.cache import MediaCache
from toolkit.definition import ExecutionContext
from toolkit.media import start_media_run
from toolkit.registry import ToolSnapshotError
from tools.ffmpeg import FFmpeg, FFmpegError
from tools.image import MiniMaxImageTool
from tools.minimax import MiniMaxError
from tools.tts import MiniMaxTTSTool


VideoStage = Literal["images", "voice", "rendering"]


class VideoPipelineError(Exception):
    pass


def generate_video(
    run_dir: Path,
    *,
    report: Callable[[VideoStage], None] = lambda _stage: None,
    font: Path | None = None,
    bgm: Path | None = None,
    no_cache: bool = False,
    thinking: Literal["enabled", "disabled"] | None = None,
    paid_call_limit: int | None = None,
    sync_voice: bool = False,
    resubmit_unknown: bool = False,
) -> dict:
    try:
        storyboard = read_storyboard(run_dir)
    except ValueError as exc:
        raise VideoPipelineError(str(exc)) from exc
    report("images")
    runtime, snapshot = start_media_run(run_dir, paid_call_limit=paid_call_limit)
    renderer = FFmpeg(run_dir, font_path=font, bgm_path=bgm)
    renderer.check_requirements()
    run_dir = renderer.run_dir
    for name in ("images", "images.json", "audio", "voice.json", "segments", "final.mp4"):
        renderer.path_in_run(run_dir / name)
    renderer.path_in_run(run_dir / "render.json").unlink(missing_ok=True)

    with httpx.Client(timeout=httpx.Timeout(90.0, connect=10.0)) as client:
        image_tool = (MiniMaxImageTool.from_env(client=client)
                      if any(shot.source == "image" for shot in storyboard.shots) else None)
        voice_tool = MiniMaxTTSTool.from_env(client=client)
        ctx = ExecutionContext(
            run_id=run_dir.name, run_dir=run_dir, storyboard=storyboard,
            image_client=image_tool, voice_client=voice_tool, renderer=renderer,
            media_cache=None if no_cache else MediaCache(),
            async_voice=not sync_voice, resubmit_unknown=resubmit_unknown, voice_progress=print_voice_progress,
        )
        if not generate_run_images(ctx, runtime=runtime, snapshot=snapshot, thinking=thinking):
            raise VideoPipelineError(f"出图失败，记录见 {run_dir / 'images.json'}")
        report("voice")
        if not generate_run_voice(ctx, runtime=runtime, snapshot=snapshot):
            manifest = "voice.json" if sync_voice else "voice_tasks.json"
            raise VideoPipelineError(f"配音失败，记录见 {run_dir / manifest}")

    report("rendering")
    reply = call_render_video(ctx, runtime=runtime, snapshot=snapshot)
    result = json.loads(reply["content"])
    if reply["is_error"]:
        raise VideoPipelineError(f"{result['error']['code']} {result['error']['message']}")
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path, help="包含 storyboard.json 的运行目录")
    parser.add_argument("--font", type=Path, help="用于烧录字幕的 CJK 字体文件")
    parser.add_argument("--no-cache", action="store_true", help="重新出图和配音，不读写缓存")
    parser.add_argument("--thinking", choices=("enabled", "disabled"), help="示意图代码生成的思考模式")
    add_paid_call_limit(parser)
    add_bgm_option(parser)
    add_voice_options(parser)
    args = parser.parse_args(argv)

    try:
        result = generate_video(
            args.run_dir, font=args.font, bgm=args.bgm, no_cache=args.no_cache, thinking=args.thinking,
            paid_call_limit=args.paid_call_limit, sync_voice=args.sync_voice, resubmit_unknown=args.resubmit_unknown,
        )
    except (FFmpegError, MiniMaxError, OSError, ToolSnapshotError, VideoPipelineError) as exc:
        print(f"成片失败：{exc}", file=sys.stderr)
        return 1

    print(f"成片 {result['actual_duration_seconds']:.3f} 秒，文件见 {args.run_dir.resolve() / result['path']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
