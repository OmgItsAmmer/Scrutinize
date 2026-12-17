"""Tests for L-32 — an unpriced model must not bill at zero."""

from decimal import Decimal

from app.services.v5.cost_model import estimate_cost, estimate_cost_or_zero

USAGE = {"prompt_tokens": 1_000_000, "completion_tokens": 0, "cached_tokens": 0}


def test_unpriced_model_returns_unknown_not_free():
    """None means 'we do not know'; 0.0 would claim the call was free."""
    assert estimate_cost("claude-sonnet-5", USAGE) is None
    assert estimate_cost("qwen3.5:4b", USAGE) is None
    assert estimate_cost(None, USAGE) is None


def test_mini_is_not_shadowed_by_the_shorter_prefix():
    """Longest-prefix must be a property of the algorithm, not of dict order."""
    assert estimate_cost("gpt-4o-mini", USAGE) == Decimal("0.150")
    assert estimate_cost("gpt-4o", USAGE) == Decimal("2.500")


def test_exact_match_wins_over_prefix():
    assert estimate_cost("gpt-4", USAGE) == Decimal("30.000")


def test_provider_prefixed_names_are_normalized():
    assert estimate_cost("openai/gpt-4o-mini", USAGE) == Decimal("0.150")


def test_cached_tokens_are_billed_at_the_cached_rate():
    cost = estimate_cost(
        "gpt-4o-mini",
        {"prompt_tokens": 1_000_000, "completion_tokens": 0, "cached_tokens": 1_000_000},
    )
    assert cost == Decimal("0.075")


def test_accumulator_helper_treats_unknown_as_zero():
    """Running totals cannot express 'unknown'; the ERROR has already fired."""
    assert estimate_cost_or_zero("claude-sonnet-5", USAGE) == 0.0
    assert estimate_cost_or_zero("gpt-4o-mini", USAGE) == 0.15
