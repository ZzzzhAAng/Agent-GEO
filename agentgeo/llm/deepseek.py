"""DeepSeek 内部模型的本地配置与估价。"""
from decimal import Decimal

from .base import TokenPricing
from .factory import ProviderProfile, build_model

DEFAULT_MODEL = "deepseek-v4-pro"
DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_TEMPERATURE = 0.3
DEFAULT_MAX_TOKENS = 8000
MODEL_PRICES = {
    "deepseek-v4-pro": (Decimal("9"), Decimal("27")),
    "deepseek-flash": (Decimal("2"), Decimal("8")),
}
PRICING_NOTE = "按本地配置的 DeepSeek 2026-12-16 高峰缓存未命中单价估算，实际以账单为准"


def pricing_for(model: str) -> TokenPricing | None:
    prices = MODEL_PRICES.get(model)
    if prices is None:
        return None
    return TokenPricing(input_per_million=prices[0], output_per_million=prices[1])


def build_deepseek_model(
    api_key: str, *, model: str = DEFAULT_MODEL, temperature: float = DEFAULT_TEMPERATURE,
    max_tokens: int = DEFAULT_MAX_TOKENS,
):
    return build_model(ProviderProfile(
        base_url=DEFAULT_BASE_URL, api_key=api_key, model=model, temperature=temperature,
        max_tokens=max_tokens, timeout=240.0, max_retries=2, pricing=pricing_for(model),
    ))
