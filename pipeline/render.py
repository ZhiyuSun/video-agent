"""使用已有的分镜图片和音频渲染成片。"""

import argparse
import json
import sys
from pathlib import Path

from pipeline.artifacts import read_storyboard
from pipeline.options import add_bgm_option
from toolkit.composition import render_run as render_run
from toolkit.definition import ExecutionContext, ToolCall, ToolResult
from toolkit.media import start_media_run
from toolkit.registry import ToolSnapshot, ToolSnapshotError
from toolkit.runtime import ToolRuntime
from tools.ffmpeg import FFmpeg, FFmpegError


def call_render_video(ctx: ExecutionContext, *, runtime: ToolRuntime, snapshot: ToolSnapshot) -> ToolResult:
    return runtime.invoke(snapshot, ToolCall("render", "render_video", "{}"), ctx)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path, help="包含 storyboard.json、images 和 audio 的运行目录")
    parser.add_argument("--font", type=Path, help="用于烧录字幕的 CJK 字体文件")
    add_bgm_option(parser)
    args = parser.parse_args(argv)

    try:
        storyboard = read_storyboard(args.run_dir)
    except (OSError, ValueError) as exc:
        print(f"合成失败：{exc}", file=sys.stderr)
        return 1

    try:
        runtime, snapshot = start_media_run(args.run_dir)
        renderer = FFmpeg(args.run_dir, font_path=args.font, bgm_path=args.bgm)
        renderer.check_requirements()
        ctx = ExecutionContext(
            run_id=renderer.run_dir.name, run_dir=renderer.run_dir, storyboard=storyboard, renderer=renderer,
        )
        reply = call_render_video(ctx, runtime=runtime, snapshot=snapshot)
    except (FFmpegError, OSError, ToolSnapshotError) as exc:
        print(f"合成失败：{exc}", file=sys.stderr)
        return 1
    result = json.loads(reply["content"])
    if reply["is_error"]:
        print(f"合成失败：{result['error']['code']} {result['error']['message']}", file=sys.stderr)
        return 1
    print(f"合成完成，成片 {result['actual_duration_seconds']:.3f} 秒，记录见 {args.run_dir / 'render.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
