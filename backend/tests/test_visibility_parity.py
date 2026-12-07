"""Visibility parity test: /index and /search-mcp must agree on who sees
which assets, and both must match the semantics of
`permissions.effective_role`.

The visibility rule has a single source (`permissions.visible_assets_filter`);
any drift between the listing paths fails here.

Matrix: 8 principals x 5 assets (plain / project / direct-share /
assigned to a second project (ADR-0017) / soft-deleted), all tagged with a unique nonce in title and content. The index
is scoped with `q=` (title substring), search runs full-text; both return
exactly the same expected set of slugs.

A second matrix covers content rather than visibility: a document held for
review (ADR-0014) stays listed for every role with access, but each path
that carries its text answers by role, read-only roles getting none of it.

Both matrices cover `mode=hybrid` of `search-mcp` (ADR-0036) too: its semantic
channel evaluates access at query time against live rows, so a revoked share,
the trash, the archive and a held document take effect at once, without the
index changing.
"""

# Fixtures come from `search_index_rig` and are used as parameters.
# ruff: noqa: F811
from __future__ import annotations

from datetime import UTC, datetime

import pytest

from app.slug import generate_slug
from tests.conftest import login_as as _login
from tests.conftest import mk_admin, mk_asset, mk_user, put_blob
from tests.office_factory import make_docx, office_file
from tests.pdf_factory import make_pdf, pdf_file
from tests.search_index_rig import hybrid, rig  # noqa: F401


async def _seed_matrix(session):
    """Builds the matrix: an owner with 4 assets (nonce in title+content),
    a project with an accepted and a pending member, a direct share."""
    from app.models import AssetProjectShare, AssetShare, Project, ProjectMember

    nonce = f"nonce{generate_slug(8)}"

    owner = await mk_user(session)
    member_ok = await mk_user(session)
    member_pending = await mk_user(session)
    share_viewer = await mk_user(session)
    admin = await mk_admin(session)
    stranger = await mk_user(session)
    assigned_viewer = await mk_user(session)
    assigned_pending = await mk_user(session)

    project = Project(slug=generate_slug(), name=f"Parity {nonce}", created_by=owner.id)
    assigned_project = Project(slug=generate_slug(), name=f"Assigned {nonce}", created_by=owner.id)
    session.add_all([project, assigned_project])
    await session.flush()
    session.add_all(
        [
            ProjectMember(
                project_id=project.id,
                user_id=member_ok.id,
                role="editor",
                accepted_at=datetime.now(UTC),
            ),
            ProjectMember(
                project_id=project.id,
                user_id=member_pending.id,
                role="editor",
                accepted_at=None,
            ),
            ProjectMember(
                project_id=assigned_project.id,
                user_id=assigned_viewer.id,
                role="viewer",
                accepted_at=datetime.now(UTC),
            ),
            ProjectMember(
                project_id=assigned_project.id,
                user_id=assigned_pending.id,
                role="editor",
                accepted_at=None,
            ),
        ]
    )

    async def _asset(title_suffix: str, **kw):
        a = await mk_asset(session, owner, title=f"{nonce} {title_suffix}", **kw)
        a.search_content = f"content {nonce} {title_suffix}"
        return a

    a_plain = await _asset("plain")
    a_proj = await _asset("project")
    a_proj.project_id = project.id
    a_shared = await _asset("shared")
    session.add(AssetShare(asset_id=a_shared.id, user_id=share_viewer.id, role="viewer"))
    a_assigned = await _asset("assigned")
    await session.flush()
    session.add(
        AssetProjectShare(asset_id=a_assigned.id, project_id=assigned_project.id, role="editor")
    )
    a_deleted = await _asset("deleted")
    a_deleted.deleted_at = datetime.now(UTC)

    await session.commit()

    principals = {
        "owner": (owner, {a_plain.slug, a_proj.slug, a_shared.slug, a_assigned.slug}),
        "member_ok": (member_ok, {a_proj.slug}),
        "member_pending": (member_pending, set()),
        "share_viewer": (share_viewer, {a_shared.slug}),
        "admin": (admin, {a_plain.slug, a_proj.slug, a_shared.slug, a_assigned.slug}),
        "stranger": (stranger, set()),
        "assigned_viewer": (assigned_viewer, {a_assigned.slug}),
        "assigned_pending": (assigned_pending, set()),
    }
    return nonce, principals, a_plain


