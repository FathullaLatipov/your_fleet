from types import SimpleNamespace

import pytest

from voice_service.brain import add_usage, usage_cost_usd


def test_usage_is_summed_over_tool_rounds_and_priced():
    total = {}
    add_usage(
        total, SimpleNamespace(input_tokens=10, output_tokens=5, cache_read_input_tokens=None)
    )
    add_usage(total, SimpleNamespace(input_tokens=2, output_tokens=1, cache_read_input_tokens=1000))
    assert total["input_tokens"] == 12 and total["output_tokens"] == 6
    assert total["cache_read_input_tokens"] == 1000
    cost = usage_cost_usd("claude-sonnet-5-5", total)
    assert cost == pytest.approx((12 * 2 + 1000 * 0.10 + 6 * 10) / 1e6)
    assert usage_cost_usd("unknown-model", total) is None
