"""Structured logs on stdout: one JSON object per line, or a readable line
in debug mode. The log agent of the host collects them; there is no metrics
endpoint (see CONTRIBUTING.md)."""

from __future__ import annotations

import logging

import structlog

from app.config import Settings


def configure_logging(settings: Settings) -> None:
    """Set the format and the level (`ICS_LOG_LEVEL`) of every structlog
    logger of this process. Called once by the API and by each worker."""
    level = logging.getLevelNamesMapping().get(settings.log_level.strip().upper())
    if level is None:
        raise ValueError(f"ICS_LOG_LEVEL: unknown level {settings.log_level!r}")
    processors: list[structlog.typing.Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
    ]
    if settings.debug:
        processors.append(structlog.dev.ConsoleRenderer(colors=False))
    else:
        processors += [structlog.processors.format_exc_info, structlog.processors.JSONRenderer()]
    structlog.configure(
        processors=processors,
        wrapper_class=structlog.make_filtering_bound_logger(level),
        logger_factory=structlog.PrintLoggerFactory(),
        # Tests capture log entries, which a cached logger would bypass.
        cache_logger_on_first_use=False,
    )
