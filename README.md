# Course Lead Notification Agent

An autonomous Python + Supabase (Postgres) notification service that sends every course lead a **welcome** and every enrolled lead a **4-hour reminder** over **email** (Mailpit) and **WhatsApp** (mock sender behind a shared interface).

> **Note on "agent":** Per the assignment brief, this is a deterministic background service watching Postgres and deciding when to send messages. No LLM is used or required.

![One-page architecture diagram](docs/architecture.svg)

---

## Prerequisites

- Python `3.11+` (tested on `3.13.5`)
- Docker Desktop (running)
- Supabase CLI (`2.117.0` tested)
- Git

---

## Local Setup

> **Testing note:** All PowerShell commands below were executed on Windows PowerShell 5.1. Bash equivalents are provided for macOS/Linux users but were **not** executed on this Windows host.

### 1. Start local Supabase (Postgres, Studio, and Mailpit)

```powershell
# PowerShell (tested)
supabase start
```

```bash
# bash (not executed on Windows host)
supabase start
```

Local URLs:
- Postgres: `postgresql://postgres:postgres@127.0.0.1:54322/postgres`
- Studio: `http://127.0.0.1:54323`
- Mailpit UI/API: `http://127.0.0.1:54324` (SMTP exposed on `127.0.0.1:54325`)

**Disabled Supabase services:** `[analytics]` (Logflare) and `[edge_runtime]` are set to `enabled = false` in `supabase/config.toml` because Logflare failed with `No Free Plan created yet in database` and caused local startup health checks to time out.

### 2. Create a virtual environment, install pinned dependencies, and configure `.env`

```powershell
# PowerShell (tested)
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
Copy-Item .env.example .env
```

```bash
# bash (not executed on Windows host)
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
```

### 3. Run the worker, demo, review CLI, and tests

```powershell
# PowerShell (tested)
python -m notifier.worker                     # continuous per-channel loops (10s poll)
python scripts/demo.py                        # interactive Scenarios 1-5 (local hosts only)
python scripts/demo.py --no-pause             # non-interactive Scenarios 1-5
python -m notifier.review_cli list            # list needs_review + failed_permanent
pytest -v                                     # full test suite (uses isolated temp DB)
```

```bash
# bash (not executed on Windows host)
python -m notifier.worker
python scripts/demo.py
python scripts/demo.py --no-pause
python -m notifier.review_cli list
pytest -v
```

To requeue a row after human review (attempt history is always preserved):

```powershell
# For uncertain deliveries after checking provider logs confirm NO message went out:
python -m notifier.review_cli requeue <notification-id> --confirmed-not-delivered

# For permanent failures after fixing the underlying issue:
python -m notifier.review_cli requeue <notification-id> --confirmed-retry
```

For step-by-step screen-recording instructions (Scenarios 1–5), see [DEMO.md](DEMO.md).

---

## Schema & Added Tables/Columns

Migrations live in `supabase/migrations/` (`001_init.sql`, `002_add_lease_expires_at.sql`, `003_validate_course_timezone.sql`) and fictional sample data lives in `supabase/seed.sql`.

| Table | Assignment Fields | Added Fields & Why |
| --- | --- | --- |
| `campaigns` | `id`, `name` | `created_at` (audit timestamp). |
| `courses` | `id`, `campaign_id`, `name`, `description`, `start_at` (`timestamptz`) | `timezone` (IANA string validated against `pg_timezone_names` via trigger so messages render local time/DST accurately), `created_at`, `updated_at`. |
| `leads` | `id`, `course_id`, `first_name`, `last_name`, `email`, `phone_number` (`text`), `is_enrolled`, `created_at` | `updated_at`; `email` and `phone_number` are nullable and unvalidated in SQL so Scenario 7 rows can be ingested and handled per channel. |
| `notifications` | *(new queue/state table)* | `lead_id`, `type`, `channel`, `status`, `retry_count`, `retry_after` (backoff only — never `start_at - 4h`), `skip_reason`, `last_error`, `provider_message_id`, `locked_at`, `locked_by`, `lease_expires_at`, `sent_at`, timestamps. `UNIQUE (lead_id, type, channel)` prevents duplicates. |
| `notification_attempts` | *(new append-only audit log)* | `notification_id`, `lead_id`, `notification_type`, `channel`, `attempt_number` (`UNIQUE (notification_id, attempt_number)`), `status`, `attempted_at`, `error`, `provider_message_id`, `worker_id`. |

**Triggers:**
- `trg_leads_enqueue_welcome`: creates pending `welcome` rows for `email` and `whatsapp` on every new lead insert.
- `trg_courses_reset_pending_reminders`: resets `retry_count`, `retry_after`, and `last_error` on `pending` reminders when `start_at` changes while keeping all `notification_attempts` history.
- `trg_courses_validate_timezone`: rejects invalid time zones on course insert/update with `check_violation`.

