from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone
from typing import Literal, Sequence

from notifier.config import load_settings
from notifier.db import connect

ReviewFilter = Literal["needs_review", "failed_permanent", "all"]
REQUEUEABLE_STATUSES = ("needs_review", "failed_permanent")


def list_reviewable(conn, *, status_filter: ReviewFilter = "all") -> list[tuple]:
    """Return 'needs_review' and/or 'failed_permanent' notifications with attempt counts."""
    if status_filter == "all":
        statuses = list(REQUEUEABLE_STATUSES)
    elif status_filter in REQUEUEABLE_STATUSES:
        statuses = [status_filter]
    else:
        raise ValueError(f"Unsupported status filter: {status_filter}")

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
                    n.status,
                    n.updated_at,
                    n.last_error,
                    (
                        SELECT count(*)
                        FROM public.notification_attempts a
                        WHERE a.notification_id = n.id
                    ) AS attempt_count
                FROM public.notifications AS n
                JOIN public.leads AS l ON l.id = n.lead_id
                WHERE n.status = ANY(%s)
                ORDER BY n.status ASC, n.updated_at ASC, n.id ASC
                """,
                (statuses,),
            )
            return cur.fetchall()


def list_needs_review(conn) -> list[tuple]:
    """Backwards-compatible helper returning only 'needs_review' notifications."""
    return list_reviewable(conn, status_filter="needs_review")


def requeue_notification(
    conn,
    notification_id: str,
    *,
    confirmed_not_delivered: bool = False,
    confirmed_retry: bool = False,
    now: datetime | None = None,
) -> tuple[bool, str]:
    """Requeue one 'needs_review' or 'failed_permanent' row back to 'pending'.

    Requires explicit status-appropriate confirmation and preserves all existing
    notification_attempts history.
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
            if current_status == "needs_review":
                if not confirmed_not_delivered:
                    return (
                        False,
                        f"Refusing to requeue 'needs_review' row {notification_id}: "
                        "pass --confirmed-not-delivered after checking provider logs.",
                    )
            elif current_status == "failed_permanent":
                if not confirmed_retry:
                    return (
                        False,
                        f"Refusing to requeue 'failed_permanent' row {notification_id}: "
                        "pass --confirmed-retry to acknowledge manual retry.",
                    )
            else:
                return (
                    False,
                    f"Notification {notification_id} has status '{current_status}', "
                    "not 'needs_review' or 'failed_permanent'.",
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
    return (
        True,
        f"Notification {notification_id} requeued from '{current_status}' to 'pending' "
        "(attempt history preserved).",
    )


def requeue_needs_review(conn, notification_id: str, now: datetime | None = None) -> tuple[bool, str]:
    """Backwards-compatible helper for already-confirmed 'needs_review' requeues."""
    with conn.cursor() as cur:
        cur.execute("SELECT status FROM public.notifications WHERE id = %s", (notification_id,))
        row = cur.fetchone()
    conn.commit()
    if row is None:
        return False, f"Notification {notification_id} not found."
    if row[0] != "needs_review":
        return False, f"Notification {notification_id} has status '{row[0]}', not 'needs_review'."
    return requeue_notification(conn, notification_id, confirmed_not_delivered=True, now=now)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Inspect and manually requeue 'needs_review' and 'failed_permanent' notifications."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    list_cmd = sub.add_parser("list", help="List reviewable notifications.")
    list_cmd.add_argument(
        "--status",
        choices=("needs_review", "failed_permanent", "all"),
        default="all",
        help="Filter by status (default: all).",
    )

    req = sub.add_parser(
        "requeue",
        help="Requeue one 'needs_review' or 'failed_permanent' notification with explicit confirmation.",
    )
    req.add_argument("notification_id", help="UUID of the notification row to requeue.")
    req.add_argument(
        "--confirmed-not-delivered",
        action="store_true",
        help="Required for 'needs_review' after checking provider logs confirm no delivery occurred.",
    )
    req.add_argument(
        "--confirmed-retry",
        action="store_true",
        help="Required for 'failed_permanent' to confirm a manual retry after fixing the root cause.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    settings = load_settings()
    conn = connect(settings.database_url)
    try:
        if args.command == "list":
            rows = list_reviewable(conn, status_filter=args.status)
            if not rows:
                label = "needs_review or failed_permanent" if args.status == "all" else args.status
                print(f"No notifications in '{label}'.")
                return 0
            for (
                notif_id,
                lead_id,
                first_name,
                contact,
                ntype,
                channel,
                status,
                updated_at,
                last_error,
                attempts,
            ) in rows:
                print(
                    f"id={notif_id} | status={status} | lead={first_name} ({lead_id}) | "
                    f"{ntype}/{channel} -> {contact} | attempts={attempts} | "
                    f"updated_at={updated_at.isoformat()}\n  error: {last_error}"
                )
            return 0

        if args.command == "requeue":
            ok, msg = requeue_notification(
                conn,
                args.notification_id,
                confirmed_not_delivered=args.confirmed_not_delivered,
                confirmed_retry=args.confirmed_retry,
            )
            print(msg, file=(sys.stdout if ok else sys.stderr))
            return 0 if ok else 1
    finally:
        conn.close()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
