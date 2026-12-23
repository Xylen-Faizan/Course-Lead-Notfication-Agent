from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from notifier.clock import FrozenClock
from notifier.config import Settings
from notifier.db import claim_one_notification, sync_reminders
from notifier.models import RenderedMessage, SendResult
from notifier.senders.base import NotificationSender, TemporarySendError
from notifier.templates import format_start_time
from notifier.validation import validate_recipient
from notifier.worker import NotificationWorker


class _RecordingSender(NotificationSender):
    timeout_seconds = 1.0

    def __init__(self, channel: str) -> None:
        self.channel = channel
        self.sent: list[tuple[str, RenderedMessage, str]] = []
        self.fail_next_temporary = False

    def send(self, recipient: str, message: RenderedMessage, idempotency_key: str) -> SendResult:
        if self.fail_next_temporary:
            self.fail_next_temporary = False
            raise TemporarySendError("450 temporary failure")
        self.sent.append((recipient, message, idempotency_key))
        return SendResult(provider_message_id=f"{self.channel}-{len(self.sent)}")


def _make_course(conn, start_at: datetime, tz: str = "UTC", name: str = "Timing Course") -> str:
    with conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO public.campaigns (name) VALUES ('Timing Campaign') RETURNING id")
            camp_id = cur.fetchone()[0]
            cur.execute(
                """
                INSERT INTO public.courses (campaign_id, name, description, start_at, timezone)
                VALUES (%s, %s, 'Course details here', %s, %s)
                RETURNING id
                """,
                (camp_id, name, start_at, tz),
            )
            return str(cur.fetchone()[0])


