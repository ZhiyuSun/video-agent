"""校验模型输出的分镜 JSON，并整理可用于修复的错误。"""

from dataclasses import dataclass, field
from typing import TypedDict

from pydantic import ValidationError

from schemas import Storyboard, is_valid_target_seconds


class ValidationIssue(TypedDict):
    path: str
    code: str
    message: str


@dataclass
class StoryboardValidation:
    valid: bool
    storyboard: Storyboard | None = None
    issues: list[ValidationIssue] = field(default_factory=list)


def _unwrap_json_fence(raw: str) -> str:
    stripped = raw.strip()
    if not stripped.startswith("```"):
        return raw

    lines = stripped.split("\n")
    if (
        len(lines) >= 3
        and lines[0].rstrip(" \t\r") in ("```", "```json")
        and lines[-1].lstrip(" \t") == "```"
        and not any(line.lstrip(" \t").startswith("```") for line in lines[1:-1])
    ):
        return "\n".join(lines[1:-1])
    return raw


def validate_storyboard(raw: str, target_seconds: int) -> StoryboardValidation:
    if not is_valid_target_seconds(target_seconds):
        raise TypeError("target_seconds 必须是正整数")

    try:
        storyboard = Storyboard.model_validate_json(
            _unwrap_json_fence(raw), context={"target_seconds": target_seconds}
        )
    except ValidationError as error:
        issues: list[ValidationIssue] = [
            {
                "path": ".".join(str(part) for part in detail["loc"]) or "$",
                "code": detail["type"],
                "message": detail["msg"],
            }
            for detail in error.errors(
                include_url=False, include_context=False, include_input=False
            )
        ]
        return StoryboardValidation(valid=False, issues=issues)

    return StoryboardValidation(valid=True, storyboard=storyboard)
