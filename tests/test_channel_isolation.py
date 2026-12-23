from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone

from notifier.config import Settings
from notifier.models import RenderedMessage, SendResult
from notifier.senders.base import AmbiguousSendError, NotificationSender
from notifier.worker import run_channel_workers


class _HangingTimeoutWhatsAppSender(NotificationSender):
    channel = "whatsapp"

    def __init__(self, timeout_seconds: float, first_call_started: threading.Event) -> None:
        self.timeout_seconds = timeout_seconds
        self.first_call_started = first_call_started
        self.call_count = 0
        self._lock = threading.Lock()

    def send(self, recipient: str, message: RenderedMessage, idempotency_key: str) -> SendResult:
        with self._lock:
            self.call_count += 1
        self.first_call_started.set()
        time.sleep(self.timeout_seconds)
        raise AmbiguousSendError(f"Simulated WhatsApp hang/timeout after {self.timeout_seconds}s")


class _FastEmailSender(NotificationSender):
    channel = "email"

    def __init__(self, timeout_seconds: float) -> None:
        self.timeout_seconds = timeout_seconds
        self.sent_times: dict[str, float] = {}
        self._lock = threading.Lock()

    def send(self, recipient: str, message: RenderedMessage, idempotency_key: str) -> SendResult:
        with self._lock:
            self.sent_times[recipient] = time.monotonic()
        return SendResult(provider_message_id=f"fast-email-{recipient}")


def test_hanging_whatsapp_on_10_rows_does_not_block_new_emails(
    clean_db,
    test_database_url: str,
    base_settings: Settings,
):
    future_start = datetime.now(timezone.utc) + timedelta(days=2)
    with clean_db:
        with clean_db.cursor() as cur:
            cur.execute("INSERT INTO public.campaigns (name) VALUES ('Bulkhead Campaign') RETURNING id")
            campaign_id = cur.fetchone()[0]
            cur.execute(
                """
                INSERT INTO public.courses (campaign_id, name, description, start_at, timezone)
                VALUES (%s, 'Isolation Course', 'Details', %s, 'UTC')
                RETURNING id
                """,
                (campaign_id, future_start),
            )
            course_id = cur.fetchone()[0]
            for i in range(10):
                cur.execute(
                    """
                    INSERT INTO public.leads (course_id, first_name, last_name, email, phone_number, is_enrolled)
                    VALUES (%s, %s, 'Bulk', %s, %s, false)
                    """,
                    (course_id, f"Lead{i}", f"lead{i}@example.com", f"+155501010{i:02d}"),
                )

    wa_started = threading.Event()
    # 10 rows * 0.5s = ~5.0s total stall on WhatsApp channel loop.
    wa_sender = _HangingTimeoutWhatsAppSender(timeout_seconds=0.5, first_call_started=wa_started)
    email_sender = _FastEmailSender(timeout_seconds=0.5)

    settings = Settings(
        **(
            base_settings.model_dump()
            | {
                "database_url": test_database_url,
                "worker_id": "iso",
                "poll_interval_seconds": 0.1,
                "sender_timeout_seconds": 0.5,
                "lease_seconds": 5.0,
            }
        )
    )
    stop_event = threading.Event()
    started_at = time.monotonic()
    threads = run_channel_workers(
        settings=settings,
        senders={"email": email_sender, "whatsapp": wa_sender},
        stop_event=stop_event,
    )

    try:
        assert wa_started.wait(timeout=5.0), "WhatsApp worker never started hanging"

        # Add an 11th lead WHILE WhatsApp is actively hung mid-batch.
        new_lead_inserted_at = time.monotonic()
        with clean_db:
            with clean_db.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO public.leads (course_id, first_name, last_name, email, phone_number, is_enrolled)
                    VALUES (%s, 'NewLead', 'Urgent', 'new.urgent@example.com', '+15550101999', false)
                    """,
                    (course_id,),
                )

        deadline = started_at + 3.0
        while time.monotonic() < deadline:
            if len(email_sender.sent_times) == 11:
                break
            time.sleep(0.05)

        assert len(email_sender.sent_times) == 11, (
            f"Expected all 11 emails quickly even while WhatsApp hangs; got {len(email_sender.sent_times)}"
        )
        new_email_latency = email_sender.sent_times["new.urgent@example.com"] - new_lead_inserted_at
        assert new_email_latency < 2.0, f"New email took too long: {new_email_latency:.2f}s"
        assert new_email_latency < 60.0

        # Wait for all 11 hanging WhatsApp calls to finish as needs_review (no retries).
        wa_deadline = started_at + 15.0
        while time.monotonic() < wa_deadline:
            with clean_db.cursor() as cur:
                cur.execute(
                    "SELECT count(*) FROM public.notifications "
                    "WHERE channel = 'whatsapp' AND status = 'needs_review'"
                )
                done_wa = cur.fetchone()[0]
            clean_db.commit()
            if done_wa == 11:
                break
            time.sleep(0.1)

        assert done_wa == 11, f"Expected 11 WhatsApp rows in needs_review, got {done_wa}"
    finally:
        stop_event.set()
        for t in threads:
            t.join(timeout=5.0)

    with clean_db.cursor() as cur:
        cur.execute(
            "SELECT channel, worker_id, count(*) "
            "FROM public.notification_attempts "
            "GROUP BY channel, worker_id "
            "ORDER BY channel"
        )
        worker_rows = cur.fetchall()
    assert worker_rows == [
        ("email", "iso-email", 11),
        ("whatsapp", "iso-whatsapp", 11),
    ]
