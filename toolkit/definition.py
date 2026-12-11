"""Function Calling 的数据契约与同步执行边界。"""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar, Generic, Literal, TypedDict, TypeVar

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator
from pydantic_core import PydanticCustomError

from schemas import Storyboard
from toolkit.cache import MediaCache
from tools.ffmpeg import FFmpeg, resolve_run_path
from tools.image import MiniMaxImageTool
from tools.tts import MiniMaxTTSTool


class ToolSchema(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, allow_inf_nan=False, revalidate_instances="always",
    )


class ShotInput(ToolSchema):
    shot: int = Field(ge=1, description="当前分镜的镜头编号，从 1 开始")


    @field_validator("shot")
    @classmethod
    def check_shot_count(cls, shot: int, info: ValidationInfo) -> int:
        shot_count = (info.context or {}).get("shot_count")
        if type(shot_count) is not int:
            raise TypeError("校验镜头必须通过 context 提供 shot_count")
        if shot > shot_count:
            raise PydanticCustomError(
                "shot_out_of_range", "镜头编号必须在 1 到 {shot_count} 之间", {"shot_count": shot_count},
            )
        return shot


ToolErrorCode = Literal[
    "TOOL_NOT_FOUND", "TOOL_DISABLED", "APPROVAL_REQUIRED", "INVALID_ARGUMENT", "INVALID_OUTPUT", "CONFIG_MISSING",
    "CONFIG_INVALID", "AUTHENTICATION", "INSUFFICIENT_BALANCE", "RATE_LIMITED",
    "CONTENT_SENSITIVE", "NO_IMAGE", "INVALID_CHARACTERS", "UPSTREAM_ERROR",
    "INVALID_RESPONSE", "TIMEOUT", "NETWORK", "DOWNLOAD_FAILED", "INVALID_RUN_PATH", "RENDER_FAILED",
    "VOICE_TASK_UNKNOWN", "VOICE_TASK_MISMATCH", "VOICE_TASK_FAILED", "VOICE_TASK_EXPIRED",
    "DIAGRAM_FAILED",
]
ToolRisk = Literal["read", "local_write", "paid"]


class ArgumentIssue(ToolSchema):
    path: list[str | int]
    message: str


class ToolError(ToolSchema):
    code: ToolErrorCode
    message: str
    retryable: bool = False
    issues: list[ArgumentIssue] | None = None


@dataclass(frozen=True, kw_only=True)
class ExecutionContext:
    run_id: str
    run_dir: Path
    storyboard: Storyboard
    image_client: MiniMaxImageTool | None = None
    voice_client: MiniMaxTTSTool | None = None
    renderer: FFmpeg | None = None
    media_cache: MediaCache | None = None
    async_voice: bool = False
    resubmit_unknown: bool = False
    voice_progress: Callable[[str], None] = print
    voice_resume_task_id: int | None = None

    def __post_init__(self) -> None:
        run_dir = self.run_dir.resolve(strict=True)
        if self.renderer is not None and self.renderer.run_dir != run_dir:
            raise ValueError("渲染器和 ExecutionContext 必须使用同一个运行目录")
        object.__setattr__(self, "run_dir", run_dir)

    def path(self, relative: str) -> Path:
        path = self.run_dir / relative
        resolve_run_path(self.run_dir, path)
        return path


Input = TypeVar("Input", bound=ToolSchema)
Output = TypeVar("Output", bound=ToolSchema)


@dataclass(frozen=True, kw_only=True)
class ToolDefinition(Generic[Input, Output]):
    name: str
    version: int
    description: str
    input_model: type[Input]
    output_model: type[Output]
    handler: Callable[[Input, ExecutionContext], Output | dict[str, object]]
    risk: ToolRisk
    cached_handler: Callable[[Input, ExecutionContext], Callable[[], Output | dict[str, object]] | None] | None = None
    resume_handler: Callable[[Input, ExecutionContext], Callable[[], Output | dict[str, object]] | None] | None = None
    error_model: ClassVar[type[ToolError]] = ToolError

    def to_model_tool(self) -> dict:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.input_model.model_json_schema(),
            },
        }


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments_json: str


class ToolResult(TypedDict):
    tool_call_id: str
    is_error: bool
    content: str
