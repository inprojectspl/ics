"""Arq worker entrypoint: `arq app.jobs.worker.WorkerSettings`. OCR runs are in
`ocr_worker`, automatic sheet syncs in `sheets_worker`."""

from __future__ import annotations

from typing import ClassVar

from arq import cron

from app.config import get_settings
from app.jobs.queue import worker_redis_settings
from app.jobs.tasks.cleanup import (
    cleanup_oauth_artifacts,
    cleanup_old_email_outbox,
    purge_trash,
    sweep_storage_cleanup,
)
from app.jobs.tasks.micro_applications import (
    microapp_control_retry,
    microapp_process_operation,
    microapp_sweeper,
)
from app.jobs.tasks.notify import notifications_sweeper, notify_asset_event
from app.jobs.tasks.ocr import ocr_sweeper
from app.jobs.tasks.outline import outline_stale_sweeper, rebuild_outline
from app.storage import close_storages


class WorkerSettings:
    # `ClassVar` for RUF012: Arq reads these as class-level constants.
    redis_settings = worker_redis_settings()
    functions: ClassVar[list] = [
        rebuild_outline,
        outline_stale_sweeper,
        cleanup_oauth_artifacts,
        cleanup_old_email_outbox,
        purge_trash,
        sweep_storage_cleanup,
        ocr_sweeper,
        notify_asset_event,
        notifications_sweeper,
        microapp_process_operation,
        microapp_control_retry,
        microapp_sweeper,
    ]
    cron_jobs: ClassVar[list] = [
        cron(outline_stale_sweeper, minute=set(range(0, 60))),  # every minute
        cron(cleanup_oauth_artifacts, minute={0, 5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55}),
        # Retention: once a day at 03:00, when load is low.
        cron(cleanup_old_email_outbox, hour={3}, minute={0}),
        # The trash keeps an asset to its purge date, not to the next night.
        cron(purge_trash, minute={17}),
        cron(sweep_storage_cleanup, minute={7, 27, 47}),
        cron(ocr_sweeper, minute=set(range(0, 60))),
        # Debounced version events and e-mail / Chat batches (ADR-0023).
        cron(notifications_sweeper, second=set(range(0, 60, 5)), timeout=60),
        # Micro-application operations, drains, cleanup and measurements.
        cron(microapp_sweeper, second={15, 45}, timeout=55),
    ]
    max_jobs = get_settings().arq_max_jobs
    job_timeout = get_settings().arq_job_timeout
    max_tries = 3
    keep_result = 60  # seconds, for status polling

    @staticmethod
    async def on_startup(ctx):
        import structlog

        from app.log_config import configure_logging

        configure_logging(get_settings())
        structlog.get_logger("arq").info("worker.started")

    @staticmethod
    async def on_shutdown(ctx):
        import structlog

        from app.services.notifications.channels import webpush

        await webpush.close_client()
        await close_storages()

        structlog.get_logger("arq").info("worker.shutdown")
