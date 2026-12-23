"""Interactive end-to-end demo script for Scenarios 1-5 (plus optional 6-7).

Resets the local Supabase database, Mailpit inbox, and mock WhatsApp outbox to a
known starting state, then walks through each scenario with an optional pause so
you can narrate during a screen recording.

Usage:
    PYTHONPATH=src python scripts/demo.py
    PYTHONPATH=src python scripts/demo.py --no-pause --include-edge-cases
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def assert_local_url(url: str, label: str) -> None:
    """Refuse to run destructive demo resets against any non-local host."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if host not in LOCAL_HOSTS:
        raise ValueError(
            f"Refusing to run demo.py: {label} host {host!r} is not local "
            f"(allowed: {sorted(LOCAL_HOSTS)})."
        )
    qs = parse_qs(parsed.query)
    for override_host in qs.get("host", []):
        if override_host.lower() not in LOCAL_HOSTS:
            raise ValueError(
                f"Refusing to run demo.py: {label} query host {override_host!r} is not local "
                f"(allowed: {sorted(LOCAL_HOSTS)})."
            )

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from notifier.config import Settings, load_settings
from notifier.db import connect
from notifier.senders.email_smtp import EmailSmtpSender
from notifier.senders.whatsapp_mock import MockWhatsAppSender
from notifier.worker import NotificationWorker

SEED_SQL_PATH = REPO_ROOT / "supabase" / "seed.sql"