@pytest.mark.asyncio
async def test_index_and_search_agree_on_visibility_matrix(client, session):
    nonce, principals, _ = await _seed_matrix(session)

    for name, (principal, expected) in principals.items():
        await _login(client, principal)

        r_index = await client.get(f"/api/assets/index?q={nonce}")
        assert r_index.status_code == 200, (name, r_index.text)
        index_slugs = {item["slug"] for item in r_index.json()["items"]}

        r_search = await client.get(f"/api/assets/search-mcp?q={nonce}")
        assert r_search.status_code == 200, (name, r_search.text)
        search_slugs = {item["slug"] for item in r_search.json()["items"]}

        for path in ("/api/assets/search", "/api/assets"):
            response = await client.get(path, params={"q": nonce})
            assert response.status_code == 200, (name, response.text)
            body = response.json()
            items = body if isinstance(body, list) else body["items"]
            assert {item["slug"] for item in items} == expected, (name, path)

        assert index_slugs == expected, f"{name}: /index sees {index_slugs}, expected {expected}"
        assert search_slugs == expected, f"{name}: /search sees {search_slugs}, expected {expected}"


@pytest.mark.asyncio
async def test_index_access_role_matches_meta_for_admin(client, session):
    """/index and /by-slug/{slug}/meta (effective_role) both report
    access_role='owner_file' to an admin on other users' assets, through the
    admin bypass in _build_role_case."""
    nonce, principals, a_plain = await _seed_matrix(session)
    admin = principals["admin"][0]
    await _login(client, admin)

    r_index = await client.get(f"/api/assets/index?q={nonce}")
    roles = {item["slug"]: item["access_role"] for item in r_index.json()["items"]}
    assert roles[a_plain.slug] == "owner_file"

    r_meta = await client.get(f"/api/assets/by-slug/{a_plain.slug}/meta")
    assert r_meta.json()["access_role"] == "owner_file"


@pytest.mark.asyncio
async def test_index_scope_flags_still_narrow_visibility(client, session):
    """Index scope filters (`shared_with_me`, `owned=false`) still narrow to
    'access through someone else'."""
    nonce, principals, _ = await _seed_matrix(session)
    member_ok, _expected = principals["member_ok"]
    await _login(client, member_ok)

    r = await client.get(f"/api/assets/index?q={nonce}&shared_with_me=true")
    slugs = {item["slug"] for item in r.json()["items"]}
    assert slugs == _expected  # the project asset is the member's only access through someone else

    owner, owner_expected = principals["owner"]
    await _login(client, owner)
    r2 = await client.get(f"/api/assets/index?q={nonce}&shared_with_me=true")
    # The owner has nothing through someone else: all 4 are their own.
    assert {item["slug"] for item in r2.json()["items"]} == set()
    r3 = await client.get(f"/api/assets/index?q={nonce}")
    assert {item["slug"] for item in r3.json()["items"]} == owner_expected


@pytest.mark.asyncio
async def test_index_access_role_matches_meta_for_project_share(client, session):
    """A project share (ADR-0017) is capped by the member's project role: an
    editor share seen by a project viewer is `viewer`, in /index and in meta
    alike. `shared_with_me` includes it, because it is someone else's file."""
    nonce, principals, _ = await _seed_matrix(session)
    assigned_viewer, expected = principals["assigned_viewer"]
    await _login(client, assigned_viewer)

    r_index = await client.get(f"/api/assets/index?q={nonce}")
    roles = {item["slug"]: item["access_role"] for item in r_index.json()["items"]}
    assert set(roles) == expected
    (slug,) = expected
    assert roles[slug] == "viewer"
    r_meta = await client.get(f"/api/assets/by-slug/{slug}/meta")
    assert r_meta.json()["access_role"] == "viewer"

    r_scope = await client.get(f"/api/assets/index?q={nonce}&shared_with_me=true")
    assert {item["slug"] for item in r_scope.json()["items"]} == expected


