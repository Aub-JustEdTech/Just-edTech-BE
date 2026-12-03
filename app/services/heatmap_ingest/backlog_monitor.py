"""Health check for the chunk-classification backlog.

The hourly submit cron cannot tell anyone that it is falling behind, so this
module computes a few cheap indicators and, when something is off, emails
HEATMAP_ALERT_EMAIL_TO (SMTP via app/utils/email.py). It is read-only.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.batch_classification_job import BatchClassificationJob
from app.models.pending_classification import PendingClassification
from app.services.heatmap_ingest.batch_classifier import (
    IN_FLIGHT_STATUSES,
    BatchClassifier,
)
from app.utils.email import send_email

logger = logging.getLogger(__name__)

# OpenAI expires a batch after its 24h completion window, so an in-flight job
# much older than that is stuck on our side (poll task not running?).
STUCK_INFLIGHT_HOURS = 26
UNAPPLIED_COMPLETED_HOURS = 2


async def collect_backlog_health(db: AsyncSession) -> dict[str, Any]:
    """Return counts, ages and a list of human-readable ``problems``."""
    now = datetime.now(UTC)

    status_counts = {
        status: int(count)
        for status, count in (
            await db.execute(
                select(PendingClassification.status, func.count()).group_by(
                    PendingClassification.status
                )
            )
        ).all()
    }
    pending = status_counts.get("pending", 0)

    oldest_pending = (
        await db.execute(
            select(func.min(PendingClassification.created_at)).where(
                PendingClassification.status == "pending"
            )
        )
    ).scalar_one()
    oldest_pending_hours = (
        round((now - oldest_pending).total_seconds() / 3600, 1)
        if oldest_pending
        else 0.0
    )

    dead_recent = int(
        (
            await db.execute(
                select(func.count()).where(
                    PendingClassification.status == "dead_letter",
                    PendingClassification.updated_at >= now - timedelta(hours=24),
                )
            )
        ).scalar_one()
    )

    stuck_inflight = int(
        (
            await db.execute(
                select(func.count()).where(
                    BatchClassificationJob.status.in_(IN_FLIGHT_STATUSES),
                    BatchClassificationJob.submitted_at
                    < now - timedelta(hours=STUCK_INFLIGHT_HOURS),
                )
            )
        ).scalar_one()
    )
    unapplied_completed = int(
        (
            await db.execute(
                select(func.count()).where(
                    BatchClassificationJob.status == "completed",
                    BatchClassificationJob.completed_at
                    < now - timedelta(hours=UNAPPLIED_COMPLETED_HOURS),
                )
            )
        ).scalar_one()
    )
    paused = await BatchClassifier.submission_pause_reason(db)

    problems: list[str] = []
    if paused:
        problems.append(f"Submission is paused by the circuit breaker: {paused}")
    if pending > settings.HEATMAP_ALERT_PENDING_THRESHOLD:
        problems.append(
            f"{pending} chunks pending (threshold "
            f"{settings.HEATMAP_ALERT_PENDING_THRESHOLD})"
        )
    if oldest_pending_hours > settings.HEATMAP_ALERT_OLDEST_PENDING_HOURS:
        problems.append(
            f"Oldest pending chunk is {oldest_pending_hours}h old (threshold "
            f"{settings.HEATMAP_ALERT_OLDEST_PENDING_HOURS}h)"
        )
    if dead_recent:
        problems.append(f"{dead_recent} chunk(s) moved to dead_letter in the last 24h")
    if stuck_inflight:
        problems.append(
            f"{stuck_inflight} batch job(s) in flight for more than "
            f"{STUCK_INFLIGHT_HOURS}h (is the poll task running?)"
        )
    if unapplied_completed:
        problems.append(
            f"{unapplied_completed} completed batch job(s) not applied after "
            f"{UNAPPLIED_COMPLETED_HOURS}h"
        )

    return {
        "status_counts": status_counts,
        "oldest_pending_hours": oldest_pending_hours,
        "dead_letter_last_24h": dead_recent,
        "stuck_inflight_jobs": stuck_inflight,
        "unapplied_completed_jobs": unapplied_completed,
        "breaker": paused,
        "problems": problems,
    }


def send_backlog_alert(health: dict[str, Any]) -> bool:
    """Email the problem list. Returns False when no recipient is set or the
    send failed (always logged)."""
    to_email = settings.HEATMAP_ALERT_EMAIL_TO
    if not to_email:
        logger.warning("HEATMAP_ALERT_EMAIL_TO is not set; alert not emailed.")
        return False

    problems = "".join(f"<li>{p}</li>" for p in health["problems"])
    counts = "".join(
        f"<tr><td>{k}</td><td>{v}</td></tr>"
        for k, v in sorted(health["status_counts"].items())
    )
    html = (
        "<h3>Heatmap chunk classification needs attention</h3>"
        f"<ul>{problems}</ul>"
        "<p>pending_classifications by status:</p>"
        f"<table border='1' cellpadding='4'>{counts}</table>"
        "<p>If submission is paused, fix the cause and run "
        "<code>submit_pending_batch_classification</code> with "
        "<code>force=true</code>.</p>"
    )
    text = (
        "Heatmap chunk classification needs attention:\n- "
        + "\n- ".join(health["problems"])
        + f"\n\nBy status: {health['status_counts']}"
    )
    return send_email(
        to_email, "[Just EdTech] Chunk classification backlog alert", html, text
    )
