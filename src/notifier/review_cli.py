from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone
from typing import Sequence

from notifier.config import load_settings
from notifier.db import connect


def list_needs_review(conn) -> list[tuple]:
    """Return all notifications currently in 'needs_review' with their lead and attempt count."""
    with conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    n.id,
                    n.lead_id,
                    l.first_name,
                    COALESCE(CASE WHEN n.channel = 'email' THEN l.email ELSE l.phone_number END, '(missing)'),
                    n.type,
                    n.channel,
                    n.updated_at,
                    n.last_error,
                    (
                        SELECT count(*)
                        FROM public.notification_attempts a
                        WHERE a.notification_id = n.id
                    ) AS attempt_count
                FROM public.notifications AS n
                JOIN public.leads AS l ON l.id = n.lead_id
                WHERE n.status = 'needs_review'
                ORDER BY n.updated_at ASC, n.id ASC
                """
            )
            return cur.fetchall()


def requeue_needs_review(conn, notification_id: str, now: datetime | None = None) -> tuple[bool, str]:
    """Move a single 'needs_review' notification back to 'pending' while keeping attempt history.

    Only intended AFTER a human confirms the message was NOT delivered externally.
    """
    ts = now or datetime.now(timezone.utc)
    with conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT status
                FROM public.notifications
                WHERE id = %s
                FOR UPDATE
                """,
                (notification_id,),
            )
            row = cur.fetchone()
            if row is None:
                return False, f"Notification {notification_id} not found."
            current_status = row[0]
            if current_status != "needs_review":
                return (
                    False,
                    f"Notification {notification_id} has status '{current_status}', not 'needs_review'.",
                )
            cur.execute(
                """
                UPDATE public.notifications
                SET status = 'pending',
                    retry_count = 0,
                    retry_after = NULL,
                    skip_reason = NULL,
                    last_error = NULL,
                    locked_at = NULL,
                    locked_by = NULL,
                    lease_expires_at = NULL,
                    updated_at = %s
                WHERE id = %s
                """,
                (ts, notification_id),
            )
    return True, f"Notification {notification_id} requeued to 'pending' (attempt history preserved)."


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Inspect and manually requeue notifications stuck in 'needs_review'."
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="List all notifications with status='needs_review'.")
    req = sub.add_parser(
        "requeue",
        help="Requeue one 'needs_review' notification after verifying it was NOT delivered.",
    )
    req.add_argument("notification_id", help="UUID of the notification row to requeue.")
    req.add_argument(
        "--confirmed-not-delivered",
        action="store_true",
        required=True,
        help="Required acknowledgment that a human verified the provider did not deliver it.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    settings = load_settings()
    conn = connect(settings.database_url)
    try:
        if args.command == "list":
            rows = list_needs_review(conn)
            if not rows:
                print("No notifications in 'needs_review'.")
                return 0
            for notif_id, lead_id, first_name, contact, ntype, channel, updated_at, last_error, attempts in rows:
                print(
                    f"id={notif_id} | lead={first_name} ({lead_id}) | "
                    f"{ntype}/{channel} -> {contact} | attempts={attempts} | "
                    f"updated_at={updated_at.isoformat()}\n  error: {last_error}"
                )
            return 0

        if args.command == "requeue":
            ok, msg = requeue_needs_review(conn, args.notification_id)
            print(msg, file=(sys.stdout if ok else sys.stderr))
            return 0 if ok else 1
    finally:
        conn.close()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
