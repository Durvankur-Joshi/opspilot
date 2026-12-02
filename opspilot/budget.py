"""Token cost accounting for Gemini API usage_metadata."""

from .config import PRICE_CACHE_READ, PRICE_IN, PRICE_OUT


def cost_of(usage) -> float:
    """USD cost of one Gemini API response, from response.usage_metadata."""
    if usage is None:
        return 0.0
    prompt = usage.prompt_token_count or 0
    cached = usage.cached_content_token_count or 0
    # prompt_token_count already includes cached_content_token_count; avoid double-counting.
    non_cached_in = max(0, prompt - cached)
    out = (usage.candidates_token_count or 0) + (usage.thoughts_token_count or 0)
    return (
        non_cached_in * PRICE_IN
        + cached * PRICE_CACHE_READ
        + out * PRICE_OUT
    ) / 1_000_000
