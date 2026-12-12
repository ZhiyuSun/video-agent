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
from agent.review import RewriteNarration, RewriteVisual, apply_rewrite, run_review
from llm_types import ModelCall
from pipeline.artifacts import read_storyboard
from pipeline.completion import (
    COMPLETION_FILE, REVIEWED_STORYBOARD, CompletionRecord, check_completion, collect_evidence,
    evidence_changes, storyboard_sha256,
)
from pipeline.diagram import invoke_shot_diagram
from pipeline.options import add_bgm_option, add_paid_call_limit
from pipeline.render import call_render_video
from pipeline.voice import print_voice_progress
from runtime.gateway import ModelGateway
from runtime.redaction import redact_text_values, run_redactor
from schemas import Storyboard
from toolkit.artifacts import read_shot_manifest, write_run_record
from toolkit.cache import MediaCache, cache_key
from toolkit.definition import ExecutionContext, ToolCall, ToolResult
from toolkit.media import VOICE_ID, start_media_run
from toolkit.registry import ToolSnapshot, ToolSnapshotError
from toolkit.runtime import ToolRuntime
from toolkit.voice_tasks import latest_voice_tasks
from tools.ffmpeg import FFmpeg, FFmpegError
from tools.image import MiniMaxImageTool
from tools.minimax import MiniMaxError
from tools.tts import MiniMaxTTSTool, async_voice_payload

def _execution(reply: ToolResult) -> dict:
    body = json.loads(reply["content"])
    if reply["is_error"]:
        return {"status": "failed", "error_code": body["error"]["code"], "error": body["error"]}
    return {"status": "success", "result": body}


def _unfinished_rewrites(reviews: list[dict]) -> dict[int, list[RewriteNarration]]:
    pending: dict[int, list[RewriteNarration]] = {}
    for review in reviews:
        for row in [*review.get("recoveries", []), *review["rounds"]]:
            decision = row["decision"]
            if not decision or decision.get("action") != "rewrite_narration":
                continue
            shot = decision["shot"]
            if row.get("execution", {}).get("status") == "success":
                pending.pop(shot, None)
            elif row.get("action") == "allowed":
                pending.setdefault(shot, []).append(RewriteNarration.model_validate(decision))
        if "inflight_voice" in review:
            decision = RewriteNarration.model_validate(review["inflight_voice"])
            pending.setdefault(decision.shot, []).append(decision)
    return pending


