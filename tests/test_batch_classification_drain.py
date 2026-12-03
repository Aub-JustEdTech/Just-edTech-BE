"""Guards for the hourly batch-classification drain.

Covers the failure modes behind the 373k-chunk backlog: a once-a-day,
500-chunk submit; platform failures burning chunk retries; per-chunk
'failed' rows never being retried; completed-but-unapplied jobs being
stranded; and nothing alerting when the queue stalls. Everything is faked
(no DB, no OpenAI, no SMTP).

Run:
    poetry run pytest tests/test_batch_classification_drain.py -v
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.config import settings
from app.models.batch_classification_job import BatchClassificationJob
from app.models.pending_classification import PendingClassification
from app.services.heatmap_ingest import backlog_monitor
from app.services.heatmap_ingest.batch_classifier import (
    HIGH_FAILURE_PREFIX,
    BatchClassifier,
)
from app.tasks import batch_classification_tasks as tasks

# --------------------------------------------------------------------------
# poll_batch: platform failures must not spend chunk retry budget
# --------------------------------------------------------------------------


def _poll_classifier(status: str, error_codes: list[str] | None = None):
    errors = (
        SimpleNamespace(data=[SimpleNamespace(code=c, message=c) for c in error_codes])
        if error_codes
        else None
    )
    inst = BatchClassifier.__new__(BatchClassifier)
    inst._client = SimpleNamespace(
        batches=SimpleNamespace(
            retrieve=AsyncMock(return_value=SimpleNamespace(status=status, errors=errors))
        )
    )
    return inst


def _poll_db(job, rows):
    job_result = MagicMock()
    job_result.scalar_one_or_none.return_value = job
    rows_result = MagicMock()
    rows_result.scalars.return_value.all.return_value = rows
    db = MagicMock()
    db.execute = AsyncMock(side_effect=[job_result, rows_result])
    db.commit = AsyncMock()
    return db


def _submitted_row(retry_count: int = 0):
    return PendingClassification(
        document_id=1,
        qdrant_point_id="p",
        chunk_index=0,
        chunk_text="t",
        status="submitted",
        batch_id="b",
        retry_count=retry_count,
    )


@pytest.mark.parametrize(
    ("status", "codes"),
    [("failed", ["token_limit_exceeded"]), ("expired", None)],
)
async def test_platform_failure_resets_without_spending_retries(status, codes):
    row = _submitted_row(retry_count=3)  # would dead-letter if counted
    job = BatchClassificationJob(batch_id="b", status="in_progress")
    await _poll_classifier(status, codes).poll_batch(_poll_db(job, [row]), "b")

    assert row.status == "pending"
    assert row.retry_count == 3
    assert "not counted" in row.error_message


async def test_unknown_failure_still_counts_toward_dead_letter():
    row = _submitted_row(retry_count=3)
    job = BatchClassificationJob(batch_id="b", status="in_progress")
    await _poll_classifier("failed").poll_batch(_poll_db(job, [row]), "b")

    assert row.status == "dead_letter"


# --------------------------------------------------------------------------
# requeue_failed / circuit breaker
# --------------------------------------------------------------------------


async def test_requeue_failed_reports_counts():
    db = MagicMock()
    db.execute = AsyncMock(
        side_effect=[SimpleNamespace(rowcount=2), SimpleNamespace(rowcount=7)]
    )
    db.commit = AsyncMock()

    result = await BatchClassifier.__new__(BatchClassifier).requeue_failed(db)

    assert result == {"requeued": 7, "dead_lettered": 2}
    db.commit.assert_awaited_once()


def _jobs_db(jobs):
    result = MagicMock()
    result.scalars.return_value.all.return_value = jobs
    db = MagicMock()
    db.execute = AsyncMock(return_value=result)
    return db


def _job(status: str, error: str | None = None, bid: str = "b"):
    return BatchClassificationJob(batch_id=bid, status=status, error_message=error)


async def test_breaker_trips_after_consecutive_bad_jobs(monkeypatch):
    monkeypatch.setattr(settings, "HEATMAP_INGEST_BREAKER_CONSECUTIVE_BAD_JOBS", 2)
    jobs = [_job("failed", bid="b2"), _job("applied", f"{HIGH_FAILURE_PREFIX}: 9/10", "b1")]
    reason = await BatchClassifier.submission_pause_reason(_jobs_db(jobs))
    assert reason and "b2=failed" in reason


async def test_breaker_stays_closed_when_a_recent_job_was_good(monkeypatch):
    monkeypatch.setattr(settings, "HEATMAP_INGEST_BREAKER_CONSECUTIVE_BAD_JOBS", 2)
    jobs = [_job("applied", bid="b2"), _job("failed", bid="b1")]
    assert await BatchClassifier.submission_pause_reason(_jobs_db(jobs)) is None


async def test_breaker_needs_enough_history(monkeypatch):
    monkeypatch.setattr(settings, "HEATMAP_INGEST_BREAKER_CONSECUTIVE_BAD_JOBS", 2)
    assert await BatchClassifier.submission_pause_reason(_jobs_db([_job("failed")])) is None


# --------------------------------------------------------------------------
# submit loop (the hourly drain)
# --------------------------------------------------------------------------


@pytest.fixture
def drain(monkeypatch):
    """Patch the task's collaborators; returns the fake classifier."""
    monkeypatch.setattr(settings, "HEATMAP_INGEST_MAX_BATCHES_PER_RUN", 4)
    monkeypatch.setattr(settings, "HEATMAP_INGEST_MAX_INFLIGHT_CHUNKS", 3000)
    monkeypatch.setattr(settings, "HEATMAP_INGEST_SUBMIT_MAX_RSS_MB", 1200)
    monkeypatch.setattr(tasks, "_current_rss_mb", lambda: 300.0)

    @asynccontextmanager
    async def fake_session():
        yield MagicMock()

    monkeypatch.setattr(tasks, "AsyncSessionLocal", fake_session)

    fake = MagicMock()
    fake.submission_pause_reason = AsyncMock(return_value=None)
    fake.requeue_failed = AsyncMock(return_value={"requeued": 0, "dead_lettered": 0})
    fake.inflight_chunk_count = AsyncMock(return_value=0)
    counter = iter(range(1, 100))
    fake.submit_pending_batch = AsyncMock(
        side_effect=lambda db, max_chunks=None: SimpleNamespace(
            batch_id=f"batch_{next(counter)}", chunk_count=500
        )
    )
    monkeypatch.setattr(
        "app.services.heatmap_ingest.batch_classifier.BatchClassifier",
        lambda: fake,
    )
    return fake


