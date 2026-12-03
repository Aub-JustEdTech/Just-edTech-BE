"""
OpenAI Batch API classifier for heatmap chunk-level taxonomy tagging.

Lifecycle:
  1. step6_accumulate_batch (in document_pipeline.py) inserts one row into
     `pending_classifications` per chunk after step5_store_vectors stores
     them in Qdrant. Rows start with status='pending'.

  2. submit_pending_batch() pulls all status='pending' rows, builds a JSONL
     file (one line per chunk using the prompt from Phase 1's eval
     harness), uploads to S3, submits via openai.batches.create with
     endpoint /v1/chat/completions, and flips rows to status='submitted'.

  3. poll_batch(batch_id) refreshes a job's status from OpenAI.

  4. apply_batch_results(batch_id) downloads the output JSONL, parses each
     result, calls qdrant set_payload per point (topics, action_types,
     subtopics, evidence_quote, off_topic, classified=true), upserts into
     heatmap_aggregate, and flips rows to status='applied'.

Cost: ~$155 for the one-off 2.5M-chunk backfill, ~$6-12/month incremental.
"""

import asyncio
import io
import json
import logging
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.batch_classification_job import BatchClassificationJob
from app.models.heatmap_aggregate import HeatmapAggregate
from app.models.pending_classification import PendingClassification
from app.services.heatmap_ingest.prompt import (
    build_batch_request_line,
    serialize_batch_line,
)
from app.services.heatmap_ingest.taxonomy import ChunkClassification
from app.services.llm.client import (
    get_openai_batch_client,
    strip_model_provider_prefix,
)
from app.utils.s3 import S3Manager

logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


# OpenAI batch lifecycle states in which the job still occupies the org's
# enqueued-token budget (and still needs polling).
IN_FLIGHT_STATUSES: tuple[str, ...] = (
    "submitted",
    "validating",
    "in_progress",
    "finalizing",
    "cancelling",
)

# Batch-level error codes that say nothing about the chunks' content: the
# platform refused or dropped the batch. Resetting the chunks must NOT spend
# their retry budget, or an outage dead-letters healthy rows.
CAPACITY_ERROR_CODES: frozenset[str] = frozenset(
    {
        "token_limit_exceeded",
        "rate_limit_exceeded",
        "insufficient_quota",
        "server_error",
    }
)

HIGH_FAILURE_PREFIX = "high_failure_rate"


