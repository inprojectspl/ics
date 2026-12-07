"""Where the embedding key may and may not go (ADR-0036): never to a child process that parses
uploads, never to a compose service other than `backend` and the indexing job; and every setting of
the provider layer and of the job is described for the people who deploy ICS."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from app.child_process import child, child_env, run_child
from app.config import Settings

ROOT = Path(__file__).resolve().parents[2]
COMPOSE_FILES = sorted(ROOT.glob("compose*.yaml"))
# Services that may hold the key: the backend, which embeds queries, and the indexing job, which has
# a service of its own so that no other worker's environment carries it.
KEY_HOLDERS = {"backend", "index-worker"}
# The settings of the provider layer: each is described in `.env.example` and `docs/DEPLOY.md` and
# passed to the backend by `compose.yaml`. Other `semantic_*` settings (the chunker's, say) are
# described where they are added.
PROVIDER_SETTINGS = (
    "ICS_SEMANTIC_ENABLED",
    "ICS_SEMANTIC_BASE_URL",
    "ICS_SEMANTIC_API_KEY",
    "ICS_SEMANTIC_MODEL",
    "ICS_SEMANTIC_DIMENSIONS",
    "ICS_SEMANTIC_TASK_TYPES",
    "ICS_SEMANTIC_TOKENS_PER_MINUTE",
    "ICS_SEMANTIC_DAILY_TOKENS",
)
# How the indexing job paces and retries itself: described like the provider's, and passed to the
# job's service alone.
JOB_SETTINGS = (
    "ICS_SEMANTIC_LEASE_SECONDS",
    "ICS_SEMANTIC_RETRY_BASE_SECONDS",
    "ICS_SEMANTIC_RETRY_MAX_SECONDS",
    "ICS_SEMANTIC_PAUSE_SECONDS",
    "ICS_SEMANTIC_SWEEP_SECONDS",
    "ICS_SEMANTIC_RUN_TIMEOUT_SECONDS",
    "ICS_SEMANTIC_MAX_DOCUMENT_TOKENS",
)


class _ComposeLoader(yaml.SafeLoader):
    """SafeLoader that keeps the value of a Compose tag such as `!reset`."""


def _ignore_tag(loader: yaml.SafeLoader, suffix: str, node: yaml.Node) -> Any:
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node)
    return loader.construct_scalar(node)  # type: ignore[arg-type]


_ComposeLoader.add_multi_constructor("!", _ignore_tag)


def _load(text: str) -> dict[str, Any]:
    loaded = yaml.load(text, Loader=_ComposeLoader)  # a SafeLoader subclass
    return loaded or {}


def _env_names(service: dict[str, Any]) -> set[str]:
    env = service.get("environment") or {}
    if isinstance(env, list):
        return {item.split("=", 1)[0] for item in env}
    return set(env)


def _leaks(compose: dict[str, Any], allowed: set[str]) -> list[str]:
    """Services outside `allowed` that receive an ICS_SEMANTIC_* variable, directly or through
    an anchor or a merge key, or a whole env file (which would carry the key with it)."""
    found = []
    for name, service in (compose.get("services") or {}).items():
        if name in allowed:
            continue
        if any(var.startswith("ICS_SEMANTIC_") for var in _env_names(service)):
            found.append(name)
        elif service.get("env_file"):
            found.append(name)
    return sorted(found)


# ---------- child processes ----------


def test_child_env_withholds_every_ics_variable_and_keeps_the_rest(monkeypatch):
    monkeypatch.setenv("ICS_SEMANTIC_API_KEY", "sk-must-not-leak")
    monkeypatch.setenv("ICS_SECRET_KEY", "secret-of-the-parent")
    monkeypatch.setenv("ics_lowercase", "withheld too")
    monkeypatch.setenv("CHILD_KEPT", "kept")

    env = child_env({"ICS_EXTRA": "added"})

    assert env["CHILD_KEPT"] == "kept"
    assert env["ICS_EXTRA"] == "added"
    assert {name for name in env if name.upper().startswith("ICS_")} == {"ICS_EXTRA"}


@pytest.mark.asyncio
async def test_a_child_process_does_not_inherit_the_secrets_of_its_parent(monkeypatch):
    monkeypatch.setenv("ICS_SEMANTIC_API_KEY", "sk-must-not-leak")
    monkeypatch.setenv("ICS_SECRET_KEY", "secret-of-the-parent")
    monkeypatch.setenv("CHILD_KEPT", "kept")

    out = await run_child("tests.child_env_probe", [], b"", timeout=60)

    assert out is not None
    names = set(json.loads(out))
    # The child does see the rest of the environment, so the probe proves something.
    assert {"CHILD_KEPT", "PATH"} <= names
    assert not {name for name in names if name.upper().startswith("ICS_")}


@pytest.mark.asyncio
async def test_variables_a_caller_adds_reach_the_child_but_the_secrets_still_do_not(monkeypatch):
    monkeypatch.setenv("ICS_SEMANTIC_API_KEY", "sk-must-not-leak")

    async with child("tests.child_env_probe", [], env={"ICS_EXTRA": "1"}) as proc:
        out, _ = await proc.communicate(b"")

    names = set(json.loads(out))
    assert "ICS_EXTRA" in names
    assert "ICS_SEMANTIC_API_KEY" not in names


# ---------- compose ----------


_TRAP = """
x-shared: &shared
  ICS_SEMANTIC_API_KEY: ${ICS_SEMANTIC_API_KEY:-}
