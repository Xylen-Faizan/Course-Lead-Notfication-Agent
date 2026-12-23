from __future__ import annotations

from abc import ABC, abstractmethod

from notifier.models import Channel, RenderedMessage, SendResult


class SendError(Exception):
    """Base error raised by NotificationSender implementations."""


class TemporarySendError(SendError):
    """Transient failure that may succeed on retry with exponential backoff."""


class PermanentSendError(SendError):
    """Non-retryable failure (e.g., rejected recipient or bad credentials)."""


class NotificationSender(ABC):
    """Shared interface for Email and WhatsApp senders so providers can be swapped cleanly."""

    channel: Channel
    timeout_seconds: float

    @abstractmethod
    def send(
        self,
        recipient: str,
        message: RenderedMessage,
        idempotency_key: str,
    ) -> SendResult:
        """Deliver a single message.

        Raises:
            TemporarySendError: transient issue eligible for backoff retry.
            PermanentSendError: non-retryable failure; do not retry.
        """
