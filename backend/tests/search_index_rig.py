"""Shared pieces of the index job tests (ADR-0036, section 3): the job's moving
parts on a test database, a provider that can be held or switched off, and the
notes the tests make through the API, so the lifecycle is the real one.

Fixtures are imported by the test modules that use them (`rig`, `owner`)."""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from redis.exceptions import RedisError
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import Settings, get_settings
from app.models import AssetChunk, AssetIndexState
from app.redis_client import get_redis
from app.routes.mcp_assets import search_hybrid
from app.services.search_index import indexer, job, pipeline
from app.services.semantic.base import EmbeddingError, normalize
from tests.conftest import login_as, mk_user
from tests.semantic_helpers import FakeProvider
from tests.semantic_helpers import settings as semantic_settings

DIMENSIONS = get_settings().semantic_dimensions

# About 25 estimated tokens each: with the small target below, one chunk apiece.
_BODIES = {
    "Alpha": "The alpha section explains how invoices are approved by the finance team.",
    "Bravo": "The bravo section lists the holiday rules that apply to every employee.",
    "Charlie": "The charlie section describes the process of ordering new laptops.",
    "Delta": "The delta section covers parking permits for the main office building.",
}
# The card, and a chunk for each of the four sections.
CHUNKS = 5


def note(**changes: str) -> str:
    """A note with four sections; `changes` replaces the body of a section."""
    bodies = {**_BODIES, **changes}
    return "# Handbook\n\n" + "\n\n".join(f"## {name}\n\n{body}" for name, body in bodies.items())


def semantic_conf(**overrides: Any) -> Settings:
    """Settings of the job: the stand-in provider's, with the storage the
    `fs_storage` fixture made (it patches the process's settings, not new ones)."""
    values: dict[str, Any] = {
        "storage_url": get_settings().storage_url,
        "semantic_dimensions": DIMENSIONS,
        "semantic_chunk_tokens": 30,
        "semantic_lease_seconds": 300,
        "semantic_pause_seconds": 120,
    }
    values.update(overrides)
    return semantic_settings(**values)


class ScriptedProvider(FakeProvider):
    """The offline provider, plus what the failure tests need: `down` makes
    every call fail with that error, from the call numbered `down_from` on, and
    `gate` holds the first call until it is set, with `entered` telling a test
    that the call has begun and `cancelled` that a held call was given up."""

    def __init__(self, dimensions: int = DIMENSIONS) -> None:
        super().__init__(dimensions)
        self.down: EmbeddingError | None = None
        self.down_from = 1
        self.gate: asyncio.Event | None = None
        self.entered = asyncio.Event()
        self.cancelled = False
        self.started = 0

    async def embed_documents(self, texts):
        self.started += 1
        self.entered.set()
        if self.gate is not None and self.started == 1:
            try:
                await self.gate.wait()
            except asyncio.CancelledError:
                self.cancelled = True
                raise
        if self.down is not None and self.started >= self.down_from:
            self.calls.append(("documents", len(texts)))
            raise self.down
        return await super().embed_documents(texts)


# Words that mean the same thing share a direction, so a question that has no
# word in common with a document can still be nearest to it, which is what a
# search by meaning is for. Every other word only nudges a vector.
CONCEPTS: dict[str, tuple[str, ...]] = {
    "invoice": ("faktura", "faktury", "fakturze", "fakturę", "rachunek", "rachunki", "rachunków"),
    "approve": ("zatwierdzana", "zatwierdzanie", "zatwierdzić", "akceptuje", "akceptacja"),
    "holiday": ("urlop", "urlopu", "urlopy", "urlopowy", "wakacje", "wypoczynek"),
    "parking": ("parking", "parkingowy", "miejsce", "miejsca", "postojowe"),
    "purchase": ("zakupowa", "zakupowy", "zakupy", "zamówienia", "zamówień", "kupno"),
    "process": ("procedura", "procedury", "proces", "tryb"),
}
_AXIS = {word: axis for axis, words in enumerate(CONCEPTS.values()) for word in words}


class ConceptProvider(ScriptedProvider):
    """A provider whose vectors are known: one direction per concept of
    `CONCEPTS`. `query_as` makes every question be embedded as that text, so a
    test places the question exactly where it wants it."""

    query_as: str | None = None

    def vector(self, text: str) -> list[float]:
        values = [0.0] * self.dimensions
        for word in re.findall(r"\w+", text.lower()):
            axis = _AXIS.get(word)
            if axis is None:
                slot = int.from_bytes(hashlib.blake2b(word.encode(), digest_size=4).digest(), "big")
                values[len(CONCEPTS) + slot % (self.dimensions - len(CONCEPTS))] += 0.02
            else:
                values[axis] += 1.0
        if not any(values):
            values[-1] = 1.0
        return normalize(values)

    async def embed_query(self, text: str) -> list[float]:
        return await super().embed_query(self.query_as or text)


