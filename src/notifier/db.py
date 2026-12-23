from __future__ import annotations

from datetime import datetime, timedelta
from typing import Literal, Sequence

import psycopg2
from psycopg2.extensions import connection as PgConnection

from notifier.models import ClaimedNotification, NotificationType

OutcomeStatus = Literal["sent", "failed_temporary", "failed_permanent", "skipped"]

EXPIRED_LEASE_ERROR = (
    "Lease expired while status was 'sending' (worker may have crashed after send); "
    "marked for manual review instead of resending."
)


def connect(database_url: str) -> PgConnection:
    """Create a Postgres connection (autocommit=False so explicit short transactions are used)."""
    conn = psycopg2.connect(database_url)
    conn.autocommit = False
    return conn


def _next_attempt_number(cur, notification_id: str) -> int:
    """Compute strictly monotonic attempt_number independent of notifications.retry_count.

    Must be called while holding a row lock (FOR UPDATE) on public.notifications.id.
    """
    cur.execute(
        """
        SELECT COALESCE(MAX(attempt_number), 0) + 1
        FROM public.notification_attempts
        WHERE notification_id = %s
        """,
        (notification_id,),
    )
    return int(cur.fetchone()[0])


def recover_expired_leases(conn: PgConnection, worker_id: str, now: datetime) -> int:
    """Transition expired 'sending' rows to 'needs_review' (never back to 'pending')."""
    recovered = 0
    with conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, lead_id, type, channel
                FROM public.notifications
                WHERE status = 'sending'
                  AND lease_expires_at <= %s
                ORDER BY lease_expires_at ASC, id ASC
                FOR UPDATE SKIP LOCKED
                """,
                (now,),
            )
            rows = cur.fetchall()
            for notification_id, lead_id, notification_type, channel in rows:
                attempt_number = _next_attempt_number(cur, notification_id)
                cur.execute(
                    """
                    UPDATE public.notifications
                    SET status = 'needs_review',
                        last_error = %s,
                        locked_at = NULL,
                        locked_by = NULL,
                        lease_expires_at = NULL,
                        updated_at = %s
                    WHERE id = %s
                    """,
                    (EXPIRED_LEASE_ERROR, now, notification_id),
                )
                cur.execute(
                    """
                    INSERT INTO public.notification_attempts (
                        notification_id,
                        lead_id,
                        notification_type,
                        channel,
                        attempt_number,
                        status,
                        attempted_at,
                        error,
                        worker_id
                    )
                    VALUES (%s, %s, %s, %s, %s, 'needs_review', %s, %s, %s)
                    """,
                    (
                        notification_id,
                        lead_id,
                        notification_type,
                        channel,
                        attempt_number,
                        now,
                        EXPIRED_LEASE_ERROR,
                        worker_id,
                    ),
                )
                recovered += 1
    return recovered


def claim_one_notification(
    conn: PgConnection,
    worker_id: str,
    now: datetime,
    lease_seconds: float,
    notification_types: Sequence[NotificationType] = ("welcome",),
    reminder_window_hours: int = 4,
) -> ClaimedNotification | None:
    """Claim exactly one eligible row and COMMIT status='sending' with lease_expires_at.

    Because the transaction commits before this function returns, no DB lock or
    transaction is held open while calling external email/WhatsApp senders.
    """
    lease_expires_at = now + timedelta(seconds=lease_seconds)
    with conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    n.id,
                    n.lead_id,
                    n.type,
                    n.channel,
                    n.retry_count,
                    l.first_name,
                    l.last_name,
                    l.email,
                    l.phone_number,
                    l.is_enrolled,
                    c.id,
                    c.name,
                    c.description,
                    c.start_at,
                    c.timezone
                FROM public.notifications AS n
                JOIN public.leads AS l ON l.id = n.lead_id
                JOIN public.courses AS c ON c.id = l.course_id
                WHERE n.status = 'pending'
                  AND n.type = ANY(%s)
                  AND (n.retry_after IS NULL OR n.retry_after <= %s)
                  AND (
                      n.type = 'welcome'
                      OR (
                          n.type = 'reminder'
                          AND %s >= c.start_at - make_interval(hours => %s)
                          AND %s < c.start_at
                      )
                  )
                ORDER BY n.created_at ASC, n.id ASC
                FOR UPDATE OF n SKIP LOCKED
                LIMIT 1
                """,
                (list(notification_types), now, now, reminder_window_hours, now),
            )
            row = cur.fetchone()
            if row is None:
                return None

            notification_id = row[0]
            cur.execute(
                """
                UPDATE public.notifications
                SET status = 'sending',
                    locked_at = %s,
                    locked_by = %s,
                    lease_expires_at = %s,
                    updated_at = %s
                WHERE id = %s
                """,
                (now, worker_id, lease_expires_at, now, notification_id),
            )

    return ClaimedNotification(
        notification_id=str(row[0]),
        lead_id=str(row[1]),
        notification_type=row[2],
        channel=row[3],
        retry_count=int(row[4]),
        first_name=row[5],
        last_name=row[6],
        email=row[7],
        phone_number=row[8],
        is_enrolled=bool(row[9]),
        course_id=str(row[10]),
        course_name=row[11],
        course_description=row[12],
        course_start_at=row[13],
        course_timezone=row[14],
        lease_expires_at=lease_expires_at,
    )


