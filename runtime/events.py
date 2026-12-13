"""将一次运行的阶段事件追加到 JSON Lines 日志。"""

import json
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Literal, TextIO

from .redaction import redact_text_values, run_redactor


EventType = Literal[
    "run.started", "round.started", "round.finished", "run.completed", "run.failed",
    "asr.cache_hit", "asr.resumed", "asr.started",
]


class RunEventLog:
    def __init__(self, stream: TextIO, run_id: str, *, start_seq: int = 0) -> None:
        self._stream = stream
        self._run_id = run_id
        self._seq = start_seq
        self._redact = run_redactor()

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
            "data": redact_text_values(data, lambda text: self._redact(redact(text))),
        }
        self._stream.write(json.dumps(event, ensure_ascii=False) + "\n")
        self._stream.flush()
        self._seq += 1
