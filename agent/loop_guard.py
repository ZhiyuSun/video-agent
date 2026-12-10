"""审片循环的轮次预算、动作去重和终止状态。"""

from collections import Counter
from typing import Literal

ReviewAction = Literal["rewrite_narration", "rewrite_visual"]
StopReason = Literal["passed", "max_rounds", "repeated_action", "model_error", "approval_required"]


class LoopGuard:
    MAX_ROUNDS = 4
    ACTION_LIMIT = 2

    def __init__(self) -> None:
        self._rounds = 0
        self._actions: Counter[tuple[ReviewAction, int]] = Counter()
        self._stop_reason: StopReason | None = None

    @property
    def stop_reason(self) -> StopReason | None:
        return self._stop_reason

    def stop(self, reason: StopReason) -> None:
        if self._stop_reason is None:
            self._stop_reason = reason

    def start_round(self) -> int | None:
        if self.stop_reason is not None:
            return None
        if self._rounds >= self.MAX_ROUNDS:
            self.stop("max_rounds")
            return None
        self._rounds += 1
        return self._rounds

    def allow_action(self, action: ReviewAction, shot: int) -> bool:
        if self.stop_reason is not None:
            return False
        fingerprint = (action, shot)
        if self._actions[fingerprint] >= self.ACTION_LIMIT:
            self.stop("repeated_action")
            return False
        self._actions[fingerprint] += 1
        return True
