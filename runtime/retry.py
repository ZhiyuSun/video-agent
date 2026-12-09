"""为单轮模型调用执行有界重试。"""

from collections.abc import Callable
from dataclasses import dataclass, field
from math import isfinite
from time import monotonic, sleep as time_sleep
from typing import TypeVar

from llm_types import ModelCallError, ModelCallErrorCode


T = TypeVar("T")


@dataclass
class TransportAttempts:
    attempt_count: int = 0
    error_codes: list[ModelCallErrorCode | None] = field(default_factory=list)
    wait_seconds: float = 0.0


def call_with_retry(
    op: Callable[[], T],
    *,
    max_attempts: int,
    base_delay: float,
    max_delay: float,
    total_deadline: float | None = None,
    deadline: float | None = None,
    sleep: Callable[[float], None] = time_sleep,
    clock: Callable[[], float] = monotonic,
    stats: TransportAttempts | None = None,
) -> T:
    """执行同步操作。总时限约束后续重试，操作本身负责设置调用超时。"""
    if type(max_attempts) is not int or max_attempts < 1:
        raise ValueError("max_attempts 必须是正整数")
    if not all(isfinite(value) and value >= 0 for value in (base_delay, max_delay)):
        raise ValueError("等待时间必须是有限的非负数")
    if deadline is None:
        if total_deadline is None or not isfinite(total_deadline) or total_deadline <= 0:
            raise ValueError("total_deadline 必须是有限的正数")
        deadline = clock() + total_deadline
    elif total_deadline is not None or not isfinite(deadline):
        raise ValueError("deadline 必须是有限值，且不能与 total_deadline 同时指定")

    stats = stats if stats is not None else TransportAttempts()
    if clock() >= deadline:
        raise ModelCallError("模型调用已达到传输总时限", code="timeout", retryable=False)
    backoff = min(base_delay, max_delay)
    for attempt in range(1, max_attempts + 1):
        stats.attempt_count += 1
        try:
            result = op()
        except ModelCallError as exc:
            stats.error_codes.append(exc.code)
            if not exc.retryable or attempt == max_attempts:
                raise

            delay = backoff if exc.retry_after is None else exc.retry_after
            before_sleep = clock()
            if delay > max_delay or delay >= deadline - before_sleep:
                raise
            if delay > 0:
                sleep(delay)
                after_sleep = clock()
                stats.wait_seconds += after_sleep - before_sleep
                if after_sleep >= deadline:
                    raise
            backoff = min(backoff * 2, max_delay)
        else:
            stats.error_codes.append(None)
            return result
