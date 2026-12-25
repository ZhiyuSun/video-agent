"""同步工具调用的准备、执行、收尾及逐调用记录。"""

import hashlib
import json
import os
from collections.abc import Callable
from functools import partial
from time import perf_counter
from typing import Any
from uuid import uuid4

from pydantic import ValidationError

from toolkit.audit import append_audit, open_audit, paid_calls_used
from toolkit.definition import (
    ArgumentIssue, RunContext, ToolCall, ToolDefinition, ToolError, ToolErrorCode, ToolExecutionError, ToolResult, ToolSchema,
)
from toolkit.registry import ToolSnapshot
from toolkit.sandbox import DiagramError, DiagramTimeout
from tools.ffmpeg import FFmpegError, FFmpegTimeout, RunPathError
from tools.image import ImageToolError
from tools.minimax import is_explicit_rate_limit
from tools.tts import TTSToolError, VoiceTaskError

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
    "voice_task_unknown": ("VOICE_TASK_UNKNOWN", "提交结果未知，请核实供应商账单和任务后再决定是否重提"),
    "voice_task_mismatch": ("VOICE_TASK_MISMATCH", "请使用提交时的分镜和 MiniMax 站点恢复配音任务"),
    "voice_task_failed": ("VOICE_TASK_FAILED", "供应商报告配音任务失败"),
    "voice_task_expired": ("VOICE_TASK_EXPIRED", "远端配音产物已过期"),
}

# 这些错误表示请求没有进入生成。超时、断网、未知响应和下载失败都可能已计费。
_NO_CHARGE_ERRORS = frozenset({
    "CONFIG_MISSING", "CONFIG_INVALID", "AUTHENTICATION", "INSUFFICIENT_BALANCE", "INVALID_ARGUMENT",
    "RATE_LIMITED", "CONTENT_SENSITIVE", "INVALID_CHARACTERS",
})


class _ToolFailure(Exception):
    def __init__(self, error: ToolError, *, no_charge: bool = False) -> None:
        super().__init__(error.code)
        self.error = error
        self.no_charge = no_charge


