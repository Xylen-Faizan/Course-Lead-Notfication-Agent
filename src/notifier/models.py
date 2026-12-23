from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

NotificationType = Literal["welcome", "reminder"]
Channel = Literal["email", "whatsapp"]


@dataclass(frozen=True)
class ClaimedNotification:
    notification_id: str
    lead_id: str
    notification_type: NotificationType
    channel: Channel
    retry_count: int
    first_name: str
    last_name: str
    email: str | None
    phone_number: str | None
    is_enrolled: bool
    course_id: str
    course_name: str
    course_description: str
    course_start_at: datetime
    course_timezone: str
    lease_expires_at: datetime


@dataclass(frozen=True)
class FreshNotificationContext:
    first_name: str
    last_name: str
    email: str | None
    phone_number: str | None
    is_enrolled: bool
    course_id: str
    course_name: str
    course_description: str
    course_start_at: datetime
    course_timezone: str


@dataclass(frozen=True)
class RenderedMessage:
    subject: str
    body: str


@dataclass(frozen=True)
class SendResult:
    provider_message_id: str


@dataclass(frozen=True)
class SyncStats:
    reopened: int = 0
    enqueued: int = 0
    skipped_started: int = 0
    skipped_unenrolled: int = 0


@dataclass(frozen=True)
class TickStats:
    recovered_to_review: int = 0
    reopened_reminders: int = 0
    enqueued_reminders: int = 0
    skipped_before_claim: int = 0
    claimed: int = 0
    sent: int = 0
    skipped: int = 0
    released_postponed: int = 0
    retried_temporary: int = 0
    failed_permanent: int = 0
    marked_needs_review: int = 0
    fenced_stale_worker: int = 0
