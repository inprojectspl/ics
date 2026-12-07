"""Which documents a search may return: one definition for both channels.

The word channel and the semantic channel of a hybrid search (ADR-0036) must
see the same documents, so the predicates that decide it are built here and
nowhere else: what the person may read (`visible_assets_filter`, which also
leaves out the trash), the archive view and the metadata filters the caller
built, and the kind and the project of the request. `test_visibility_parity.py`
holds both channels to it.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import ColumnElement

from app import permissions
from app.models import Asset, User
from app.services.project_shares import in_project_filter


def scope_filters(
    user: User,
    *,
    kind: Sequence[str] | None = None,
    project_id: UUID | None = None,
    filters: Sequence[Any] = (),
) -> list[ColumnElement[bool]]:
    """The conditions on `Asset` that every document of a result satisfies."""
    scope: list[ColumnElement[bool]] = [permissions.visible_assets_filter(user), *filters]
    if kind:
        scope.append(Asset.kind.in_(kind))
    if project_id is not None:
        scope.append(in_project_filter(project_id))
    return scope