class ToolRuntime:
    def __init__(
        self, disabled: set[str] | None = None, *,
        paid_call_limit: int | None = None, approved_by: str | None = None,
    ) -> None:
        if paid_call_limit is not None and (type(paid_call_limit) is not int or paid_call_limit < 0):
            raise ValueError("付费调用上限必须是非负整数")
        # 直接读取调用方持有的集合，旧快照也能即时停用。
        self.disabled = disabled if disabled is not None else set()
        self.paid_call_limit = paid_call_limit
        self.approved_by = approved_by

    def invoke(self, snapshot: ToolSnapshot, call: ToolCall, ctx: RunContext) -> ToolResult:
        if snapshot.run_dir != ctx.run_dir:
            raise ValueError("工具快照和 ExecutionContext 必须使用同一个运行目录")

        with open_audit(ctx.path("tool_calls.jsonl")) as log:
            started = perf_counter()
            tool = snapshot.tools.get(call.name)
            paid = tool is not None and tool.risk == "paid"
            limit = ctx.default_paid_call_limit if self.paid_call_limit is None else self.paid_call_limit
            common = {
                "invocation_id": uuid4().hex,
                "tool_call_id": call.id,
                "name": call.name,
                "version": tool.version if tool else None,
                "risk": tool.risk if tool else None,
                "arguments_sha256": hashlib.sha256(
                    call.arguments_json.encode("utf-8", errors="surrogatepass"),
                ).hexdigest(),
            }
            stage = "prepare"
            used = None
            reserved = False
            released = False
            decision_written = False

            def write_decision(decision: str, reason: str, code: str | None = None) -> None:
                append_audit(log, dict(
                    common, type="decision", stage="prepare", decision=decision, reason=reason,
                    error_code=code, paid_calls_used=used, paid_call_limit=limit,
                    limit_source="default" if self.paid_call_limit is None else "operator_override",
                    approved_by=self.approved_by, paid_slot_reserved=reserved,
                    elapsed_ms=(perf_counter() - started) * 1000,
                ), reserve_paid_slot=reserved)

            def write_execution(status: str, code: str | None) -> None:
                append_audit(log, dict(
                    common, type="execution", stage=stage, status=status, error_code=code,
                    paid_slot_released=released, elapsed_ms=(perf_counter() - started) * 1000,
                ))

            try:
                try:
                    args = self._prepare(tool, call, ctx)
                    assert tool is not None
                    resumed = tool.resume_handler(args, ctx) if tool.resume_handler is not None else None
                    cached = None
                    if resumed is None and paid and tool.cached_handler is not None:
                        cached = tool.cached_handler(args, ctx)
                    if paid:
                        used = paid_calls_used(log)
                        if resumed is None and cached is None and used >= limit:
                            raise _ToolFailure(ToolError(
                                code="APPROVAL_REQUIRED", message=f"已用 {used}/{limit} 次付费调用，需要操作员提高上限",
                            ))
                except _ToolFailure as exc:
                    code = exc.error.code
                    if code == "APPROVAL_REQUIRED":
                        write_decision("confirm", "paid_limit_reached", code)
                    else:
                        write_decision("deny", code.lower(), code)
                    decision_written = True
                    outcome = exc
                else:
                    reserved = paid and resumed is None and cached is None
                    reason = "paid_budget_available" if reserved else "non_paid_tool"
                    if cached is not None:
                        reason = "cache_hit"
                    if resumed is not None:
                        reason = "resume_existing_task"
                    write_decision("allow", reason)
                    decision_written = True
                    stage = "execute"
                    handler = resumed or cached or partial(tool.handler, args, ctx)
                    try:
                        outcome = self._execute(tool, handler)
                    except _ToolFailure as exc:
                        released = reserved and exc.no_charge
                        outcome = exc
                reply, error = self._finalize(call, tool, outcome)
            except BaseException as exc:
                # 编程异常和中断也留痕，只记录分类，随后原样抛出。
                try:
                    if not decision_written and not reserved:
                        write_decision("deny", "unexpected_error", "UNEXPECTED_ERROR")
                    write_execution("failed", "UNEXPECTED_ERROR")
                except OSError:
                    exc.add_note("无法写入 tool_calls.jsonl")
                raise

            status = "skipped" if stage == "prepare" else "failed" if error is not None else "success"
            write_execution(status, error.code if error else None)
            return reply

    def _prepare(
        self, tool: ToolDefinition[Any, Any, Any] | None, call: ToolCall, ctx: RunContext,
    ) -> ToolSchema:
        if tool is None:
            raise _ToolFailure(ToolError(code="TOOL_NOT_FOUND", message="工具不存在"))
        disabled_in_env = {name.strip() for name in os.environ.get("VIDEO_AGENT_DISABLED_TOOLS", "").split(",")}
        if call.name in self.disabled or call.name in disabled_in_env:
            raise _ToolFailure(ToolError(code="TOOL_DISABLED", message="工具已停用"))

        try:
            args = tool.input_model.model_validate_json(
                call.arguments_json, context=ctx.validation_context(),
            )
        except ValidationError as exc:
            errors = exc.errors(include_input=False, include_url=False, include_context=False)
            issues = [ArgumentIssue(path=list(item["loc"]), message=item["msg"]) for item in errors]
            message = "请根据字段错误修正参数"
            if len(errors) == 1 and errors[0]["type"] == "shot_out_of_range":
                message = errors[0]["msg"]
            raise _ToolFailure(ToolError(code="INVALID_ARGUMENT", message=message, issues=issues)) from None
        return args

    @staticmethod
    def _execute(tool: ToolDefinition[Any, Any, Any], handler: Callable[[], object]) -> object:
        try:
            return handler()
        except ToolExecutionError as exc:
            error = exc.error
            if tool.risk == "paid":
                error = error.model_copy(update={"retryable": False})
            raise _ToolFailure(error) from None
        except (ImageToolError, TTSToolError) as exc:
            code, message = _PROVIDER_ERRORS.get(exc.code, ("UPSTREAM_ERROR", "上游服务调用失败"))
            # 付费工具只认供应商明确拒绝的业务限流，不能凭异常自报可重试。
            retryable = is_explicit_rate_limit(exc) if tool.risk == "paid" else exc.retryable
            raise _ToolFailure(
                ToolError(code=code, message=message, retryable=retryable),
                no_charge=code in _NO_CHARGE_ERRORS and not isinstance(exc, VoiceTaskError),
            ) from None
        except RunPathError:
            raise _ToolFailure(
                ToolError(code="INVALID_RUN_PATH", message="素材或产物路径不在当前运行目录内"), no_charge=True,
            ) from None
        except FFmpegTimeout:
            raise _ToolFailure(ToolError(
                code="TIMEOUT", message="视频合成超时", retryable=tool.risk != "paid",
            )) from None
        except FFmpegError:
            raise _ToolFailure(ToolError(code="RENDER_FAILED", message="视频渲染或成片校验失败")) from None
        except DiagramTimeout as exc:
            raise _ToolFailure(ToolError(code="TIMEOUT", message=str(exc), retryable=tool.risk != "paid")) from None
        except DiagramError as exc:
            raise _ToolFailure(ToolError(code="DIAGRAM_FAILED", message=str(exc))) from None

    @staticmethod
    def _finalize(
        call: ToolCall, tool: ToolDefinition[Any, Any, Any] | None, outcome: object,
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
