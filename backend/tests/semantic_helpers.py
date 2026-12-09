"""Shared pieces of the semantic provider tests.

The answers and error bodies below follow the OpenAI embeddings answer and the
error body of a LiteLLM gateway. They were written by hand from those shapes: no
key was used to record them, and none is needed to run the tests."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Callable, Sequence
from typing import Any

import httpx

from app.config import Settings
from app.services.semantic.base import EmbeddingError, normalize

# What a gateway that quotes the input in its error message would leak.
ECHOED_SNIPPET = "SECRET-SNIPPET-OF-THE-DOCUMENT"

RATE_LIMIT_BODY = {
    "error": {
        "message": (
            "litellm.RateLimitError: geminiException - You exceeded your current quota, "
            "please check your plan and billing details."
        ),
        "type": None,
        "param": None,
        "code": "429",
    }
}
AUTH_BODY = {
    "error": {
        "message": "Authentication Error, Invalid proxy server token passed.",
        "type": "auth_error",
        "param": "None",
        "code": "401",
    }
}
BAD_REQUEST_BODY = {
    "error": {
        "message": f"litellm.BadRequestError: the input was rejected: '{ECHOED_SNIPPET}'",
        "type": None,
        "param": None,
        "code": "400",
    }
}


def settings(**overrides: Any) -> Settings:
    """Settings of an enabled provider that returns 8-dimensional vectors."""
    values: dict[str, Any] = {
        "debug": True,
        "semantic_enabled": True,
        "semantic_base_url": "https://gateway.example.com/v1",
        "semantic_api_key": "sk-test-key",
        "semantic_model": "test-embedding",
        "semantic_dimensions": 8,
    }
    values.update(overrides)
    return Settings(**values)


def answer(vectors: Sequence[Sequence[float]], model: str = "test-embedding") -> dict[str, Any]:
    """The body of a successful embeddings answer."""
    return {
        "object": "list",
        "data": [
            {"object": "embedding", "index": i, "embedding": list(vector)}
            for i, vector in enumerate(vectors)
        ],
        "model": model,
        "usage": {"prompt_tokens": 1, "total_tokens": 1},
    }


def echo_handler(seen: list[dict[str, Any]]) -> Callable[[httpx.Request], httpx.Response]:
    """An endpoint that records each request and answers with one vector per
    input, `[len(text) + 1, 1, 0, ...]`, so the order of an answer can be checked."""

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append({"url": str(request.url), "headers": dict(request.headers), "body": body})
        vectors = [[len(text) + 1.0, 1.0] + [0.0] * 6 for text in body["input"]]
        return httpx.Response(200, json=answer(vectors, body["model"]))

    return handler


def unit_length(vector: Sequence[float]) -> float:
    return math.sqrt(math.sumprod(vector, vector))


class FakeProvider:
    """An offline provider for tests that need vectors but no endpoint. Vectors
    are built from hashed words, so texts that share words have similar vectors
    and a test can see a ranking by "meaning"; the same text gives the same
    vector in every process. It records its calls and can fail once."""

    name = "fake"
    model = "fake-embedding"
    batch_size = 16

    def __init__(self, dimensions: int = 768) -> None:
        self.dimensions = dimensions
        # (kind, number of texts) of every call, for assertions.
        self.calls: list[tuple[str, int]] = []
        # Raised by the next call, once, to test the failure paths.
        self.fail_next: EmbeddingError | None = None

    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        self._enter("documents", len(texts))
        return [self.vector(text) for text in texts]

    async def embed_query(self, text: str) -> list[float]:
        self._enter("query", 1)
        return self.vector(text)

    def vector(self, text: str) -> list[float]:
        values = [0.0] * self.dimensions
        for word in re.findall(r"\w+", text.lower()):
            digest = hashlib.blake2b(word.encode(), digest_size=8).digest()
            slot = int.from_bytes(digest[:4], "big") % self.dimensions
            values[slot] += 1.0 if digest[4] & 1 else -1.0
        if not any(values):
            # A text without words (or whose words cancelled out) still has a vector.
            values[0] = 1.0
        return normalize(values)

    def _enter(self, kind: str, count: int) -> None:
        self.calls.append((kind, count))
        if self.fail_next is not None:
            error, self.fail_next = self.fail_next, None
            raise error