@pytest.mark.asyncio
async def test_context_pack_follows_matrix_with_graph_access(client, session):
    """The context pack (ADR-0019) lists the same documents as /index, minus
    those reached only through a direct viewer share: those need graph access
    (ADR-0016), which such a share does not give."""
    import secrets

    from sqlalchemy import select

    from app.models import Asset, AssetExternalRef

    nonce, principals, _ = await _seed_matrix(session)
    wp = str(secrets.randbelow(10**9) + 1)
    matrix_assets = (
        await session.scalars(select(Asset).where(Asset.title.like(f"{nonce}%")))
    ).all()
    assert len(matrix_assets) == 5
    session.add_all(
        AssetExternalRef(
            asset_id=a.id,
            system="openproject",
            entity="work_package",
            external_id=wp,
            role="context",
            origin="manual",
        )
        for a in matrix_assets
    )
    await session.commit()
    shared_only = {"share_viewer"}

    for name, (principal, expected) in principals.items():
        await _login(client, principal)
        r = await client.get("/api/context", params={"wp": wp, "budget_tokens": 4000})
        assert r.status_code == 200, (name, r.text)
        pack = {d["slug"] for d in r.json()["documents"]}
        assert pack == (set() if name in shared_only else expected), name
        assert "hidden_count" not in r.json(), name


async def _seed_held_document(client, session, monkeypatch, *, upload, files):
    """A document the scanner holds for review (critical, no bypass) with one
    reader per role. The flag says whether the role may read its content;
    `None` is no access at all."""
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.jobs.tasks import outline as outline_mod
    from app.models import Asset, AssetShare, Project, ProjectMember

    owner = await mk_user(session)
    project_editor = await mk_user(session)
    project_viewer = await mk_user(session)
    share_editor = await mk_user(session)
    share_viewer = await mk_user(session)
    admin = await mk_admin(session)
    stranger = await mk_user(session)
    project = Project(slug=generate_slug(), name=f"Held {generate_slug(8)}", created_by=owner.id)
    session.add(project)
    await session.commit()

    await _login(client, owner)
    r = await client.post(upload, files=files)
    assert r.status_code == 201, r.text
    asset = await session.scalar(select(Asset).where(Asset.slug == r.json()["slug"]))
    assert asset is not None
    assert asset.security_status == "critical"
    assert not asset.security_bypass
    asset.project_id = project.id
    accepted = datetime.now(UTC)
    session.add_all(
        [
            ProjectMember(
                project_id=project.id,
                user_id=project_editor.id,
                role="editor",
                accepted_at=accepted,
            ),
            ProjectMember(
                project_id=project.id,
                user_id=project_viewer.id,
                role="viewer",
                accepted_at=accepted,
            ),
            AssetShare(asset_id=asset.id, user_id=share_editor.id, role="editor"),
            AssetShare(asset_id=asset.id, user_id=share_viewer.id, role="viewer"),
        ]
    )
    await session.commit()

    # A job builds the outline; run it so the roles that may read get headings.
    # The job writes through its own session, so reload the row in this one.
    monkeypatch.setattr(
        outline_mod, "SessionLocal", async_sessionmaker(session.bind, expire_on_commit=False)
    )
    await outline_mod.rebuild_outline({}, str(asset.id))
    await session.refresh(asset)

    principals = {
        "owner": (owner, True),
        "project_editor": (project_editor, True),
        "share_editor": (share_editor, True),
        "admin": (admin, True),
        "project_viewer": (project_viewer, False),
        "share_viewer": (share_viewer, False),
        "stranger": (stranger, None),
    }
    return asset, principals


