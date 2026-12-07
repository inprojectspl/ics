"""The embedding provider the settings describe (ADR-0036)."""

from __future__ import annotations

from app.config import Settings
from app.redis_client import get_redis
from app.services.semantic.base import EmbeddingProvider
from app.services.semantic.budget import TokenBudget
from app.services.semantic.openai_compat import OpenAICompatibleProvider


def get_provider(settings: Settings) -> EmbeddingProvider | None:
    """The configured provider, or None while the feature is off: no key, no
    feature and no outbound call. Each call builds a new provider; the token
    budget behind it is shared through Redis, not through this object."""
    if not settings.semantic_active:
        return None
    budget = TokenBudget(
        get_redis(),
        per_minute=settings.semantic_tokens_per_minute,
        per_day=settings.semantic_daily_tokens,
    )
    return OpenAICompatibleProvider(settings, budget)
