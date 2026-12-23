from __future__ import annotations

import argparse
import dataclasses
import logging
import os
import signal
import threading
from datetime import timedelta
from typing import Mapping, Sequence

import psycopg2

from notifier.clock import Clock, SystemClock
from notifier.config import Settings, load_settings
from notifier.db import (
    claim_one_notification,
    connect,
    record_outcome,
    recover_expired_leases,
    refresh_claimed_notification,
    release_postponed_reminder,
    sync_reminders,
)
from notifier.models import Channel, NotificationType, SyncStats, TickStats
from notifier.senders.base import (
    AmbiguousSendError,
    NotificationSender,
    PermanentSendError,
    TemporarySendError,
)
from notifier.senders.email_smtp import EmailSmtpSender
from notifier.senders.whatsapp_mock import MockWhatsAppSender
from notifier.templates import render_message
from notifier.validation import validate_recipient

logger = logging.getLogger("notifier.worker")

_DB_CONNECTION_ERRORS = (psycopg2.OperationalError, psycopg2.InterfaceError)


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
    """Autonomous polling worker scoped to one or more channels.

    In production (`run_channel_workers`), each channel runs in its own loop
    with its own database connection and claims only its own channel so a slow
    or hanging provider cannot delay the other channel.
    """

    def __init__(
        self,
        settings: Settings,
        senders: Mapping[Channel, NotificationSender],
        *,
        clock: Clock | None = None,
        notification_types: Sequence[NotificationType] = ("welcome", "reminder"),
        channels: Sequence[Channel] = ("email", "whatsapp"),
        crash_after_send: bool = False,
    ) -> None:
        self.settings = settings
        self.senders = dict(senders)
        self.clock = clock or SystemClock()
        self.notification_types = tuple(notification_types)
        self.channels = tuple(channels)
        self.crash_after_send = crash_after_send

    def run_tick(self, conn) -> TickStats:
        """Recover expired leases, sync reminders, then claim and send one row at a time."""
        recover_channel = self.channels[0] if len(self.channels) == 1 else None
        recovered = recover_expired_leases(
            conn,
            self.settings.worker_id,
            self.clock.now(),
            channel=recover_channel,
        )
        if recovered:
            logger.warning("Recovered %d expired 'sending' row(s) to 'needs_review'", recovered)

        sync_stats = SyncStats()
        if "reminder" in self.notification_types:
            sync_stats = sync_reminders(
                conn,
                worker_id=self.settings.worker_id,
                now=self.clock.now(),
                reminder_window_hours=self.settings.reminder_window_hours,
            )
            if (
                sync_stats.reopened
                or sync_stats.enqueued
                or sync_stats.skipped_started
                or sync_stats.skipped_unenrolled
            ):
                logger.info("Reminder sync: %s", sync_stats)

        claimed_count = 0
        sent_count = 0
        skipped_count = 0
        released_postponed = 0
        retried_count = 0
        failed_perm_count = 0
        needs_review_count = 0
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
                channels=self.channels,
            )
            if claimed is None:
                break

            claimed_count += 1

            # Pre-send preparation: unexpected non-DB errors here happened BEFORE any send call,
            # so record them as failed_permanent and keep processing subsequent rows.
            try:
                fresh = refresh_claimed_notification(conn, claimed.lead_id)
                if fresh is not None:
                    claimed = dataclasses.replace(
                        claimed,
                        first_name=fresh.first_name,
                        last_name=fresh.last_name,
                        email=fresh.email,
                        phone_number=fresh.phone_number,
                        is_enrolled=fresh.is_enrolled,
                        course_id=fresh.course_id,
                        course_name=fresh.course_name,
                        course_description=fresh.course_description,
                        course_start_at=fresh.course_start_at,
                        course_timezone=fresh.course_timezone,
                    )

                check_now = self.clock.now()
                if claimed.notification_type == "reminder":
                    if not claimed.is_enrolled:
                        fenced, final_status = record_outcome(
                            conn,
                            claimed,
                            self.settings.worker_id,
                            check_now,
                            "skipped",
                            skip_reason="not_enrolled",
                            error="Reminder skipped at send time because lead is not enrolled.",
                            max_retries=self.settings.max_retries,
                            backoff_base_seconds=self.settings.backoff_base_seconds,
                        )
                        if fenced:
                            fenced_count += 1
                        else:
                            skipped_count += 1
                        logger.info(
                            "notification_id=%s type=reminder channel=%s -> %s (not_enrolled)",
                            claimed.notification_id,
                            claimed.channel,
                            final_status,
                        )
                        continue

                    if check_now >= claimed.course_start_at:
                        fenced, final_status = record_outcome(
                            conn,
                            claimed,
                            self.settings.worker_id,
                            check_now,
                            "skipped",
                            skip_reason="course_already_started",
                            error="Reminder skipped at send time because course has already started.",
                            max_retries=self.settings.max_retries,
                            backoff_base_seconds=self.settings.backoff_base_seconds,
                        )
                        if fenced:
                            fenced_count += 1
                        else:
                            skipped_count += 1
                        logger.info(
                            "notification_id=%s type=reminder channel=%s -> %s (course_already_started)",
                            claimed.notification_id,
                            claimed.channel,
                            final_status,
                        )
                        continue

                    window_start = claimed.course_start_at - timedelta(
                        hours=self.settings.reminder_window_hours
                    )
                    if check_now < window_start:
                        released = release_postponed_reminder(
                            conn,
                            claimed,
                            self.settings.worker_id,
                            check_now,
                        )
                        if released:
                            released_postponed += 1
                        else:
                            fenced_count += 1
                        logger.info(
                            "notification_id=%s type=reminder channel=%s postponed outside window -> released=%s",
                            claimed.notification_id,
                            claimed.channel,
                            released,
                        )
                        continue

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
            except _DB_CONNECTION_ERRORS:
                raise
            except Exception as exc:  # noqa: BLE001
                err_msg = f"Unexpected error before send: {type(exc).__name__}: {exc}"
                logger.exception("notification_id=%s %s", claimed.notification_id, err_msg)
                fenced, _ = record_outcome(
                    conn,
                    claimed,
                    self.settings.worker_id,
                    self.clock.now(),
                    "failed_permanent",
                    error=err_msg,
                    max_retries=self.settings.max_retries,
                    backoff_base_seconds=self.settings.backoff_base_seconds,
                )
                if fenced:
                    fenced_count += 1
                else:
                    failed_perm_count += 1
                continue

            # Send call: any unexpected error here happens after handoff started, so
            # delivery is uncertain -> mark needs_review (never blindly retry) and continue.
            try:
                result = sender.send(
                    recipient=recipient,
                    message=message,
                    idempotency_key=claimed.notification_id,
                )
            except AmbiguousSendError as exc:
                fenced, final_status = record_outcome(
                    conn,
                    claimed,
                    self.settings.worker_id,
                    self.clock.now(),
                    "needs_review",
                    error=str(exc),
                    max_retries=self.settings.max_retries,
                    backoff_base_seconds=self.settings.backoff_base_seconds,
                )
                if fenced:
                    fenced_count += 1
                else:
                    needs_review_count += 1
                logger.error(
                    "notification_id=%s type=%s channel=%s ambiguous send error -> %s: %s",
                    claimed.notification_id,
                    claimed.notification_type,
                    claimed.channel,
                    final_status,
                    exc,
                )
                continue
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
            except Exception as exc:  # noqa: BLE001
                err_msg = (
                    f"Unexpected error during send (delivery uncertain): "
                    f"{type(exc).__name__}: {exc}"
                )
                logger.exception("notification_id=%s %s", claimed.notification_id, err_msg)
                fenced, final_status = record_outcome(
                    conn,
                    claimed,
                    self.settings.worker_id,
                    self.clock.now(),
                    "needs_review",
                    error=err_msg,
                    max_retries=self.settings.max_retries,
                    backoff_base_seconds=self.settings.backoff_base_seconds,
                )
                if fenced:
                    fenced_count += 1
                else:
                    needs_review_count += 1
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
            reopened_reminders=sync_stats.reopened,
            enqueued_reminders=sync_stats.enqueued,
            skipped_before_claim=sync_stats.skipped_started + sync_stats.skipped_unenrolled,
            claimed=claimed_count,
            sent=sent_count,
            skipped=skipped_count,
            released_postponed=released_postponed,
            retried_temporary=retried_count,
            failed_permanent=failed_perm_count,
            marked_needs_review=needs_review_count,
            fenced_stale_worker=fenced_count,
        )

    def run_forever(self, stop_event: threading.Event | None = None) -> None:
        stop = stop_event or threading.Event()
        conn = None
        logger.info(
            "Worker '%s' started (poll=%ss, reconnect_delay=%ss, lease=%ss, sender_timeout=%ss, types=%s, channels=%s)",
            self.settings.worker_id,
            self.settings.poll_interval_seconds,
            self.settings.db_reconnect_delay_seconds,
            self.settings.lease_seconds,
            self.settings.sender_timeout_seconds,
            ",".join(self.notification_types),
            ",".join(self.channels),
        )
        try:
            while not stop.is_set():
                if conn is None or conn.closed:
                    try:
                        conn = connect(
                            self.settings.database_url,
                            application_name=self.settings.worker_id,
                        )
                        logger.info("Worker '%s' connected to Postgres", self.settings.worker_id)
                    except _DB_CONNECTION_ERRORS as exc:
                        logger.warning(
                            "Worker '%s' failed to connect to Postgres (%s); retrying in %ss",
                            self.settings.worker_id,
                            exc,
                            self.settings.db_reconnect_delay_seconds,
                        )
                        stop.wait(timeout=self.settings.db_reconnect_delay_seconds)
                        continue

                try:
                    stats = self.run_tick(conn)
                    if (
                        stats.claimed
                        or stats.recovered_to_review
                        or stats.reopened_reminders
                        or stats.enqueued_reminders
                        or stats.skipped_before_claim
                    ):
                        logger.info("[%s] Tick stats: %s", self.settings.worker_id, stats)
                    stop.wait(timeout=self.settings.poll_interval_seconds)
                except _DB_CONNECTION_ERRORS as exc:
                    logger.warning(
                        "Worker '%s' lost Postgres connection (%s); reconnecting in %ss",
                        self.settings.worker_id,
                        exc,
                        self.settings.db_reconnect_delay_seconds,
                    )
                    self._safe_close(conn)
                    conn = None
                    stop.wait(timeout=self.settings.db_reconnect_delay_seconds)
                except Exception:  # noqa: BLE001
                    logger.exception(
                        "Worker '%s' hit unexpected tick error; staying alive and retrying in %ss",
                        self.settings.worker_id,
                        self.settings.db_reconnect_delay_seconds,
                    )
                    self._safe_close(conn)
                    conn = None
                    stop.wait(timeout=self.settings.db_reconnect_delay_seconds)
        finally:
            self._safe_close(conn)
            logger.info("Worker '%s' stopped", self.settings.worker_id)

    @staticmethod
    def _safe_close(conn) -> None:
        if conn is None:
            return
        try:
            if not conn.closed:
                conn.close()
        except Exception:  # noqa: BLE001
            pass


