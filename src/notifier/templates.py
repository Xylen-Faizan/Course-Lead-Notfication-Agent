from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from notifier.models import ClaimedNotification, RenderedMessage


def format_start_time(start_at: datetime, timezone_name: str) -> str:
    """Format a UTC/aware course start timestamp in the course's IANA time zone."""
    tz = ZoneInfo(timezone_name)
    local_dt = start_at.astimezone(tz)
    offset = local_dt.strftime("%z")  # e.g. +0530 or -0500
    offset_formatted = f"{offset[:3]}:{offset[3:]}" if len(offset) == 5 else offset
    tz_abbr = local_dt.tzname() or timezone_name
    return f"{local_dt.strftime('%Y-%m-%d %H:%M')} {tz_abbr} ({timezone_name}, UTC{offset_formatted})"


def render_message(notification: ClaimedNotification) -> RenderedMessage:
    """Render notification content from the current lead and course fields at send time."""
    when_text = format_start_time(notification.course_start_at, notification.course_timezone)
    details = notification.course_description.strip() or "No additional details provided."

    if notification.notification_type == "welcome":
        subject = f"Welcome to {notification.course_name}"
        body = (
            f"Hi {notification.first_name},\n\n"
            f"Thanks for your interest in {notification.course_name}.\n\n"
            f"Course details: {details}\n"
            f"Starts: {when_text}\n\n"
            f"We'll keep you posted with next steps."
        )
        return RenderedMessage(subject=subject, body=body)

    if notification.notification_type == "reminder":
        subject = f"Reminder: {notification.course_name} starts soon"
        body = (
            f"Hi {notification.first_name},\n\n"
            f"This is a reminder that {notification.course_name} is starting soon.\n\n"
            f"Course details: {details}\n"
            f"Starts: {when_text}\n\n"
            f"See you in class!"
        )
        return RenderedMessage(subject=subject, body=body)

    raise ValueError(f"Unsupported notification type: {notification.notification_type}")
