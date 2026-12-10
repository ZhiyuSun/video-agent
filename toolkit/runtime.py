"""同步工具调用的准备、执行、收尾及逐调用记录。"""

import hashlib
import json
from time import perf_counter
from typing import Any, Literal, TextIO

from pydantic import ValidationError

from toolkit.definition import (
    ArgumentIssue, ExecutionContext, ToolCall, ToolDefinition, ToolError, ToolErrorCode, ToolResult, ToolSchema,
)
from toolkit.registry import ToolSnapshot
from tools.ffmpeg import FFmpegError, FFmpegTimeout, RunPathError
from tools.image import ImageToolError
from tools.tts import TTSToolError

Phase = Literal["prepare", "execute"]
Status = Literal["rejected", "failed", "success"]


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


class _ToolFailure(Exception):
    def __init__(self, error: ToolError) -> None:
        super().__init__(error.code)
        self.error = error


class ToolRuntime:
    def __init__(self, disabled: set[str] | None = None) -> None:
        # 直接读取调用方持有的集合，旧快照也能即时停用。
        self.disabled = disabled if disabled is not None else set()

    def invoke(self, snapshot: ToolSnapshot, call: ToolCall, ctx: ExecutionContext) -> ToolResult:
        if snapshot.run_dir != ctx.run_dir:
            raise ValueError("工具快照和 ExecutionContext 必须使用同一个运行目录")

        # 先确认日志可打开，再允许 handler 执行付费或写入操作。
        with ctx.path("tool_calls.jsonl").open("a", encoding="utf-8") as log:
            started = perf_counter()
            stage: Phase = "prepare"
            tool = None
            try:
                try:
                    tool, args = self._prepare(snapshot, call, ctx)
                    stage = "execute"
                    outcome = self._execute(tool, args, ctx)
                except _ToolFailure as exc:
                    outcome = exc
                reply, error = self._finalize(call, tool, outcome)
            except BaseException as exc:
                # 编程异常和中断也留痕，只记录分类，随后原样抛出。
                try:
                    self._record(log, snapshot, call, stage, "failed", "UNEXPECTED_ERROR", started)
                except OSError:
                    exc.add_note("无法写入 tool_calls.jsonl")
                raise

            status: Status = "success"
            if error is not None:
                status = "rejected" if stage == "prepare" else "failed"
            self._record(log, snapshot, call, stage, status, error.code if error else None, started)
            return reply

    def _prepare(
        self, snapshot: ToolSnapshot, call: ToolCall, ctx: ExecutionContext,
    ) -> tuple[ToolDefinition[Any, Any], ToolSchema]:
        tool = snapshot.tools.get(call.name)
        if tool is None:
            raise _ToolFailure(ToolError(code="TOOL_NOT_FOUND", message="工具不存在"))
        if call.name in self.disabled:
            raise _ToolFailure(ToolError(code="TOOL_DISABLED", message="工具已停用"))

        try:
            args = tool.input_model.model_validate_json(
                call.arguments_json, context={"shot_count": len(ctx.storyboard.shots)},
            )
        except ValidationError as exc:
            errors = exc.errors(include_input=False, include_url=False, include_context=False)
            issues = [ArgumentIssue(path=list(item["loc"]), message=item["msg"]) for item in errors]
            message = "请根据字段错误修正参数"
            if len(errors) == 1 and errors[0]["type"] == "shot_out_of_range":
                message = errors[0]["msg"]
            raise _ToolFailure(ToolError(code="INVALID_ARGUMENT", message=message, issues=issues)) from None
        return tool, args

    @staticmethod
    def _execute(tool: ToolDefinition[Any, Any], args: ToolSchema, ctx: ExecutionContext) -> object:
        try:
            return tool.handler(args, ctx)
        except (ImageToolError, TTSToolError) as exc:
            code, message = _PROVIDER_ERRORS.get(exc.code, ("UPSTREAM_ERROR", "上游服务调用失败"))
            raise _ToolFailure(ToolError(code=code, message=message, retryable=exc.retryable)) from None
        except RunPathError:
            raise _ToolFailure(ToolError(code="INVALID_RUN_PATH", message="素材或产物路径不在当前运行目录内")) from None
        except FFmpegTimeout:
            raise _ToolFailure(ToolError(code="TIMEOUT", message="视频合成超时，可安全重试", retryable=True)) from None
        except FFmpegError:
            raise _ToolFailure(ToolError(code="RENDER_FAILED", message="视频渲染或成片校验失败")) from None

    @staticmethod
    def _finalize(
        call: ToolCall, tool: ToolDefinition[Any, Any] | None, outcome: object,
    ) -> tuple[ToolResult, ToolError | None]:
        if isinstance(outcome, _ToolFailure):
            error = outcome.error
        else:
            assert tool is not None
            try:
                output = tool.output_model.model_validate(outcome)
            except ValidationError:
                error = ToolError(code="INVALID_OUTPUT", message="工具返回结果不符合 Output Schema")
            else:
                return {"tool_call_id": call.id, "is_error": False, "content": output.model_dump_json()}, None
        content = json.dumps({"error": error.model_dump(exclude_none=True)}, ensure_ascii=False)
        return {"tool_call_id": call.id, "is_error": True, "content": content}, error

    @staticmethod
    def _record(
        log: TextIO,
        snapshot: ToolSnapshot,
        call: ToolCall,
        stage: Phase,
        status: Status,
        error_code: str | None,
        started: float,
    ) -> None:
        tool = snapshot.tools.get(call.name)
        record = {
            "tool_call_id": call.id,
            "name": call.name,
            "version": tool.version if tool else None,
            "stage": stage,
            "status": status,
            "error_code": error_code,
            "elapsed_ms": (perf_counter() - started) * 1000,
            "arguments_sha256": hashlib.sha256(call.arguments_json.encode("utf-8", errors="surrogatepass")).hexdigest(),
        }
        log.write(json.dumps(record, ensure_ascii=True) + "\n")
        log.flush()