**Security:** RLS is enabled on all 5 tables with `REVOKE ALL ... FROM anon, authenticated` (deny-by-default on the public Data API). Secrets live in `.env` (gitignored); only fictional data is seeded.

---

## Key Design Choices & Tradeoffs

- **Postgres + `FOR UPDATE SKIP LOCKED` (no Redis/Celery):** At course-lead notification volume, Postgres already gives durability, atomic claiming, triggers, and zero extra infrastructure.
- **Per-channel worker loops (bulkhead isolation):** `python -m notifier.worker` runs separate threads and DB connections for `email` and `whatsapp` (or separate processes via `--channel`). A hanging WhatsApp provider cannot stall email delivery.
- **Committed `sending` lease + `needs_review` (honest at-most-once):** Each worker claims one row, commits `status='sending'` with `lease_expires_at`, closes the DB transaction, then calls the sender (`SENDER_TIMEOUT_SECONDS < LEASE_SECONDS` enforced by config). If the worker crashes or times out **after** handoff began, the row becomes `needs_review` — **never** blindly resent. Tradeoff: avoids duplicates, at the cost of manual review if a crash happened right before the provider actually received the bytes.
- **Error boundaries:** Pre-handoff connection errors or explicit `4xx` replies retry with exponential backoff (default **6 retries**: `30s, 60s, 120s, 240s, 480s, 960s`; reminders still stop at `start_at`). `5xx` or unexpected pre-send bugs become `failed_permanent`. Post-handoff timeouts/disconnects or unexpected errors during `send()` become `needs_review`.
- **Dynamic reminders & eligibility:** `sync_reminders()` uses an advisory lock and evaluates `start_at` and `is_enrolled` against the current (or injected) clock. The claim query directly enforces `is_enrolled = true`, `now >= start_at - 4h`, `now < start_at`, and `retry_after` due; a fresh read right before sending acts as a second guard and renders the latest course details.
- **Strict `UNIQUE (lead_id, type, channel)` on reschedule after send:** If a course time changes **after** a reminder was already `sent`, a second reminder is intentionally **not** sent. Supporting post-reminder time changes would require a separate `schedule_changed` notification type/event.

---

## Scenarios 6 & 7 Behavior

- **Scenario 6 (late enrolment < 4 hours before start):** Sends the welcome **and** the reminder immediately, as long as `now < start_at`. If the course has already started, only the welcome sends; the reminder is never sent.
- **Scenario 7 (missing or invalid email/phone):** Marks only the affected channel `skipped` with an explicit `skip_reason` (`missing_email`, `invalid_email`, `missing_phone`, `invalid_phone`), logs an attempt row, does **not** retry, and still sends the valid channel independently.

---

## Swapping in a Real WhatsApp Provider

Email and WhatsApp both implement `NotificationSender` (`src/notifier/senders/base.py`):

```python
def send(self, recipient: str, message: RenderedMessage, idempotency_key: str) -> SendResult
```

To replace `MockWhatsAppSender` with Meta WhatsApp Cloud API or Twilio:
1. Create e.g. `src/notifier/senders/whatsapp_meta.py` subclassing `NotificationSender`.
2. Pass `idempotency_key` (`notification_id`) to the provider if supported, pass `timeout=self.timeout_seconds` to the HTTP client, and map:
   - connect failure / explicit `429` or `4xx` retryable reply → `TemporarySendError`
   - explicit `4xx`/`5xx` permanent rejection → `PermanentSendError`
   - request timeout / disconnect after sending body → `AmbiguousSendError`
3. Add credentials to `.env` (never code) and return the new sender in `build_senders()` in `src/notifier/worker.py`.

---

## Known Gaps

- **No provider delivery webhooks / read receipts:** Delivery status stops at SMTP/mock acceptance (`2xx`).
- **No `schedule_changed` notification:** Leads who already received a reminder won't be notified if `start_at` changes afterward.
- **No automated alerting:** Rows in `needs_review` or `failed_permanent` must be checked via `review_cli` or SQL.
- **No WhatsApp template pre-approval management:** Meta Cloud API requires approved message templates outside the 24-hour session window.
- **Single-host mock WhatsApp outbox:** `mock_whatsapp_outbox.jsonl` appends locally without cross-process file locking (fine for local mock/demo, not production).
- **Timezone catalog vs. strict IANA subset:** `pg_timezone_names` rejects invalid names like `Invalid/Mars` but still includes standard abbreviations (e.g., `EST`, `GMT`).
- **No automated CI workflow or hosted Supabase deployment config:** All tests and demos run locally against Docker.

---

## AI Usage

See [AI_USAGE.md](AI_USAGE.md) for what was generated by AI, what was requested in prompts, and the human review section.
