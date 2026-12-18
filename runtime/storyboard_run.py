"""运行单次分镜生成并记录产物，供 CLI 和评测共用。"""

import json
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from math import isfinite
from pathlib import Path
from time import monotonic
from typing import Literal

from agent.generation import (
    RoundResult,
    StoryboardGenerationError,
    StoryboardModelCallError,
    generate_storyboard_with_attempts,
)
from llm_types import Message, ModelCallError, ModelCallErrorCode
from schemas import Storyboard

from .events import RunEventLog
from .redaction import redact_text_values, run_redactor
from .gateway import GatewayTransport, ModelGateway
from .pricing import CostBreakdown, CostTotal, TokenUsage


DEFAULT_MAX_SECONDS = 180.0
RunStatus = Literal["success", "repair_exhausted", "model_call_failed", "timeout"]


@dataclass(frozen=True)
class StoryboardRun:
    status: RunStatus
    round_count: int
    round_error_codes: list[list[str]]
    run_dir: Path
    storyboard: Storyboard | None
    error_message: str | None
    error_type: ModelCallErrorCode | None
    model: str | None
    prompt_version: str
    prompt_fingerprint: str
    served_model: str | None
    round_served_models: list[str | None]
    cost: CostBreakdown

    @property
    def repair_rounds(self) -> int:
        return max(0, self.round_count - 1)


def run_storyboard(
    topic: str,
    target_seconds: int,
    *,
    thinking: Literal["enabled", "disabled"] | None = None,
    max_seconds: float = DEFAULT_MAX_SECONDS,
    clock: Callable[[], float] = monotonic,
    run_dir: Path | None = None,
    prompt_version: Literal["v3", "animation-v1"] = "v3",
) -> StoryboardRun:
    """生成一次分镜并写入与 CLI 一致的运行产物。"""
    if not isfinite(max_seconds) or max_seconds <= 0:
        raise ValueError("max_seconds 必须是有限的正数")
    started_at = datetime.now(timezone.utc)
    started = clock()
    if run_dir is None:
        run_dir = Path("runs") / started_at.strftime("%Y%m%dT%H%M%S.%fZ")
        run_dir.mkdir(parents=True)
    else:
        run_dir.mkdir(parents=True, exist_ok=True)
    with (run_dir / "events.jsonl").open("a", encoding="utf-8") as stream:
        events = RunEventLog(stream, run_dir.name)
        events.append("run.started", {})
        model = None
        try:
            model = ModelGateway("storyboard", thinking=thinking)
            run = _generate_and_write(
                topic, target_seconds, model, run_dir, events, started_at, started, clock, max_seconds=max_seconds,
                prompt_version=prompt_version,
            )
        except BaseException as exc:
            try:
                if isinstance(exc, KeyboardInterrupt):
                    events.append("run.failed", {"reason": "interrupted"})
                else:
                    events.append("run.failed", {
                        "reason": "unexpected_error",
                        "error_class": type(exc).__name__,
                    }, redact=model.redact if model is not None else str)
            except Exception:
                # 日志写入失败时，仍将触发失败的原始异常交给调用方。
                exc.add_note("无法写入 run.failed 事件")
            raise
        if run.status == "success":
            events.append("run.completed", {})
        else:
            events.append("run.failed", {
                "reason": run.status,
                "error_codes": [run.error_type] if run.error_type is not None else run.round_error_codes[-1],
            }, redact=model.redact)
        return run


