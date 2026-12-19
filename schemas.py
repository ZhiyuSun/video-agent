"""分镜的数据结构和校验规则。"""

from decimal import Decimal
import re
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    ValidationInfo,
    model_validator,
)
from pydantic_core import InitErrorDetails, PydanticCustomError


NonEmptyText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
CharacterName = Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=24)]
# 旧 run 中 12 段去重配音的实测中位数为 3.47 字/秒，含标点。
MAX_NARRATION_RATE = Decimal("3.4")
MAX_DIAGRAM_SHOTS = 2
MAX_ANIMATION_LINES = 8
_SENTENCE_END = re.compile(r"(?<=[。！？；!?;])(?![。！？；!?;])")


def narration_sentences(text: str) -> list[str]:
    return [part.strip() for part in _SENTENCE_END.split(text) if part.strip()]


def is_valid_target_seconds(target_seconds: object) -> bool:
    return type(target_seconds) is int and target_seconds > 0


def max_narration_chars(seconds: int) -> int:
    """按时长计算旁白字符上限，向下取整。"""
    numerator, denominator = MAX_NARRATION_RATE.as_integer_ratio()
    return seconds * numerator // denominator


class Character(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: CharacterName = Field(description="全片引用这个角色时使用的唯一名称。")
    appearance: NonEmptyText = Field(
        max_length=180, description="角色跨镜头保持一致的年龄、脸型、发型、胡须、服装等可见特征。",
    )


class Shot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    shot: int = Field(strict=True, description="镜头编号，按播放顺序从 1 开始连续递增。")
    narration: NonEmptyText = Field(
        description=f"本镜实际朗读的旁白，不能为空。每秒最多 {MAX_NARRATION_RATE} 个字符，含标点。",
    )
    visual: NonEmptyText = Field(description="本镜的画面描述，写明可见的主体、动作或场景。")
    seconds: int = Field(strict=True, gt=0, description="本镜的播放时长，单位为秒，必须是正整数。")
    source: Literal["image", "diagram"] = Field(default="image", description="普通画面用 image，原理示意图用 diagram。")
    characters: list[CharacterName] = Field(
        default_factory=list, max_length=2, description="从 cast 引用本镜实际出场的角色名。无人出场时为空。",
    )


class Storyboard(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: NonEmptyText = Field(description="视频标题，概括用户指定的主题，不能为空。")
    style: NonEmptyText = Field(description="全片共用的画风，写明画种、色调、光线和构图。", max_length=300)
    cast: list[Character] = Field(default_factory=list, max_length=8, description="需要跨镜头保持外观的角色设定。")
    shots: list[Shot] = Field(min_length=1, description="按播放顺序排列的分镜，至少包含一镜。")
    total_seconds: int = Field(
        strict=True,
        gt=0,
        description="视频总时长，单位为秒，必须等于用户指定的目标时长及各镜时长之和。",
    )

    @model_validator(mode="before")
    @classmethod
    def require_target_seconds(cls, data: object, info: ValidationInfo) -> object:
        context = info.context if isinstance(info.context, dict) else {}
        target_seconds = context.get("target_seconds")
        if not is_valid_target_seconds(target_seconds):
            # 调用方配置错误应直接冒泡，修复循环只捕获 ValidationError。
            raise TypeError("调用方必须通过 context['target_seconds'] 提供正整数目标时长")
        return data

    @model_validator(mode="after")
    def validate_business_rules(self, info: ValidationInfo) -> "Storyboard":
        target_seconds = info.context["target_seconds"]
        actual_seconds = sum(shot.seconds for shot in self.shots)
        errors: list[InitErrorDetails] = []

        cast_names: set[str] = set()
        for index, character in enumerate(self.cast):
            if character.name in cast_names:
                errors.append({
                    "type": PydanticCustomError("duplicate_character", "角色名「{name}」重复，请保留一份设定",
                                                {"name": character.name}),
                    "loc": ("cast", index, "name"),
                    "input": character.name,
                })
            cast_names.add(character.name)

        diagram_count = sum(shot.source == "diagram" for shot in self.shots)
        if diagram_count > MAX_DIAGRAM_SHOTS:
            errors.append({
                "type": PydanticCustomError(
                    "too_many_diagrams", "全片最多 {limit} 镜用 diagram，实际 {actual} 镜，只保留最能说明原理的镜头",
                    {"limit": MAX_DIAGRAM_SHOTS, "actual": diagram_count},
                ),
                "loc": ("shots",),
                "input": diagram_count,
            })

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
            seen: set[str] = set()
            for position, name in enumerate(shot.characters):
                if name not in cast_names or name in seen:
                    error = (
                        PydanticCustomError("unknown_character", "角色「{name}」未在 cast 定义", {"name": name})
                        if name not in cast_names else
                        PydanticCustomError("duplicate_character", "本镜已经引用角色「{name}」", {"name": name})
                    )
                    errors.append({
                        "type": error, "loc": ("shots", index, "characters", position), "input": name,
                    })
                seen.add(name)

            # 字段校验已去掉首尾空白。
            narration_length = len(shot.narration)
            max_chars = max_narration_chars(shot.seconds)
            if narration_length > max_chars and not info.context.get("legacy_artifact"):
                errors.append({
                    "type": PydanticCustomError(
                        "narration_too_fast",
                        "本镜 {seconds} 秒最多 {max_chars} 字（含标点），当前 {length} 字，需删 {excess} 字，不要改 seconds",
                        {
                            "seconds": shot.seconds,
                            "max_chars": max_chars,
                            "length": narration_length,
                            "excess": narration_length - max_chars,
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

    def characters_for(self, shot: Shot) -> list[Character]:
        referenced = set(shot.characters)
        return [character for character in self.cast if character.name in referenced]
