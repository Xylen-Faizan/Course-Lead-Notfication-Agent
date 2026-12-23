from __future__ import annotations

import importlib.util
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
from psycopg2 import errors

from notifier.config import Settings
from notifier.models import RenderedMessage, SendResult
from notifier.senders.base import NotificationSender
from notifier.templates import render_message as real_render_message
from notifier.worker import NotificationWorker, run_channel_workers

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_demo_module():
    spec = importlib.util.spec_from_file_location("demo_script", REPO_ROOT / "scripts" / "demo.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _StubEmailSender(NotificationSender):
    channel = "email"
    timeout_seconds = 1.0

    def __init__(self, *, boom_on: set[str] | None = None) -> None:
        self.boom_on = boom_on or set()
        self.sent: list[str] = []
        self._lock = threading.Lock()

    def send(self, recipient: str, message: RenderedMessage, idempotency_key: str) -> SendResult:
        if recipient in self.boom_on:
            raise RuntimeError("unexpected provider SDK crash")
        with self._lock:
            self.sent.append(recipient)
        return SendResult(provider_message_id=f"stub-{recipient}")


def test_worker_reconnects_after_pg_terminate_backend(
    clean_db,
    test_database_url: str,
    base_settings: Settings,
):
    future_start = datetime.now(timezone.utc) + timedelta(days=2)
    with clean_db:
        with clean_db.cursor() as cur:
            cur.execute("INSERT INTO public.campaigns (name) VALUES ('Reconnect Campaign') RETURNING id")
            camp_id = cur.fetchone()[0]
            cur.execute(
                """
                INSERT INTO public.courses (campaign_id, name, description, start_at, timezone)
                VALUES (%s, 'Reconnect Course', 'Details', %s, 'UTC')
                RETURNING id
                """,
                (camp_id, future_start),
            )
            course_id = cur.fetchone()[0]

    email_sender = _StubEmailSender()
    settings = Settings(
        **(
            base_settings.model_dump()
            | {
                "database_url": test_database_url,
                "worker_id": "pgkill",
                "poll_interval_seconds": 0.1,
                "db_reconnect_delay_seconds": 0.2,
                "sender_timeout_seconds": 1.0,
                "lease_seconds": 5.0,
            }
        )
    )
    stop_event = threading.Event()
    threads = run_channel_workers(
        settings=settings,
        senders={"email": email_sender},
        channels=("email",),
        stop_event=stop_event,
    )
    try:
        # Wait for the worker connection to appear in pg_stat_activity.
        deadline = time.monotonic() + 5.0
        old_pid = None
        while time.monotonic() < deadline:
            with clean_db.cursor() as cur:
                cur.execute(
                    "SELECT pid FROM pg_stat_activity WHERE application_name = 'pgkill-email'"
                )
                row = cur.fetchone()
            clean_db.commit()
            if row is not None:
                old_pid = row[0]
                break
            time.sleep(0.05)
        assert old_pid is not None, "Worker connection never appeared in pg_stat_activity"

        # Terminate its live Postgres backend session.
        with clean_db:
            with clean_db.cursor() as cur:
                cur.execute("SELECT pg_terminate_backend(%s)", (old_pid,))
                assert cur.fetchone()[0] is True

        # Wait until the worker reconnects with a NEW backend PID and thread stays alive.
        deadline = time.monotonic() + 5.0
        new_pid = None
        while time.monotonic() < deadline:
            assert threads[0].is_alive(), "Worker thread died after pg_terminate_backend"
            with clean_db.cursor() as cur:
                cur.execute(
                    "SELECT pid FROM pg_stat_activity WHERE application_name = 'pgkill-email'"
                )
                row = cur.fetchone()
            clean_db.commit()
            if row is not None and row[0] != old_pid:
                new_pid = row[0]
                break
            time.sleep(0.05)
        assert new_pid is not None and new_pid != old_pid

        # Insert a lead after reconnection and confirm the recovered worker sends it.
        with clean_db:
            with clean_db.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO public.leads (course_id, first_name, last_name, email, phone_number, is_enrolled)
                    VALUES (%s, 'After', 'Kill', 'after.kill@example.com', '+15550106001', false)
                    """,
                    (course_id,),
                )

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if "after.kill@example.com" in email_sender.sent:
                break
            time.sleep(0.05)
        assert "after.kill@example.com" in email_sender.sent
        assert threads[0].is_alive()
    finally:
        stop_event.set()
        threads[0].join(timeout=5.0)


def test_invalid_iana_timezone_rejected_on_insert_and_update(clean_db):
    future_start = datetime.now(timezone.utc) + timedelta(days=2)
    with clean_db:
        with clean_db.cursor() as cur:
            cur.execute("INSERT INTO public.campaigns (name) VALUES ('TZ Campaign') RETURNING id")
            camp_id = cur.fetchone()[0]

    with pytest.raises(errors.CheckViolation, match="Invalid IANA time zone"):
        with clean_db:
            with clean_db.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO public.courses (campaign_id, name, description, start_at, timezone)
                    VALUES (%s, 'Bad Course', 'Details', %s, 'Invalid/Mars')
                    """,
                    (camp_id, future_start),
                )

    with clean_db:
        with clean_db.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.courses (campaign_id, name, description, start_at, timezone)
                VALUES (%s, 'Good Course', 'Details', %s, 'Asia/Kolkata')
                RETURNING id
                """,
                (camp_id, future_start),
            )
            course_id = cur.fetchone()[0]

    with pytest.raises(errors.CheckViolation, match="Invalid IANA time zone"):
        with clean_db:
            with clean_db.cursor() as cur:
                cur.execute(
                    "UPDATE public.courses SET timezone = 'Not/A_Zone' WHERE id = %s",
                    (course_id,),
                )


def test_unexpected_errors_do_not_stop_loop_and_post_handoff_marks_needs_review(
    clean_db,
    test_database_url: str,
    base_settings: Settings,
):
    future_start = datetime.now(timezone.utc) + timedelta(days=2)
    with clean_db:
        with clean_db.cursor() as cur:
            cur.execute("INSERT INTO public.campaigns (name) VALUES ('Resilience Campaign') RETURNING id")
            camp_id = cur.fetchone()[0]
            cur.execute(
                """
                INSERT INTO public.courses (campaign_id, name, description, start_at, timezone)
                VALUES (%s, 'Good Course', 'Details', %s, 'UTC')
                RETURNING id
                """,
                (camp_id, future_start),
            )
            good_course = cur.fetchone()[0]

            cur.execute(
                "INSERT INTO public.leads (course_id, first_name, last_name, email, phone_number, is_enrolled) "
                "VALUES (%s, 'BadRender', 'One', 'badrender@example.com', '+15550107001', false)",
                (good_course,),
            )
            cur.execute(
                "INSERT INTO public.leads (course_id, first_name, last_name, email, phone_number, is_enrolled) "
                "VALUES (%s, 'Boom', 'Two', 'boom@example.com', '+15550107002', false)",
                (good_course,),
            )
            cur.execute(
                "INSERT INTO public.leads (course_id, first_name, last_name, email, phone_number, is_enrolled) "
                "VALUES (%s, 'Healthy', 'Three', 'healthy@example.com', '+15550107003', false)",
                (good_course,),
            )

    def _flaky_render(claimed):
        if claimed.email == "badrender@example.com":
            raise ValueError("unexpected template rendering bug")
        return real_render_message(claimed)

    email_sender = _StubEmailSender(boom_on={"boom@example.com"})
    settings = Settings(
        **(base_settings.model_dump() | {"database_url": test_database_url, "worker_id": "res-w"})
    )
    worker = NotificationWorker(
        settings=settings,
        senders={"email": email_sender},
        channels=("email",),
        notification_types=("welcome",),
    )

    with patch("notifier.worker.render_message", side_effect=_flaky_render):
        stats = worker.run_tick(clean_db)
    assert stats.claimed == 3
    assert stats.failed_permanent == 1
    assert stats.marked_needs_review == 1
    assert stats.sent == 1
    assert email_sender.sent == ["healthy@example.com"]

    with clean_db.cursor() as cur:
        cur.execute(
            """
            SELECT l.email, n.status, n.last_error
            FROM public.notifications n
            JOIN public.leads l ON l.id = n.lead_id
            WHERE n.channel = 'email'
            ORDER BY l.email
            """
        )
        rows = {r[0]: (r[1], r[2]) for r in cur.fetchall()}

    assert rows["badrender@example.com"][0] == "failed_permanent"
    assert "ValueError" in rows["badrender@example.com"][1]
    assert rows["boom@example.com"][0] == "needs_review"
    assert "RuntimeError" in rows["boom@example.com"][1]
    assert rows["healthy@example.com"] == ("sent", None)


@pytest.mark.parametrize(
    "bad_url",
    [
        "postgresql://postgres:secret@db.prod.supabase.co:5432/postgres",
        "http://mailpit.internal.company.com:8025",
        "smtp://smtp.sendgrid.net:587",
        "postgresql://127.0.0.1:54322/postgres?host=prod.example.com",
    ],
)
def test_demo_refuses_non_local_hosts(bad_url: str):
    demo = _load_demo_module()
    with pytest.raises(ValueError, match="not local"):
        demo.assert_local_url(bad_url, "TEST_URL")


@pytest.mark.parametrize(
    "good_url",
    [
        "postgresql://postgres:postgres@127.0.0.1:54322/postgres",
        "http://localhost:54324",
        "http://[::1]:54324",
    ],
)
def test_demo_allows_local_hosts(good_url: str):
    demo = _load_demo_module()
    demo.assert_local_url(good_url, "TEST_URL")