def _generate_and_write(
    topic: str,
    target_seconds: int,
    model: ModelGateway,
    run_dir: Path,
    events: RunEventLog,
    started_at: datetime,
    started: float,
    clock: Callable[[], float],
    *,
    max_seconds: float,
    prompt_version: Literal["v3", "animation-v1"] = "v3",
) -> StoryboardRun:
    deadline = started + max_seconds
    round_durations: list[float] = []
    round_transport: list[GatewayTransport] = []
    round_started = started

    def timed_call(messages: list[Message]) -> str:
        try:
            return model(messages, deadline=deadline)
        finally:
            # 失败的模型调用也占一轮，并记录其耗时。
            round_durations.append(clock() - round_started)
            round_transport.append(model.last_transport)

    def record_round_start(round_number: int) -> None:
        nonlocal round_started
        round_started = clock()
        if round_started >= deadline:
            raise ModelCallError("分镜生成已达到总时限", code="timeout", retryable=False)
        events.append("round.started", {"round": round_number, "phase": "initial" if round_number == 1 else "repair"})

    def record_round_end(round_number: int, result: RoundResult) -> None:
        events.append("round.finished", {
            "round": round_number,
            "phase": "initial" if round_number == 1 else "repair",
            "result": result.status,
            "error_codes": result.error_codes,
            "duration_seconds": round_durations[-1],
            "served_model": round_transport[-1].served_model,
        }, redact=model.redact)

    error_type: ModelCallErrorCode | None = None
    last_round_error_codes = None
    storyboard = None
    error_message = None
    status: RunStatus
    try:
        result = generate_storyboard_with_attempts(
            topic, target_seconds, timed_call, on_round_start=record_round_start, on_round_end=record_round_end,
            prompt_version=prompt_version,
        )
    except (StoryboardGenerationError, StoryboardModelCallError) as exc:
        if isinstance(exc, StoryboardModelCallError):
            error_type = exc.code
            status = "timeout" if error_type == "timeout" and clock() >= deadline else "model_call_failed"
        else:
            status = "repair_exhausted"
            last_round_error_codes = exc.attempts[-1].error_codes
        attempts = exc.attempts
        prompt = exc.prompt
        error_message = model.redact(str(exc))
    else:
        status = "success"
        storyboard = result.storyboard
        attempts = result.attempts
        prompt = result.prompt

    round_served_models = [transport.served_model for transport in round_transport]
    served_model = round_served_models[-1] if round_served_models else None
    round_billing = [
        [attempt for route in transport.routes for attempt in route.billing_attempts]
        for transport in round_transport
    ]
    round_costs = [CostTotal.from_attempts(attempts) for attempts in round_billing]
    round_usages = [
        TokenUsage.combine(attempt.usage for attempt in attempts if attempt.usage is not None)
        for attempts in round_billing
    ]
    total_usage = TokenUsage.combine(usage for usage in round_usages if usage is not None)
    cost = CostBreakdown(
        total=CostTotal.combine(round_costs), first_round=CostTotal.combine(round_costs[:1]),
        repair_rounds=CostTotal.combine(round_costs[1:]),
    )
    run = {
        "status": status,
        "topic": topic,
        "target_seconds": target_seconds,
        "prompt_version": prompt.version,
        "prompt_fingerprint": prompt.fingerprint,
        "model": model.model,
        "served_model": served_model,
        "request_parameters": model.request_parameters,
        "started_at": started_at.isoformat(),
        "duration_seconds": clock() - started,
        "max_seconds": max_seconds,
        "round_count": len(round_durations),
        "round_durations_seconds": round_durations,
        "round_transport": [
            dict(asdict(transport), cost=asdict(round_cost), usage=asdict(usage) if usage is not None else None)
            for transport, round_cost, usage in zip(round_transport, round_costs, round_usages, strict=True)
        ],
        "cost": asdict(cost),
        "usage": asdict(total_usage) if total_usage is not None else None,
    }
    if error_type is not None:
        run["error_type"] = error_type
    if last_round_error_codes is not None:
        run["last_round_error_codes"] = last_round_error_codes

    artifacts: dict[str, object] = {"attempts.json": [asdict(attempt) for attempt in attempts]}
    if storyboard is not None:
        artifacts["storyboard.json"] = storyboard.model_dump(mode="json")
    artifacts["run.json"] = run
    redact = run_redactor()
    for name, data in artifacts.items():
        safe_data = redact_text_values(data, lambda value: redact(model.redact(value)))
        content = json.dumps(safe_data, ensure_ascii=False, indent=2)
        (run_dir / name).write_text(content + "\n", encoding="utf-8")

    round_error_codes = [attempt.error_codes for attempt in attempts]
    if status == "success":
        round_error_codes.append([])
    elif error_type is not None and len(round_durations) > len(attempts):
        round_error_codes.append([error_type])

    return StoryboardRun(
        status=status,
        round_count=len(round_durations),
        round_error_codes=round_error_codes,
        run_dir=run_dir,
        storyboard=storyboard,
        error_message=error_message,
        error_type=error_type,
        model=model.redact(model.model) if model.model is not None else None,
        prompt_version=prompt.version,
        prompt_fingerprint=prompt.fingerprint,
        served_model=model.redact(served_model) if served_model is not None else None,
        round_served_models=[model.redact(name) if name is not None else None for name in round_served_models],
        cost=cost,
    )
