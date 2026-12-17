import logging
from decimal import Decimal

logger = logging.getLogger(__name__)

# Prices per 1M tokens in USD
LLM_PRICES = {
    "gpt-4o-mini": {
        "input": 0.150,
        "cached_input": 0.075,
        "output": 0.600,
    },
    "gpt-4o": {
        "input": 2.500,
        "cached_input": 1.250,
        "output": 10.000,
    },
    "gpt-4-turbo": {
        "input": 10.000,
        "cached_input": 5.000,
        "output": 30.000,
    },
    "gpt-4": {
        "input": 30.000,
        "cached_input": 15.000,
        "output": 60.000,
    },
    "gpt-3.5-turbo": {
        "input": 0.500,
        "cached_input": 0.250,
        "output": 1.500,
    },
    "text-embedding-3-small": {
        "input": 0.020,
        "cached_input": 0.020,
        "output": 0.0,
    },
    "text-embedding-3-large": {
        "input": 0.130,
        "cached_input": 0.130,
        "output": 0.0,
    },
    "text-embedding-ada-002": {
        "input": 0.100,
        "cached_input": 0.100,
        "output": 0.0,
    },
}

# Counter of calls billed at an unknown rate, exported for monitoring. A rising
# value means the price table has drifted behind the models actually in use and
# revenue is being under-reported.
unpriced_model_calls = 0


def estimate_cost(model: str | None, usage: dict) -> Decimal | None:
    """Estimate the cost of a model invocation, or None if the model is unpriced.

    None and Decimal("0.0") are deliberately different answers: None means the
    price is *unknown*, zero means the call was *free*. Conflating them is how a
    pricing model quietly drifts away from reality — every self-hosted or
    non-OpenAI model would bill at zero and nobody would notice.
    """
    global unpriced_model_calls

    if not model:
        return None

    prompt_tokens = usage.get("prompt_tokens", 0) or 0
    completion_tokens = usage.get("completion_tokens", 0) or 0
    cached_tokens = usage.get("cached_tokens", 0) or 0

    # Normalize model name for lookup
    clean_model = model.split("/")[-1].lower()

    # Exact match first, then longest matching prefix. Longest-first makes
    # "gpt-4o-mini" winning over "gpt-4o" a property of the algorithm rather
    # than of dict insertion order.
    price_info = LLM_PRICES.get(clean_model) or next(
        (
            prices
            for pattern, prices in sorted(LLM_PRICES.items(), key=lambda kv: -len(kv[0]))
            if clean_model.startswith(pattern)
        ),
        None,
    )

    if not price_info:
        unpriced_model_calls += 1
        logger.error(
            "No price is configured for model '%s'; cost recorded as unknown. "
            "Add it to LLM_PRICES or billing will under-report.",
            model,
        )
        return None

    # Calculate uncached input vs cached input
    uncached_input = max(0, prompt_tokens - cached_tokens)

    input_cost = Decimal(str(uncached_input)) * Decimal(str(price_info["input"]))
    cached_cost = Decimal(str(cached_tokens)) * Decimal(str(price_info["cached_input"]))
    output_cost = Decimal(str(completion_tokens)) * Decimal(str(price_info["output"]))

    total_cost = (input_cost + cached_cost + output_cost) / Decimal("1000000")
    return total_cost


def estimate_cost_or_zero(model: str | None, usage: dict) -> float:
    """Cost as a float for running totals, treating an unpriced model as zero.

    Only for accumulators that have no way to represent "unknown". The ERROR and
    the counter have already fired inside `estimate_cost`, so the gap is visible
    even though this particular number cannot express it.
    """
    cost = estimate_cost(model, usage)
    return float(cost) if cost is not None else 0.0
