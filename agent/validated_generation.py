"""与产物类型无关的模型生成、校验和修复循环。"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, TypeVar

from llm_types import Message, ModelCall, ModelCallError

from .validation import ValidationIssue


T = TypeVar("T")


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


@dataclass(frozen=True)
class RoundResult:
    status: Literal["valid", "invalid", "model_call_failed"]
    error_codes: tuple[str, ...] = ()


def ignore_round(round_number: int, result: RoundResult | None = None) -> None:
    pass


class GenerationExhausted(RuntimeError):
    def __init__(self, attempts: list[RepairAttempt]):
        super().__init__(f"调用模型 {len(attempts)} 次后仍未通过校验")
        self.attempts = attempts


class GenerationCallFailed(RuntimeError):
    def __init__(self, error: ModelCallError, attempts: list[RepairAttempt]):
        super().__init__(str(error))
        self.error = error
        self.attempts = attempts


def _preview(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text

    remaining = limit - len(OMISSION_MARKER)
    head = remaining // 2
    return text[:head] + OMISSION_MARKER + text[-(remaining - head):]


def generate_validated(
    messages: list[Message],
    call_model: ModelCall,
    validate: Callable[[str], tuple[T | None, list[ValidationIssue]]],
    build_repair: Callable[[list[ValidationIssue]], str],
    max_repairs: int = 2,
    *,
    output_name: str = "输出",
    on_round_start: Callable[[int], None] = ignore_round,
    on_round_end: Callable[[int, RoundResult], None] = ignore_round,
) -> tuple[T, list[RepairAttempt]]:
    if type(max_repairs) is not int or max_repairs < 0:
        raise ValueError("max_repairs 必须是非负整数")

    messages = list(messages)
    attempts: list[RepairAttempt] = []
    max_calls = max_repairs + 1

    for attempt in range(1, max_calls + 1):
        try:
            on_round_start(attempt)
        except ModelCallError as exc:
            # 运行时可能在预算耗尽时拒绝开启新一轮，此时没有轮次结果。
            raise GenerationCallFailed(exc, attempts) from exc
        try:
            raw_output = call_model([message.copy() for message in messages])
        except ModelCallError as exc:
            on_round_end(attempt, RoundResult("model_call_failed", (exc.code,)))
            raise GenerationCallFailed(exc, attempts) from exc
        value, validation_issues = validate(raw_output)
        if value is not None:
            on_round_end(attempt, RoundResult("valid"))
            return value, attempts

        issues = [
            {
                "path": _preview(issue["path"], MAX_ISSUE_TEXT_CHARS),
                "code": issue["code"],
                "message": _preview(issue["message"], MAX_ISSUE_TEXT_CHARS),
            }
            for issue in validation_issues[:MAX_REPORTED_ISSUES]
        ]
        issue_count = len(validation_issues)
        attempts.append(
            RepairAttempt(
                attempt=attempt,
                output_preview=_preview(raw_output, MAX_ATTEMPT_PREVIEW_CHARS),
                output_length=len(raw_output),
                issues=issues,
                issue_count=issue_count,
                # 详细信息有条数上限，错误码仍保留完整集合供实验分析。
                error_codes=list(dict.fromkeys(issue["code"] for issue in validation_issues)),
            )
        )
        on_round_end(attempt, RoundResult("invalid", tuple(attempts[-1].error_codes)))
        if attempt == max_calls:
            break

        repair_message = build_repair(issues)
        if issue_count > len(issues):
            repair_message += f"\n仅列出 {issue_count} 条错误中的前 {len(issues)} 条，请检查整份{output_name}。"

        messages.extend([
            {"role": "assistant", "content": _preview(raw_output, MAX_REPAIR_OUTPUT_CHARS)},
            {"role": "user", "content": repair_message},
        ])

    raise GenerationExhausted(attempts)