def run_channel_workers(
    settings: Settings,
    senders: Mapping[Channel, NotificationSender],
    *,
    channels: Sequence[Channel] = ("email", "whatsapp"),
    clock: Clock | None = None,
    notification_types: Sequence[NotificationType] = ("welcome", "reminder"),
    stop_event: threading.Event | None = None,
) -> list[threading.Thread]:
    """Start one independent worker thread (and DB connection) per channel."""
    stop = stop_event or threading.Event()
    threads: list[threading.Thread] = []
    for channel in channels:
        ch_settings = Settings(
            **(settings.model_dump() | {"worker_id": f"{settings.worker_id}-{channel}"})
        )
        worker = NotificationWorker(
            settings=ch_settings,
            senders={channel: senders[channel]},
            clock=clock,
            notification_types=notification_types,
            channels=(channel,),
        )
        t = threading.Thread(
            target=worker.run_forever,
            args=(stop,),
            name=f"worker-{channel}",
            daemon=True,
        )
        t.start()
        threads.append(t)
    return threads


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the Course Lead Notification Worker.")
    parser.add_argument("--once", action="store_true", help="Run a single poll tick and exit.")
    parser.add_argument(
        "--channel",
        choices=("email", "whatsapp"),
        default=None,
        help="Run only one channel loop. Omit to run separate loops per channel concurrently.",
    )
    parser.add_argument("--worker-id", type=str, default=None)
    parser.add_argument("--poll-interval", type=float, default=None)
    parser.add_argument("--lease-seconds", type=float, default=None)
    parser.add_argument("--sender-timeout", type=float, default=None)
    parser.add_argument(
        "--whatsapp-mode",
        choices=("ok", "fail_temporary", "fail_permanent", "timeout_after_send"),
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
    selected_channels: tuple[Channel, ...] = (args.channel,) if args.channel else ("email", "whatsapp")

    if args.once:
        worker = NotificationWorker(
            settings=settings,
            senders=senders,
            notification_types=("welcome", "reminder"),
            channels=selected_channels,
            crash_after_send=args.crash_after_send,
        )
        conn = connect(settings.database_url, application_name=settings.worker_id)
        try:
            stats = worker.run_tick(conn)
            logger.info("Single tick complete: %s", stats)
        finally:
            conn.close()
        return

    stop_event = threading.Event()

    def _handle_signal(_signum, _frame) -> None:
        logger.info("Shutdown signal received; stopping all channel workers.")
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    threads = run_channel_workers(
        settings=settings,
        senders=senders,
        channels=selected_channels,
        notification_types=("welcome", "reminder"),
        stop_event=stop_event,
    )
    try:
        while not stop_event.is_set():
            stop_event.wait(timeout=0.5)
    finally:
        stop_event.set()
        for t in threads:
            t.join(timeout=settings.sender_timeout_seconds + 5.0)


if __name__ == "__main__":
    main()
