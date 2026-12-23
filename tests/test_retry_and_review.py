from __future__ import annotations

from datetime import datetime, timedelta, timezone

from notifier.clock import FrozenClock
from notifier.config import Settings
from notifier.models import RenderedMessage, SendResult
from notifier.review_cli import (
    list_needs_review,
    list_reviewable,
    requeue_needs_review,
    requeue_notification,
)
from notifier.senders.base import (
    AmbiguousSendError,
    NotificationSender,
    PermanentSendError,
    TemporarySendError,
)
from notifier.worker import NotificationWorker


class _AlwaysTempFailSender(NotificationSender):
    timeout_seconds = 1.0

    def __init__(self, channel: str) -> None:
        self.channel = channel
        self.calls = 0

    def send(self, recipient: str, message: RenderedMessage, idempotency_key: str) -> SendResult:
        self.calls += 1
        raise TemporarySendError("429 temporary rate limit")


class _ModeSwitchSender(NotificationSender):
    timeout_seconds = 1.0

    def __init__(self, channel: str, mode: str = "ambiguous") -> None:
        self.channel = channel
        self.mode = mode
        self.calls = 0

    def send(self, recipient: str, message: RenderedMessage, idempotency_key: str) -> SendResult:
        self.calls += 1
        if self.mode == "ambiguous":
            raise AmbiguousSendError("timeout after handoff")
        return SendResult(provider_message_id=f"ok-{self.calls}")


def _seed_lead(conn, start_at: datetime, *, is_enrolled: bool = True) -> str:
    with conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO public.campaigns (name) VALUES ('Retry Campaign') RETURNING id")
            cid = cur.fetchone()[0]
            cur.execute(
                """
                INSERT INTO public.courses (campaign_id, name, description, start_at, timezone)
                VALUES (%s, 'Retry Course', 'Details', %s, 'UTC')
                RETURNING id
                """,
                (cid, start_at),
            )
            course_id = cur.fetchone()[0]
            cur.execute(
                """
                INSERT INTO public.leads (course_id, first_name, last_name, email, phone_number, is_enrolled)
                VALUES (%s, 'Sam', 'Retry', 'sam.retry@example.com', '+15550102001', %s)
                RETURNING id
                """,
                (course_id, is_enrolled),
            )
            return str(cur.fetchone()[0])


def test_default_retry_config_is_6_retries_30s_base():
    s = Settings(database_url="postgresql://example/db")
    assert s.max_retries == 6
    assert s.backoff_base_seconds == 30.0
    assert s.poll_interval_seconds == 10.0


def test_exponential_backoff_6_retries_doubling_from_30s(
    clean_db,
    test_database_url: str,
    base_settings: Settings,
):
    now = datetime(2026, 9, 1, 10, 0, tzinfo=timezone.utc)
    clock = FrozenClock(now)
    lead_id = _seed_lead(clean_db, now + timedelta(days=2), is_enrolled=False)

    email_fail = _AlwaysTempFailSender("email")
    wa_ok = _ModeSwitchSender("whatsapp", mode="ok")
    settings = Settings(
        **(
            base_settings.model_dump()
            | {
                "database_url": test_database_url,
                "max_retries": 6,
                "backoff_base_seconds": 30.0,
            }
        )
    )
    worker = NotificationWorker(
        settings=settings,
        senders={"email": email_fail, "whatsapp": wa_ok},
        clock=clock,
        notification_types=("welcome",),
    )

    expected_delays = [30, 60, 120, 240, 480, 960]
    current = now
    for idx, delay in enumerate(expected_delays, start=1):
        stats = worker.run_tick(clean_db)
        assert stats.retried_temporary == 1
        with clean_db.cursor() as cur:
            cur.execute(
                "SELECT status, retry_count, retry_after "
                "FROM public.notifications WHERE lead_id = %s AND channel = 'email'",
                (lead_id,),
            )
            status, retry_count, retry_after = cur.fetchone()
        assert status == "pending"
        assert retry_count == idx
        assert retry_after == current + timedelta(seconds=delay)

        # 1 second before retry_after: must NOT claim yet.
        clock.set(retry_after - timedelta(seconds=1))
        assert worker.run_tick(clean_db).claimed == 0

        current = retry_after
        clock.set(current)

    # 7th failure exhausts all 6 retries -> failed_permanent.
    stats_final = worker.run_tick(clean_db)
    assert stats_final.failed_permanent == 1
    assert email_fail.calls == 7
    assert wa_ok.calls == 1

    with clean_db.cursor() as cur:
        cur.execute(
            "SELECT status, retry_count, retry_after "
            "FROM public.notifications WHERE lead_id = %s AND channel = 'email'",
            (lead_id,),
        )
        assert cur.fetchone() == ("failed_permanent", 7, None)
        cur.execute(
            "SELECT attempt_number, status "
            "FROM public.notification_attempts WHERE lead_id = %s AND channel = 'email' "
            "ORDER BY attempt_number",
            (lead_id,),
        )
        attempts = cur.fetchall()
    assert attempts == [
        (1, "failed_temporary"),
        (2, "failed_temporary"),
        (3, "failed_temporary"),
        (4, "failed_temporary"),
        (5, "failed_temporary"),
        (6, "failed_temporary"),
        (7, "failed_permanent"),
    ]


