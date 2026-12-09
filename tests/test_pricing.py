"""验证 UTC 计价档位以及未知成本的汇总口径。"""

import unittest
from datetime import datetime, timezone

from runtime.pricing import AttemptBilling, CostTotal, TokenUsage, estimate_cost_usd


class PricingTest(unittest.TestCase):
    def test_documented_legacy_vision_model_uses_flash_rates(self):
        stamp = datetime(2026, 12, 7, tzinfo=timezone.utc)
        usage = TokenUsage(40, 60, 20, 5)
        self.assertEqual(estimate_cost_usd("deepseek-v4-flash-vision-exp", usage, requested_at=stamp), 0.00002112)
        self.assertIsNone(estimate_cost_usd("deepseek-v4-flash-vision-fast", usage, requested_at=stamp))

    def test_flash_uses_separate_cache_rates_at_utc_boundary(self):
        usage = TokenUsage(hit=1_000_000, miss=2_000_000, output=3_000_000, reasoning=1_000_000)
        for weekday, hour, minute, expected in [(7, 0, 59, 2.103), (7, 1, 0, 4.206), (12, 1, 0, 2.103)]:
            with self.subTest(day=weekday, hour=hour):
                stamp = datetime(2026, 12, weekday, hour, minute, tzinfo=timezone.utc)
                self.assertEqual(estimate_cost_usd("deepseek-flash", usage, requested_at=stamp), expected)

    def test_unknown_cost_is_counted_separately_from_known_zero(self):
        stamp = datetime(2026, 12, 7, tzinfo=timezone.utc)
        zero_usage = TokenUsage(0, 0, 0, None)
        unknown_model = estimate_cost_usd("unpriced-model", zero_usage, requested_at=stamp)
        known_zero = estimate_cost_usd("deepseek-flash", zero_usage, requested_at=stamp)
        self.assertIsNone(unknown_model)
        self.assertEqual(known_zero, 0)
        attempts = [
            AttemptBilling(stamp.isoformat(), "unpriced-model", zero_usage, unknown_model),
            AttemptBilling(stamp.isoformat(), "deepseek-flash", zero_usage, known_zero),
        ]
        self.assertEqual(CostTotal.from_attempts(attempts), CostTotal(known_cost_usd=0, unknown_cost_calls=1))
