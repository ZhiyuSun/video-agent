"""将一次运行的阶段事件追加到 JSON Lines 日志。"""

import json
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Literal, TextIO


EventType = Literal["run.started", "round.started", "round.finished", "run.completed", "run.failed"]


def redact_text_values(value: object, redact: Callable[[str], str]) -> object:
    # 在 JSON 编码前脱敏，避免密钥中的特殊字符转义后无法匹配。
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {key: redact_text_values(item, redact) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_text_values(item, redact) for item in value]
    return value


class RunEventLog:
    def __init__(self, stream: TextIO, run_id: str) -> None:
        self._stream = stream
        self._run_id = run_id
        self._seq = 0

    def append(
        self,
        event_type: EventType,
        data: dict[str, object],
        *,
        redact: Callable[[str], str] = str,
    ) -> None:
        event = {
            "run_id": self._run_id,
            "seq": self._seq,
            "ts": datetime.now(timezone.utc).isoformat(),
            "type": event_type,
            "data": redact_text_values(data, redact),
        }
        self._stream.write(json.dumps(event, ensure_ascii=False) + "\n")
        self._stream.flush()
        self._seq += 1
