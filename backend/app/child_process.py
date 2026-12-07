"""Child processes of the pure parsers (`python -m app.<module>`).

Untrusted file bytes (PDF, Office, OCR input) are parsed only in a child:
it can be killed on a timeout and held to a memory limit, which a thread
cannot. Every parent goes through `child` so the child is always reaped,
whether the parent finishes, times out or is cancelled.
"""

from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from pathlib import Path

_BACKEND_ROOT = Path(__file__).resolve().parents[1]

# A parsing child reads untrusted file bytes, and the environment of its parent
# holds every secret ICS is configured with: the database URL, the secret key,
# storage and OAuth keys, the key of the embedding provider (ADR-0036). The
# children import only pure modules and read no `ICS_*` variable, so none is
# passed on; what a caller adds through `env` is. This keeps the variables out
# of the child's environment. It is hygiene, not a sandbox: a child running as
# the same user could still read its parent's environment through /proc.
_WITHHELD_ENV_PREFIXES = ("ICS_",)


def child_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment of a child: the parent's without its `ICS_*` variables,
    plus `extra`."""
    env = {
        name: value
        for name, value in os.environ.items()
        if not name.upper().startswith(_WITHHELD_ENV_PREFIXES)
    }
    if extra:
        env.update(extra)
    return env


@asynccontextmanager
async def child(
    module: str,
    args: Sequence[str],
    *,
    line_limit: int | None = None,
    env: Mapping[str, str] | None = None,
) -> AsyncIterator[asyncio.subprocess.Process]:
    """A running `python -m module args...` with piped stdin and stdout,
    killed and reaped on the way out if it is still alive. `env` is added
    to the parent's environment minus its `ICS_*` variables (`child_env`)."""
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        module,
        *args,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        cwd=_BACKEND_ROOT,
        env=child_env(env),
        # asyncio's own default line limit is 64 KiB.
        limit=line_limit or 2**16,
    )
    try:
        yield proc
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


async def run_child(module: str, args: Sequence[str], data: bytes, timeout: float) -> bytes | None:
    """Feed `data` to the child and return its stdout; None when it failed
    (non-zero exit or no output). Raises `TimeoutError` past `timeout`."""
    async with child(module, args) as proc:
        out, _ = await asyncio.wait_for(proc.communicate(data), timeout=timeout)
    if proc.returncode != 0 or not out:
        return None
    return out
