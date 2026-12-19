"""生成分镜，并在模型输出未通过校验时请求修复。"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from llm_types import ModelCall, ModelCallError
from schemas import MAX_ANIMATION_LINES, Storyboard, is_valid_target_seconds, narration_sentences

from .repair import build_repair_message
from .storyboard_prompt import RenderedStoryboardPrompt, render_storyboard_prompt
from .validated_generation import (
    GenerationCallFailed,
    GenerationExhausted,
    RepairAttempt,
    RoundResult,
    generate_validated,
    ignore_round,
)
from .validation import ValidationIssue, validate_storyboard


@dataclass
class StoryboardGenerationResult:
    storyboard: Storyboard
    attempts: list[RepairAttempt]
    prompt: RenderedStoryboardPrompt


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
    on_round_start: Callable[[int], None] = ignore_round,
    on_round_end: Callable[[int, RoundResult], None] = ignore_round,
    prompt_version: Literal["v3", "animation-v1"] = "v3",
) -> StoryboardGenerationResult:
    """生成分镜，并通过回调报告每轮开始和已知结果。max_repairs 只计修复轮。"""
    if not is_valid_target_seconds(target_seconds):
        raise TypeError("target_seconds 必须是正整数")
    if type(max_repairs) is not int or max_repairs < 0:
        raise ValueError("max_repairs 必须是非负整数")

    prompt = render_storyboard_prompt(topic, target_seconds, version=prompt_version)

    def validate(raw: str) -> tuple[Storyboard | None, list[ValidationIssue]]:
        result = validate_storyboard(raw, target_seconds)
        if prompt_version == "animation-v1" and result.storyboard is not None:
            shots = result.storyboard.shots
            issues: list[ValidationIssue] = []
            if len(shots) > MAX_ANIMATION_LINES:
                issues.append({"path": "shots", "code": "too_many_animation_lines",
                               "message": f"知识动画最多 {MAX_ANIMATION_LINES} 句，请合并镜头"})
            for index, shot in enumerate(shots):
                if len(narration_sentences(shot.narration)) != 1:
                    issues.append({"path": f"shots.{index}.narration", "code": "multiple_sentences",
                                   "message": "动画每镜只有一句旁白，请合并为一句"})
            if issues:
                return None, issues
        return result.storyboard, result.issues

    try:
        storyboard, attempts = generate_validated(
            [prompt.system, prompt.user], call_model, validate, build_repair_message, max_repairs,
            output_name="分镜", on_round_start=on_round_start, on_round_end=on_round_end,
        )
    except GenerationCallFailed as exc:
        raise StoryboardModelCallError(exc.error, exc.attempts, prompt) from exc.error
    except GenerationExhausted as exc:
        raise StoryboardGenerationError(exc.attempts, prompt) from None
    return StoryboardGenerationResult(storyboard, attempts, prompt)