def _mailpit_messages(api_url: str) -> list[dict]:
    with urllib.request.urlopen(f"{api_url}/api/v1/messages?limit=500", timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8")).get("messages", [])


def _mailpit_detail(api_url: str, message_id: str) -> dict:
    with urllib.request.urlopen(f"{api_url}/api/v1/message/{message_id}", timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _clear_mailpit(api_url: str) -> None:
    req = urllib.request.Request(f"{api_url}/api/v1/messages", method="DELETE")
    with urllib.request.urlopen(req, timeout=5) as resp:
        assert resp.status == 200


def _read_outbox(outbox_path: Path) -> list[dict]:
    if not outbox_path.exists():
        return []
    return [json.loads(line) for line in outbox_path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _banner(title: str) -> None:
    print("\n" + "=" * 72)
    print(title)
    print("=" * 72)


def _pause(enabled: bool) -> None:
    if enabled:
        input("\n[Press Enter to continue to the next scenario...] ")


def _run_per_channel_once(conn, settings: Settings, *, whatsapp_mode: str = "ok", worker_prefix: str = "demo"):
    """Run one tick of each channel worker independently with its own connection."""
    stats_by_channel = {}
    for channel in ("email", "whatsapp"):
        ch_settings = Settings(
            **(
                settings.model_dump()
                | {
                    "worker_id": f"{worker_prefix}-{channel}",
                    "whatsapp_mock_mode": whatsapp_mode,
                }
            )
        )
        sender = (
            EmailSmtpSender(
                host=ch_settings.smtp_host,
                port=ch_settings.smtp_port,
                email_from=ch_settings.email_from,
                timeout_seconds=ch_settings.sender_timeout_seconds,
                username=ch_settings.smtp_username,
                password=ch_settings.smtp_password,
                use_tls=ch_settings.smtp_use_tls,
            )
            if channel == "email"
            else MockWhatsAppSender(
                timeout_seconds=ch_settings.sender_timeout_seconds,
                mode=ch_settings.whatsapp_mock_mode,
                outbox_path=ch_settings.whatsapp_mock_outbox,
            )
        )
        ch_conn = connect(ch_settings.database_url)
        try:
            worker = NotificationWorker(
                settings=ch_settings,
                senders={channel: sender},
                channels=(channel,),
            )
            stats_by_channel[channel] = worker.run_tick(ch_conn)
        finally:
            ch_conn.close()
    return stats_by_channel


def _reset_known_state(conn, settings: Settings) -> None:
    _banner("Resetting to a known clean state")
    with conn:
        with conn.cursor() as cur:
            cur.execute(
                "TRUNCATE public.notification_attempts, public.notifications, "
                "public.leads, public.courses, public.campaigns CASCADE"
            )
            cur.execute(SEED_SQL_PATH.read_text(encoding="utf-8"))
    _clear_mailpit(settings.mailpit_api_url)
    if settings.whatsapp_mock_outbox.exists():
        settings.whatsapp_mock_outbox.unlink()

    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM public.campaigns")
        campaigns = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM public.courses")
        courses = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM public.leads")
        leads = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM public.notifications WHERE status = 'pending'")
        pending = cur.fetchone()[0]
    print(f"Seeded: {campaigns} campaigns, {courses} courses, {leads} leads, {pending} pending welcome rows.")
    print(f"Mailpit inbox cleared ({len(_mailpit_messages(settings.mailpit_api_url))} messages).")
    print(f"Mock WhatsApp outbox cleared ({len(_read_outbox(settings.whatsapp_mock_outbox))} messages).")


def main() -> int:
    parser = argparse.ArgumentParser(description="Run DroneX AI assignment demo (Scenarios 1-5).")
    parser.add_argument("--no-pause", action="store_true", help="Run continuously without waiting for Enter.")
    parser.add_argument(
        "--include-edge-cases",
        action="store_true",
        help="Also demonstrate Scenarios 6 (late enrolment) and 7 (invalid/missing contacts).",
    )
    args = parser.parse_args()
    pause_enabled = not args.no_pause

    started = time.monotonic()
    base = load_settings(REPO_ROOT / ".env")
    assert_local_url(base.database_url, "DATABASE_URL")
    assert_local_url(base.mailpit_api_url, "MAILPIT_API_URL")
    assert_local_url(f"smtp://{base.smtp_host}:{base.smtp_port}", "SMTP_HOST")

    # Short retry/backoff overrides are strictly local to this demo run.
    demo_settings = Settings(
        **(
            base.model_dump()
            | {
                "backoff_base_seconds": 2.0,
                "max_retries": 2,
                "whatsapp_mock_outbox": REPO_ROOT / "mock_whatsapp_outbox.jsonl",
            }
        )
    )
    print(
        f"Demo config: default .env uses MAX_RETRIES={base.max_retries}, "
        f"BACKOFF_BASE_SECONDS={base.backoff_base_seconds}s; "
        f"demo overrides ONLY: MAX_RETRIES={demo_settings.max_retries}, "
        f"BACKOFF_BASE_SECONDS={demo_settings.backoff_base_seconds}s."
    )

    conn = connect(demo_settings.database_url)
    try:
        _reset_known_state(conn, demo_settings)
        _pause(pause_enabled)

        # Scenario 1: New lead added -> welcome on both channels
        _banner("Scenario 1: New lead added -> receives welcome on Email and WhatsApp")
        with conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO public.leads (course_id, first_name, last_name, email, phone_number, is_enrolled)
                    VALUES ('22222222-2222-4222-8222-222222222201', 'Clara', 'Vance', 'clara.vance@example.com', '+15550100201', false)
                    RETURNING id
                    """
                )
                clara_id = str(cur.fetchone()[0])
                cur.execute(
                    "SELECT type, channel, status FROM public.notifications WHERE lead_id = %s ORDER BY channel",
                    (clara_id,),
                )
                print("Trigger created pending welcome rows for Clara:", cur.fetchall())

        stats_1 = _run_per_channel_once(conn, demo_settings, worker_prefix="demo-s1")
        print("Worker ticks:", stats_1)

        with conn.cursor() as cur:
            cur.execute(
                "SELECT type, channel, status FROM public.notifications WHERE lead_id = %s ORDER BY type, channel",
                (clara_id,),
            )
            print("Clara notification states:", cur.fetchall())
        clara_mail = next(
            m for m in _mailpit_messages(demo_settings.mailpit_api_url)
            if m["To"][0]["Address"] == "clara.vance@example.com"
        )
        clara_detail = _mailpit_detail(demo_settings.mailpit_api_url, clara_mail["ID"])
        print(f"Email delivered -> Subject: {clara_detail['Subject']!r}")
        print(clara_detail["Text"].strip())
        clara_wa = [w for w in _read_outbox(demo_settings.whatsapp_mock_outbox) if w["to"] == "+15550100201"]
        print(f"WhatsApp delivered count for Clara: {len(clara_wa)} (id={clara_wa[0]['provider_message_id']})")
        _pause(pause_enabled)

        # Scenario 2: Course is <4h away -> enrolled gets reminder, non-enrolled does not
        _banner("Scenario 2: Course is within 4 hours -> enrolled gets reminder, others do not")
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT l.first_name, l.is_enrolled, n.type, n.channel, n.status
                FROM public.leads l
                LEFT JOIN public.notifications n ON n.lead_id = l.id AND n.type = 'reminder'
                WHERE l.course_id = '22222222-2222-4222-8222-222222222202'
                ORDER BY l.first_name, n.channel
                """
            )
            for row in cur.fetchall():
                print("  Aerial Mapping Workshop (+2h):", row)
        liam_rem = [
            m for m in _mailpit_messages(demo_settings.mailpit_api_url)
            if m["To"][0]["Address"] == "liam.chen@example.com" and m["Subject"].startswith("Reminder:")
        ]
        sofia_rem = [
            m for m in _mailpit_messages(demo_settings.mailpit_api_url)
            if m["To"][0]["Address"] == "sofia.patel@example.com" and m["Subject"].startswith("Reminder:")
        ]
        print(f"Liam (enrolled) reminder emails: {len(liam_rem)}")
        print(f"Sofia (NOT enrolled) reminder emails: {len(sofia_rem)}")
        _pause(pause_enabled)

        # Scenario 3: Service restarts -> nobody receives a second copy
        _banner("Scenario 3: Worker restarts -> zero duplicate notifications")
        mail_before = len(_mailpit_messages(demo_settings.mailpit_api_url))
        wa_before = len(_read_outbox(demo_settings.whatsapp_mock_outbox))
        stats_3 = _run_per_channel_once(conn, demo_settings, worker_prefix="demo-restart")
        mail_after = len(_mailpit_messages(demo_settings.mailpit_api_url))
        wa_after = len(_read_outbox(demo_settings.whatsapp_mock_outbox))
        print("Restart worker ticks:", stats_3)
        print(f"Mailpit count: {mail_before} -> {mail_after}")
        print(f"WhatsApp count: {wa_before} -> {wa_after}")
        assert mail_before == mail_after and wa_before == wa_after
        _pause(pause_enabled)

        # Scenario 4: WhatsApp fails temporarily -> email still goes out, WhatsApp retries
        _banner("Scenario 4: WhatsApp fails temporarily -> email sends, WhatsApp retries")
        with conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO public.leads (course_id, first_name, last_name, email, phone_number, is_enrolled)
                    VALUES ('22222222-2222-4222-8222-222222222201', 'Devon', 'Brooks', 'devon.brooks@example.com', '+15550100202', false)
                    RETURNING id
                    """
                )
                devon_id = str(cur.fetchone()[0])

        print("Run A (WhatsApp mode=fail_temporary):")
        stats_4a = _run_per_channel_once(conn, demo_settings, whatsapp_mode="fail_temporary", worker_prefix="demo-s4a")
        print(" ", stats_4a)
        with conn.cursor() as cur:
            cur.execute(
                "SELECT channel, status, retry_count, retry_after, last_error "
                "FROM public.notifications WHERE lead_id = %s ORDER BY channel",
                (devon_id,),
            )
            for row in cur.fetchall():
                print("  DB state after Run A:", row)

        print(f"Waiting {demo_settings.backoff_base_seconds + 0.3:.1f}s for demo retry_after backoff...")
        time.sleep(demo_settings.backoff_base_seconds + 0.3)

        print("Run B (WhatsApp recovered, mode=ok):")
        stats_4b = _run_per_channel_once(conn, demo_settings, whatsapp_mode="ok", worker_prefix="demo-s4b")
        print(" ", stats_4b)
        with conn.cursor() as cur:
            cur.execute(
                "SELECT channel, attempt_number, status, error "
                "FROM public.notification_attempts WHERE lead_id = %s ORDER BY channel, attempt_number",
                (devon_id,),
            )
            print("  Attempt history for Devon:")
            for row in cur.fetchall():
                print("   ", row)
        _pause(pause_enabled)

        # Scenario 5: Course start time changes before reminder is sent
        _banner("Scenario 5: Course start time changes before reminder -> follows new time")
        now_utc = datetime.now(timezone.utc)
        initial_start = now_utc + timedelta(hours=2)
        postponed_start = now_utc + timedelta(hours=8)
        moved_earlier_start = now_utc + timedelta(hours=3)
        with conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO public.courses (campaign_id, name, description, start_at, timezone)
                    VALUES (
                        '11111111-1111-4111-8111-111111111102',
                        'Night Thermal Survey',
                        'Thermal imaging safety and low-light autonomous flight checks.',
                        %s,
                        'Europe/London'
                    )
                    RETURNING id
                    """,
                    (initial_start,),
                )
                s5_course_id = str(cur.fetchone()[0])
                cur.execute(
                    """
                    INSERT INTO public.leads (course_id, first_name, last_name, email, phone_number, is_enrolled)
                    VALUES (%s, 'Elena', 'Gomez', 'elena.gomez@example.com', '+15550100203', true)
                    RETURNING id
                    """,
                    (s5_course_id,),
                )
                elena_id = str(cur.fetchone()[0])
                # Pre-send welcome rows so this step focuses cleanly on reminder rescheduling.
                cur.execute(
                    "UPDATE public.notifications SET status = 'sent', sent_at = %s WHERE lead_id = %s AND type = 'welcome'",
                    (now_utc, elena_id),
                )

        print("5a) Reminder enters window at +2h; WhatsApp fails temporarily:")
        stats_5a = _run_per_channel_once(conn, demo_settings, whatsapp_mode="fail_temporary", worker_prefix="demo-s5a")
        print(" ", stats_5a)

        print("5b) Course postponed from +2h to +8h (outside 4h window):")
        with conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE public.courses SET start_at = %s WHERE id = %s", (postponed_start, s5_course_id))
                cur.execute(
                    "SELECT channel, status, retry_count, retry_after "
                    "FROM public.notifications WHERE lead_id = %s AND type = 'reminder' ORDER BY channel",
                    (elena_id,),
                )
                print("  After postpone (trigger reset retries on pending WhatsApp):", cur.fetchall())
        stats_5b = _run_per_channel_once(conn, demo_settings, whatsapp_mode="ok", worker_prefix="demo-s5b")
        print("  Tick while postponed (nothing claimed):", stats_5b)

        print("5c) Course moved earlier to +3h (back inside 4h window):")
        with conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE public.courses SET start_at = %s WHERE id = %s", (moved_earlier_start, s5_course_id))
        stats_5c = _run_per_channel_once(conn, demo_settings, whatsapp_mode="ok", worker_prefix="demo-s5c")
        print("  Tick after moving earlier:", stats_5c)
        with conn.cursor() as cur:
            cur.execute(
                "SELECT channel, attempt_number, status "
                "FROM public.notification_attempts WHERE lead_id = %s AND notification_type = 'reminder' "
                "ORDER BY channel, attempt_number",
                (elena_id,),
            )
            print("  Elena reminder attempts (monotonic after reschedule reset):", cur.fetchall())
        elena_wa = [
            w for w in _read_outbox(demo_settings.whatsapp_mock_outbox)
            if w["to"] == "+15550100203" and "reminder" in w["subject"].lower()
        ]
        print("  Elena WhatsApp reminder body reflecting NEW start time:")
        print(elena_wa[0]["body"])

        if args.include_edge_cases:
            _pause(pause_enabled)
            _banner("Scenario 6 (Late enrolment) & Scenario 7 (Missing/invalid contact)")
            with conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO public.leads (course_id, first_name, last_name, email, phone_number, is_enrolled)
                        VALUES ('22222222-2222-4222-8222-222222222202', 'Late', 'Learner', 'late.demo@example.com', '+15550100204', true)
                        RETURNING id
                        """
                    )
                    late_id = str(cur.fetchone()[0])
            stats_6 = _run_per_channel_once(conn, demo_settings, worker_prefix="demo-s6")
            print("Scenario 6 ticks (welcome + reminder sent immediately):", stats_6)
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT type, channel, status FROM public.notifications WHERE lead_id = %s ORDER BY type, channel",
                    (late_id,),
                )
                print("  Late learner notifications:", cur.fetchall())
                cur.execute(
                    """
                    SELECT l.first_name, n.channel, n.status, n.skip_reason
                    FROM public.notifications n
                    JOIN public.leads l ON l.id = n.lead_id
                    WHERE l.id IN (
                        '33333333-3333-4333-8333-333333333305',
                        '33333333-3333-4333-8333-333333333306'
                    )
                    ORDER BY l.first_name, n.channel
                    """
                )
                print("Scenario 7 (missing email / invalid phone from seed):")
                for row in cur.fetchall():
                    print(" ", row)

        elapsed = time.monotonic() - started
        print(f"\nDemo finished cleanly in {elapsed:.1f}s.")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
