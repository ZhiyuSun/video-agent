"""校验模型输出的分镜 JSON，并整理可用于修复的错误。"""

from dataclasses import dataclass, field
from typing import TypedDict

from pydantic import ValidationError

from schemas import Storyboard


class ValidationIssue(TypedDict):
    path: str
    code: str
    message: str


@dataclass
class StoryboardValidation:
    valid: bool
    storyboard: Storyboard | None = None
    issues: list[ValidationIssue] = field(default_factory=list)


def validate_storyboard(raw: str, target_seconds: int) -> StoryboardValidation:
    try:
        storyboard = Storyboard.model_validate_json(
            raw, context={"target_seconds": target_seconds}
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
