from __future__ import annotations

from abc import ABC, abstractmethod

from notifier.models import Channel, RenderedMessage, SendResult


class SendError(Exception):
    """Base error raised by NotificationSender implementations."""


class TemporarySendError(SendError):
    """Provably failed before provider accepted the message; safe to retry with backoff."""


class PermanentSendError(SendError):
    """Non-retryable rejection (e.g., 5xx error, bad credentials, invalid recipient)."""


class AmbiguousSendError(SendError):
    """Timeout or disconnect after handoff started; message may have been delivered.

    Must transition to 'needs_review' immediately with NO automatic retry.
    """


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
            TemporarySendError: failed before handoff or explicit 4xx; retryable.
            PermanentSendError: non-retryable rejection; do not retry.
            AmbiguousSendError: timeout/disconnect after handoff began; mark needs_review.
        """
