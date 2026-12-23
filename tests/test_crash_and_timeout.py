from __future__ import annotations

import json
import os
import smtplib
import subprocess
import sys
import time
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from notifier.clock import FrozenClock
from notifier.config import Settings
from notifier.models import RenderedMessage
from notifier.senders.base import (
    AmbiguousSendError,
    PermanentSendError,
    TemporarySendError,
)
from notifier.senders.email_smtp import EmailSmtpSender
from notifier.senders.whatsapp_mock import MockWhatsAppSender
from notifier.worker import NotificationWorker

REPO_ROOT = Path(__file__).resolve().parent.parent


def _seed_single_lead(conn, *, email: str, phone: str, start_at: datetime, is_enrolled: bool = True) -> str:
    with conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO public.campaigns (name) VALUES ('Test Campaign') RETURNING id")
            campaign_id = cur.fetchone()[0]
            cur.execute(
                """
                INSERT INTO public.courses (campaign_id, name, description, start_at, timezone)
                VALUES (%s, 'Test Course', 'Test details', %s, 'UTC')
                RETURNING id
                """,
                (campaign_id, start_at),
            )
            course_id = cur.fetchone()[0]
            cur.execute(
                """
                INSERT INTO public.leads (course_id, first_name, last_name, email, phone_number, is_enrolled)
                VALUES (%s, 'Alex', 'Tester', %s, %s, %s)
                RETURNING id
                """,
                (course_id, email, phone, is_enrolled),
            )
            lead_id = str(cur.fetchone()[0])
    return lead_id


def _count_mailpit_for(mailpit_api_url: str, recipient_email: str) -> int:
    with urllib.request.urlopen(f"{mailpit_api_url}/api/v1/messages?limit=500", timeout=5) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return sum(
        1
        for msg in data.get("messages", [])
        if any(addr.get("Address") == recipient_email for addr in msg.get("To", []))
    )