async def _search_hit(client, word: str, slug: str) -> dict | None:
    r = await client.get("/api/assets/search-mcp", params={"q": word})
    assert r.status_code == 200, r.text
    return next((hit for hit in r.json()["items"] if hit["slug"] == slug), None)


_HELD_WORD = f"heldword{generate_slug(10)}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("upload", "files", "viewer_path"),
    [
        (
            "/api/assets/document",
            office_file(
                "held.docx",
                make_docx(
                    [("h1", f"Chapter {_HELD_WORD}"), ("p", f"Body {_HELD_WORD} text.")],
                    macros=True,
                ),
            ),
            "doc",
        ),
        (
            "/api/assets/pdf",
            pdf_file("held.pdf", make_pdf([f"Body {_HELD_WORD} text."], launch=True)),
            "pdf",
        ),
    ],
    ids=["office-macros", "pdf-launch"],
)
async def test_held_document_content_follows_the_role_on_every_content_path(
    client, session, fs_storage, monkeypatch, upload, files, viewer_path
):
    """ADR-0014: a document held for review is withheld from read-only roles
    on every path that carries its content. Search keeps the hit (title,
    summary) and drops the snippet; the reads answer 410. Editors and above
    are unaffected, and an admin bypass opens every path to every reader.

    `viewer_path` is the kind's own reader payload: `/doc` carries an Office
    document's converted text, `/pdf` the PDF itself."""
    asset, principals = await _seed_held_document(
        client, session, monkeypatch, upload=upload, files=files
    )
    slug, title = asset.slug, asset.title
    content_paths = [
        f"/api/assets/by-slug/{slug}/{name}"
        for name in ("file-mcp", "outline", "download", viewer_path)
    ]

    async def check(*, bypassed: bool) -> None:
        for name, (principal, reads) in principals.items():
            await _login(client, principal)
            hit = await _search_hit(client, _HELD_WORD, slug)
            if reads is None:
                assert hit is None, name
            else:
                assert hit is not None, name
                assert hit["title"] == title, name
                if reads or bypassed:
                    assert f"<em>{_HELD_WORD}</em>" in hit["snippets"][0]["text"], name
                else:
                    assert hit["snippets"] == [], name

            for path in content_paths:
                r = await client.get(path)
                if reads is None:
                    assert r.status_code == 404, (name, path)
                elif reads or bypassed:
                    assert r.status_code == 200, (name, path, r.text[:200])
                else:
                    assert r.status_code == 410, (name, path)
                    assert r.json()["code"] == "bundle_withheld", (name, path)
                    assert _HELD_WORD not in r.text, (name, path)

    await check(bypassed=False)

    asset.security_bypass = True
    await session.commit()
    await check(bypassed=True)


# ---------- mode=hybrid ----------


async def _hybrid_slugs(client, q: str, **params) -> set[str]:
    r = await client.get("/api/assets/search-mcp", params={"q": q, "mode": "hybrid", **params})
    assert r.status_code == 200, r.text
    return {item["slug"] for item in r.json()["items"]}


async def _index_matrix(session, hybrid, nonce: str) -> None:
    """Give the matrix's documents text in storage and index them all."""
    from sqlalchemy import select

    from app.models import Asset

    assets = (await session.scalars(select(Asset).where(Asset.title.like(f"{nonce} %")))).all()
    for asset in assets:
        await put_blob(asset, "doc.md", f"# {asset.title}\n\ncontent {asset.title}\n".encode())
    await hybrid.run()


