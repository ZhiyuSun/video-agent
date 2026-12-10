"""审查已有素材的分镜，逐镜返工，然后合成一次。"""

import argparse
import json
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import httpx

from agent.loop_guard import StopReason
from agent.review import RewriteNarration, RewriteVisual, run_review
from llm_types import ModelCall
from pipeline.artifacts import read_storyboard
from pipeline.options import add_paid_call_limit
from pipeline.render import call_render_video
from pipeline.voice import add_voice_options, print_voice_progress
from runtime.gateway import ModelGateway
from runtime.redaction import redact_text_values
from schemas import Storyboard
from toolkit.artifacts import write_run_record
from toolkit.cache import MediaCache
from toolkit.definition import ExecutionContext, ToolCall, ToolResult
from toolkit.media import start_media_run
from toolkit.registry import ToolSnapshot, ToolSnapshotError
from toolkit.runtime import ToolRuntime
from tools.ffmpeg import FFmpeg, FFmpegError
from tools.image import MiniMaxImageTool
from tools.minimax import MiniMaxError
from tools.tts import MiniMaxTTSTool

_REVIEWED_STORYBOARD = "storyboard.reviewed.json"


def _execution(reply: ToolResult) -> dict:
    body = json.loads(reply["content"])
    if reply["is_error"]:
        return {"status": "failed", "error_code": body["error"]["code"], "error": body["error"]}
    return {"status": "success", "result": body}


def review_run(
    ctx: ExecutionContext, *, runtime: ToolRuntime, snapshot: ToolSnapshot,
    call_model: ModelCall, redact: Callable[[str], str] = str,
) -> dict:
    report_path = ctx.path("review.json")
    reviewed_path = ctx.path(_REVIEWED_STORYBOARD)
    review_id = uuid4().hex
    report = {"review_id": review_id, "storyboard": _REVIEWED_STORYBOARD, "render": None}
    prior_history = []
    if report_path.is_file():
        previous = json.loads(report_path.read_text(encoding="utf-8"))
        archived = previous.pop("previous_reviews", [])
        report["previous_reviews"] = [*archived, previous]
        # 已出结果的返工由修订稿体现。保留仍可能需要查单的原参数。
        pending = {}
        for review in report["previous_reviews"]:
            for item in review["rounds"]:
                decision = item["decision"]
                execution = item.get("execution", {})
                if not decision or decision.get("action") != "rewrite_narration":
                    continue
                shot = decision["shot"]
                if (execution.get("status") == "success"
                        or execution.get("error_code") in ("VOICE_TASK_FAILED", "VOICE_TASK_EXPIRED")):
                    pending.pop(shot, None)
                if execution.get("error_code") in ("TIMEOUT", "NETWORK"):
                    pending.setdefault(shot, item)
        prior_history = list(pending.values())
    saved_storyboard = None

    def save_round(storyboard: Storyboard, rounds: list[dict], reason: StopReason | None) -> None:
        nonlocal saved_storyboard
        if storyboard is not saved_storyboard:
            write_run_record(reviewed_path, redact_text_values(storyboard.model_dump(), redact))
            saved_storyboard = storyboard
        report.update(rounds=rounds, stop_reason=reason)
        write_run_record(report_path, redact_text_values(report, redact))

    def execute(decision: RewriteNarration | RewriteVisual) -> dict:
        if isinstance(decision, RewriteNarration):
            name = "synthesize_shot_voice"
            arguments = {"shot": decision.shot, "text": decision.narration}
        else:
            name = "generate_shot_image"
            arguments = {"shot": decision.shot, "prompt": decision.prompt}
        call = ToolCall(f"review-{review_id}-{len(report['rounds']) + 1}", name,
                        json.dumps(arguments, ensure_ascii=False))
        return _execution(runtime.invoke(snapshot, call, ctx))

    save_round(ctx.storyboard, [], None)
    result = run_review(
        ctx.storyboard, call_model=call_model, execute=execute, on_round=save_round, prior_history=prior_history,
    )
    save_round(result.storyboard, result.rounds, result.stop_reason)
    # 当前分镜只纳入已经落盘的成功返工，所有停止原因都走同一次本地合成。
    render_ctx = replace(ctx, storyboard=result.storyboard)
    report["render"] = _execution(call_render_video(render_ctx, runtime=runtime, snapshot=snapshot))
    write_run_record(report_path, redact_text_values(report, redact))
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path, help="已有 storyboard.json 和逐镜图片、音频的运行目录")
    parser.add_argument("--font", type=Path, help="CJK 字体文件")
    parser.add_argument("--thinking", choices=("enabled", "disabled"), help="显式设置审片模型的思考模式")
    parser.add_argument("--no-cache", action="store_true", help="返工时不读写跨运行缓存")
    add_paid_call_limit(parser)
    add_voice_options(parser)
    args = parser.parse_args(argv)

    try:
        renderer = FFmpeg(args.run_dir, font_path=args.font)
        renderer.check_requirements()
        run_dir = renderer.run_dir
        reviewed = renderer.path_in_run(run_dir / _REVIEWED_STORYBOARD)
        filename = _REVIEWED_STORYBOARD if reviewed.is_file() else "storyboard.json"
        renderer.path_in_run(run_dir / filename)
        try:
            storyboard = read_storyboard(run_dir, filename=filename)
        except ValueError as exc:
            print(f"审片失败：{exc}", file=sys.stderr)
            return 1
        for shot in storyboard.shots:
            for name in (f"images/shot_{shot.shot:02d}.png", f"audio/shot_{shot.shot:02d}.mp3"):
                if not renderer.path_in_run(run_dir / name).is_file():
                    raise FileNotFoundError(f"缺少审片所需的素材 {name}")
        runtime, snapshot = start_media_run(run_dir, paid_call_limit=args.paid_call_limit)
        gateway = ModelGateway("storyboard", thinking=args.thinking)
        with httpx.Client(timeout=httpx.Timeout(90.0, connect=10.0)) as client:
            ctx = ExecutionContext(
                run_id=run_dir.name, run_dir=run_dir, storyboard=storyboard, renderer=renderer,
                image_client=MiniMaxImageTool.from_env(client=client),
                voice_client=MiniMaxTTSTool.from_env(client=client),
                media_cache=None if args.no_cache else MediaCache(),
                async_voice=not args.sync_voice, resubmit_unknown=args.resubmit_unknown,
                voice_progress=print_voice_progress,
            )
            report = review_run(ctx, runtime=runtime, snapshot=snapshot, call_model=gateway, redact=gateway.redact)
    except (FFmpegError, MiniMaxError, OSError, ToolSnapshotError) as exc:
        print(f"审片失败：{exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("审片已中断，已落盘的结果可在同一运行目录查看。", file=sys.stderr)
        return 130
    reason, render = report["stop_reason"], report["render"]
    print(f"审片停止（{reason}），共 {len(report['rounds'])} 轮，记录见 {run_dir / 'review.json'}")
    if render["status"] == "success":
        print(f"成片见 {run_dir / render['result']['path']}")
    else:
        print(f"合成失败（{render['error_code']}）", file=sys.stderr)
    return 0 if reason == "passed" and render["status"] == "success" else 1


if __name__ == "__main__":
    raise SystemExit(main())
