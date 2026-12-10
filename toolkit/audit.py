"""同一 run 的工具审计与付费次数账本。"""

import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TextIO

from runtime.redaction import redact_text_values, run_redactor


@contextmanager
def open_audit(path: Path) -> Iterator[TextIO]:
    # 对账、放行和执行串行化，两个进程不能同时拿到最后一个名额。
    with path.open("a+", encoding="utf-8") as log:
        if os.name == "nt":
            import msvcrt

            log.seek(0)
            msvcrt.locking(log.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(log, fcntl.LOCK_EX)
        yield log  # 关闭文件时由系统释放锁，进程退出时也会释放。


def paid_calls_used(log: TextIO) -> int:
    log.seek(0)
    used = 0
    for line in log:
        row = json.loads(line)
        used += int(row.get("paid_slot_reserved") is True) - int(row.get("paid_slot_released") is True)
        if used < 0:
            raise ValueError("工具审计中的付费计数无效")
    return used


def append_audit(log: TextIO, record: dict, *, reserve_paid_slot: bool = False) -> None:
    safe = redact_text_values(record, run_redactor())
    log.write(json.dumps(safe, ensure_ascii=True) + "\n")
    log.flush()
    if reserve_paid_slot:
        # 先落盘再调用供应商。进程中断后保留占用，避免未知结果被当成免费。
        os.fsync(log.fileno())
