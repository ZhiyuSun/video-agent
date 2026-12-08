"""分镜的数据结构和校验规则。"""

from typing import Annotated

from pydantic import (
    BaseModel,
    Field,
    StringConstraints,
    ValidationError,
    ValidationInfo,
    model_validator,
)
from pydantic_core import InitErrorDetails, PydanticCustomError


NonEmptyText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
MAX_NARRATION_RATE = 4.5


class Shot(BaseModel):
    shot: int = Field(strict=True)
    narration: NonEmptyText
    visual: NonEmptyText
    seconds: int = Field(strict=True, gt=0)


class Storyboard(BaseModel):
    title: str
    shots: list[Shot]
    total_seconds: int = Field(strict=True)

    @model_validator(mode="after")
    def validate_business_rules(self, info: ValidationInfo) -> "Storyboard":
        # 调用方可通过 context 传入目标时长，默认以声明的总时长为准。
        context = info.context if isinstance(info.context, dict) else {}
        target_seconds = context.get("target_seconds", self.total_seconds)
        actual_seconds = sum(shot.seconds for shot in self.shots)
        errors: list[InitErrorDetails] = []

        if actual_seconds != target_seconds or actual_seconds != self.total_seconds:
            errors.append({
                "type": PydanticCustomError(
                    "duration_mismatch",
                    "各镜合计 {actual} 秒，声明 {declared} 秒，目标 {target} 秒，三者须一致",
                    {
                        "actual": actual_seconds,
                        "declared": self.total_seconds,
                        "target": target_seconds,
                    },
                ),
                "loc": ("total_seconds",),
                "input": self.total_seconds,
            })

        for index, shot in enumerate(self.shots):
            if len(shot.narration) / shot.seconds > MAX_NARRATION_RATE:
                errors.append({
                    "type": PydanticCustomError(
                        "narration_too_fast",
                        "{seconds} 秒内有 {length} 个字符，超过每秒 {limit} 个字符的上限",
                        {
                            "seconds": shot.seconds,
                            "length": len(shot.narration),
                            "limit": MAX_NARRATION_RATE,
                        },
                    ),
                    "loc": ("shots", index, "narration"),
                    "input": shot.narration,
                })

            expected_number = index + 1
            if shot.shot != expected_number:
                errors.append({
                    "type": PydanticCustomError(
                        "shot_out_of_sequence",
                        "此处镜头编号应为 {expected}",
                        {"expected": expected_number},
                    ),
                    "loc": ("shots", index, "shot"),
                    "input": shot.shot,
                })

        if errors:
            raise ValidationError.from_exception_data(type(self).__name__, errors)
        return self
