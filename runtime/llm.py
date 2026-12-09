"""OpenAI 兼容的 Chat Completions 客户端。"""

import os
from collections.abc import Callable
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from math import isfinite
from time import monotonic, sleep
from typing import Literal, cast

from openai import (
    APIConnectionError, APIError, APIResponseValidationError, APIStatusError, APITimeoutError, OpenAI,
)
from openai.types.chat import ChatCompletion, ChatCompletionMessageParam
from openai.types.chat.chat_completion import Choice

from llm_types import Message, ModelCallError as ModelCallError, ModelCallErrorCode

from .retry import TransportAttempts, call_with_retry


_MAX_ATTEMPTS = 3
_BASE_DELAY = 1.0
_MAX_DELAY = 8.0
CALL_TIMEOUT_SECONDS = 60.0

_HTTP_ERROR_POLICIES: dict[int, tuple[ModelCallErrorCode, bool]] = {
    400: ("invalid_request", False),  # 请求格式或参数有误，需要修改请求。
    401: ("authentication", False),  # 需要更换密钥或修正权限。
    402: ("insufficient_balance", False),  # 需要恢复账户余额。
    403: ("authentication", False),
    408: ("timeout", True),  # 请求或网关超时可能是暂时的。
    422: ("invalid_request", False),
    429: ("rate_limited", True),  # 等待后速率或并发配额可能恢复。
    504: ("timeout", True),
}


class OpenAIChatModel:
    """为一次运行保存模型配置，并提供符合 ModelCall 的调用入口。"""

    def __init__(
        self,
        *,
        thinking: Literal["enabled", "disabled"] | None = None,
        config: dict[str, str] | None = None,
    ) -> None:
        self._config = config.copy() if config is not None else {
            name: os.environ.get(name, "").strip()
            for name in ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL")
        }
        self.model = self._config["LLM_MODEL"] or None
        self.request_parameters = {"thinking": {"type": thinking} if thinking is not None else None}
        self.last_transport = TransportAttempts()
        self.last_served_model: str | None = None

    def __call__(self, messages: list[Message], *, deadline: float | None = None) -> str:
        self.last_transport = TransportAttempts()
        self.last_served_model = None
        if deadline is None:
            deadline = monotonic() + CALL_TIMEOUT_SECONDS
        base_url = _validate_config(self._config)
        extra_body = self.request_parameters if self.request_parameters["thinking"] is not None else None

        # 重试统一由 runtime 控制，避免 SDK 重试叠加、绕过预算和日志。
        with OpenAI(base_url=base_url, api_key=self._config["LLM_API_KEY"], max_retries=0) as client:
            def request() -> tuple[str, str]:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise ModelCallError("模型调用已达到传输总时限", code="timeout", retryable=False)
                result = _complete(client, messages, self._config["LLM_MODEL"], extra_body, remaining, self.redact)
                if monotonic() >= deadline:
                    raise ModelCallError("模型响应超过传输总时限", code="timeout", retryable=False)
                return result

            content, self.last_served_model = call_with_retry(
                request,
                max_attempts=_MAX_ATTEMPTS,
                base_delay=_BASE_DELAY,
                max_delay=_MAX_DELAY,
                deadline=deadline,
                sleep=sleep,
                clock=monotonic,
                stats=self.last_transport,
            )
            return content

    def redact(self, text: str) -> str:
        api_key = self._config["LLM_API_KEY"]
        return text.replace(api_key, "[已隐藏]") if api_key else text


def call_model(messages: list[Message]) -> str:
    """发送聊天消息并返回首条回复的正文。"""
    return OpenAIChatModel()(messages)


def _validate_config(config: dict[str, str]) -> str:
    missing = [name for name, value in config.items() if not value]
    if missing:
        # 配置缺失需要调用方补齐。
        raise ModelCallError(f"缺少环境变量：{', '.join(missing)}", code="config_missing", retryable=False)

    base_url = config["LLM_BASE_URL"].rstrip("/")
    if not base_url.startswith(("https://", "http://")):
        # 配置无效需要调用方修正地址。
        raise ModelCallError("LLM_BASE_URL 必须是 HTTP 或 HTTPS 接口地址", code="config_invalid", retryable=False)
    return base_url