services:
  backend:
    environment:
      <<: *shared
  worker: &worker
    environment: &worker-env
      <<: *shared
  other-worker:
    <<: *worker
    command: ["run"]
  quiet:
    env_file: .env
  clean:
    environment:
      ICS_BASE_URL: x
"""


def test_the_review_sees_a_key_that_reaches_a_service_through_an_anchor_or_an_env_file():
    assert _leaks(_load(_TRAP), {"backend"}) == ["other-worker", "quiet", "worker"]


def test_the_review_reads_the_list_form_of_environment_too():
    compose = {"services": {"web": {"environment": ["ICS_SEMANTIC_API_KEY=x", "A=b"]}}}

    assert _leaks(compose, set()) == ["web"]


def test_compose_files_exist_to_review():
    assert "compose.yaml" in [path.name for path in COMPOSE_FILES]


@pytest.mark.parametrize("path", COMPOSE_FILES, ids=lambda path: path.name)
def test_only_the_backend_and_the_index_job_receive_the_embedding_key(path):
    compose = _load(path.read_text())

    assert _leaks(compose, KEY_HOLDERS) == [], (
        f"{path.name}: a service other than {sorted(KEY_HOLDERS)} receives an ICS_SEMANTIC_* "
        "variable or a whole env file. `ocr-worker` and `sheets-worker` copy `arq-worker`, so a "
        "variable added to the worker block reaches them too."
    )


def test_the_index_job_runs_in_a_service_of_its_own_that_holds_the_key():
    services = _load((ROOT / "compose.yaml").read_text())["services"]
    job = services["index-worker"]

    assert job["command"] == ["arq", "app.jobs.index_worker.IndexWorkerSettings"]
    assert {"ICS_SEMANTIC_API_KEY", "ICS_SEMANTIC_ENABLED", "ICS_DATABASE_URL"} <= _env_names(job)
    # No other worker runs it, and none of them holds the key.
    others = [
        name
        for name, service in services.items()
        if name.endswith("worker") and name != "index-worker"
    ]
    assert others and all(
        "ICS_SEMANTIC_API_KEY" not in _env_names(services[name]) for name in others
    )
    assert all(services[name]["command"] != job["command"] for name in others)


def test_the_index_job_joins_the_proxy_network_to_reach_a_gateway_there():
    job = _load((ROOT / "compose.yaml").read_text())["services"]["index-worker"]

    # The gateway often runs in the proxy's network (`edge`). Docker answers its service name only
    # inside that network; anywhere else the lookup falls through to the host's DNS, where a
    # `search` domain can turn the bare name into a public address with the port closed.
    assert {"ics", "edge"} <= set(job["networks"])


# ---------- documentation ----------


def test_every_setting_of_the_provider_layer_is_described_for_operators_and_passed_on():
    env_example = (ROOT / ".env.example").read_text()
    deploy = (ROOT / "docs" / "DEPLOY.md").read_text()
    backend_env = _env_names(_load((ROOT / "compose.yaml").read_text())["services"]["backend"])

    missing = []
    for var in PROVIDER_SETTINGS:
        if var.removeprefix("ICS_").lower() not in Settings.model_fields:
            missing.append(f"{var} is not a setting")
        if not re.search(rf"^#?\s*{var}=", env_example, re.MULTILINE):
            missing.append(f"{var} in .env.example")
        if var not in deploy:
            missing.append(f"{var} in docs/DEPLOY.md")
        if var not in backend_env:
            missing.append(f"{var} in the backend service of compose.yaml")

    assert missing == []


def test_every_setting_of_the_index_job_is_described_and_passed_to_its_service_only():
    env_example = (ROOT / ".env.example").read_text()
    deploy = (ROOT / "docs" / "DEPLOY.md").read_text()
    services = _load((ROOT / "compose.yaml").read_text())["services"]

    missing = []
    for var in JOB_SETTINGS:
        if var.removeprefix("ICS_").lower() not in Settings.model_fields:
            missing.append(f"{var} is not a setting")
        if not re.search(rf"^#?\s*{var}=", env_example, re.MULTILINE):
            missing.append(f"{var} in .env.example")
        if var not in deploy:
            missing.append(f"{var} in docs/DEPLOY.md")
        if var not in _env_names(services["index-worker"]):
            missing.append(f"{var} in the index-worker service of compose.yaml")
        if var in _env_names(services["backend"]):
            missing.append(f"{var} should not reach the backend service")

    assert missing == []
