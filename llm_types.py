"""Agent 和 runtime 共用的文本模型调用契约。"""

from collections.abc import Callable
from typing import Literal, TypedDict


class Message(TypedDict):
    role: Literal["system", "user", "assistant"]
    content: str


ModelCall = Callable[[list[Message]], str]