def _retry_after_seconds(value: str | None, *, milliseconds: str | None = None) -> float | None:
    if milliseconds is not None:
        try:
            seconds = float(milliseconds) / 1000
        except ValueError:
            pass
        else:
            if isfinite(seconds) and seconds >= 0:
                return seconds
    if value is None:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            date = parsedate_to_datetime(value)
        except (ValueError, OverflowError):
            return None
        date = date if date.tzinfo is not None else date.replace(tzinfo=timezone.utc)
        return max(0.0, (date - datetime.now(timezone.utc)).total_seconds())
    return seconds if isfinite(seconds) and seconds >= 0 else None


def _classify_api_error(exc: APIError, redact: Callable[[str], str]) -> ModelCallError:
    # SDK 的超时是连接错误的子类。暂时超时允许重试。
    if isinstance(exc, APITimeoutError):
        return ModelCallError("模型接口请求超时", code="timeout", retryable=True)
    # 连接故障可能自行恢复。
    if isinstance(exc, APIConnectionError):
        return ModelCallError("模型接口连接失败", code="network", retryable=True)
    # 结构与客户端契约不符，重复发送同一请求不能可靠解决。
    if isinstance(exc, APIResponseValidationError):
        return ModelCallError(
            "模型接口响应结构异常", code="invalid_response", retryable=False, status_code=exc.status_code,
        )
    if isinstance(exc, APIStatusError):
        status = exc.status_code
        code: ModelCallErrorCode
        if status in _HTTP_ERROR_POLICIES:
            code, retryable = _HTTP_ERROR_POLICIES[status]
        elif 500 <= status < 600:
            code, retryable = "overloaded", True  # 服务端故障或繁忙可能缓解。
        else:
            code, retryable = "invalid_request", False  # 其余 HTTP 错误无暂态信号。
        message = f"模型接口返回 HTTP {status}"
        detail = exc.body.get("message") if isinstance(exc.body, dict) else None
        if isinstance(detail, str) and detail.strip():
            message = f"{message}：{redact(detail.strip())}"
        headers = exc.response.headers
        retry_after = (
            _retry_after_seconds(headers.get("Retry-After"), milliseconds=headers.get("retry-after-ms"))
            if retryable else None
        )
        return ModelCallError(message, code=code, retryable=retryable, status_code=status, retry_after=retry_after)

    # 无法确认是暂态故障，直接报告 SDK 异常。
    return ModelCallError("模型接口调用失败", code="api_error", retryable=False)


def _complete(
    client: OpenAI,
    messages: list[Message],
    model: str,
    extra_body: dict[str, object] | None,
    timeout: float,
    redact: Callable[[str], str],
) -> tuple[str, str]:
    try:
        completion = client.chat.completions.create(
            model=model,
            # 共享的文本消息符合 SDK 的聊天消息格式，cast 只供类型检查。
            messages=cast("list[ChatCompletionMessageParam]", messages),
            extra_body=extra_body,
            timeout=timeout,
        )
    except APIError as exc:
        raise _classify_api_error(exc, redact) from None

    choices = getattr(completion, "choices", None)
    if not isinstance(completion, ChatCompletion) or not isinstance(choices, list) or not choices:
        raise ModelCallError("模型接口响应缺少 choices[0]", code="invalid_response", retryable=False)
    choice = choices[0]
    finish_reason = getattr(choice, "finish_reason", None)
    if not isinstance(choice, Choice) or not isinstance(finish_reason, str):
        raise ModelCallError("模型接口响应的 choices[0] 结构异常", code="invalid_response", retryable=False)
    if finish_reason == "length":
        # 请求的生成长度预算不变，重复调用无法可靠解决截断。
        raise ModelCallError("模型输出被长度限制截断（finish_reason=length）", code="truncated", retryable=False)

    message = getattr(choice, "message", None)
    if message is None:
        raise ModelCallError("模型接口响应缺少 choices[0].message", code="invalid_response", retryable=False)
    content = getattr(message, "content", None)
    if not isinstance(content, str):
        raise ModelCallError(
            "模型接口响应的 choices[0].message.content 必须是字符串", code="invalid_response", retryable=False,
        )
    # 空字符串和纯空白交给 agent 校验，并按已有的 JSON 修复流程记录。
    reported_model = getattr(completion, "model", None)
    return content, reported_model.strip() if isinstance(reported_model, str) and reported_model.strip() else model