@pytest.mark.asyncio
async def test_hybrid_search_agrees_with_the_visibility_matrix(client, session, hybrid):
    nonce, principals, _ = await _seed_matrix(session)
    await _index_matrix(session, hybrid, nonce)

    for name, (principal, expected) in principals.items():
        await _login(client, principal)
        r = await client.get(
            "/api/assets/search-mcp", params={"q": nonce, "mode": "hybrid", "limit": 50}
        )
        assert r.status_code == 200, (name, r.text)
        assert {item["slug"] for item in r.json()["items"]} == expected, name
        # Everything the person may see is indexed, and nothing else is in scope.
        assert r.json()["semantic"] == "ready", name


@pytest.mark.asyncio
async def test_hybrid_search_follows_a_revoked_share_the_trash_and_the_archive_at_once(
    client, session, hybrid
):
    from sqlalchemy import delete, select, update

    from app.models import Asset, AssetShare

    nonce, principals, a_plain = await _seed_matrix(session)
    await _index_matrix(session, hybrid, nonce)
    owner, owned = principals["owner"]
    share_viewer, _ = principals["share_viewer"]
    shared = await session.scalar(select(Asset).where(Asset.title == f"{nonce} shared"))
    assert shared is not None
    indexed_calls = list(hybrid.provider.calls)

    await _login(client, share_viewer)
    assert await _hybrid_slugs(client, nonce) == {shared.slug}
    await session.execute(delete(AssetShare).where(AssetShare.asset_id == shared.id))
    await session.commit()
    assert await _hybrid_slugs(client, nonce) == set()

    await _login(client, owner)
    assert await _hybrid_slugs(client, nonce) == owned
    for change, expected in [
        # In the trash: gone for everyone, and back when restored.
        ({"deleted_at": datetime.now(UTC)}, owned - {a_plain.slug}),
        ({"deleted_at": None}, owned),
        # In the archive: only the views that ask for it.
        ({"archived_at": datetime.now(UTC)}, owned - {a_plain.slug}),
    ]:
        await session.execute(update(Asset).where(Asset.id == a_plain.id).values(**change))
        await session.commit()
        assert await _hybrid_slugs(client, nonce) == expected, change
    assert await _hybrid_slugs(client, nonce, archive="all") == owned
    assert await _hybrid_slugs(client, nonce, archive="archived") == {a_plain.slug}

    # None of it touched the index: no document was embedded again.
    assert [c for c in hybrid.provider.calls if c[0] == "documents"] == [
        c for c in indexed_calls if c[0] == "documents"
    ]


@pytest.mark.asyncio
async def test_hybrid_passages_of_a_held_document_follow_the_role(
    client, session, fs_storage, monkeypatch, hybrid
):
    """ADR-0014 for the semantic channel: a document held for review is listed
    for every role with access, but only roles that may read it get a passage."""
    asset, principals = await _seed_held_document(
        client,
        session,
        monkeypatch,
        upload="/api/assets/document",
        files=office_file(
            "held.docx",
            make_docx(
                [("h1", f"Chapter {_HELD_WORD}"), ("p", f"Body {_HELD_WORD} text.")], macros=True
            ),
        ),
    )
    assert (await hybrid.index(asset.id)).outcome.value == "indexed"
    hybrid.provider.query_as = f"Body {_HELD_WORD} text."

    async def check(*, bypassed: bool) -> None:
        for name, (principal, reads) in principals.items():
            await _login(client, principal)
            r = await client.get(
                "/api/assets/search-mcp", params={"q": _HELD_WORD, "mode": "hybrid"}
            )
            assert r.status_code == 200, (name, r.text)
            hit = next((h for h in r.json()["items"] if h["slug"] == asset.slug), None)
            if reads is None:
                assert hit is None, name
            elif reads or bypassed:
                assert hit is not None and hit["passages"], name
                assert _HELD_WORD in hit["passages"][0]["text"], name
            else:
                assert hit is not None and hit["title"] == asset.title, name
                assert hit["passages"] == [] and hit["snippets"] == [], name
                assert _HELD_WORD not in r.text, name

    await check(bypassed=False)

    asset.security_bypass = True
    await session.commit()
    await check(bypassed=True)