class BatchClassifier:
    """
    Orchestrates OpenAI Batch API submissions for chunk classification.

    One instance per process; methods are async and take a session so they
    can be called from Celery tasks or scripts.
    """

    def __init__(self, model: str | None = None):
        # OpenAI Batch JSONL requires bare model ids (gpt-6-luna), not
        # OpenRouter-style openai/gpt-6-luna prefixes.
        self._model = strip_model_provider_prefix(
            model
            or getattr(
                settings, "HEATMAP_INGEST_CHUNK_CLASSIFIER_MODEL", "openai/gpt-6-luna"
            )
        )
        self._client = get_openai_batch_client()
        # Reuse a single S3Manager instance.
        self._s3 = S3Manager(
            bucket_name=settings.S3_BUCKET_NAME,
            region_name=settings.S3_REGION,
            aws_access_key_id=settings.AWS_ACCESS_KEY_ID,
            aws_secret_access_key=settings.AWS_SECRET_ACCESS_KEY,
        )

    async def _wait_for_file_processed(
        self,
        file_id: str,
        *,
        poll_interval_s: float = 1.0,
        timeout_s: float = 60.0,
    ) -> None:
        """Block until an uploaded Files API object reaches status='processed'.

        Immediately calling batches.create with a freshly-created file_id can
        fail with "Cannot find file ... or organization does not have access
        to it" even though the file is valid and shows status='processed'
        moments later -- OpenAI's file-create and batch-create paths read
        from backends that aren't always consistent within the first second.
        A short poll here avoids burning a whole batch (and a retry_count) on
        that race.
        """
        elapsed = 0.0
        while elapsed < timeout_s:
            file_obj = await self._client.files.retrieve(file_id)
            if file_obj.status == "processed":
                return
            if file_obj.status in ("error",):
                raise RuntimeError(
                    f"File {file_id} failed processing on OpenAI's side "
                    f"(status={file_obj.status})."
                )
            await asyncio.sleep(poll_interval_s)
            elapsed += poll_interval_s
        logger.warning(
            "File %s did not reach status='processed' within %ss; "
            "proceeding anyway.",
            file_id,
            timeout_s,
        )

    # ------------------------------------------------------------------
    # 1. Submit
    # ------------------------------------------------------------------

    async def submit_pending_batch(
        self, db: AsyncSession, max_chunks: int | None = None
    ) -> BatchClassificationJob | None:
        """
        Pull status='pending' rows, build + upload JSONL, submit to the
        OpenAI Batch API. Returns the new job row, or None if no pending
        rows existed.

        Always uses OpenAI Files/Batches (via get_openai_batch_client), even
        when LLM_API_PROVIDER=openrouter for the rest of the app. OpenRouter
        has no Batch API; the old inline chat path is intentionally gone so
        the daily cron cannot starve the single ingest worker.

        ``max_chunks`` lowers the per-batch row cap below
        HEATMAP_INGEST_BATCH_SIZE (used to stay under the in-flight budget).
        """
        # Defaults match settings (500 / 20 MB) — sized for the 2G ingest
        # worker. Larger values OOM the fork child during JSONL build.
        batch_size = int(getattr(settings, "HEATMAP_INGEST_BATCH_SIZE", 500))
        max_bytes = int(
            getattr(settings, "HEATMAP_INGEST_BATCH_MAX_BYTES", 20 * 1024 * 1024)
        )
        if max_chunks is not None:
            batch_size = min(batch_size, max_chunks)
        if batch_size <= 0:
            return None

        pending_rows = (
            (
                await db.execute(
                    select(PendingClassification)
                    .where(PendingClassification.status == "pending")
                    .order_by(PendingClassification.id)
                    .limit(batch_size)
                )
            )
            .scalars()
            .all()
        )
        if not pending_rows:
            logger.info("No pending classifications to submit.")
            return None

        logger.info(f"Building batch of up to {len(pending_rows)} chunks for submission.")

        # Build the JSONL payload.
        # Resolve state per document so the state vocabulary pack (A3b) is
        # injected into each chunk's prompt. Cached per call to avoid
        # repeated DB hits within a single batch.
        doc_state_cache: dict[int, str | None] = {}
        lines: list[str] = []
        running_bytes = 0
        skipped_for_size = 0
        for row in pending_rows:
            if row.document_id not in doc_state_cache:
                doc_state_cache[row.document_id] = await self._state_for_doc(
                    db, row.document_id
                )
            request = build_batch_request_line(
                custom_id=str(row.id),
                chunk_text=row.chunk_text,
                entity_type=row.entity_type,
                meeting_date=(
                    row.meeting_date.isoformat() if row.meeting_date else None
                ),
                state=doc_state_cache[row.document_id],
                model=self._model,
            )
            line = serialize_batch_line(request)
            line_bytes = len(line.encode("utf-8")) + 1  # +1 for the newline
            if running_bytes + line_bytes > max_bytes and lines:
                # Stop here; remaining rows stay 'pending' for the next submit.
                skipped_for_size += 1
                continue
            lines.append(line)
            running_bytes += line_bytes

        if skipped_for_size:
            logger.info(
                f"Stopping batch at {len(lines)} rows / "
                f"{running_bytes / 1024 / 1024:.1f} MB "
                f"(max {max_bytes / 1024 / 1024:.0f} MB); {skipped_for_size} "
                f"row(s) left 'pending' for the next submit."
            )

        pending_rows = pending_rows[: len(lines)]
        jsonl_bytes = ("\n".join(lines) + "\n").encode("utf-8")

        # Upload to S3.
        s3_key = (
            f"heatmap_ingest/batch_classification/"
            f"{_utcnow().strftime('%Y%m%d_%H%M%S')}/input.jsonl"
        )
        s3_url = await self._s3.upload_file_object(jsonl_bytes, s3_key)

        # Submit to OpenAI Batch API.
        # The input file must be uploaded via the OpenAI Files API first.
        file_obj = await self._client.files.create(
            file=("input.jsonl", io.BytesIO(jsonl_bytes), "application/jsonl"),
            purpose="batch",
        )
        # files.create can return before the file is queryable by
        # batches.create on OpenAI's backend -- calling batches.create
        # immediately intermittently fails with "Cannot find file ... or
        # organization does not have access to it" even though the file
        # shows status="processed" moments later via files.retrieve/list.
        # Poll the file's own status until it flips to "processed" first.
        await self._wait_for_file_processed(file_obj.id)
        batch = await self._client.batches.create(
            input_file_id=file_obj.id,
            endpoint="/v1/chat/completions",
            completion_window="24h",
            metadata={
                "purpose": "heatmap_chunk_classification",
                "chunk_count": str(len(pending_rows)),
                "input_s3_key": s3_key,
            },
        )

        # Persist the job row.
        job = BatchClassificationJob(
            batch_id=batch.id,
            input_jsonl_s3_key=s3_key,
            chunk_count=len(pending_rows),
            status=batch.status or "submitted",
            submitted_at=_utcnow(),
        )
        db.add(job)

        # Flip pending rows to 'submitted' and stamp the batch_id.
        for row in pending_rows:
            row.status = "submitted"
            row.batch_id = batch.id

        await db.commit()
        logger.info(
            f"Submitted batch {batch.id} ({len(pending_rows)} chunks, "
            f"input file {file_obj.id}, s3 {s3_url})"
        )
        return job

    # ------------------------------------------------------------------
    # 2. Poll
    # ------------------------------------------------------------------

    async def poll_batch(self, db: AsyncSession, batch_id: str) -> BatchClassificationJob:
        """Refresh a batch job's status from OpenAI.

        If the batch ended in failed/expired/cancelled, resets its
        still-'submitted' pending_classifications rows back to 'pending' so
        the next submit picks them back up -- otherwise they'd be stranded
        pointing at a dead batch_id forever.

        Each reset increments the row's retry_count. Once it exceeds
        HEATMAP_INGEST_MAX_BATCH_RETRIES, the row is parked at
        'dead_letter' instead of 'pending' -- a batch failing repeatedly for
        a content reason (not a transient bug) would otherwise retry on
        every daily submit forever.
        """
        job = (
            await db.execute(
                select(BatchClassificationJob).where(
                    BatchClassificationJob.batch_id == batch_id
                )
            )
        ).scalar_one_or_none()
        if job is None:
            raise ValueError(f"No BatchClassificationJob for batch_id={batch_id!r}")

        batch = await self._client.batches.retrieve(batch_id)
        job.status = batch.status or job.status
        if batch.status in ("completed", "failed", "expired", "cancelled"):
            job.completed_at = _utcnow()
            if getattr(batch, "errors", None):
                errs = batch.errors.data or [] if hasattr(batch.errors, "data") else []
                job.error_message = "; ".join(
                    (getattr(e, "message", "") or "") for e in errs
                ) or None

        if batch.status in ("failed", "expired", "cancelled"):
            # Platform-side endings (capacity / outage / 24h expiry) say
            # nothing about the chunks, so they must not spend retry budget.
            count_retry = not self._is_platform_failure(batch)
            stranded = (
                (
                    await db.execute(
                        select(PendingClassification).where(
                            PendingClassification.batch_id == batch_id,
                            PendingClassification.status == "submitted",
                        )
                    )
                )
                .scalars()
                .all()
            )
            max_retries = int(
                getattr(settings, "HEATMAP_INGEST_MAX_BATCH_RETRIES", 3)
            )
            reset_count = 0
            dead_lettered = 0
            for row in stranded:
                if count_retry:
                    row.retry_count += 1
                row.batch_id = None
                if row.retry_count > max_retries:
                    row.status = "dead_letter"
                    row.error_message = (
                        f"batch {batch_id} ended {batch.status}; exceeded "
                        f"max retries ({max_retries})"
                    )
                    dead_lettered += 1
                else:
                    row.status = "pending"
                    row.error_message = (
                        f"batch {batch_id} ended {batch.status}; "
                        f"retry {row.retry_count}/{max_retries}"
                        + ("" if count_retry else " (platform failure, not counted)")
                    )
                    reset_count += 1
            if stranded:
                logger.warning(
                    f"Batch {batch_id} ended {batch.status}; reset "
                    f"{reset_count} chunk(s) back to pending for resubmission, "
                    f"{dead_lettered} chunk(s) moved to dead_letter "
                    f"(exceeded {max_retries} retries)"
                )

        await db.commit()
        logger.info(f"Batch {batch_id} status: {job.status}")
        return job

    @staticmethod
    def _is_platform_failure(batch: Any) -> bool:
        """True when a failed/expired batch was the platform's doing.

        Expiry (24h window elapsed) and capacity/outage error codes are not
        evidence that the chunks are bad. Cancellation and unknown failures
        keep counting so a genuinely poisonous chunk still dead-letters.
        """
        if batch.status == "expired":
            return True
        errors = getattr(batch, "errors", None)
        data = (getattr(errors, "data", None) or []) if errors else []
        return any(
            getattr(e, "code", None) in CAPACITY_ERROR_CODES for e in data
        )

    # ------------------------------------------------------------------
    # 2b. Guards for the hourly drain
    # ------------------------------------------------------------------

    @staticmethod
    async def inflight_chunk_count(db: AsyncSession) -> int:
        """Chunks currently occupying OpenAI's enqueued-token budget."""
        total = (
            await db.execute(
                select(func.coalesce(func.sum(BatchClassificationJob.chunk_count), 0))
                .where(BatchClassificationJob.status.in_(IN_FLIGHT_STATUSES))
            )
        ).scalar_one()
        return int(total or 0)

    @staticmethod
    async def submission_pause_reason(db: AsyncSession) -> str | None:
        """Circuit breaker: why submitting should pause, or None to proceed.

        Looks at the most recent *finished* jobs. If the last N of them were
        all bad, something systemic is wrong (model/params rejected, quota,
        prompt error) and resubmitting hourly would just burn retries and
        tokens. Resume by fixing the cause and calling the submit task with
        force=True; the next good job clears the breaker by itself.
        """
        n = int(getattr(settings, "HEATMAP_INGEST_BREAKER_CONSECUTIVE_BAD_JOBS", 2))
        if n <= 0:
            return None
        finished = (
            (
                await db.execute(
                    select(BatchClassificationJob)
                    .where(
                        BatchClassificationJob.status.in_(
                            ["applied", "failed", "expired", "cancelled"]
                        )
                    )
                    .order_by(BatchClassificationJob.submitted_at.desc())
                    .limit(n)
                )
            )
            .scalars()
            .all()
        )
        if len(finished) < n:
            return None

        def _bad(job: BatchClassificationJob) -> bool:
            if job.status != "applied":
                return True
            return (job.error_message or "").startswith(HIGH_FAILURE_PREFIX)

        if all(_bad(j) for j in finished):
            summary = ", ".join(
                f"{j.batch_id}={j.status}"
                + (f" ({j.error_message[:80]})" if j.error_message else "")
                for j in finished
            )
            return f"last {n} finished batch jobs were bad: {summary}"
        return None

    async def requeue_failed(self, db: AsyncSession) -> dict[str, int]:
        """Give per-chunk 'failed' rows another go (bounded by max retries).

        apply_batch_results leaves request/parse/Qdrant errors at 'failed' and
        nothing else ever revisited them, so one bad day silently shrank the
        corpus. This moves them back to 'pending' (retry_count + 1) until
        HEATMAP_INGEST_MAX_BATCH_RETRIES is reached, then parks them at
        'dead_letter' where the backlog monitor reports them.
        """
        max_retries = int(getattr(settings, "HEATMAP_INGEST_MAX_BATCH_RETRIES", 3))
        dead = await db.execute(
            update(PendingClassification)
            .where(
                PendingClassification.status == "failed",
                PendingClassification.retry_count >= max_retries,
            )
            .values(status="dead_letter")
        )
        requeued = await db.execute(
            update(PendingClassification)
            .where(PendingClassification.status == "failed")
            .values(
                status="pending",
                batch_id=None,
                retry_count=PendingClassification.retry_count + 1,
            )
        )
        await db.commit()
        result = {
            "requeued": int(requeued.rowcount or 0),
            "dead_lettered": int(dead.rowcount or 0),
        }
        if result["requeued"] or result["dead_lettered"]:
            logger.info("requeue_failed: %s", result)
        return result

    # ------------------------------------------------------------------
    # 3. Apply results
    # ------------------------------------------------------------------

    async def apply_batch_results(
        self, db: AsyncSession, batch_id: str
    ) -> dict[str, Any]:
        """
        Download the output JSONL for a completed batch, write the
        classification results to Qdrant (per-point set_payload), upsert
        into heatmap_aggregate, and flip pending rows to 'applied'.

        Returns a small stats dict.
        """
        job = await self.poll_batch(db, batch_id)
        if job.status != "completed":
            raise RuntimeError(
                f"Batch {batch_id} is not completed (status={job.status}). "
                f"Cannot apply results."
            )

        # Download the output file from OpenAI.
        batch = await self._client.batches.retrieve(batch_id)
        output_file_id = getattr(batch, "output_file_id", None)
        if not output_file_id:
            raise RuntimeError(f"Batch {batch_id} has no output_file_id.")

        file_response = await self._client.files.content(output_file_id)
        output_text = await file_response.aread() if hasattr(file_response, "aread") else file_response.read()
        if isinstance(output_text, bytes):
            output_text = output_text.decode("utf-8")

        # Cache all pending rows for this batch keyed by custom_id (which
        # we set to the pending_classification.id as a string).
        pending_rows = {
            str(r.id): r
            for r in (
                await db.execute(
                    select(PendingClassification).where(
                        PendingClassification.batch_id == batch_id
                    )
                )
            ).scalars().all()
        }
        if not pending_rows:
            logger.warning(f"No pending rows found for batch {batch_id}; nothing to apply.")
            # Mark the job done, otherwise the poller (which also retries
            # completed-but-unapplied jobs) would revisit it every 15 min.
            job.status = "applied"
            job.applied_at = _utcnow()
            await db.commit()
            return {"applied": 0, "skipped": 0, "failed": 0}

        # Group results by document for aggregate upsert efficiency.
        per_doc_classifications: dict[int, list[tuple[PendingClassification, ChunkClassification]]] = {}
        stats = {"applied": 0, "skipped": 0, "failed": 0}

        # Official Batch docs: successful requests land in output_file_id,
        # failed requests land in error_file_id (a separate file). The output
        # file can also contain in-line `"error": {...}` entries, but a
        # dedicated error file is the authoritative source for request-level
        # failures. Download it when present and mark those custom_ids failed
        # before the success pass, so a row never stays 'submitted' after a
        # completed batch.
        seen_custom_ids: set[str] = set()
        error_file_id = getattr(batch, "error_file_id", None)
        if error_file_id:
            try:
                err_response = await self._client.files.content(error_file_id)
                err_text = (
                    await err_response.aread()
                    if hasattr(err_response, "aread")
                    else err_response.read()
                )
                if isinstance(err_text, bytes):
                    err_text = err_text.decode("utf-8")
                for line in err_text.splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        err_row = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    cid = err_row.get("custom_id")
                    if cid is None:
                        continue
                    seen_custom_ids.add(cid)
                    pending = pending_rows.get(cid)
                    if pending is not None and pending.status == "submitted":
                        pending.status = "failed"
                        pending.error_message = (
                            f"batch error_file: {json.dumps(err_row.get('error') or {})[:900]}"
                        )
                        stats["failed"] += 1
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    f"Failed to download/parse error_file_id {error_file_id} "
                    f"for batch {batch_id}: {exc}. In-line output errors still "
                    f"handled; leftover 'submitted' sweep below catches the rest."
                )

        # Create a single vector store instance for the whole apply run.
        from app.services.vector_store.factory import (
            VectorStoreFactory,
            VectorStoreType,
        )

        vector_store = VectorStoreFactory.create(
            VectorStoreType(settings.VECTOR_STORE_TYPE)
        )

        # Cache tenant_id per document_id to avoid re-querying.
        tenant_cache: dict[int, int] = {}

        # Commit progress periodically rather than once at the end -- a
        # single failure late in a large batch (e.g. one bad
        # heatmap_aggregate row) must not roll back every chunk already
        # classified. expire_on_commit=False on AsyncSessionLocal means
        # objects already in `pending_rows` stay usable after a mid-loop
        # commit without needing a re-fetch.
        commit_batch_size = int(
            getattr(settings, "HEATMAP_INGEST_APPLY_COMMIT_BATCH_SIZE", 200)
        )
        uncommitted_count = 0

        async def _checkpoint() -> None:
            nonlocal uncommitted_count
            uncommitted_count += 1
            if uncommitted_count >= commit_batch_size:
                await db.commit()
                uncommitted_count = 0

        # First parse all lines.
        for line in output_text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                result = json.loads(line)
            except json.JSONDecodeError as exc:
                logger.warning(f"Skipping unparseable batch output line: {exc}")
                stats["failed"] += 1
                continue

            custom_id = result.get("custom_id")
            if custom_id is not None:
                seen_custom_ids.add(custom_id)
            pending = pending_rows.get(custom_id)
            if pending is None:
                stats["skipped"] += 1
                continue
            if pending.status != "submitted":
                # Already applied/failed by an earlier (partially committed)
                # attempt at this same batch; re-applying would double count.
                stats["skipped"] += 1
                continue

            # The batch response wraps the chat completion in
            # `response.body.choices[0].message.content`.
            error = result.get("error")
            if error:
                pending.status = "failed"
                pending.error_message = json.dumps(error)[:1000]
                stats["failed"] += 1
                await _checkpoint()
                continue

            try:
                body = result["response"]["body"]
                content = body["choices"][0]["message"]["content"]
                payload = json.loads(content)
                classification = ChunkClassification.model_validate(payload)
            except Exception as exc:  # noqa: BLE001
                pending.status = "failed"
                pending.error_message = f"parse error: {exc}"[:1000]
                stats["failed"] += 1
                await _checkpoint()
                continue

            # Write the classification fields to the Qdrant point.
            try:
                if pending.document_id not in tenant_cache:
                    tenant_cache[pending.document_id] = (
                        await self._tenant_id_for_doc(db, pending.document_id)
                    )
                tenant_id = tenant_cache[pending.document_id]
                if hasattr(vector_store, "update_metadata"):
                    await self._update_metadata_with_retry(
                        vector_store,
                        chunk_ids=[pending.qdrant_point_id],
                        metadata=self._build_payload_metadata(
                            classification, row_entity_type=pending.entity_type
                        ),
                        tenant_id=tenant_id,
                    )
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    f"Failed to set_payload for point {pending.qdrant_point_id}: {exc}",
                    exc_info=True,
                )
                pending.status = "failed"
                pending.error_message = f"qdrant set_payload: {exc}"[:1000]
                stats["failed"] += 1
                await _checkpoint()
                continue

            # Buffer for the aggregate upsert.
            per_doc_classifications.setdefault(pending.document_id, []).append(
                (pending, classification)
            )

            pending.status = "applied"
            pending.error_message = None
            stats["applied"] += 1

            # A9 safety-net signal: a keyword flag fired but the
            # classifier produced no topic_tags. Logged (not actioned)
            # so eval can spot classifier misses during spot-check.
            if not classification.topic_tags and pending.chunk_text:
                self._log_keyword_safety_net(
                    pending.chunk_text,
                    # state lookup deferred to avoid an extra DB hit per
                    # chunk; the per-call doc_state cache isn't available
                    # in the apply path. Pass None and the helper resolves
                    # via the document lookup if needed.
                    None,
                    pending.id,
                )

            await _checkpoint()

        # Flush any remainder before the aggregate step -- per-chunk
        # classification results must be durable even if the aggregate
        # upsert below fails, since heatmap_aggregate has its own nightly
        # reconcile_heatmap_aggregate safety net but pending_classifications
        # does not.
        await db.commit()

        # Leftover 'submitted' sweep: any pending row for this batch that we
        # did NOT see in either the output file or the error file is an
        # unidentified request-level failure (or a row that lost its result
        # line). Mark it 'failed' so it is never silently stranded pointing
        # at a completed-but-incomplete batch forever. Without this, such rows
        # stay 'submitted' and are only visible by querying the DB — they
        # never get retried because poll_batch only resets 'submitted' rows
        # when a batch ends failed/expired/cancelled, not completed.
        leftover_failed = 0
        for cid, pending in pending_rows.items():
            if pending.status == "submitted" and cid not in seen_custom_ids:
                pending.status = "failed"
                pending.error_message = (
                    "missing from both output_file and error_file; "
                    "request likely lost or unparseable at the API layer"
                )
                leftover_failed += 1
        if leftover_failed:
            logger.warning(
                f"Batch {batch_id} completed but {leftover_failed} pending "
                f"row(s) were missing from both output and error files; "
                f"marked failed."
            )
            stats["failed"] += leftover_failed
            await db.commit()

        # Sanity-check against OpenAI's request_counts if available. A mismatch
        # here is logged, not fatal — the per-row state above is authoritative.
        try:
            req_counts = getattr(batch, "request_counts", None)
            if req_counts is not None:
                expected = getattr(req_counts, "completed", 0) + getattr(
                    req_counts, "failed", 0
                )
                actual = stats["applied"] + stats["failed"]
                if expected != actual:
                    logger.warning(
                        f"Batch {batch_id} count mismatch: OpenAI "
                        f"completed+failed={expected} vs applied+failed={actual} "
                        f"(skipped={stats.get('skipped', 0)}). Inspect pending "
                        f"classifications WHERE batch_id={batch_id!r}."
                    )
        except Exception:  # noqa: BLE001
            pass

        # Upsert heatmap_aggregate per (school, topic). Failures here are
        # logged but must not roll back or block the per-chunk results
        # already committed above -- reconcile_heatmap_aggregate (nightly)
        # recomputes this table from Qdrant and will pick up the slack.
        try:
            await self._upsert_heatmap_aggregate(db, per_doc_classifications)
            await db.commit()
        except Exception as exc:  # noqa: BLE001
            logger.error(
                f"heatmap_aggregate upsert failed for batch {batch_id}; "
                f"{stats['applied']} chunk result(s) are still applied and "
                f"safe. Nightly reconcile_heatmap_aggregate will backfill "
                f"the aggregate: {exc}",
                exc_info=True,
            )
            await db.rollback()
            stats["aggregate_failed"] = True

        # Persist output S3 key on the job row.
        output_s3_key = (
            f"heatmap_ingest/batch_classification/"
            f"{batch_id}/output.jsonl"
        )
        try:
            await self._s3.upload_file_object(
                output_text.encode("utf-8"), output_s3_key
            )
            job.output_jsonl_s3_key = output_s3_key
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Failed to mirror batch output to S3: {exc}")
        total_results = stats["applied"] + stats["failed"]
        if (
            total_results
            >= int(getattr(settings, "HEATMAP_INGEST_BREAKER_MIN_REQUESTS", 20))
            and stats["failed"] / total_results
            >= float(getattr(settings, "HEATMAP_INGEST_BREAKER_FAILURE_RATIO", 0.5))
        ):
            job.error_message = (
                f"{HIGH_FAILURE_PREFIX}: {stats['failed']}/{total_results} failed"
            )
            logger.error(
                "Batch %s applied with %s/%s failed requests; submission "
                "circuit breaker may trip.",
                batch_id,
                stats["failed"],
                total_results,
            )
        job.status = "applied"
        job.applied_at = _utcnow()

        await db.commit()
        logger.info(
            f"Applied batch {batch_id}: "
            f"{stats['applied']} applied, {stats['skipped']} skipped, "
            f"{stats['failed']} failed"
        )
        return stats

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _build_payload_metadata(
        self,
        classification: ChunkClassification,
        *,
        row_entity_type: str | None,
    ) -> dict[str, Any]:
        """Build the Qdrant set_payload dict for one chunk classification.

        V1 additions (spec A3/A5): topic_tags, action_stage, speakers.
        The legacy topics / action_types / subtopics fields are preserved
        for backward compatibility with the heatmap_aggregate roll-up and
        the existing retrieval path; do NOT drop until the follow-up
        migration.
        """
        return {
            # Legacy fields (backward compat).
            "topics": classification.topics,
            "action_types": classification.action_types,
            "subtopics": classification.subtopics,
            "evidence_quote": classification.evidence_quote,
            "off_topic": classification.off_topic,
            "entity_type": row_entity_type,
            "classified": True,
            "classified_at": _utcnow().isoformat(),
            # V1 fields (spec A3/A5).
            "topic_tags": [
                {"category": t.category, "subtopic": t.subtopic}
                for t in classification.topic_tags
            ],
            "action_stage": classification.action_stage,
            "speakers": [
                {"name": s.name, "role": s.role}
                for s in classification.speakers
            ],
        }

    def _log_keyword_safety_net(
        self,
        chunk_text: str,
        state: str | None,
        pending_id: int | str,
    ) -> None:
        """Log A9 safety-net events: keyword flag fired but topic_tags empty.

        Reconciles the pre-computed `keyword_flags` (from ingest) against
        the classifier output. Per A9 this is expected and useful — the
        safety net for classifier misses. We log so eval can spot misses
        during spot-check; we do NOT mutate the classification.
        """
        try:
            from app.services.heatmap_ingest.vocabulary_packs import (
                get_keyword_flags_for_state,
                match_keyword_flags,
            )

            flags = match_keyword_flags(
                chunk_text, get_keyword_flags_for_state(state)
            )
            if flags:
                logger.info(
                    "A9 safety-net: pending_id=%s state=%s keyword_flags=%s "
                    "but topic_tags=[]",
                    pending_id,
                    state,
                    flags,
                )
        except Exception:  # noqa: BLE001
            # Reconciliation is best-effort; never fail a classification on it.
            pass

    async def _state_for_doc(
        self, db: AsyncSession, document_id: int
    ) -> str | None:
        """Look up the state (2-letter) for a document (cached per call)."""
        from app.models.documents import Document

        doc = await db.get(Document, document_id)
        if doc is None:
            return None
        return doc.state

    async def _update_metadata_with_retry(
        self,
        vector_store: Any,
        *,
        chunk_ids: list[str],
        metadata: dict[str, Any],
        tenant_id: int,
    ) -> None:
        """Retry a single point's set_payload a few times before giving up.

        At ~8k-chunk apply volumes, Qdrant intermittently times out on a
        handful of points even with a generous client timeout. Retrying
        cheaply here avoids marking an otherwise-successful chunk 'failed'
        (and needing a full batch resubmission) for a transient blip.
        """
        max_retries = int(
            getattr(settings, "HEATMAP_INGEST_APPLY_SET_PAYLOAD_RETRIES", 2)
        )
        for attempt in range(max_retries + 1):
            try:
                await vector_store.update_metadata(
                    chunk_ids=chunk_ids, metadata=metadata, tenant_id=tenant_id
                )
                return
            except Exception:
                if attempt >= max_retries:
                    raise
                await asyncio.sleep(0.5 * (attempt + 1))

    async def _tenant_id_for_doc(
        self, db: AsyncSession, document_id: int
    ) -> int:
        """Look up tenant_id for a document (cached per call)."""
        from app.models.documents import Document

        doc = await db.get(Document, document_id)
        if doc is None:
            raise ValueError(f"Document {document_id} not found")
        return doc.tenant_id

    async def _upsert_heatmap_aggregate(
        self,
        db: AsyncSession,
        per_doc_classifications: dict[int, list[tuple[PendingClassification, ChunkClassification]]],
    ) -> None:
        """
        For each (document, topic) pair, increment heatmap_aggregate.

        Aggregation rules per the plan:
          - chunk_count: +1 per chunk with that topic
          - doc_count: +1 per (doc, topic) pair (once per doc)
          - meeting_count: +1 per distinct meeting_date within that doc
            (a doc has one meeting_date, so this is 0 or 1)
          - last_meeting_date: max meeting_date seen
          - action_types: increment counts per action_type seen
        """
        # Look up source_id (school_id) per document. We join through
        # scraped_media → schools to get the school row id, since the
        # heatmap is one pin per charter school.
        from app.models.documents import Document
        from app.models.school import ScrapedMedia

        doc_to_school: dict[int, int | None] = {}
        for doc_id in per_doc_classifications.keys():
            doc = await db.get(Document, doc_id)
            if doc is None or not doc.source_metadata:
                doc_to_school[doc_id] = None
                continue
            sm_id = doc.source_metadata.get("scraped_media_id")
            if not sm_id:
                doc_to_school[doc_id] = None
                continue
            sm = await db.get(ScrapedMedia, sm_id)
            if sm is None:
                doc_to_school[doc_id] = None
                continue
            doc_to_school[doc_id] = sm.school_id

        # Walk each (doc, topic) and upsert.
        for doc_id, classifications in per_doc_classifications.items():
            school_id = doc_to_school.get(doc_id)
            if school_id is None:
                continue

            # Aggregate per topic within this doc.
            doc_topic_chunks: dict[str, int] = {}
            doc_topic_actions: dict[str, dict[str, int]] = {}
            doc_meeting_date: datetime | None = None

            for pending, classification in classifications:
                if classification.off_topic:
                    continue
                # Pull the doc-level meeting_date from the pending row.
                if pending.meeting_date and not doc_meeting_date:
                    doc_meeting_date = pending.meeting_date
                for topic in classification.topics:
                    doc_topic_chunks[topic] = doc_topic_chunks.get(topic, 0) + 1
                    if topic not in doc_topic_actions:
                        doc_topic_actions[topic] = {}
                    for action in classification.action_types:
                        doc_topic_actions[topic][action] = (
                            doc_topic_actions[topic].get(action, 0) + 1
                        )

            for topic, chunk_count in doc_topic_chunks.items():
                await self._upsert_aggregate_row(
                    db,
                    source_id=school_id,
                    topic=topic,
                    chunk_delta=chunk_count,
                    doc_delta=1,
                    meeting_delta=1 if doc_meeting_date else 0,
                    meeting_date=doc_meeting_date,
                    action_counts=doc_topic_actions.get(topic, {}),
                )

    async def _upsert_aggregate_row(
        self,
        db: AsyncSession,
        *,
        source_id: int,
        topic: str,
        chunk_delta: int,
        doc_delta: int,
        meeting_delta: int,
        meeting_date: datetime | None,
        action_counts: dict[str, int],
    ) -> None:
        """Upsert one (school, topic) row in heatmap_aggregate."""
        existing = (
            await db.execute(
                select(HeatmapAggregate).where(
                    HeatmapAggregate.source_id == source_id,
                    HeatmapAggregate.topic == topic,
                )
            )
        ).scalar_one_or_none()

        if existing is None:
            # New row.
            existing = HeatmapAggregate(
                source_id=source_id,
                topic=topic,
                chunk_count=chunk_delta,
                doc_count=doc_delta,
                meeting_count=meeting_delta,
                last_meeting_date=meeting_date,
                action_types=action_counts,
            )
            db.add(existing)
        else:
            existing.chunk_count += chunk_delta
            existing.doc_count += doc_delta
            existing.meeting_count += meeting_delta
            if meeting_date:
                if existing.last_meeting_date is None or meeting_date > existing.last_meeting_date:
                    existing.last_meeting_date = meeting_date
            # Merge action counts.
            existing_actions = dict(existing.action_types or {})
            for action, count in action_counts.items():
                existing_actions[action] = existing_actions.get(action, 0) + count
            existing.action_types = existing_actions

        await db.flush()