class MemoryCache:
    """A cache Redis that lives and dies with a test, and can be switched off.
    Nothing of it reaches the Redis the other tests share."""

    def __init__(self, *, failing: bool = False) -> None:
        self.data: dict[str, str] = {}
        self.expiry: dict[str, int] = {}
        self.failing = failing

    async def get(self, key: str) -> str | None:
        if self.failing:
            raise RedisError("down")
        return self.data.get(key)

    async def set(self, key: str, value: str, ex: int) -> None:
        if self.failing:
            raise RedisError("down")
        self.data[key] = value
        self.expiry[key] = ex


@dataclass
class Rig:
    factory: async_sessionmaker
    conf: Settings
    provider: ScriptedProvider
    cache: MemoryCache = field(default_factory=MemoryCache)

    async def run(self, seconds: float = 30) -> dict[str, object]:
        return await job.run(self.factory, self.conf, self.provider, get_redis(), seconds=seconds)

    async def index(self, asset_id: UUID) -> pipeline.Result:
        return await pipeline.index_document(self.factory, asset_id, self.conf, self.provider)

    async def state(self, asset_id: UUID) -> AssetIndexState | None:
        async with self.factory() as session:
            return await session.get(AssetIndexState, asset_id)

    async def chunks(self, asset_id: UUID) -> list[AssetChunk]:
        async with self.factory() as session:
            rows = await session.scalars(
                select(AssetChunk)
                .where(AssetChunk.asset_id == asset_id)
                .order_by(AssetChunk.ordinal)
            )
            return list(rows)

    async def vector_count(self, asset_id: UUID) -> int:
        async with self.factory() as session:
            return await session.scalar(
                text(
                    "SELECT count(*) FROM chunk_embeddings e JOIN asset_chunks c ON c.id = e.chunk_id "
                    "WHERE c.asset_id = :id"
                ),
                {"id": asset_id},
            )

    async def due(self) -> list[UUID]:
        async with self.factory() as session:
            return await indexer.due_assets(session, self.conf, 1000)

    async def sql(self, statement: str, **params: Any) -> None:
        async with self.factory() as session:
            await session.execute(text(statement), params)
            await session.commit()

    async def skip_the_wait(self) -> None:
        """Let the clock run past every pause and every retry delay."""
        await get_redis().delete(job.PAUSE_KEY)
        await self.sql("UPDATE asset_index_state SET next_attempt_at = NULL")

    def embedded(self) -> list[int]:
        """The number of texts of each provider call so far."""
        return [count for kind, count in self.provider.calls if kind == "documents"]


@pytest_asyncio.fixture
async def rig(session, vector_store, fs_storage) -> AsyncIterator[Rig]:
    """The job on this test's database. The tests of a worker share it, so the
    documents the other tests left behind are switched out of the index first:
    what is due, and what a run does, is then this test's own documents."""
    factory = async_sessionmaker(session.bind, expire_on_commit=False)
    async with factory() as db:
        await db.execute(
            text(
                "INSERT INTO asset_index_state (asset_id, status) SELECT id, 'disabled' FROM assets "
                "ON CONFLICT (asset_id) DO UPDATE SET status = 'disabled'"
            )
        )
        await db.commit()
    yield Rig(factory, semantic_conf(), ScriptedProvider())


@pytest_asyncio.fixture
async def owner(client, session, fs_storage):
    user = await mk_user(session)
    await session.commit()
    await login_as(client, user)
    return user


@pytest.fixture
def hybrid(rig, monkeypatch) -> Rig:
    """The rig with a provider of known vectors, also behind `mode=hybrid` of the
    search: the process's settings carry the rig's index profile, no vector is
    cached, and the cache Redis is the rig's own `cache`."""
    settings = get_settings()
    monkeypatch.setattr(settings, "semantic_model", rig.conf.semantic_model)
    monkeypatch.setattr(settings, "semantic_dimensions", rig.conf.semantic_dimensions)
    monkeypatch.setattr(settings, "semantic_query_cache_seconds", 0)
    rig.provider = ConceptProvider()
    monkeypatch.setattr(search_hybrid, "get_provider", lambda _settings: rig.provider)
    monkeypatch.setattr(search_hybrid, "get_cache_redis", lambda: rig.cache)
    return rig


async def create_note(client, content: str | None = None, name: str = "handbook.md") -> UUID:
    files = {"file": (name, (content or note()).encode(), "text/markdown")}
    r = await client.post("/api/assets", files=files)
    assert r.status_code == 201, r.text
    return UUID(r.json()["id"])


async def edit_note(client, asset_id: UUID, content: str) -> None:
    r = await client.put(f"/api/assets/{asset_id}/content", json={"content": content})
    assert r.status_code == 201, r.text