def review_run(
    ctx: ExecutionContext, *, runtime: ToolRuntime, snapshot: ToolSnapshot,
    call_model: ModelCall, redact: Callable[[str], str] = str,
) -> dict:
    report_path = ctx.path("review.json")
    reviewed_path = ctx.path(REVIEWED_STORYBOARD)
    review_id = uuid4().hex
    report = {"review_id": review_id, "storyboard": REVIEWED_STORYBOARD, "render": None, "recoveries": []}
    if report_path.is_file():
        previous = json.loads(report_path.read_text(encoding="utf-8"))
        archived = previous.pop("previous_reviews", [])
        report["previous_reviews"] = [*archived, previous]
    saved_storyboard = None
    # 兼容 3-4 手工画过的旧镜头，分镜没有 source 时也能沿用原画法。
    diagram_shots = {row["shot"] for row in read_shot_manifest(ctx.path("images.json"))
                     if row.get("source") == "diagram"}
    diagram_shots.update(shot.shot for shot in ctx.storyboard.shots if shot.source == "diagram")

    def write_report() -> None:
        write_run_record(report_path, redact_text_values(report, redact))

    def save_round(storyboard: Storyboard, rounds: list[dict], reason: StopReason | None) -> None:
        nonlocal saved_storyboard
        if storyboard is not saved_storyboard:
            write_run_record(reviewed_path, redact_text_values(storyboard.model_dump(exclude_unset=True), redact))
            saved_storyboard = storyboard
        report.update(rounds=rounds, stop_reason=reason)
        report.pop("inflight_voice", None)
        write_report()

    def execute(decision: RewriteNarration | RewriteVisual, *, task_id: int | None = None) -> dict:
        if isinstance(decision, RewriteVisual) and decision.shot in diagram_shots:
            assert saved_storyboard is not None
            tool_ctx = replace(ctx, storyboard=apply_rewrite(saved_storyboard, decision))
            return _execution(invoke_shot_diagram(
                tool_ctx, decision.shot, call_id=f"review-{review_id}-{len(report['rounds']) + 1}",
                call_model=call_model, runtime=runtime, redact_model=redact,
            ))
        if isinstance(decision, RewriteNarration):
            name = "synthesize_shot_voice"
            arguments = {"shot": decision.shot, "text": decision.narration}
        else:
            name = "generate_shot_image"
            arguments = {"shot": decision.shot, "prompt": decision.prompt}
        if task_id is not None:
            suffix = f"recovery-{decision.shot}"
            tool_ctx = replace(ctx, voice_resume_task_id=task_id)
        else:
            suffix = str(len(report["rounds"]) + 1)
            tool_ctx = ctx
            if isinstance(decision, RewriteNarration) and ctx.async_voice:
                report["inflight_voice"] = decision.model_dump()
                write_report()
        call = ToolCall(f"review-{review_id}-{suffix}", name, json.dumps(arguments, ensure_ascii=False))
        return _execution(runtime.invoke(snapshot, call, tool_ctx))

    def pending_voice_shots() -> set[int]:
        return {shot for shot, task in latest_voice_tasks(ctx).items()
                if task.status in ("submitted", "submitting", "unknown")}

    storyboard = ctx.storyboard
    save_round(storyboard, [], None)
    unfinished = _unfinished_rewrites(report.get("previous_reviews", []))
    redact_payload = run_redactor()
    for shot, task in sorted(latest_voice_tasks(ctx).items()):
        if (not 1 <= shot <= len(storyboard.shots) or task.task_id is None
                or task.status not in ("submitted", "succeeded")):
            continue
        for decision in reversed(unfinished.get(shot, [])):
            payload = async_voice_payload(redact_payload(decision.narration), voice_id=VOICE_ID)
            if cache_key(payload) != task.payload_sha256:
                continue
            if task.status == "succeeded" and storyboard.shots[shot - 1].narration == decision.narration:
                break
            outcome = execute(decision, task_id=task.task_id)
            report["recoveries"].append({"task_id": task.task_id, "decision": decision.model_dump(), "execution": outcome})
            if outcome["status"] == "success":
                storyboard = apply_rewrite(storyboard, decision)
            save_round(storyboard, [], None)
            break
    renderer = ctx.renderer if ctx.renderer is not None else FFmpeg(ctx.run_dir)
    result = run_review(
        storyboard, call_model=call_model, execute=execute, on_round=save_round, pending_voice_shots=pending_voice_shots,
        collect_evidence=lambda current: collect_evidence(current, renderer),
    )
    save_round(result.storyboard, result.rounds, result.stop_reason)
    # 当前分镜只纳入已经落盘的成功返工，所有停止原因都走同一次本地合成。
    render_ctx = replace(ctx, storyboard=result.storyboard)
    report["render"] = _execution(call_render_video(render_ctx, runtime=runtime, snapshot=snapshot))
    if result.evidence is not None and report["render"]["status"] == "success":
        record = CompletionRecord(
            review_id=review_id,
            storyboard_sha256=storyboard_sha256(result.storyboard),
            shots=list(result.evidence.values()),
            final_sha256=report["render"]["result"]["sha256"],
        )
        # 签字对应模型看到的版本。合成后复核，避免把合成期间改动的素材绑定到旧签字。
        issues = evidence_changes(ctx.run_dir, record)
        if issues:
            report["completion"] = {"status": "rejected", "issues": issues}
        else:
            write_run_record(ctx.path(COMPLETION_FILE), record.model_dump())
            report["completion"] = {"status": "success", "path": COMPLETION_FILE}
    write_report()
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path, help="已有 storyboard.json 和逐镜图片、音频的运行目录")
    parser.add_argument("--font", type=Path, help="CJK 字体文件")
    parser.add_argument("--thinking", choices=("enabled", "disabled"), help="显式设置审片模型的思考模式")
    parser.add_argument("--no-cache", action="store_true", help="返工时不读写跨运行缓存")
    add_paid_call_limit(parser)
    add_bgm_option(parser)
    parser.add_argument("--sync-voice", action="store_true", help="在没有异步任务台账的运行中使用同步配音")
    parser.add_argument("--check", action="store_true", help="只校验 completion.json 和当前产物的哈希")
    args = parser.parse_args(argv)

    try:
        if args.check:
            issues = check_completion(args.run_dir)
            if issues:
                print("完成记录已过期", file=sys.stderr)
                for issue in issues:
                    print(f"- {issue}", file=sys.stderr)
                return 1
            print("完成记录有效")
            return 0
        renderer = FFmpeg(args.run_dir, font_path=args.font, bgm_path=args.bgm)
        renderer.check_requirements()
        run_dir = renderer.run_dir
        reviewed = renderer.path_in_run(run_dir / REVIEWED_STORYBOARD)
        filename = REVIEWED_STORYBOARD if reviewed.is_file() else "storyboard.json"
        renderer.path_in_run(run_dir / filename)
        try:
            storyboard = read_storyboard(run_dir, filename=filename)
        except ValueError as exc:
            print(f"审片失败：{exc}", file=sys.stderr)
            return 1
        runtime, snapshot = start_media_run(run_dir, paid_call_limit=args.paid_call_limit)
        gateway = ModelGateway("storyboard", thinking=args.thinking)
        with httpx.Client(timeout=httpx.Timeout(90.0, connect=10.0)) as client:
            ctx = ExecutionContext(
                run_id=run_dir.name, run_dir=run_dir, storyboard=storyboard, renderer=renderer,
                image_client=MiniMaxImageTool.from_env(client=client),
                voice_client=MiniMaxTTSTool.from_env(client=client),
                media_cache=None if args.no_cache else MediaCache(),
                async_voice=not args.sync_voice,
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
    completion = report.get("completion", {})
    if completion.get("status") == "rejected":
        print(f"完成记录未写入：{'；'.join(completion['issues'])}", file=sys.stderr)
    return 0 if completion.get("status") == "success" else 1


if __name__ == "__main__":
    raise SystemExit(main())
