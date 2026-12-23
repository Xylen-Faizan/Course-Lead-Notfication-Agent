from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from notifier.config import Settings

REPO_ROOT = Path(__file__).resolve().parent.parent


def _mailpit_count(api_url: str, recipient: str) -> int:
    with urllib.request.urlopen(f"{api_url}/api/v1/messages?limit=500", timeout=5) as resp:
        messages = json.loads(resp.read().decode("utf-8")).get("messages", [])
    return sum(
        1 for m in messages if any(addr.get("Address") == recipient for addr in m.get("To", []))
    )


def _outbox_count(outbox_path: Path, phone: str) -> int:
    if not outbox_path.exists():
        return 0
    lines = [json.loads(line) for line in outbox_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return sum(1 for item in lines if item.get("to") == phone)


def test_real_worker_process_sends_within_1min_and_no_duplicates_after_kill_restart(
    clean_db,
    test_database_url: str,
    base_settings: Settings,
    tmp_path: Path,
):
    unique = uuid.uuid4().hex[:8]
    email = f"e2e.real.{unique}@example.com"
    phone = f"+155502{int(unique[:4], 16) % 10000:04d}"
    outbox = tmp_path / "e2e_wa_outbox.jsonl"

    with clean_db:
        with clean_db.cursor() as cur:
            cur.execute("INSERT INTO public.campaigns (name) VALUES ('E2E Campaign') RETURNING id")
            camp_id = cur.fetchone()[0]
            cur.execute(
                """
                INSERT INTO public.courses (campaign_id, name, description, start_at, timezone)
                VALUES (%s, 'E2E Course', 'Real worker SLA test', %s, 'UTC')
                RETURNING id
                """,
                (camp_id, datetime.now(timezone.utc) + timedelta(days=2)),
            )
            course_id = cur.fetchone()[0]

    env = os.environ.copy()
    env["DATABASE_URL"] = test_database_url
    env["WHATSAPP_MOCK_MODE"] = "ok"
    env["WHATSAPP_MOCK_OUTBOX"] = str(outbox)
    env["PYTHONPATH"] = str(REPO_ROOT / "src")

    # Start the REAL worker process with default 10-second polling (no --once, no manual ticks).
    proc1 = subprocess.Popen(
        [sys.executable, "-m", "notifier.worker", "--worker-id", "e2e-w1", "--poll-interval", "10"],
        cwd=str(REPO_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    proc2 = None
    try:
        # Let startup tick run before inserting the new lead.
        time.sleep(1.5)
        inserted_at = time.monotonic()
        with clean_db:
            with clean_db.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO public.leads (course_id, first_name, last_name, email, phone_number, is_enrolled)
                    VALUES (%s, 'Real', 'Worker', %s, %s, false)
                    RETURNING id
                    """,
                    (course_id, email, phone),
                )
                lead_id = str(cur.fetchone()[0])

        deadline = inserted_at + 60.0
        sent_both = False
        while time.monotonic() < deadline:
            with clean_db.cursor() as cur:
                cur.execute(
                    "SELECT count(*) FROM public.notifications WHERE lead_id = %s AND status = 'sent'",
                    (lead_id,),
                )
                count = cur.fetchone()[0]
            clean_db.commit()
            if count == 2:
                sent_both = True
                break
            time.sleep(0.25)

        elapsed = time.monotonic() - inserted_at
        assert sent_both, f"Real worker did not deliver both welcome channels within 60s (elapsed={elapsed:.1f}s)"
        assert elapsed < 60.0
        assert _mailpit_count(base_settings.mailpit_api_url, email) == 1
        assert _outbox_count(outbox, phone) == 1

        # Kill the worker process hard, then restart a brand new worker process.
        proc1.kill()
        proc1.wait(timeout=10)

        proc2 = subprocess.Popen(
            [sys.executable, "-m", "notifier.worker", "--worker-id", "e2e-w2", "--poll-interval", "2"],
            cwd=str(REPO_ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        # Wait past multiple poll ticks after restart.
        time.sleep(5.0)
        proc2.terminate()
        proc2.wait(timeout=10)

        assert _mailpit_count(base_settings.mailpit_api_url, email) == 1
        assert _outbox_count(outbox, phone) == 1
        with clean_db.cursor() as cur:
            cur.execute(
                "SELECT channel, count(*) FROM public.notification_attempts "
                "WHERE lead_id = %s AND status = 'sent' GROUP BY channel ORDER BY channel",
                (lead_id,),
            )
            assert cur.fetchall() == [("email", 1), ("whatsapp", 1)]
    finally:
        for proc in (proc1, proc2):
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)