def test_reminder_retries_stop_when_course_starts(
    clean_db,
    test_database_url: str,
    base_settings: Settings,
):
    now = datetime(2026, 9, 1, 10, 0, tzinfo=timezone.utc)
    clock = FrozenClock(now)
    # Only 20 seconds left before course starts -> first retry (+30s) crosses start_at.
    lead_id = _seed_lead(clean_db, now + timedelta(seconds=20), is_enrolled=True)
    with clean_db:
        with clean_db.cursor() as cur:
            cur.execute(
                "UPDATE public.notifications SET status = 'sent', sent_at = %s "
                "WHERE lead_id = %s AND type = 'welcome'",
                (now, lead_id),
            )

    wa_fail = _AlwaysTempFailSender("whatsapp")
    email_ok = _ModeSwitchSender("email", mode="ok")
    settings = Settings(
        **(
            base_settings.model_dump()
            | {
                "database_url": test_database_url,
                "max_retries": 6,
                "backoff_base_seconds": 30.0,
            }
        )
    )
    worker = NotificationWorker(
        settings=settings,
        senders={"email": email_ok, "whatsapp": wa_fail},
        clock=clock,
    )

    s1 = worker.run_tick(clean_db)
    assert s1.sent == 1 and s1.retried_temporary == 1
    assert wa_fail.calls == 1

    # Advance past retry_after (+30s) AND past course start (+20s).
    clock.set(now + timedelta(seconds=35))
    s2 = worker.run_tick(clean_db)
    assert s2.claimed == 0
    assert s2.skipped_before_claim == 1
    assert wa_fail.calls == 1  # Never retried after course start!

    with clean_db.cursor() as cur:
        cur.execute(
            "SELECT status, skip_reason FROM public.notifications "
            "WHERE lead_id = %s AND type = 'reminder' AND channel = 'whatsapp'",
            (lead_id,),
        )
        assert cur.fetchone() == ("skipped", "course_already_started")