async def test_drain_submits_up_to_max_batches_per_run(drain):
    result = await tasks._submit_pending_batch_async()

    assert len(result["batches"]) == 4
    assert result["chunk_count"] == 2000
    assert result["stop_reason"] == "max batches per run reached"


async def test_drain_stops_when_nothing_pending(drain):
    drain.submit_pending_batch.side_effect = [
        SimpleNamespace(batch_id="b1", chunk_count=120),
        None,
    ]
    result = await tasks._submit_pending_batch_async()

    assert result["chunk_count"] == 120
    assert result["stop_reason"] == "no pending chunks"


async def test_drain_respects_inflight_ceiling(drain):
    drain.inflight_chunk_count.return_value = 3000
    result = await tasks._submit_pending_batch_async()

    assert result["submitted"] is False
    assert "in-flight ceiling" in result["stop_reason"]
    drain.submit_pending_batch.assert_not_awaited()


async def test_drain_caps_batch_to_remaining_inflight_room(drain):
    drain.inflight_chunk_count.return_value = 2800
    await tasks._submit_pending_batch_async()

    assert drain.submit_pending_batch.await_args.kwargs["max_chunks"] == 200


async def test_drain_stops_when_worker_rss_is_high(drain, monkeypatch):
    monkeypatch.setattr(tasks, "_current_rss_mb", lambda: 1500.0)
    result = await tasks._submit_pending_batch_async()

    assert result["submitted"] is False
    assert "RSS" in result["stop_reason"]
    drain.submit_pending_batch.assert_not_awaited()


async def test_drain_paused_by_breaker_unless_forced(drain):
    drain.submission_pause_reason.return_value = "last 2 finished batch jobs were bad"

    paused = await tasks._submit_pending_batch_async()
    assert paused == {"submitted": False, "paused": "last 2 finished batch jobs were bad"}
    drain.submit_pending_batch.assert_not_awaited()

    forced = await tasks._submit_pending_batch_async(force=True)
    assert forced["submitted"] is True


# --------------------------------------------------------------------------
# backlog alert
# --------------------------------------------------------------------------


def test_alert_not_sent_without_recipient(monkeypatch):
    monkeypatch.setattr(settings, "HEATMAP_ALERT_EMAIL_TO", None)
    send = MagicMock()
    monkeypatch.setattr(backlog_monitor, "send_email", send)

    health = {"problems": ["x"], "status_counts": {"pending": 9}}
    assert backlog_monitor.send_backlog_alert(health) is False
    send.assert_not_called()


def test_alert_emails_configured_recipient(monkeypatch):
    monkeypatch.setattr(settings, "HEATMAP_ALERT_EMAIL_TO", "ops@example.com")
    send = MagicMock(return_value=True)
    monkeypatch.setattr(backlog_monitor, "send_email", send)

    health = {"problems": ["5000 chunks pending"], "status_counts": {"pending": 5000}}
    assert backlog_monitor.send_backlog_alert(health) is True
    to, subject, html, text = send.call_args.args
    assert to == "ops@example.com"
    assert "5000 chunks pending" in html and "5000 chunks pending" in text
