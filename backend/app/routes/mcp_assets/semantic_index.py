"""Leaving a document out of the semantic index, and taking it back (ADR-0036,
section 5): a document's managers decide whether its text goes to the embedding
provider. The word search is not affected."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import Depends, Request
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app import audit, permissions
from app.auth import CurrentUser
from app.db import get_session
from app.json_response import ORJSONResponse
from app.models import AssetIndexState
from app.services.search_index import indexer

from ._router import router


class SemanticIndexUpdate(BaseModel):
    enabled: bool


@router.put("/{asset_id}/semantic-index")
async def set_semantic_index(
    asset_id: UUID,
    body: SemanticIndexUpdate,
    user: CurrentUser,
    session: Annotated[AsyncSession, Depends(get_session)],
    request: Request,
) -> ORJSONResponse:
    """Switch one document out of the semantic index (`enabled: false`): its
    chunks and vectors are deleted, nothing more of it goes to the provider, and
    it stays findable by words. `enabled: true` takes it back and it is indexed
    again. Only the people who manage the document (an owner of it or of its
    project, an administrator); anyone else is told it does not exist.
    Idempotent: `noop` says nothing changed."""
    asset = await permissions.get_managed_asset(session, user, asset_id)
    state = await session.get(AssetIndexState, asset.id)
    switched_off = state is not None and state.status == "disabled"
    changed = body.enabled == switched_off
    if changed:
        if body.enabled:
            await indexer.enable_document(session, asset.id)
        else:
            await indexer.disable_document(session, asset.id)
        await audit.record_from_request(
            session,
            request,
            actor=user,
            action="asset_semantic_index_enabled"
            if body.enabled
            else "asset_semantic_index_disabled",
            target=f"asset:{asset.id}",
        )
    await session.commit()
    return ORJSONResponse(
        {
            "id": str(asset.id),
            "slug": asset.slug,
            "semantic_index": "enabled" if body.enabled else "disabled",
            "noop": not changed,
        }
    )