def test_review_cli_list_and_requeue_preserves_attempt_history(
    clean_db,
    test_database_url: str,
    base_settings: Settings,
):
    now = datetime(2026, 9, 1, 10, 0, tzinfo=timezone.utc)
    clock = FrozenClock(now)
    lead_id = _seed_lead(clean_db, now + timedelta(days=2), is_enrolled=False)

    wa_sender = _ModeSwitchSender("whatsapp", mode="ambiguous")
    email_sender = _ModeSwitchSender("email", mode="ok")
    settings = Settings(
        **(
            base_settings.model_dump()
            | {"database_url": test_database_url}
        )
    )
    worker = NotificationWorker(
        settings=settings,
        senders={"email": email_sender, "whatsapp": wa_sender},
        clock=clock,
        notification_types=("welcome",),
    )
    worker.run_tick(clean_db)

    review_rows = list_needs_review(clean_db)
    assert len(review_rows) == 1
    wa_notif_id = str(review_rows[0][0])
    assert review_rows[0][5] == "whatsapp"
    assert review_rows[0][6] == "needs_review"
    assert review_rows[0][9] == 1  # 1 attempt so far

    # Non-needs_review email row must be rejected by requeue.
    with clean_db.cursor() as cur:
        cur.execute(
            "SELECT id FROM public.notifications WHERE lead_id = %s AND channel = 'email'",
            (lead_id,),
        )
        email_notif_id = str(cur.fetchone()[0])
    ok_bad, msg_bad = requeue_needs_review(clean_db, email_notif_id, now=now)
    assert not ok_bad and "not 'needs_review'" in msg_bad

    # Explicit confirmation required for needs_review.
    ok_unconfirmed, msg_unconfirmed = requeue_notification(clean_db, wa_notif_id, now=now)
    assert not ok_unconfirmed and "--confirmed-not-delivered" in msg_unconfirmed

    # Requeue WhatsApp after human verification; attempt history must stay intact.
    ok, _ = requeue_needs_review(clean_db, wa_notif_id, now=now)
    assert ok
    assert list_needs_review(clean_db) == []

    wa_sender.mode = "ok"
    stats = worker.run_tick(clean_db)
    assert stats.sent == 1

    with clean_db.cursor() as cur:
        cur.execute(
            "SELECT attempt_number, status "
            "FROM public.notification_attempts WHERE notification_id = %s ORDER BY attempt_number",
            (wa_notif_id,),
        )
        attempts = cur.fetchall()
    assert attempts == [(1, "needs_review"), (2, "sent")]


def test_review_cli_list_and_requeue_failed_permanent_keeps_history(
    clean_db,
    test_database_url: str,
    base_settings: Settings,
):
    now = datetime(2026, 9, 2, 10, 0, tzinfo=timezone.utc)
    clock = FrozenClock(now)
    _seed_lead(clean_db, now + timedelta(days=2), is_enrolled=False)

    class _PermThenOkSender(NotificationSender):
        timeout_seconds = 1.0

        def __init__(self) -> None:
            self.channel = "whatsapp"
            self.fail_perm = True

        def send(self, recipient: str, message: RenderedMessage, idempotency_key: str) -> SendResult:
            if self.fail_perm:
                raise PermanentSendError("550 provider blocked")
            return SendResult(provider_message_id="wa-recovered-1")

    wa_sender = _PermThenOkSender()
    email_sender = _ModeSwitchSender("email", mode="ambiguous")
    settings = Settings(**(base_settings.model_dump() | {"database_url": test_database_url}))
    worker = NotificationWorker(
        settings=settings,
        senders={"email": email_sender, "whatsapp": wa_sender},
        clock=clock,
        notification_types=("welcome",),
    )
    worker.run_tick(clean_db)

    all_rows = list_reviewable(clean_db, status_filter="all")
    assert {r[6] for r in all_rows} == {"needs_review", "failed_permanent"}
    fp_rows = list_reviewable(clean_db, status_filter="failed_permanent")
    assert len(fp_rows) == 1
    wa_notif_id = str(fp_rows[0][0])

    # Explicit confirmation flag required for failed_permanent (and wrong flag is rejected).
    ok_none, msg_none = requeue_notification(clean_db, wa_notif_id, now=now)
    assert not ok_none and "--confirmed-retry" in msg_none
    ok_wrong, _ = requeue_notification(clean_db, wa_notif_id, confirmed_not_delivered=True, now=now)
    assert not ok_wrong

    ok, msg = requeue_notification(clean_db, wa_notif_id, confirmed_retry=True, now=now)
    assert ok and "failed_permanent" in msg

    wa_sender.fail_perm = False
    stats = worker.run_tick(clean_db)
    assert stats.sent == 1

    with clean_db.cursor() as cur:
        cur.execute(
            "SELECT attempt_number, status FROM public.notification_attempts "
            "WHERE notification_id = %s ORDER BY attempt_number",
            (wa_notif_id,),
        )
        assert cur.fetchall() == [(1, "failed_permanent"), (2, "sent")]
