"""
Celery tasks for OpenAI Batch API chunk classification.

Three scheduled tasks:
  - submit_pending_batch_classification: HOURLY. Drains status='pending'
    rows from pending_classifications in up to
    HEATMAP_INGEST_MAX_BATCHES_PER_RUN batches (each capped at
    HEATMAP_INGEST_BATCH_SIZE chunks / _MAX_BYTES so the 2G worker never
    holds more than one batch in memory), uploads each to OpenAI's Batch API
    (OPENAI_API_KEY only — never OpenRouter), and flips rows to 'submitted'.
    Guards: in-flight chunk ceiling (OpenAI enqueued-token limit), worker RSS
    ceiling, and a circuit breaker after consecutive bad jobs.
  - poll_batch_classification: every 15 minutes. For every in-flight batch
    job — and every 'completed' job whose results were never applied —
    refreshes status from OpenAI and applies the results (writes to Qdrant +
    heatmap_aggregate).
  - monitor_classification_backlog: daily. Logs backlog health and emails
    HEATMAP_ALERT_EMAIL_TO when it is unhealthy.

These run on the default queue (not the scraping or documents queues) so
they don't compete with the heavy ingest path.
"""

import gc
import logging

from sqlalchemy import select

from app.celery_app import celery_app
from app.core.config import settings
from app.db.connector import AsyncSessionLocal
from app.models.batch_classification_job import BatchClassificationJob
from app.services.heatmap_ingest.batch_classifier import IN_FLIGHT_STATUSES
from app.tasks.loop_utils import get_event_loop

logger = logging.getLogger(__name__)


def _current_rss_mb() -> float | None:
    """Resident set size of this process in MB (Linux), else None."""
    try:
        with open("/proc/self/status") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


@celery_app.task(
    name="submit_pending_batch_classification",
    bind=True,
    max_retries=1,
)
def submit_pending_batch_classification_task(self, force: bool = False) -> dict:
    """
    Submit pending chunk classifications to OpenAI's Batch API.

    Scheduled hourly. ``force=True`` bypasses the circuit breaker (use after
    fixing whatever tripped it). Can also be triggered manually for a
    backfill (see scripts/backfill/run_heatmap_backfill.py).
    """
    loop = get_event_loop()
    try:
        result = loop.run_until_complete(_submit_pending_batch_async(force=force))
        logger.info(f"submit_pending_batch_classification: {result}")
        return result
    except Exception as exc:
        logger.error(
            f"submit_pending_batch_classification failed: {exc}",
            exc_info=True,
        )
        raise self.retry(exc=exc, countdown=300) from exc


async def _submit_pending_batch_async(force: bool = False) -> dict:
    """Drain pending rows in several bounded batches.

    Memory: every batch uses its own session and is released (gc) before the
    next one is built, so peak usage is one batch (<= BATCH_SIZE rows /
    BATCH_MAX_BYTES) no matter how many batches run. The loop also stops if
    the worker RSS is already high.
    """
    from app.services.heatmap_ingest.batch_classifier import BatchClassifier

    max_batches = max(1, int(settings.HEATMAP_INGEST_MAX_BATCHES_PER_RUN))
    inflight_cap = int(settings.HEATMAP_INGEST_MAX_INFLIGHT_CHUNKS)
    rss_cap = int(settings.HEATMAP_INGEST_SUBMIT_MAX_RSS_MB)

    classifier = BatchClassifier()
    batches: list[dict] = []
    stop_reason = "max batches per run reached"

    async with AsyncSessionLocal() as db:
        if not force:
            paused = await classifier.submission_pause_reason(db)
            if paused:
                logger.error(
                    "Batch classification submission PAUSED by circuit "
                    "breaker: %s. Fix the cause, then run the task with "
                    "force=true to resume.",
                    paused,
                )
                return {"submitted": False, "paused": paused}
        # Retry per-chunk failures from earlier batches before building new ones.
        requeue = await classifier.requeue_failed(db)

    for _ in range(max_batches):
        rss = _current_rss_mb()
        if rss_cap and rss is not None and rss > rss_cap:
            stop_reason = f"worker RSS {rss:.0f} MB > {rss_cap} MB"
            break

        async with AsyncSessionLocal() as db:
            room = inflight_cap - await classifier.inflight_chunk_count(db)
            if room <= 0:
                stop_reason = f"in-flight ceiling {inflight_cap} chunks reached"
                break
            job = await classifier.submit_pending_batch(db, max_chunks=room)
            if job is None:
                stop_reason = "no pending chunks"
                break
            batches.append({"batch_id": job.batch_id, "chunk_count": job.chunk_count})
        gc.collect()

    logger.info(
        "submit_pending_batch_classification: %d batch(es), stop=%s",
        len(batches),
        stop_reason,
    )
    return {
        "submitted": bool(batches),
        "batches": batches,
        "chunk_count": sum(b["chunk_count"] for b in batches),
        "stop_reason": stop_reason,
        "requeue": requeue,
    }


