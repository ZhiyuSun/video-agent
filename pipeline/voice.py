"""为每镜旁白生成 MP3，并记录音频时长与分镜时长的差值。"""

import argparse
import json
import sys
from pathlib import Path

import httpx

from pipeline.artifacts import read_storyboard
from pipeline.options import add_paid_call_limit
from toolkit.cache import MediaCache
from toolkit.definition import ExecutionContext, ToolCall
from toolkit.media import VOICE_ID, start_media_run
from toolkit.registry import ToolSnapshot, ToolSnapshotError
from toolkit.runtime import ToolRuntime
from tools.ffmpeg import RunPathError
from tools.tts import TTSToolError, MiniMaxTTSTool


def generate_run_voice(ctx: ExecutionContext, *, runtime: ToolRuntime, snapshot: ToolSnapshot) -> bool:
    all_succeeded = True
    for shot in ctx.storyboard.shots:
        call = ToolCall(
            f"voice-{shot.shot}", "synthesize_shot_voice",
            json.dumps({"shot": shot.shot, "text": shot.narration}, ensure_ascii=False),
        )
        if runtime.invoke(snapshot, call, ctx)["is_error"]:
            all_succeeded = False
    return all_succeeded


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path, help="包含 storyboard.json 的运行目录")
    parser.add_argument("--no-cache", action="store_true", help="重新配音，不读写缓存")
    add_paid_call_limit(parser)
    args = parser.parse_args(argv)

    try:
        storyboard = read_storyboard(args.run_dir)
    except (OSError, ValueError) as exc:
        parser.error(f"无法读取分镜（{type(exc).__name__}）")

    try:
        runtime, snapshot = start_media_run(args.run_dir, paid_call_limit=args.paid_call_limit)
    except (OSError, RunPathError, ToolSnapshotError) as exc:
        print(f"配音失败：{exc}", file=sys.stderr)
        return 1

    with httpx.Client(timeout=httpx.Timeout(90.0, connect=10.0)) as client:
        try:
            tool = MiniMaxTTSTool.from_env(client=client)
        except TTSToolError as exc:
            print(f"MiniMax 配置失败（{exc.code}），请检查 MINIMAX_API_KEY 和 MINIMAX_BASE_URL", file=sys.stderr)
            return 2
        ctx = ExecutionContext(
            run_id=args.run_dir.resolve().name, run_dir=args.run_dir, storyboard=storyboard, voice_client=tool,
            media_cache=None if args.no_cache else MediaCache(),
        )
        try:
            succeeded = generate_run_voice(ctx, runtime=runtime, snapshot=snapshot)
        except (OSError, RunPathError) as exc:
            print(f"配音失败：{exc}", file=sys.stderr)
            return 1

    print(f"{'配音完成' if succeeded else '部分或全部镜头配音失败'}，记录见 {args.run_dir / 'voice.json'}")
    return 0 if succeeded else 1


if __name__ == "__main__":
    raise SystemExit(main())
