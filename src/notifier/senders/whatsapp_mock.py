from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from notifier.models import Channel, RenderedMessage, SendResult
from notifier.senders.base import (
    NotificationSender,
    PermanentSendError,
    TemporarySendError,
)

MockMode = Literal["ok", "fail_temporary", "fail_permanent"]


class MockWhatsAppSender(NotificationSender):
    """Mock WhatsApp sender implementing NotificationSender with switchable failure modes."""

    channel: Channel = "whatsapp"

    def __init__(
        self,
        timeout_seconds: float,
        mode: MockMode = "ok",
        outbox_path: Path | None = None,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        if mode not in ("ok", "fail_temporary", "fail_permanent"):
            raise ValueError(f"Unsupported mock WhatsApp mode: {mode}")
        self.timeout_seconds = timeout_seconds
        self.mode: MockMode = mode
        self.outbox_path = outbox_path
        self.sent_messages: list[dict[str, str]] = []

    def send(
        self,
        recipient: str,
        message: RenderedMessage,
        idempotency_key: str,
    ) -> SendResult:
        if self.mode == "fail_temporary":
            raise TemporarySendError("Mock WhatsApp temporary outage (503 Service Unavailable)")
        if self.mode == "fail_permanent":
            raise PermanentSendError("Mock WhatsApp permanent rejection (recipient cannot receive WhatsApp)")

        provider_message_id = f"wamid.mock.{uuid.uuid4().hex[:16]}"
        record = {
            "provider_message_id": provider_message_id,
            "idempotency_key": idempotency_key,
            "to": recipient,
            "subject": message.subject,
            "body": message.body,
            "sent_at": datetime.now(timezone.utc).isoformat(),
        }
        self.sent_messages.append(record)
        if self.outbox_path is not None:
            self.outbox_path.parent.mkdir(parents=True, exist_ok=True)
            with self.outbox_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")

        return SendResult(provider_message_id=provider_message_id)