@celery_app.task(
    name="poll_batch_classification",
    bind=True,
    max_retries=1,
)
def poll_batch_classification_task(self) -> dict:
    """
    Poll all in-flight batch jobs and apply results for any that completed.

    Scheduled every 15 minutes. A job is 'in-flight' while OpenAI is still
    working on it. A job left at 'completed' (OpenAI finished but applying
    results failed, e.g. Qdrant was down) is also revisited — nothing else
    would ever apply it, stranding its rows at 'submitted'.
    """
    loop = get_event_loop()
    try:
        result = loop.run_until_complete(_poll_batches_async())
        logger.info(f"poll_batch_classification: {result}")
        return result
    except Exception as exc:
        logger.error(
            f"poll_batch_classification failed: {exc}", exc_info=True
        )
        raise self.retry(exc=exc, countdown=120) from exc


async def _poll_batches_async() -> dict:
    from app.services.heatmap_ingest.batch_classifier import BatchClassifier

    async with AsyncSessionLocal() as db:
        # Find all in-flight batches. We poll each one; if it's completed,
        # poll_batch (called inside apply_batch_results) will flip it to
        # 'completed' and then apply_batch_results applies the results.
        in_flight = (
            await db.execute(
                select(BatchClassificationJob).where(
                    BatchClassificationJob.status.in_(
                        [*IN_FLIGHT_STATUSES, "completed"]
                    )
                )
            )
        ).scalars().all()

        if not in_flight:
            return {"polled": 0, "applied": 0, "failed": 0}

        classifier = BatchClassifier()
        applied = 0
        failed = 0
        for job in in_flight:
            try:
                # Refresh status first.
                refreshed = await classifier.poll_batch(db, job.batch_id)
                if refreshed.status == "completed":
                    stats = await classifier.apply_batch_results(db, job.batch_id)
                    applied += stats.get("applied", 0)
                    failed += stats.get("failed", 0)
                elif refreshed.status in ("failed", "expired", "cancelled"):
                    failed += 1
                    logger.warning(
                        f"Batch {job.batch_id} ended in status "
                        f"{refreshed.status}: {refreshed.error_message}"
                    )
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    f"Failed to process batch {job.batch_id}: {exc}",
                    exc_info=True,
                )
                failed += 1

        return {
            "polled": len(in_flight),
            "applied": applied,
            "failed": failed,
        }


@celery_app.task(name="apply_batch_results", bind=True, max_retries=1)
def apply_batch_results_task(self, batch_id: str) -> dict:
    """
    Manually apply results for a specific completed batch.

    Useful for the backfill script (Phase 8) where we want to block on a
    specific batch rather than wait for the 15-min poller.
    """
    loop = get_event_loop()
    try:
        result = loop.run_until_complete(_apply_batch_async(batch_id))
        logger.info(f"apply_batch_results({batch_id}): {result}")
        return result
    except Exception as exc:
        logger.error(
            f"apply_batch_results failed for {batch_id}: {exc}",
            exc_info=True,
        )
        raise self.retry(exc=exc, countdown=120) from exc


async def _apply_batch_async(batch_id: str) -> dict:
    from app.services.heatmap_ingest.batch_classifier import BatchClassifier

    async with AsyncSessionLocal() as db:
        classifier = BatchClassifier()
        return await classifier.apply_batch_results(db, batch_id)


@celery_app.task(name="monitor_classification_backlog", bind=True, max_retries=0)
def monitor_classification_backlog_task(self) -> dict:
    """Log backlog health and email HEATMAP_ALERT_EMAIL_TO when unhealthy."""
    loop = get_event_loop()
    return loop.run_until_complete(_monitor_backlog_async())


async def _monitor_backlog_async() -> dict:
    from app.services.heatmap_ingest.backlog_monitor import (
        collect_backlog_health,
        send_backlog_alert,
    )

    async with AsyncSessionLocal() as db:
        health = await collect_backlog_health(db)

    if health["problems"]:
        logger.error("classification backlog UNHEALTHY: %s", health)
        health["alert_sent"] = send_backlog_alert(health)
    else:
        logger.info("classification backlog healthy: %s", health)
    return health