def _make_lead(
    conn,
    course_id: str,
    *,
    first_name: str = "Priya",
    email: str | None = "priya@example.com",
    phone: str | None = "+15550103001",
    is_enrolled: bool = True,
    drain_welcome: bool = True,
) -> str:
    with conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.leads (course_id, first_name, last_name, email, phone_number, is_enrolled)
                VALUES (%s, %s, 'Test', %s, %s, %s)
                RETURNING id
                """,
                (course_id, first_name, email, phone, is_enrolled),
            )
            lead_id = str(cur.fetchone()[0])
            if drain_welcome:
                cur.execute(
                    "UPDATE public.notifications SET status = 'sent' "
                    "WHERE lead_id = %s AND type = 'welcome'",
                    (lead_id,),
                )
    return lead_id


def _worker(test_database_url: str, base_settings: Settings, clock: FrozenClock):
    email_sender = _RecordingSender("email")
    wa_sender = _RecordingSender("whatsapp")
    settings = Settings(
        **(base_settings.model_dump() | {"database_url": test_database_url, "worker_id": "timing-w"})
    )
    return (
        NotificationWorker(settings=settings, senders={"email": email_sender, "whatsapp": wa_sender}, clock=clock),
        email_sender,
        wa_sender,
    )


def test_reminder_4h_exact_boundary(clean_db, test_database_url: str, base_settings: Settings):
    start_at = datetime(2026, 7, 10, 14, 0, 0, tzinfo=timezone.utc)
    clock = FrozenClock(start_at - timedelta(hours=4, seconds=1))
    course_id = _make_course(clean_db, start_at)
    _make_lead(clean_db, course_id, is_enrolled=True)
    _make_lead(clean_db, course_id, email="not@example.com", phone="+15550103002", is_enrolled=False)

    worker, email_sender, wa_sender = _worker(test_database_url, base_settings, clock)

    # 4h + 1s before start -> NOT due.
    s_before = worker.run_tick(clean_db)
    assert s_before.enqueued_reminders == 0 and s_before.claimed == 0
    assert email_sender.sent == [] and wa_sender.sent == []

    # Exact 4h boundary -> DUE for enrolled lead only.
    clock.set(start_at - timedelta(hours=4))
    s_at = worker.run_tick(clean_db)
    assert s_at.enqueued_reminders == 2 and s_at.sent == 2
    assert [r[0] for r in email_sender.sent] == ["priya@example.com"]
    assert [r[0] for r in wa_sender.sent] == ["+15550103001"]


def test_late_enrolment_under_4h_sends_immediately_and_past_start_never_sends(
    clean_db,
    test_database_url: str,
    base_settings: Settings,
):
    start_at = datetime(2026, 7, 10, 14, 0, 0, tzinfo=timezone.utc)
    # 15 minutes before start -> sends immediately.
    clock = FrozenClock(start_at - timedelta(minutes=15))
    course_id = _make_course(clean_db, start_at)
    _make_lead(clean_db, course_id, is_enrolled=True)

    worker, email_sender, wa_sender = _worker(test_database_url, base_settings, clock)
    stats = worker.run_tick(clean_db)
    assert stats.sent == 2
    assert len(email_sender.sent) == 1 and len(wa_sender.sent) == 1

    # Exact start_at -> second enrolled lead must NOT get a reminder.
    clock.set(start_at)
    _make_lead(clean_db, course_id, email="exact@example.com", phone="+15550103003", is_enrolled=True)
    s_exact = worker.run_tick(clean_db)
    assert s_exact.enqueued_reminders == 0 and s_exact.claimed == 0
    assert len(email_sender.sent) == 1 and len(wa_sender.sent) == 1


def test_postponed_pending_reminder_not_claimed_then_sent_once_when_moved_earlier(
    clean_db,
    test_database_url: str,
    base_settings: Settings,
):
    t0 = datetime(2026, 7, 10, 10, 0, 0, tzinfo=timezone.utc)
    clock = FrozenClock(t0)
    course_id = _make_course(clean_db, t0 + timedelta(hours=2), tz="Asia/Kolkata")
    lead_id = _make_lead(clean_db, course_id, is_enrolled=True)

    worker, email_sender, wa_sender = _worker(test_database_url, base_settings, clock)
    email_sender.fail_next_temporary = True

    s1 = worker.run_tick(clean_db)
    assert s1.retried_temporary == 1 and s1.sent == 1

    # Move course later to t0 + 10h: trigger resets retry_count & retry_after.
    with clean_db:
        with clean_db.cursor() as cur:
            cur.execute("UPDATE public.courses SET start_at = %s WHERE id = %s", (t0 + timedelta(hours=10), course_id))
            cur.execute(
                "SELECT status, retry_count, retry_after FROM public.notifications "
                "WHERE lead_id = %s AND type = 'reminder' AND channel = 'email'",
                (lead_id,),
            )
            assert cur.fetchone() == ("pending", 0, None)

    for minutes in (1, 120, 359):
        clock.set(t0 + timedelta(minutes=minutes))
        assert worker.run_tick(clean_db).claimed == 0

    # Move course earlier to t0 + 8h (2h01m away) -> claimed & sent once with new time.
    with clean_db:
        with clean_db.cursor() as cur:
            cur.execute("UPDATE public.courses SET start_at = %s WHERE id = %s", (t0 + timedelta(hours=8), course_id))

    s_final = worker.run_tick(clean_db)
    assert s_final.claimed == 1 and s_final.sent == 1
    assert "2026-07-10 23:30 IST (Asia/Kolkata, UTC+05:30)" in email_sender.sent[0][1].body
    assert worker.run_tick(clean_db).claimed == 0

    with clean_db.cursor() as cur:
        cur.execute(
            "SELECT attempt_number, status FROM public.notification_attempts "
            "WHERE lead_id = %s AND notification_type = 'reminder' AND channel = 'email' "
            "ORDER BY attempt_number",
            (lead_id,),
        )
        assert cur.fetchall() == [(1, "failed_temporary"), (2, "sent")]

    # Reschedule after reminder was already sent must NOT send a second reminder.
    with clean_db:
        with clean_db.cursor() as cur:
            cur.execute("UPDATE public.courses SET start_at = %s WHERE id = %s", (t0 + timedelta(hours=9), course_id))
    assert worker.run_tick(clean_db).claimed == 0
    assert len(email_sender.sent) == 1 and len(wa_sender.sent) == 1


def test_skipped_reminders_reopen_and_welcome_always_sends(
    clean_db,
    test_database_url: str,
    base_settings: Settings,
):
    t0 = datetime(2026, 7, 10, 10, 0, 0, tzinfo=timezone.utc)
    clock = FrozenClock(t0)
    course_id = _make_course(clean_db, t0 + timedelta(hours=2))
    lead_id = _make_lead(clean_db, course_id, is_enrolled=True, drain_welcome=False)

    worker, email_sender, wa_sender = _worker(test_database_url, base_settings, clock)

    # Enqueue reminders while eligible, then unenroll -> claim query returns None.
    sync_reminders(clean_db, "test-sync", clock.now(), 4)
    with clean_db:
        with clean_db.cursor() as cur:
            cur.execute("UPDATE public.leads SET is_enrolled = false WHERE id = %s", (lead_id,))
    assert claim_one_notification(clean_db, "direct", clock.now(), 30, notification_types=("reminder",)) is None

    # sync skips reminders ('not_enrolled'), then re-enrolling re-opens them to 'pending'.
    assert sync_reminders(clean_db, "test-sync", clock.now(), 4).skipped_unenrolled == 2
    with clean_db:
        with clean_db.cursor() as cur:
            cur.execute("UPDATE public.leads SET is_enrolled = true WHERE id = %s", (lead_id,))
    assert sync_reminders(clean_db, "test-sync", clock.now(), 4).reopened == 2

    # Move course to past -> skipped ('course_already_started'); move to future -> re-opened.
    with clean_db:
        with clean_db.cursor() as cur:
            cur.execute("UPDATE public.courses SET start_at = %s WHERE id = %s", (t0 - timedelta(minutes=5), course_id))
    assert sync_reminders(clean_db, "test-sync", clock.now(), 4).skipped_started == 2
    with clean_db:
        with clean_db.cursor() as cur:
            cur.execute("UPDATE public.courses SET start_at = %s WHERE id = %s", (t0 + timedelta(hours=2), course_id))
    assert sync_reminders(clean_db, "test-sync", clock.now(), 4).reopened == 2

    # Even if course moves to past AND lead unenrolls, WELCOME still sends on both channels.
    with clean_db:
        with clean_db.cursor() as cur:
            cur.execute("UPDATE public.courses SET start_at = %s WHERE id = %s", (t0 - timedelta(hours=1), course_id))
            cur.execute("UPDATE public.leads SET is_enrolled = false WHERE id = %s", (lead_id,))
    s_welcome = worker.run_tick(clean_db)
    assert s_welcome.sent == 2 and s_welcome.skipped_before_claim == 2
    assert len(email_sender.sent) == 1 and len(wa_sender.sent) == 1
    assert email_sender.sent[0][1].subject.startswith("Welcome")


def test_dst_timezone_formatting():
    summer = datetime(2026, 7, 15, 18, 0, tzinfo=timezone.utc)
    winter = datetime(2026, 12, 15, 18, 0, tzinfo=timezone.utc)
    assert "EDT (America/New_York, UTC-04:00)" in format_start_time(summer, "America/New_York")
    assert "EST (America/New_York, UTC-05:00)" in format_start_time(winter, "America/New_York")


@pytest.mark.parametrize(
    "channel,email,phone,expected",
    [
        ("email", None, "+15550100101", (None, "missing_email")),
        ("email", "   ", "+15550100101", (None, "missing_email")),
        ("email", "not-an-email", "+15550100101", (None, "invalid_email")),
        ("email", " ok@example.com ", None, ("ok@example.com", None)),
        ("whatsapp", "ok@example.com", None, (None, "missing_phone")),
        ("whatsapp", "ok@example.com", "not-a-phone", (None, "invalid_phone")),
        ("whatsapp", "ok@example.com", "+1 (555) 010-0101", ("+15550100101", None)),
    ],
)
def test_validate_recipient_cases(channel, email, phone, expected):
    assert validate_recipient(channel, email, phone) == expected
