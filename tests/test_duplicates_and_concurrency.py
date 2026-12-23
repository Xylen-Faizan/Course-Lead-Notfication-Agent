from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest
from psycopg2 import errors

from notifier.clock import FrozenClock
from notifier.config import Settings
from notifier.db import (
    claim_one_notification,
    connect,
    record_outcome,
    recover_expired_leases,
    sync_reminders,
)
from notifier.models import RenderedMessage, SendResult
from notifier.senders.base import NotificationSender
from notifier.worker import NotificationWorker


class _ThreadSafeRecordingSender(NotificationSender):
    timeout_seconds = 2.0

    def __init__(self, channel: str, lock: threading.Lock, seen: list[str]) -> None:
        self.channel = channel
        self._lock = lock
        self._seen = seen

    def send(self, recipient: str, message: RenderedMessage, idempotency_key: str) -> SendResult:
        # Small delay increases overlap between concurrent workers racing on SKIP LOCKED.
        time.sleep(0.01)
        with self._lock:
            self._seen.append(idempotency_key)
        return SendResult(provider_message_id=f"{self.channel}-{idempotency_key}")


def test_concurrent_workers_skip_locked_send_each_notification_exactly_once(
    clean_db,
    test_database_url: str,
    base_settings: Settings,
):
    future_start = datetime.now(timezone.utc) + timedelta(days=2)
    with clean_db:
        with clean_db.cursor() as cur:
            cur.execute("INSERT INTO public.campaigns (name) VALUES ('Concurrency Campaign') RETURNING id")
            camp_id = cur.fetchone()[0]
            cur.execute(
                """
                INSERT INTO public.courses (campaign_id, name, description, start_at, timezone)
                VALUES (%s, 'Race Course', 'Details', %s, 'UTC')
                RETURNING id
                """,
                (camp_id, future_start),
            )
            course_id = cur.fetchone()[0]
            for i in range(20):
                cur.execute(
                    """
                    INSERT INTO public.leads (course_id, first_name, last_name, email, phone_number, is_enrolled)
                    VALUES (%s, %s, 'Race', %s, %s, true)
                    """,
                    (course_id, f"User{i}", f"user{i}@example.com", f"+155501040{i:02d}"),
                )

    lock = threading.Lock()
    sent_keys: list[str] = []
    email_sender = _ThreadSafeRecordingSender("email", lock, sent_keys)
    wa_sender = _ThreadSafeRecordingSender("whatsapp", lock, sent_keys)

    def _run_worker(worker_idx: int) -> int:
        conn = connect(test_database_url, application_name=f"race-{worker_idx}")
        try:
            settings = Settings(
                **(
                    base_settings.model_dump()
                    | {"database_url": test_database_url, "worker_id": f"race-{worker_idx}"}
                )
            )
            w = NotificationWorker(
                settings=settings,
                senders={"email": email_sender, "whatsapp": wa_sender},
            )
            return w.run_tick(conn).sent
        finally:
            conn.close()

    with ThreadPoolExecutor(max_workers=4) as pool:
        counts = list(pool.map(_run_worker, range(4)))

    assert sum(counts) == 40
    assert len(sent_keys) == 40
    assert len(set(sent_keys)) == 40

    with clean_db.cursor() as cur:
        cur.execute("SELECT count(*) FROM public.notifications WHERE status = 'sent'")
        assert cur.fetchone()[0] == 40
        cur.execute("SELECT count(*) FROM public.notification_attempts WHERE status = 'sent'")
        assert cur.fetchone()[0] == 40


def test_unique_constraint_and_repeated_sync_prevent_duplicates(clean_db):
    now = datetime(2026, 10, 1, 10, 0, tzinfo=timezone.utc)
    with clean_db:
        with clean_db.cursor() as cur:
            cur.execute("INSERT INTO public.campaigns (name) VALUES ('Dup Campaign') RETURNING id")
            camp_id = cur.fetchone()[0]
            cur.execute(
                """
                INSERT INTO public.courses (campaign_id, name, description, start_at, timezone)
                VALUES (%s, 'Dup Course', 'Details', %s, 'UTC')
                RETURNING id
                """,
                (camp_id, now + timedelta(hours=2)),
            )
            course_id = cur.fetchone()[0]
            cur.execute(
                """
                INSERT INTO public.leads (course_id, first_name, last_name, email, phone_number, is_enrolled)
                VALUES (%s, 'Dup', 'Lead', 'dup@example.com', '+15550105001', true)
                RETURNING id
                """,
                (course_id,),
            )
            lead_id = cur.fetchone()[0]

    assert sync_reminders(clean_db, "w1", now, 4).enqueued == 2
    assert sync_reminders(clean_db, "w2", now, 4).enqueued == 0

    with pytest.raises(errors.UniqueViolation):
        with clean_db:
            with clean_db.cursor() as cur:
                cur.execute(
                    "INSERT INTO public.notifications (lead_id, type, channel, status) "
                    "VALUES (%s, 'welcome', 'email', 'pending')",
                    (lead_id,),
                )


def test_fenced_stale_worker_cannot_overwrite_needs_review(clean_db):
    now = datetime(2026, 10, 1, 10, 0, tzinfo=timezone.utc)
    clock = FrozenClock(now)
    with clean_db:
        with clean_db.cursor() as cur:
            cur.execute("INSERT INTO public.campaigns (name) VALUES ('Fence Campaign') RETURNING id")
            camp_id = cur.fetchone()[0]
            cur.execute(
                """
                INSERT INTO public.courses (campaign_id, name, description, start_at, timezone)
                VALUES (%s, 'Fence Course', 'Details', %s, 'UTC')
                RETURNING id
                """,
                (camp_id, now + timedelta(days=2)),
            )
            course_id = cur.fetchone()[0]
            cur.execute(
                """
                INSERT INTO public.leads (course_id, first_name, last_name, email, phone_number, is_enrolled)
                VALUES (%s, 'Slow', 'Worker', 'slow@example.com', '+15550105002', false)
                RETURNING id
                """,
                (course_id,),
            )

    claimed = claim_one_notification(clean_db, "worker-a", clock.now(), lease_seconds=5, channels=("email",))
    assert claimed is not None

    # Lease expires; reaper moves row to needs_review before slow worker-a saves.
    assert recover_expired_leases(clean_db, "reaper", clock.now() + timedelta(seconds=6), channel="email") == 1

    fenced, final_status = record_outcome(
        clean_db,
        claimed,
        "worker-a",
        clock.now() + timedelta(seconds=7),
        "sent",
        provider_message_id="late-msg-1",
    )
    assert fenced is True
    assert final_status == "needs_review"

    with clean_db.cursor() as cur:
        cur.execute("SELECT status FROM public.notifications WHERE id = %s", (claimed.notification_id,))
        assert cur.fetchone()[0] == "needs_review"
        cur.execute(
            "SELECT attempt_number, status, worker_id FROM public.notification_attempts "
            "WHERE notification_id = %s ORDER BY attempt_number",
            (claimed.notification_id,),
        )
        assert cur.fetchall() == [
            (1, "needs_review", "reaper"),
            (2, "sent", "worker-a"),
        ]
