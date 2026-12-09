"""Function Calling 的数据契约与同步执行边界。"""

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar, Generic, Literal, TypedDict, TypeVar

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from schemas import Storyboard
from tools.ffmpeg import FFmpeg, FFmpegError, RunPathError, resolve_run_path
from tools.image import ImageToolError, MiniMaxImageTool
from tools.tts import MiniMaxTTSTool, TTSToolError


class ToolSchema(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, allow_inf_nan=False, revalidate_instances="always",
    )


class ShotInput(ToolSchema):
    shot: int = Field(ge=1, description="当前分镜的镜头编号，从 1 开始")


ToolErrorCode = Literal[
    "TOOL_NOT_FOUND", "INVALID_ARGUMENT", "INVALID_OUTPUT", "CONFIG_MISSING",
    "CONFIG_INVALID", "AUTHENTICATION", "INSUFFICIENT_BALANCE", "RATE_LIMITED",
    "CONTENT_SENSITIVE", "NO_IMAGE", "INVALID_CHARACTERS", "UPSTREAM_ERROR",
    "INVALID_RESPONSE", "TIMEOUT", "NETWORK", "DOWNLOAD_FAILED", "INVALID_RUN_PATH", "RENDER_FAILED",
]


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
    description: str
    input_model: type[Input]
    output_model: type[Output]
    handler: Callable[[Input, ExecutionContext], Output | dict[str, object]]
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


_PROVIDER_ERRORS: dict[str, tuple[ToolErrorCode, str]] = {
    "config_missing": ("CONFIG_MISSING", "缺少服务配置"),
    "config_invalid": ("CONFIG_INVALID", "服务配置无效"),
    "authentication": ("AUTHENTICATION", "服务认证失败"),
    "insufficient_balance": ("INSUFFICIENT_BALANCE", "服务账户余额不足"),
    "invalid_request": ("INVALID_ARGUMENT", "服务拒绝了请求参数"),
    "rate_limited": ("RATE_LIMITED", "服务限流"),
    "content_sensitive": ("CONTENT_SENSITIVE", "出图内容未通过审核"),
    "no_image": ("NO_IMAGE", "服务没有生成可用图片"),
    "invalid_characters": ("INVALID_CHARACTERS", "旁白包含过多不受支持的字符"),
    "invalid_response": ("INVALID_RESPONSE", "服务响应结构无效"),
    "timeout": ("TIMEOUT", "服务请求超时"),
    "network": ("NETWORK", "服务连接失败"),
    "download_failed": ("DOWNLOAD_FAILED", "生成的图片下载失败"),
}


def _error_result(
    call: ToolCall,
    code: ToolErrorCode,
    message: str,
    *,
    retryable: bool = False,
    issues: list[ArgumentIssue] | None = None,
) -> ToolResult:
    error = ToolError(code=code, message=message, retryable=retryable, issues=issues)
    content = json.dumps({"error": error.model_dump(exclude_none=True)}, ensure_ascii=False)
    return {"tool_call_id": call.id, "is_error": True, "content": content}


def call_tool(
    tools: Mapping[str, ToolDefinition[Any, Any]], call: ToolCall, ctx: ExecutionContext,
) -> ToolResult:
    tool = tools.get(call.name)
    if tool is None:
        return _error_result(call, "TOOL_NOT_FOUND", "工具不存在")

    try:
        args = tool.input_model.model_validate_json(call.arguments_json)
    except ValidationError as exc:
        issues = [
            ArgumentIssue(path=list(item["loc"]), message=item["msg"])
            for item in exc.errors(include_input=False, include_url=False, include_context=False)
        ]
        return _error_result(call, "INVALID_ARGUMENT", "请根据字段错误修正参数", issues=issues)
    shot_count = len(ctx.storyboard.shots)
    if isinstance(args, ShotInput) and args.shot > shot_count:
        return _error_result(call, "INVALID_ARGUMENT", f"镜头编号必须在 1 到 {shot_count} 之间")

    try:
        raw_output = tool.handler(args, ctx)
    except (ImageToolError, TTSToolError) as exc:
        code, message = _PROVIDER_ERRORS.get(exc.code, ("UPSTREAM_ERROR", "上游服务调用失败"))
        return _error_result(call, code, message, retryable=exc.retryable)
    except RunPathError:
        return _error_result(call, "INVALID_RUN_PATH", "素材或产物路径不在当前运行目录内")
    except FFmpegError:
        return _error_result(call, "RENDER_FAILED", "视频渲染或成片校验失败")

    # 校验范围只包住返回值，handler 自己的异常照常向上传播。
    try:
        output = tool.output_model.model_validate(raw_output)
    except ValidationError:
        return _error_result(call, "INVALID_OUTPUT", "工具返回结果不符合 Output Schema")
    return {"tool_call_id": call.id, "is_error": False, "content": output.model_dump_json()}
