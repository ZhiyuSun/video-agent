"""为每镜旁白生成 MP3，并记录音频时长与分镜时长的差值。"""

import argparse
import json
import sys
from pathlib import Path

import httpx

from pipeline.artifacts import read_storyboard
from pipeline.options import add_paid_call_limit
from schemas import Storyboard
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
        reply = runtime.invoke(snapshot, call, ctx)
        if reply["is_error"] and json.loads(reply["content"])["error"]["code"] == "VOICE_TASK_EXPIRED":
            # 查实过期才重提，仍走付费闸门。每镜本次最多自动补交一次。
            reply = runtime.invoke(snapshot, call, ctx)
        if reply["is_error"]:
            error = json.loads(reply["content"])["error"]
            print(f"第 {shot.shot} 镜配音失败（{error['code']}）", file=sys.stderr)
            all_succeeded = False
    return all_succeeded


def generate_voice_only(run_dir: Path, *, no_cache: bool = False, paid_call_limit: int | None = None,
                        sync_voice: bool = False, resubmit_unknown: bool = False,
                        storyboard: Storyboard | None = None) -> bool:
    """供配音 CLI 和知识动画共用，复用工具治理、缓存与任务台账。"""
    if storyboard is None:
        storyboard = read_storyboard(run_dir)
    runtime, snapshot = start_media_run(run_dir, paid_call_limit=paid_call_limit)
    with httpx.Client(timeout=httpx.Timeout(90.0, connect=10.0)) as client:
        tool = MiniMaxTTSTool.from_env(client=client)
        ctx = ExecutionContext(
            run_id=run_dir.resolve().name, run_dir=run_dir, storyboard=storyboard, voice_client=tool,
            media_cache=None if no_cache else MediaCache(),
            async_voice=not sync_voice, resubmit_unknown=resubmit_unknown,
            voice_progress=print_voice_progress,
        )
        return generate_run_voice(ctx, runtime=runtime, snapshot=snapshot)


def add_voice_options(parser: argparse.ArgumentParser) -> None:
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--sync-voice", action="store_true", help="在没有异步任务台账的运行中使用同步配音")
    mode.add_argument("--resubmit-unknown", action="store_true", help="明确允许为结果未知的任务重新付费提交")


def print_voice_progress(message: str) -> None:
    print(message, flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path, help="包含 storyboard.json 的运行目录")
    parser.add_argument("--no-cache", action="store_true", help="重新配音，不读写缓存")
    add_paid_call_limit(parser)
    add_voice_options(parser)
    args = parser.parse_args(argv)

    try:
        storyboard = read_storyboard(args.run_dir)
    except (OSError, ValueError) as exc:
        parser.error(f"无法读取分镜（{type(exc).__name__}）")
    try:
        succeeded = generate_voice_only(args.run_dir, no_cache=args.no_cache, paid_call_limit=args.paid_call_limit,
                                        sync_voice=args.sync_voice, resubmit_unknown=args.resubmit_unknown,
                                        storyboard=storyboard)
    except TTSToolError as exc:
        print(f"MiniMax 配置失败（{exc.code}），请检查 MINIMAX_API_KEY 和 MINIMAX_BASE_URL", file=sys.stderr)
        return 2
    except (OSError, RunPathError, ToolSnapshotError) as exc:
        print(f"配音失败：{exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("配音已中断，重开同一命令可恢复查询。", file=sys.stderr)
        return 130

    record = "voice.json" if succeeded or args.sync_voice else "voice_tasks.json"
    print(f"{'配音完成' if succeeded else '部分或全部镜头配音失败'}，记录见 {args.run_dir / record}")
    return 0 if succeeded else 1


if __name__ == "__main__":
    raise SystemExit(main())
