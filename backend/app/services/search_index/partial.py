"""Vectors of a run that did not finish (ADR-0036, section 3, "Partial results").

A large document is embedded in many requests, minutes apart behind a rate
limit, and a run can end between two of them: a deploy restarts the worker, a
budget is spent, the provider fails. What was answered by then is paid for, so
the job keeps it: after each request that another one follows, the vectors go
to the database, and the next run asks for the rest only.

A kept vector is a row of `asset_chunks` with a negative `ordinal` (its text
has no place in an indexed version yet) and its row in the vector table.
Nothing else is stored. `vectors.reusable` finds a vector by the text of any
stored chunk of the document under the current profile, a kept one included,
and whatever removes the chunks of a document removes the kept ones with them:
the write of a finished run, which replaces every row, a manager who switches
the document off, a request to index it again, a purge. A kept row never
reaches a search: while a run is unfinished the state row does not say `ready`
for the live document, and the query reads ordinals from 0 only.
"""

from __future__ import annotations

from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import func, select

from app.models import AssetChunk
from app.services.search_index import indexer, vectors
from app.services.search_index.indexer import ClaimLost, Profile, SessionFactory


async def keep(
    factory: SessionFactory,
    asset_id: UUID,
    token: str,
    profile: Profile,
    rows: Sequence[AssetChunk],
    produced: Sequence[Sequence[float]],
) -> None:
    """Store the vectors of one answered request, in one short transaction
    under the claim `token`. `rows` are the chunks the texts belong to, one for
    each vector of `produced`; they are stored below every ordinal the document
    has. Raises `ClaimLost` when the claim or the document is gone: what the
    run would still compute is for nobody."""
    async with factory() as session:
        if await indexer.hold(session, asset_id, token) is None:
            raise ClaimLost
        lowest = await session.scalar(
            select(func.min(AssetChunk.ordinal)).where(AssetChunk.asset_id == asset_id)
        )
        below = min(lowest or 0, 0)
        for offset, row in enumerate(rows, start=1):
            row.ordinal = below - offset
        session.add_all(rows)
        await session.flush()
        await vectors.store_vectors(
            session,
            [(row.id, profile.key, vector) for row, vector in zip(rows, produced, strict=True)],
        )
        await session.commit()
