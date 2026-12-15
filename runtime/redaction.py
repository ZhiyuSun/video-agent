"""运行记录的已知密钥脱敏。"""

import os
import re
from collections.abc import Callable


def secret_redactor(*secrets: str) -> Callable[[str], str]:
    # 长密钥优先，用一次匹配处理相互包含的密钥。
    values = sorted({secret for secret in secrets if secret}, key=len, reverse=True)
    if not values:
        return str
    pattern = re.compile("|".join(map(re.escape, values)))
    return lambda text: pattern.sub("[已隐藏]", text)


def run_redactor() -> Callable[[str], str]:
    return secret_redactor(*(os.environ.get(name, "").strip() for name in ("MINIMAX_API_KEY", "LLM_API_KEY", "LLM_FALLBACK_API_KEY")))


def redact_text_values(value: object, redact: Callable[[str], str]) -> object:
    # 先脱敏再编码 JSON，密钥中有引号或反斜杠时也能匹配。
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {key: redact_text_values(item, redact) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_text_values(item, redact) for item in value]
    return value
