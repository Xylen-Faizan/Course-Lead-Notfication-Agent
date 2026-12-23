from __future__ import annotations

import logging
import smtplib
import uuid
from email.message import EmailMessage

from notifier.models import Channel, RenderedMessage, SendResult
from notifier.senders.base import (
    AmbiguousSendError,
    NotificationSender,
    PermanentSendError,
    TemporarySendError,
)

logger = logging.getLogger("notifier.senders.email_smtp")


def _classify_smtp_code(code: int, detail: bytes | str, stage: str) -> TemporarySendError | PermanentSendError:
    if 400 <= code < 500:
        return TemporarySendError(f"SMTP temporary error during {stage} ({code}): {detail!r}")
    return PermanentSendError(f"SMTP permanent error during {stage} ({code}): {detail!r}")


class EmailSmtpSender(NotificationSender):
    """SMTP email sender with explicit pre-handoff vs post-handoff error classification."""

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
        message_id = f"<{idempotency_key}.{uuid.uuid4().hex[:8]}@dronex-agent.local>"
        msg["Message-ID"] = message_id
        msg["X-Idempotency-Key"] = idempotency_key
        msg.set_content(message.body)
        raw_bytes = msg.as_bytes()

        # Phase A: Connect, optional TLS/auth, MAIL FROM, RCPT TO.
        # No message body has been transmitted yet, so disconnects/timeouts are safely retryable.
        smtp: smtplib.SMTP | None = None
        try:
            smtp = smtplib.SMTP(self.host, self.port, timeout=self.timeout_seconds)
            smtp.ehlo_or_helo_if_needed()
            if self.use_tls:
                smtp.starttls()
                smtp.ehlo()
            if self.username:
                smtp.login(self.username, self.password)

            code, resp = smtp.mail(self.email_from)
            if not (200 <= code < 300):
                raise _classify_smtp_code(code, resp, "MAIL FROM")

            code, resp = smtp.rcpt(recipient)
            if not (200 <= code < 300):
                raise _classify_smtp_code(code, resp, "RCPT TO")
        except (TemporarySendError, PermanentSendError):
            self._safe_close(smtp)
            raise
        except smtplib.SMTPAuthenticationError as exc:
            self._safe_close(smtp)
            raise PermanentSendError(f"SMTP authentication failed: {exc}") from exc
        except smtplib.SMTPResponseException as exc:
            self._safe_close(smtp)
            raise _classify_smtp_code(exc.smtp_code, exc.smtp_error, "connect/negotiate") from exc
        except (TimeoutError, OSError, smtplib.SMTPServerDisconnected, smtplib.SMTPConnectError) as exc:
            self._safe_close(smtp)
            raise TemporarySendError(f"SMTP pre-handoff connection error: {exc}") from exc

        # Phase B: DATA handoff. Once DATA begins, a timeout or disconnect is ambiguous
        # because the server may already have accepted the message before the reply arrived.
        try:
            code, resp = smtp.data(raw_bytes)
        except smtplib.SMTPResponseException as exc:
            self._safe_close(smtp)
            raise _classify_smtp_code(exc.smtp_code, exc.smtp_error, "DATA") from exc
        except (TimeoutError, OSError, smtplib.SMTPServerDisconnected) as exc:
            self._safe_close(smtp)
            raise AmbiguousSendError(
                f"SMTP timeout/disconnect during DATA handoff (delivery uncertain): {exc}"
            ) from exc

        if not (200 <= code < 300):
            self._safe_close(smtp)
            raise _classify_smtp_code(code, resp, "DATA")

        # Message was accepted (2xx). Ignore any disconnect/timeout during QUIT.
        self._safe_quit(smtp)
        return SendResult(provider_message_id=message_id)

    @staticmethod
    def _safe_quit(smtp: smtplib.SMTP | None) -> None:
        if smtp is None:
            return
        try:
            smtp.quit()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Ignoring error during SMTP QUIT after accepted 2xx response: %s", exc)

    @staticmethod
    def _safe_close(smtp: smtplib.SMTP | None) -> None:
        if smtp is None:
            return
        try:
            smtp.close()
        except Exception:  # noqa: BLE001
            pass
