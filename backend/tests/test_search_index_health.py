"""The state of the semantic index for monitoring inside the network (ADR-0036):
`/health/semantic-index` next to `/health/jobs`, with no login, counts and
codes only, and out of the public proxy."""

# Fixtures come from `search_index_rig` and are used as parameters.
# ruff: noqa: F811
from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.services.search_index import job
from tests.conftest import login_as, mk_admin, mk_asset, mk_user
from tests.search_index_rig import rig  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]
SECRET_TITLE = "Quarterly layoffs plan, strictly confidential"


@pytest.mark.asyncio
async def test_monitoring_reads_the_state_without_a_login_and_sees_no_titles(client, session, rig):
    user = await mk_user(session)
    asset = await mk_asset(
        session, user, kind="html_bundle", entry_path="index.html", title=SECRET_TITLE
    )
    await session.commit()
    await rig.index(asset.id)

    r = await client.get("/health/semantic-index")

    assert r.status_code == 200, r.text
    report = r.json()
    assert report["states"]["ready"] == 1 and report["vector_table"] == "ok"
    assert set(report) == {
        "documents",
        "due",
        "states",
        "failed_for",
        "paused",
        "last_run",
        "vector_table",
    }
    # Counts and codes: no title, no text, no id of any document.
    assert SECRET_TITLE not in r.text and str(asset.id) not in r.text


@pytest.mark.asyncio
async def test_admins_get_the_same_report_over_the_api(client, session, rig):
    anonymous = (await client.get("/health/semantic-index")).json()
    await login_as(client, await mk_admin(session))

    admin = (await client.get("/api/admin/semantic-index")).json()

    assert admin == anonymous


@pytest.mark.asyncio
async def test_report_is_kept_for_a_few_seconds_so_polling_cannot_scan_the_documents(
    client, rig, monkeypatch
):
    calls = []
    real = job.overview

    async def counted(*args, **kwargs):
        calls.append(1)
        return await real(*args, **kwargs)

    monkeypatch.setattr(job, "overview", counted)

    first = await client.get("/health/semantic-index")
    second = await client.get("/health/semantic-index")

    assert first.status_code == second.status_code == 200
    assert first.json() == second.json() and len(calls) == 1


def _proxied_locations(nginx: str) -> list[tuple[str, str]]:
    """`(modifier, path)` of every `location` block that hands the request to the
    backend as it is. The block of the HTML origin rewrites every path under
    `/html` first, so the backend never sees a health path from it."""
    found = []
    for match in re.finditer(r"location\s+(=|~\*|~|\^~)?\s*(\S+)\s*\{", nginx):
        depth, end = 1, match.end()
        while depth and end < len(nginx):
            depth += {"{": 1, "}": -1}.get(nginx[end], 0)
            end += 1
        body = nginx[match.end() : end]
        if "proxy_pass http://ics_backend" in body and "/html$1" not in body:
            found.append((match.group(1) or "", match.group(2)))
    return found


def _matches(location: tuple[str, str], path: str) -> bool:
    modifier, pattern = location
    if modifier == "=":
        return path == pattern
    if modifier in ("~", "~*"):
        return re.search(pattern, path, re.I if modifier == "~*" else 0) is not None
    return path.startswith(pattern)


def test_the_example_proxy_publishes_no_path_that_reaches_the_health_report():
    """The report needs no login, so it is out of the public proxy: not one
    `location` that passes a request to the backend unchanged may match its
    path (a catch-all would)."""
    nginx = (ROOT / "docs" / "deploy" / "nginx.example.conf").read_text()
    published = _proxied_locations(nginx)

    # The check is not empty: the probes and the API are published.
    assert any(_matches(loc, "/healthz") for loc in published)
    assert any(_matches(loc, "/api/assets") for loc in published)
    for hidden in ("/health/semantic-index", "/health/jobs"):
        assert not [loc for loc in published if _matches(loc, hidden)], hidden