def record_outcome(
    conn: PgConnection,
    claimed: ClaimedNotification,
    worker_id: str,
    now: datetime,
    outcome: OutcomeStatus,
    *,
    error: str | None = None,
    skip_reason: str | None = None,
    provider_message_id: str | None = None,
    max_retries: int = 3,
    backoff_base_seconds: float = 15.0,
) -> tuple[bool, str]:
    """Persist send outcome and append a row to notification_attempts.

    Returns (fenced_out, final_status). If another worker already transitioned
    the row (e.g., expired lease -> 'needs_review'), notifications.status is not
    overwritten, and the late result is still logged in notification_attempts.
    """
    with conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT status, locked_by, retry_count
                FROM public.notifications
                WHERE id = %s
                FOR UPDATE
                """,
                (claimed.notification_id,),
            )
            current = cur.fetchone()
            if current is None:
                return True, "missing"

            current_status, current_locked_by, current_retry_count = current
            attempt_number = _next_attempt_number(cur, claimed.notification_id)

            # Fencing check: only the current lease holder may transition 'sending'.
            if current_status != "sending" or current_locked_by != worker_id:
                late_error = (
                    f"Worker '{worker_id}' finished after lease ownership changed "
                    f"(current status={current_status!r}, locked_by={current_locked_by!r}). "
                    f"Original outcome={outcome!r}; error={error!r}"
                )
                cur.execute(
                    """
                    INSERT INTO public.notification_attempts (
                        notification_id,
                        lead_id,
                        notification_type,
                        channel,
                        attempt_number,
                        status,
                        attempted_at,
                        error,
                        provider_message_id,
                        worker_id
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        claimed.notification_id,
                        claimed.lead_id,
                        claimed.notification_type,
                        claimed.channel,
                        attempt_number,
                        outcome,
                        now,
                        late_error,
                        provider_message_id,
                        worker_id,
                    ),
                )
                return True, current_status

            if outcome == "sent":
                final_status = "sent"
                cur.execute(
                    """
                    UPDATE public.notifications
                    SET status = 'sent',
                        sent_at = %s,
                        provider_message_id = %s,
                        last_error = NULL,
                        skip_reason = NULL,
                        retry_after = NULL,
                        locked_at = NULL,
                        locked_by = NULL,
                        lease_expires_at = NULL,
                        updated_at = %s
                    WHERE id = %s
                    """,
                    (now, provider_message_id, now, claimed.notification_id),
                )
            elif outcome == "skipped":
                if not skip_reason:
                    raise ValueError("skip_reason is required when outcome='skipped'")
                final_status = "skipped"
                cur.execute(
                    """
                    UPDATE public.notifications
                    SET status = 'skipped',
                        skip_reason = %s,
                        last_error = %s,
                        retry_after = NULL,
                        locked_at = NULL,
                        locked_by = NULL,
                        lease_expires_at = NULL,
                        updated_at = %s
                    WHERE id = %s
                    """,
                    (skip_reason, error or skip_reason, now, claimed.notification_id),
                )
            elif outcome == "failed_permanent":
                final_status = "failed_permanent"
                cur.execute(
                    """
                    UPDATE public.notifications
                    SET status = 'failed_permanent',
                        last_error = %s,
                        retry_after = NULL,
                        locked_at = NULL,
                        locked_by = NULL,
                        lease_expires_at = NULL,
                        updated_at = %s
                    WHERE id = %s
                    """,
                    (error, now, claimed.notification_id),
                )
            elif outcome == "failed_temporary":
                next_retry_count = int(current_retry_count) + 1
                if next_retry_count > max_retries:
                    final_status = "failed_permanent"
                    exhausted_error = (
                        f"Max retries ({max_retries}) exhausted after temporary error: {error}"
                    )
                    cur.execute(
                        """
                        UPDATE public.notifications
                        SET status = 'failed_permanent',
                            retry_count = %s,
                            retry_after = NULL,
                            last_error = %s,
                            locked_at = NULL,
                            locked_by = NULL,
                            lease_expires_at = NULL,
                            updated_at = %s
                        WHERE id = %s
                        """,
                        (next_retry_count, exhausted_error, now, claimed.notification_id),
                    )
                    error = exhausted_error
                else:
                    delay_seconds = backoff_base_seconds * (2 ** (next_retry_count - 1))
                    retry_after = now + timedelta(seconds=delay_seconds)
                    final_status = "pending"
                    cur.execute(
                        """
                        UPDATE public.notifications
                        SET status = 'pending',
                            retry_count = %s,
                            retry_after = %s,
                            last_error = %s,
                            locked_at = NULL,
                            locked_by = NULL,
                            lease_expires_at = NULL,
                            updated_at = %s
                        WHERE id = %s
                        """,
                        (next_retry_count, retry_after, error, now, claimed.notification_id),
                    )
            else:
                raise ValueError(f"Unsupported outcome: {outcome}")

            attempt_status = "failed_permanent" if (outcome == "failed_temporary" and final_status == "failed_permanent") else outcome
            cur.execute(
                """
                INSERT INTO public.notification_attempts (
                    notification_id,
                    lead_id,
                    notification_type,
                    channel,
                    attempt_number,
                    status,
                    attempted_at,
                    error,
                    provider_message_id,
                    worker_id
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    claimed.notification_id,
                    claimed.lead_id,
                    claimed.notification_type,
                    claimed.channel,
                    attempt_number,
                    attempt_status,
                    now,
                    error,
                    provider_message_id,
                    worker_id,
                ),
            )
            return False, final_status
