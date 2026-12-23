from __future__ import annotations

import smtplib
import uuid
from email.message import EmailMessage

from notifier.models import Channel, RenderedMessage, SendResult
from notifier.senders.base import (
    NotificationSender,
    PermanentSendError,
    TemporarySendError,
)


class EmailSmtpSender(NotificationSender):
    """SMTP email sender targeting local Mailpit (or any standard SMTP relay)."""

    channel: Channel = "email"

    def __init__(
        self,
        host: str,
        port: int,
        email_from: str,
        timeout_seconds: float,
        username: str = "",
        password: str = "",
        use_tls: bool = False,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        self.host = host
        self.port = port
        self.email_from = email_from
        self.timeout_seconds = timeout_seconds
        self.username = username
        self.password = password
        self.use_tls = use_tls

    def send(
        self,
        recipient: str,
        message: RenderedMessage,
        idempotency_key: str,
    ) -> SendResult:
        msg = EmailMessage()
        msg["From"] = self.email_from
        msg["To"] = recipient
        msg["Subject"] = message.subject
        # Correlation headers allow downstream relays and tests to trace retries/idempotency.
        message_id = f"<{idempotency_key}.{uuid.uuid4().hex[:8]}@dronex-agent.local>"
        msg["Message-ID"] = message_id
        msg["X-Idempotency-Key"] = idempotency_key
        msg.set_content(message.body)

        try:
            with smtplib.SMTP(self.host, self.port, timeout=self.timeout_seconds) as smtp:
                if self.use_tls:
                    smtp.starttls()
                if self.username:
                    smtp.login(self.username, self.password)
                smtp.send_message(msg)
        except smtplib.SMTPRecipientsRefused as exc:
            codes = [code for code, _ in exc.recipients.values()]
            if codes and all(400 <= code < 500 for code in codes):
                raise TemporarySendError(f"SMTP recipients temporarily refused: {exc}") from exc
            raise PermanentSendError(f"SMTP recipients permanently refused: {exc}") from exc
        except smtplib.SMTPAuthenticationError as exc:
            raise PermanentSendError(f"SMTP authentication failed: {exc}") from exc
        except smtplib.SMTPResponseException as exc:
            if 400 <= exc.smtp_code < 500:
                raise TemporarySendError(f"SMTP temporary error {exc.smtp_code}: {exc.smtp_error!r}") from exc
            raise PermanentSendError(f"SMTP permanent error {exc.smtp_code}: {exc.smtp_error!r}") from exc
        except (TimeoutError, OSError, smtplib.SMTPServerDisconnected, smtplib.SMTPConnectError) as exc:
            raise TemporarySendError(f"SMTP transport error: {exc}") from exc

        return SendResult(provider_message_id=message_id)
