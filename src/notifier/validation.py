from __future__ import annotations

import re

from notifier.models import Channel

# Practical email validation: single '@', non-whitespace local/domain, dot in domain, >=2 char TLD.
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]{2,}$")

# E.164 phone format after stripping common formatting separators.
_PHONE_STRIP_RE = re.compile(r"[\s\-()]")
_E164_RE = re.compile(r"^\+[1-9]\d{7,14}$")


def validate_recipient(
    channel: Channel,
    email: str | None,
    phone_number: str | None,
) -> tuple[str | None, str | None]:
    """Return (normalized_recipient, skip_reason). Exactly one element is non-None."""
    if channel == "email":
        if email is None or not email.strip():
            return None, "missing_email"
        cleaned = email.strip()
        if not _EMAIL_RE.match(cleaned):
            return None, "invalid_email"
        return cleaned, None

    if channel == "whatsapp":
        if phone_number is None or not phone_number.strip():
            return None, "missing_phone"
        cleaned = _PHONE_STRIP_RE.sub("", phone_number.strip())
        if not _E164_RE.match(cleaned):
            return None, "invalid_phone"
        return cleaned, None

    raise ValueError(f"Unsupported channel: {channel}")
