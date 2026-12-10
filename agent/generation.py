"""生成分镜，并在模型输出未通过校验时请求修复。"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from llm_types import Message, ModelCall, ModelCallError
from schemas import Storyboard, is_valid_target_seconds

from .repair import build_repair_message
from .storyboard_prompt import RenderedStoryboardPrompt, render_storyboard_prompt
from .validation import ValidationIssue, validate_storyboard


MAX_REPAIR_OUTPUT_CHARS = 2000
MAX_ATTEMPT_PREVIEW_CHARS = 500
MAX_REPORTED_ISSUES = 8
MAX_ISSUE_TEXT_CHARS = 200
OMISSION_MARKER = "\n[中间内容已省略]\n"


@dataclass
class RepairAttempt:
    attempt: int
    output_preview: str
    output_length: int
    issues: list[ValidationIssue]
    issue_count: int
    error_codes: list[str]


@dataclass
class StoryboardGenerationResult:
    storyboard: Storyboard
    attempts: list[RepairAttempt]
    prompt: RenderedStoryboardPrompt


@dataclass(frozen=True)
class RoundResult:
    status: Literal["valid", "invalid", "model_call_failed"]
    error_codes: tuple[str, ...] = ()


def _ignore_round(round_number: int, result: RoundResult | None = None) -> None:
    pass


class StoryboardGenerationError(RuntimeError):
    def __init__(self, attempts: list[RepairAttempt], prompt: RenderedStoryboardPrompt):
        super().__init__(f"调用模型 {len(attempts)} 次后，分镜仍未通过校验")
        self.attempts = attempts
        self.prompt = prompt


class StoryboardModelCallError(ModelCallError):
    """模型调用中断时保留之前各轮的校验记录。"""

    def __init__(
        self,
        model_error: ModelCallError,
        attempts: list[RepairAttempt],
        prompt: RenderedStoryboardPrompt,
    ):
        super().__init__(
            str(model_error),
            code=model_error.code,
            retryable=model_error.retryable,
            status_code=model_error.status_code,
            retry_after=model_error.retry_after,
        )
        self.model_error = model_error
        self.attempts = attempts
        self.prompt = prompt


def _preview(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text

    remaining = limit - len(OMISSION_MARKER)
    head = remaining // 2
    return text[:head] + OMISSION_MARKER + text[-(remaining - head):]


def generate_storyboard(
    topic: str,
    target_seconds: int,
    call_model: ModelCall,
    max_repairs: int = 2,
) -> Storyboard:
    """生成分镜，供只需要最终成品的调用方使用。"""
    return generate_storyboard_with_attempts(topic, target_seconds, call_model, max_repairs).storyboard


def generate_storyboard_with_attempts(
    topic: str,
    target_seconds: int,
    call_model: ModelCall,
    max_repairs: int = 2,
    *,
    on_round_start: Callable[[int], None] = _ignore_round,
    on_round_end: Callable[[int, RoundResult], None] = _ignore_round,
) -> StoryboardGenerationResult:
    """生成分镜，并通过回调报告每轮开始和已知结果。max_repairs 只计修复轮。"""
    if not is_valid_target_seconds(target_seconds):
        raise TypeError("target_seconds 必须是正整数")
    if type(max_repairs) is not int or max_repairs < 0:
        raise ValueError("max_repairs 必须是非负整数")

    prompt = render_storyboard_prompt(topic, target_seconds)
    messages: list[Message] = [prompt.system, prompt.user]
    attempts: list[RepairAttempt] = []
    max_calls = max_repairs + 1

    for attempt in range(1, max_calls + 1):
        try:
            on_round_start(attempt)
        except ModelCallError as exc:
            # 运行时可能在预算耗尽时拒绝开启新一轮，此时没有轮次结果。
            raise StoryboardModelCallError(exc, attempts, prompt) from exc
        try:
            raw_output = call_model([message.copy() for message in messages])
        except ModelCallError as exc:
            on_round_end(attempt, RoundResult("model_call_failed", (exc.code,)))
            raise StoryboardModelCallError(exc, attempts, prompt) from exc
        validation = validate_storyboard(raw_output, target_seconds)
        if validation.valid:
            assert validation.storyboard is not None
            on_round_end(attempt, RoundResult("valid"))
            return StoryboardGenerationResult(validation.storyboard, attempts, prompt)

        issues = [
            {
                "path": _preview(issue["path"], MAX_ISSUE_TEXT_CHARS),
                "code": issue["code"],
                "message": _preview(issue["message"], MAX_ISSUE_TEXT_CHARS),
            }
            for issue in validation.issues[:MAX_REPORTED_ISSUES]
        ]
        issue_count = len(validation.issues)
        attempts.append(
            RepairAttempt(
                attempt=attempt,
                output_preview=_preview(raw_output, MAX_ATTEMPT_PREVIEW_CHARS),
                output_length=len(raw_output),
                issues=issues,
                issue_count=issue_count,
                # 详细信息有条数上限，错误码仍保留完整集合供实验分析。
                error_codes=list(dict.fromkeys(issue["code"] for issue in validation.issues)),
            )
        )
        on_round_end(attempt, RoundResult("invalid", tuple(attempts[-1].error_codes)))
        if attempt == max_calls:
            break

        repair_message = build_repair_message(issues)
        if issue_count > len(issues):
            repair_message += f"\n仅列出 {issue_count} 条错误中的前 {len(issues)} 条，请检查整份分镜。"

        messages.extend([
            {"role": "assistant", "content": _preview(raw_output, MAX_REPAIR_OUTPUT_CHARS)},
            {"role": "user", "content": repair_message},
        ])

    raise StoryboardGenerationError(attempts, prompt)
