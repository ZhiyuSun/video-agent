"""按发出请求时的 UTC 档位估算文本模型费用。"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from math import fsum


@dataclass(frozen=True)
class TokenUsage:
    hit: int | None
    miss: int | None
    output: int | None
    reasoning: int | None

    @classmethod
    def combine(cls, values: Iterable["TokenUsage"]) -> "TokenUsage | None":
        values = list(values)
        if not values:
            return None

        def subtotal(counts: Iterable[int | None]) -> int | None:
            known = [count for count in counts if count is not None]
            return sum(known) if known else None

        return cls(
            hit=subtotal(usage.hit for usage in values),
            miss=subtotal(usage.miss for usage in values),
            output=subtotal(usage.output for usage in values),
            reasoning=subtotal(usage.reasoning for usage in values),
        )


@dataclass(frozen=True)
class AttemptBilling:
    requested_at_utc: str
    model: str
    usage: TokenUsage | None
    cost_usd: float | None


@dataclass(frozen=True)
class CostTotal:
    known_cost_usd: float
    unknown_cost_calls: int

    @classmethod
    def from_attempts(cls, attempts: list[AttemptBilling]) -> "CostTotal":
        known = [attempt.cost_usd for attempt in attempts if attempt.cost_usd is not None]
        return cls(_sum_usd(known), len(attempts) - len(known))

    @classmethod
    def combine(cls, totals: Iterable["CostTotal"]) -> "CostTotal":
        totals = list(totals)
        return cls(_sum_usd(total.known_cost_usd for total in totals), sum(total.unknown_cost_calls for total in totals))


@dataclass(frozen=True)
class CostBreakdown:
    total: CostTotal
    first_round: CostTotal
    repair_rounds: CostTotal


# 2026-12-09 查阅 https://api-docs.deepseek.com/quick_start/pricing/
# 低峰期每百万 token 的美元价格，依次为缓存命中、未命中和输出。
_FLASH = Decimal("0.003"), Decimal("0.15"), Decimal("0.6")
_OFF_PEAK_RATES = {
    "deepseek-flash": _FLASH,
    "deepseek-v4-flash": _FLASH,
    "deepseek-v4-flash-vision-fast": _FLASH,
    "deepseek-v4-pro": (Decimal("0.022"), Decimal("0.66"), Decimal("1.98")),
}


def _sum_usd(costs: Iterable[float]) -> float:
    # 当前价格表最小计价单位是十亿分之一美元，消除浮点求和尾数。
    return round(fsum(costs), 9)


def estimate_cost_usd(model: str, usage: TokenUsage | None, *, requested_at: datetime) -> float | None:
    rates = _OFF_PEAK_RATES.get(model)
    if rates is None or usage is None or usage.hit is None or usage.miss is None or usage.output is None:
        return None

    utc = requested_at.astimezone(timezone.utc)
    # 仅按星期和时段判断，暂不维护中国法定节假日历。
    peak = utc.weekday() < 5 and (1 <= utc.hour < 4 or 6 <= utc.hour < 10)
    hit_rate, miss_rate, output_rate = rates
    # reasoning 已包含在 output 中。
    cost = (usage.hit * hit_rate + usage.miss * miss_rate + usage.output * output_rate) / 1_000_000
    return float(cost * 2 if peak else cost)
