"""Agent 和 runtime 共用的模型调用契约。"""

from collections.abc import Callable
from typing import Literal, TypedDict


ModelCallErrorCode = Literal[
    "config_missing",
    "config_invalid",
    "authentication",
    "insufficient_balance",
    "invalid_request",
    "rate_limited",
    "overloaded",
    "timeout",
    "network",
    "truncated",
    "invalid_response",
    "api_error",
]


class TextBlock(TypedDict):
    type: Literal["text"]
    text: str


class ImageURL(TypedDict):
    url: str


class ImageBlock(TypedDict):
    type: Literal["image_url"]
    image_url: ImageURL


ContentBlock = TextBlock | ImageBlock


class Message(TypedDict):
    role: Literal["system", "user", "assistant"]
    content: str | list[ContentBlock]


class ModelCallError(RuntimeError):
    """模型服务配置、请求或响应有误。"""

    def __init__(
        self,
        message: str,
        *,
        code: ModelCallErrorCode,
        retryable: bool,
        status_code: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.status_code = status_code
        self.retry_after = retry_after


# 模型调用成功时返回正文，调用失败时可抛出 ModelCallError。
ModelCall = Callable[[list[Message]], str]
