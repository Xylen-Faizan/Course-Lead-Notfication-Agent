from __future__ import annotations

import argparse
import logging
import os
import signal
import threading
from typing import Mapping, Sequence

from notifier.clock import Clock, SystemClock
from notifier.config import Settings, load_settings
from notifier.db import claim_one_notification, connect, record_outcome, recover_expired_leases
from notifier.models import Channel, NotificationType, TickStats
from notifier.senders.base import (
    NotificationSender,
    PermanentSendError,
    TemporarySendError,
)
from notifier.senders.email_smtp import EmailSmtpSender
from notifier.senders.whatsapp_mock import MockWhatsAppSender
from notifier.templates import render_message
from notifier.validation import validate_recipient

logger = logging.getLogger("notifier.worker")


def build_senders(settings: Settings) -> dict[Channel, NotificationSender]:
    """Instantiate email and mock WhatsApp senders sharing NotificationSender."""
    return {
        "email": EmailSmtpSender(
            host=settings.smtp_host,
            port=settings.smtp_port,
            email_from=settings.email_from,
            timeout_seconds=settings.sender_timeout_seconds,
            username=settings.smtp_username,
            password=settings.smtp_password,
            use_tls=settings.smtp_use_tls,
        ),
        "whatsapp": MockWhatsAppSender(
            timeout_seconds=settings.sender_timeout_seconds,
            mode=settings.whatsapp_mock_mode,
            outbox_path=settings.whatsapp_mock_outbox,
        ),
    }