def _count_outbox_for(outbox_path: Path, phone: str) -> int:
    if not outbox_path.exists():
        return 0
    lines = [json.loads(line) for line in outbox_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return sum(1 for item in lines if item.get("to") == phone)


def test_crash_after_send_before_save_marks_needs_review_without_resend(
    clean_db,
    test_database_url: str,
    base_settings: Settings,
    tmp_path: Path,
):
    unique = uuid.uuid4().hex[:8]
    email = f"crash.{unique}@example.com"
    phone = f"+155501{int(unique[:4], 16) % 10000:04d}"
    outbox = tmp_path / "wa_outbox.jsonl"

    lead_id = _seed_single_lead(
        clean_db,
        email=email,
        phone=phone,
        start_at=datetime.now(timezone.utc) + timedelta(days=2),
        is_enrolled=True,
    )

    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    env["DATABASE_URL"] = test_database_url
    env["WHATSAPP_MOCK_OUTBOX"] = str(outbox)
    env["WHATSAPP_MOCK_MODE"] = "ok"

    # Worker 1 crashes hard (os._exit(137)) right after the first send returns, before DB save.
    crash_run = subprocess.run(
        [
            sys.executable,
            "-m",
            "notifier.worker",
            "--once",
            "--worker-id",
            "crash-worker",
            "--lease-seconds",
            "2",
            "--sender-timeout",
            "1",
            "--crash-after-send",
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert crash_run.returncode == 137

    with clean_db.cursor() as cur:
        cur.execute(
            "SELECT channel, status, locked_by, lease_expires_at IS NOT NULL "
            "FROM public.notifications WHERE lead_id = %s ORDER BY channel",
            (lead_id,),
        )
        states_after_crash = {row[0]: row[1:] for row in cur.fetchall()}

    sending_channels = [ch for ch, state in states_after_crash.items() if state[0] == "sending"]
    pending_channels = [ch for ch, state in states_after_crash.items() if state[0] == "pending"]
    assert len(sending_channels) == 1, states_after_crash
    assert len(pending_channels) == 1, states_after_crash

    crashed_channel = sending_channels[0]
    other_channel = pending_channels[0]
    assert states_after_crash[crashed_channel] == ("sending", "crash-worker", True)

    def count_delivered(ch: str) -> int:
        if ch == "email":
            return _count_mailpit_for(base_settings.mailpit_api_url, email)
        return _count_outbox_for(outbox, phone)

    assert count_delivered(crashed_channel) == 1
    assert count_delivered(other_channel) == 0

    # Wait until the 2-second lease has expired, then restart a fresh worker.
    time.sleep(2.5)
    recovery_run = subprocess.run(
        [
            sys.executable,
            "-m",
            "notifier.worker",
            "--once",
            "--worker-id",
            "recovery-worker",
            "--lease-seconds",
            "2",
            "--sender-timeout",
            "1",
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert recovery_run.returncode == 0, recovery_run.stderr

    with clean_db.cursor() as cur:
        cur.execute(
            "SELECT channel, status, locked_by, lease_expires_at "
            "FROM public.notifications WHERE lead_id = %s",
            (lead_id,),
        )
        after_recovery = {row[0]: row[1:] for row in cur.fetchall()}
        cur.execute(
            "SELECT channel, attempt_number, status, worker_id "
            "FROM public.notification_attempts WHERE lead_id = %s ORDER BY channel, attempt_number",
            (lead_id,),
        )
        attempts = cur.fetchall()

    # Crashed channel must become needs_review (never pending) with zero duplicate send.
    assert after_recovery[crashed_channel] == ("needs_review", None, None)
    assert after_recovery[other_channel] == ("sent", None, None)
    assert count_delivered(crashed_channel) == 1
    assert count_delivered(other_channel) == 1
    assert (crashed_channel, 1, "needs_review", "recovery-worker") in attempts
    assert (other_channel, 1, "sent", "recovery-worker") in attempts

    # Third run must do nothing (neither needs_review nor sent is reclaimed).
    third_run = subprocess.run(
        [
            sys.executable,
            "-m",
            "notifier.worker",
            "--once",
            "--worker-id",
            "third-worker",
            "--lease-seconds",
            "2",
            "--sender-timeout",
            "1",
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert third_run.returncode == 0
    assert "claimed=0" in third_run.stderr
    assert "recovered_to_review=0" in third_run.stderr
    assert count_delivered(crashed_channel) == 1
    assert count_delivered(other_channel) == 1


def test_whatsapp_timeout_after_send_marks_needs_review_no_retry(
    clean_db,
    test_database_url: str,
    base_settings: Settings,
    tmp_path: Path,
):
    now = datetime(2026, 6, 1, 10, 0, tzinfo=timezone.utc)
    clock = FrozenClock(now)
    outbox = tmp_path / "wa_timeout.jsonl"

    lead_id = _seed_single_lead(
        clean_db,
        email="wa.timeout@example.com",
        phone="+15550100444",
        start_at=now + timedelta(days=2),
        is_enrolled=True,
    )

    wa_sender = MockWhatsAppSender(
        timeout_seconds=1.0,
        mode="timeout_after_send",
        outbox_path=outbox,
    )

    class OkEmailSender:
        channel = "email"
        timeout_seconds = 1.0

        def __init__(self):
            self.sent = []

        def send(self, recipient: str, message: RenderedMessage, idempotency_key: str):
            from notifier.models import SendResult

            self.sent.append((recipient, idempotency_key))
            return SendResult(provider_message_id="email-ok-1")

    email_sender = OkEmailSender()
    settings = Settings(
        **(
            base_settings.model_dump()
            | {
                "database_url": test_database_url,
                "worker_id": "timeout-worker",
                "lease_seconds": 30,
                "sender_timeout_seconds": 1,
            }
        )
    )
    worker = NotificationWorker(
        settings=settings,
        senders={"email": email_sender, "whatsapp": wa_sender},
        clock=clock,
    )

    stats1 = worker.run_tick(clean_db)
    assert stats1.sent == 1
    assert stats1.marked_needs_review == 1
    assert stats1.retried_temporary == 0
    # Mock recorded the message before raising timeout/ambiguous error.
    assert len(wa_sender.sent_messages) == 1
    assert _count_outbox_for(outbox, "+15550100444") == 1
    assert len(email_sender.sent) == 1

    # Advance clock well past any backoff window and run again: must NOT retry WhatsApp.
    clock.set(now + timedelta(hours=1))
    stats2 = worker.run_tick(clean_db)
    assert stats2.claimed == 0
    assert len(wa_sender.sent_messages) == 1

    with clean_db.cursor() as cur:
        cur.execute(
            "SELECT channel, status, retry_count, retry_after "
            "FROM public.notifications WHERE lead_id = %s ORDER BY channel",
            (lead_id,),
        )
        rows = cur.fetchall()
        cur.execute(
            "SELECT channel, attempt_number, status "
            "FROM public.notification_attempts WHERE lead_id = %s ORDER BY channel, attempt_number",
            (lead_id,),
        )
        attempts = cur.fetchall()

    assert rows == [
        ("email", "sent", 0, None),
        ("whatsapp", "needs_review", 0, None),
    ]
    assert attempts == [
        ("email", 1, "sent"),
        ("whatsapp", 1, "needs_review"),
    ]


class _FakeSMTP:
    def __init__(self, *, connect_exc=None, mail_res=(250, b"OK"), rcpt_res=(250, b"OK"), data_res=(250, b"OK"), data_exc=None, quit_exc=None):
        self._connect_exc = connect_exc
        self._mail_res = mail_res
        self._rcpt_res = rcpt_res
        self._data_res = data_res
        self._data_exc = data_exc
        self._quit_exc = quit_exc
        self.closed = False
        if connect_exc is not None:
            raise connect_exc

    def ehlo_or_helo_if_needed(self):
        return None

    def mail(self, _sender):
        return self._mail_res

    def rcpt(self, _recipient):
        return self._rcpt_res

    def data(self, _raw):
        if self._data_exc is not None:
            raise self._data_exc
        return self._data_res

    def quit(self):
        if self._quit_exc is not None:
            raise self._quit_exc

    def close(self):
        self.closed = True


@pytest.mark.parametrize(
    "smtp_kwargs,expected_exc",
    [
        ({"connect_exc": TimeoutError("connect timed out")}, TemporarySendError),
        ({"connect_exc": smtplib.SMTPConnectError(421, b"try later")}, TemporarySendError),
        ({"data_res": (450, b"mailbox busy")}, TemporarySendError),
        ({"rcpt_res": (550, b"no such user")}, PermanentSendError),
        ({"data_res": (554, b"rejected")}, PermanentSendError),
        ({"data_exc": TimeoutError("timed out waiting for DATA reply")}, AmbiguousSendError),
        ({"data_exc": smtplib.SMTPServerDisconnected("connection lost mid-DATA")}, AmbiguousSendError),
    ],
)
def test_smtp_error_classification_before_vs_after_handoff(smtp_kwargs, expected_exc):
    sender = EmailSmtpSender(
        host="127.0.0.1",
        port=54325,
        email_from="noreply@example.com",
        timeout_seconds=1.0,
    )
    msg = RenderedMessage(subject="Hello", body="World")

    with patch("notifier.senders.email_smtp.smtplib.SMTP", return_value=None) as smtp_cls:
        if "connect_exc" in smtp_kwargs:
            smtp_cls.side_effect = smtp_kwargs["connect_exc"]
        else:
            smtp_cls.return_value = _FakeSMTP(**smtp_kwargs)

        with pytest.raises(expected_exc):
            sender.send("lead@example.com", msg, "notif-1")


def test_smtp_quit_timeout_after_250_still_succeeds():
    sender = EmailSmtpSender(
        host="127.0.0.1",
        port=54325,
        email_from="noreply@example.com",
        timeout_seconds=1.0,
    )
    msg = RenderedMessage(subject="Hello", body="World")

    with patch(
        "notifier.senders.email_smtp.smtplib.SMTP",
        return_value=_FakeSMTP(data_res=(250, b"Queued"), quit_exc=TimeoutError("quit timed out")),
    ):
        result = sender.send("lead@example.com", msg, "notif-2")

    assert result.provider_message_id.startswith("<notif-2.")
