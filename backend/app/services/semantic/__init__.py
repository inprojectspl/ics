"""Semantic search (ADR-0036): the embedding provider layer."""

from app.services.semantic.base import EmbeddingError, EmbeddingProvider
from app.services.semantic.providers import get_provider

__all__ = ["EmbeddingError", "EmbeddingProvider", "get_provider"]