class NotificationWorker:
    """Autonomous polling worker that processes one claimed notification at a time."""

    def __init__(
        self,
        settings: Settings,
        senders: Mapping[Channel, NotificationSender],
        *,
        clock: Clock | None = None,
        notification_types: Sequence[NotificationType] = ("welcome",),
        crash_after_send: bool = False,
    ) -> None:
        self.settings = settings
        self.senders = dict(senders)
        self.clock = clock or SystemClock()
        self.notification_types = tuple(notification_types)
        self.crash_after_send = crash_after_send

    def run_tick(self, conn) -> TickStats:
        """Recover expired leases, then claim and process due notifications one row at a time."""
        recovered = recover_expired_leases(conn, self.settings.worker_id, self.clock.now())
        if recovered:
            logger.warning("Recovered %d expired 'sending' row(s) to 'needs_review'", recovered)

        claimed_count = 0
        sent_count = 0
        skipped_count = 0
        retried_count = 0
        failed_perm_count = 0
        fenced_count = 0

        while True:
            claim_now = self.clock.now()
            claimed = claim_one_notification(
                conn,
                worker_id=self.settings.worker_id,
                now=claim_now,
                lease_seconds=self.settings.lease_seconds,
                notification_types=self.notification_types,
                reminder_window_hours=self.settings.reminder_window_hours,
            )
            if claimed is None:
                break

            claimed_count += 1
            recipient, skip_reason = validate_recipient(
                claimed.channel,
                claimed.email,
                claimed.phone_number,
            )
            if skip_reason is not None or recipient is None:
                fenced, final_status = record_outcome(
                    conn,
                    claimed,
                    self.settings.worker_id,
                    self.clock.now(),
                    "skipped",
                    skip_reason=skip_reason,
                    error=f"Invalid or missing recipient for channel {claimed.channel}: {skip_reason}",
                    max_retries=self.settings.max_retries,
                    backoff_base_seconds=self.settings.backoff_base_seconds,
                )
                if fenced:
                    fenced_count += 1
                else:
                    skipped_count += 1
                logger.info(
                    "notification_id=%s lead_id=%s type=%s channel=%s -> %s (%s)",
                    claimed.notification_id,
                    claimed.lead_id,
                    claimed.notification_type,
                    claimed.channel,
                    final_status,
                    skip_reason,
                )
                continue

            message = render_message(claimed)
            sender = self.senders[claimed.channel]

            try:
                result = sender.send(
                    recipient=recipient,
                    message=message,
                    idempotency_key=claimed.notification_id,
                )
            except TemporarySendError as exc:
                fenced, final_status = record_outcome(
                    conn,
                    claimed,
                    self.settings.worker_id,
                    self.clock.now(),
                    "failed_temporary",
                    error=str(exc),
                    max_retries=self.settings.max_retries,
                    backoff_base_seconds=self.settings.backoff_base_seconds,
                )
                if fenced:
                    fenced_count += 1
                elif final_status == "failed_permanent":
                    failed_perm_count += 1
                else:
                    retried_count += 1
                logger.warning(
                    "notification_id=%s type=%s channel=%s temporary error -> %s: %s",
                    claimed.notification_id,
                    claimed.notification_type,
                    claimed.channel,
                    final_status,
                    exc,
                )
                continue
            except PermanentSendError as exc:
                fenced, final_status = record_outcome(
                    conn,
                    claimed,
                    self.settings.worker_id,
                    self.clock.now(),
                    "failed_permanent",
                    error=str(exc),
                    max_retries=self.settings.max_retries,
                    backoff_base_seconds=self.settings.backoff_base_seconds,
                )
                if fenced:
                    fenced_count += 1
                else:
                    failed_perm_count += 1
                logger.error(
                    "notification_id=%s type=%s channel=%s permanent error -> %s: %s",
                    claimed.notification_id,
                    claimed.notification_type,
                    claimed.channel,
                    final_status,
                    exc,
                )
                continue

            if self.crash_after_send:
                # Fault-injection hook used to verify crash recovery between send and DB save.
                logger.critical(
                    "CRASH INJECTED after send before save for notification_id=%s channel=%s provider_id=%s",
                    claimed.notification_id,
                    claimed.channel,
                    result.provider_message_id,
                )
                for handler in logging.getLogger().handlers:
                    handler.flush()
                os._exit(137)

            fenced, final_status = record_outcome(
                conn,
                claimed,
                self.settings.worker_id,
                self.clock.now(),
                "sent",
                provider_message_id=result.provider_message_id,
                max_retries=self.settings.max_retries,
                backoff_base_seconds=self.settings.backoff_base_seconds,
            )
            if fenced:
                fenced_count += 1
            else:
                sent_count += 1
            logger.info(
                "notification_id=%s lead_id=%s type=%s channel=%s -> %s (provider_id=%s)",
                claimed.notification_id,
                claimed.lead_id,
                claimed.notification_type,
                claimed.channel,
                final_status,
                result.provider_message_id,
            )

        return TickStats(
            recovered_to_review=recovered,
            claimed=claimed_count,
            sent=sent_count,
            skipped=skipped_count,
            retried_temporary=retried_count,
            failed_permanent=failed_perm_count,
            fenced_stale_worker=fenced_count,
        )

    def run_forever(self, stop_event: threading.Event | None = None) -> None:
        stop = stop_event or threading.Event()
        conn = connect(self.settings.database_url)
        try:
            logger.info(
                "Worker '%s' started (poll=%ss, lease=%ss, sender_timeout=%ss, types=%s)",
                self.settings.worker_id,
                self.settings.poll_interval_seconds,
                self.settings.lease_seconds,
                self.settings.sender_timeout_seconds,
                ",".join(self.notification_types),
            )
            while not stop.is_set():
                stats = self.run_tick(conn)
                if stats.claimed or stats.recovered_to_review:
                    logger.info("Tick stats: %s", stats)
                stop.wait(timeout=self.settings.poll_interval_seconds)
        finally:
            conn.close()
            logger.info("Worker '%s' stopped", self.settings.worker_id)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the Course Lead Notification Worker.")
    parser.add_argument("--once", action="store_true", help="Run a single poll tick and exit.")
    parser.add_argument("--worker-id", type=str, default=None)
    parser.add_argument("--poll-interval", type=float, default=None)
    parser.add_argument("--lease-seconds", type=float, default=None)
    parser.add_argument("--sender-timeout", type=float, default=None)
    parser.add_argument(
        "--whatsapp-mode",
        choices=("ok", "fail_temporary", "fail_permanent"),
        default=None,
    )
    parser.add_argument(
        "--crash-after-send",
        action="store_true",
        help="Fault-injection flag: exit(137) right after first send before saving 'sent'.",
    )
    return parser.parse_args()


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    args = _parse_args()
    settings = load_settings()
    overrides = {}
    if args.worker_id is not None:
        overrides["worker_id"] = args.worker_id
    if args.poll_interval is not None:
        overrides["poll_interval_seconds"] = args.poll_interval
    if args.lease_seconds is not None:
        overrides["lease_seconds"] = args.lease_seconds
    if args.sender_timeout is not None:
        overrides["sender_timeout_seconds"] = args.sender_timeout
    if args.whatsapp_mode is not None:
        overrides["whatsapp_mock_mode"] = args.whatsapp_mode
    if overrides:
        settings = Settings(**(settings.model_dump() | overrides))

    senders = build_senders(settings)
    worker = NotificationWorker(
        settings=settings,
        senders=senders,
        notification_types=("welcome",),
        crash_after_send=args.crash_after_send,
    )

    if args.once:
        conn = connect(settings.database_url)
        try:
            stats = worker.run_tick(conn)
            logger.info("Single tick complete: %s", stats)
        finally:
            conn.close()
        return

    stop_event = threading.Event()

    def _handle_signal(_signum, _frame) -> None:
        logger.info("Shutdown signal received; stopping after current step.")
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    worker.run_forever(stop_event)


if __name__ == "__main__":
    main()
