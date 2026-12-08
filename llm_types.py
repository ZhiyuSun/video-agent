"""Agent 和 runtime 共用的文本模型调用契约。"""

from collections.abc import Callable
from typing import Literal, TypedDict


class Message(TypedDict):
    role: Literal["system", "user", "assistant"]
    content: str


class ModelCallError(RuntimeError):
    """模型服务配置、请求或响应有误。"""


# 模型调用成功时返回正文，调用失败时可抛出 ModelCallError。
ModelCall = Callable[[list[Message]], str]
