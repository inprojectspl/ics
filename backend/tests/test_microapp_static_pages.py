"""Micro-applications whose content is fixed in their page (ADR-0035): no
collections, a document view from a Markdown file, roles everyone who opens
the app holds, and page files sized for maps and images."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.domain_errors import DomainError
from app.services.micro_applications import access, document, limits, manifest, plan
from app.services.micro_applications.changes import manifest_changes
from tests.test_microapps import _enabled  # noqa: F401  (autouse fixture: microapps on)

REPORT = Path(__file__).resolve().parents[2] / "examples" / "microapps" / "report"


def _report(change=None, extra: dict[str, bytes] | None = None) -> list[tuple[str, bytes]]:
    files = {
        p.relative_to(REPORT).as_posix(): p.read_bytes() for p in REPORT.rglob("*") if p.is_file()
    }
    if change:
        m = json.loads(files["microapp.json"])
        change(m)
        files["microapp.json"] = json.dumps(m).encode()
    files.update(extra or {})
    return list(files.items())


def _codes(files) -> set[str]:
    return {d.code for d in manifest.load_package(files).diagnostics}


def test_a_page_without_data_passes_the_contract():
    pkg = manifest.load_package(_report())
    assert pkg.ok, [d.as_dict() for d in pkg.diagnostics]
    assert pkg.manifest["database"]["collections"] == {}
    assert pkg.manifest["document"] == {"file": "public/report.md"}


@pytest.mark.parametrize(
    ("change", "code"),
    [
        (lambda m: m.update(defaultRoles=["ghost"]), "role_unknown"),
        (lambda m: m.update(document={"file": "public/missing.md"}), "document_file_missing"),
        (lambda m: m.update(document={"file": "README.txt"}), "manifest_schema"),
        (
            lambda m: m.update(document={"endpoint": "x", "file": "public/report.md"}),
            "manifest_schema",
        ),
    ],
)
def test_default_roles_and_document_files_are_checked(change, code):
    assert code in _codes(_report(change))


def test_page_files_and_code_have_separate_size_limits(monkeypatch):
    monkeypatch.setitem(limits.LIMITS, "max_public_bytes", 10_000)
    monkeypatch.setitem(limits.LIMITS, "max_package_bytes", 5000)
    assert "public_too_large" in _codes(_report(extra={"public/map.webp": b"x" * 10_000}))
    # The page may be larger than all the code together.
    assert _codes(_report(extra={"public/map.webp": b"x" * 6000})) == set()
    assert "package_too_large" in _codes(_report(extra={"README.md": b"x" * 5001}))
    raw = [{"path": "public/map.webp", "content_base64": base64.b64encode(b"x" * 10_001).decode()}]
    with pytest.raises(DomainError) as exc:
        plan.decode_files(raw)
    assert exc.value.code == "public_too_large"


def test_a_package_may_carry_hundreds_of_files():
    tiles = {f"public/tiles/{i}.webp": b"RIFF" for i in range(300)}
    assert manifest.load_package(_report(extra=tiles)).ok


def test_default_roles_come_with_opening_the_app():
    release = SimpleNamespace(manifest=json.loads((REPORT / "microapp.json").read_text()))
    held = access.with_default_roles({"x.y"}, release)
    assert held == {"x.y", "role:reader"}
    assert access.expand(held, release) == {"report.view"}
    assert access.held_roles(held, release) == ["reader"]
    assert access.with_default_roles(set(), None) == set()


def test_a_change_of_default_roles_is_in_the_app_changes():
    old = json.loads((REPORT / "microapp.json").read_text())
    new = json.loads(json.dumps(old))
    new["roles"]["editor"] = {"label": "Editor", "permissions": ["report.view"]}
    new["defaultRoles"] = ["editor"]
    got = {(c["area"], c["name"], c["change"]) for c in manifest_changes(old, new)}
    assert ("default_role", "editor", "added") in got
    assert ("default_role", "reader", "removed") in got


async def test_a_document_file_is_read_from_the_release(monkeypatch):
    from app.services.micro_applications import runtime

    async def public_file(session, settings, release_id, path):
        return b"# Office map\n" if path == "public/report.md" else None

    monkeypatch.setattr(runtime, "public_file", public_file)
    view = await document._file_view(None, None, None, "public/report.md")  # type: ignore[arg-type]
    assert view == {"markdown": "# Office map\n"}
    assert await document._file_view(None, None, None, "public/x.md") == {  # type: ignore[arg-type]
        "error": "document_file_missing"
    }


def test_the_plan_warns_about_scripts_the_page_policy_blocks():
    page = (
        b'<script src="https://evil.example/x.js"></script>'
        b'<script src="//cdnjs.cloudflare.com/x/1/x.js"></script>'
        + b"".join(b'<b onclick="f()">x</b>' for _ in range(41))
    )
    pkg = manifest.load_package(_report(extra={"public/index.html": page}))
    assert pkg.ok
    warned = {(d.code, d.file) for d in pkg.diagnostics if d.severity == "warning"}
    assert ("page_script_blocked", "public/index.html") in warned
    assert ("page_inline_code_large", "public/index.html") in warned
    blocked = [d.message for d in pkg.diagnostics if d.code == "page_script_blocked"]
    assert len(blocked) == 1 and "evil.example" in blocked[0]


async def test_the_plan_api_takes_as_many_files_as_the_contract(client, session):
    """The request model once capped files at 60 while the contract allowed
    500: a map with its tiles was refused before the package was read."""
    from tests.conftest import mk_user
    from tests.test_microapps import bearer

    owner = await mk_user(session)
    await session.commit()
    tiles = {f"public/tiles/{i}.webp": b"RIFF" for i in range(100)}
    files = [
        {"path": p, "content_base64": base64.b64encode(b).decode()} for p, b in _report(extra=tiles)
    ]
    r = await client.post(
        "/api/micro-applications/plans", json={"files": files}, headers=bearer(owner)
    )
    assert r.status_code == 201, r.text
    too_many = files + [
        {"path": f"public/x/{i}.txt", "content_text": "x"}
        for i in range(limits.LIMITS["max_files"])
    ]
    r = await client.post(
        "/api/micro-applications/plans", json={"files": too_many}, headers=bearer(owner)
    )
    assert r.status_code in (413, 422)
