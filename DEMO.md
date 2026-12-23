# Demo Recording Guide (Scenarios 1–5)

This guide walks through recording a ≤ 5-minute demo covering Scenarios 1–5 from the assignment.

## Prerequisites
1. Docker Desktop is running.
2. Local Supabase stack is running:
   ```powershell
   supabase start
   ```
   (Mailpit web UI: `http://127.0.0.1:54324`, Supabase Studio: `http://127.0.0.1:54323`.)
3. `.env` exists locally (copied from `.env.example`) and points to **local** addresses (`127.0.0.1` / `localhost`). `scripts/demo.py` refuses to run against any non-local database, SMTP, or Mailpit host.

## Screen Layout Suggestion
- **Left half:** Terminal running `python scripts/demo.py`
- **Right half (top):** Mailpit web UI (`http://127.0.0.1:54324`) — refresh after Scenarios 1, 2, 3, and 4
- **Right half (bottom):** Supabase Studio (`http://127.0.0.1:54323`) → Table Editor (`notifications`, `notification_attempts`)

## Recording Steps (~3.5–4.5 minutes total)

Start recording, then run:
```powershell
python scripts/demo.py
```
*(Add `--include-edge-cases` if you also want to show Scenarios 6 and 7 at the end. Keep your default `.env` at `MAX_RETRIES=6` and `BACKOFF_BASE_SECONDS=30` — the script applies short retry overrides only in memory for Scenario 4/5.)*

1. **Reset (0:00–0:20)** — Script truncates tables, reloads `supabase/seed.sql` (`2 campaigns, 3 courses, 6 leads, 12 pending welcome rows`), and clears Mailpit + `mock_whatsapp_outbox.jsonl`.
2. **Scenario 1 — New lead welcome (0:20–1:05)** — Press Enter.
   - Show the trigger immediately created `welcome/email` and `welcome/whatsapp` rows for **Clara Vance**.
   - Refresh Mailpit and point out Clara's email includes her first name, course name, course details, and start time in `IST (Asia/Kolkata, UTC+05:30)`.
   - Mention the matching mock WhatsApp delivery count (`1`).
3. **Scenario 2 — 4-hour reminder window (1:05–1:45)** — Press Enter.
   - Show `Aerial Mapping Workshop` (+2h, `America/New_York`): **Liam** (`is_enrolled=true`) received both reminders (`EST`), while **Sofia** (`is_enrolled=false`) received none.
4. **Scenario 3 — Service restart, no duplicates (1:45–2:20)** — Press Enter.
   - Show the restarted workers report `claimed=0, sent=0` and both Mailpit and WhatsApp counts stay unchanged (`7 -> 7`).
5. **Scenario 4 — WhatsApp fails, email sends, WhatsApp retries (2:20–3:10)** — Press Enter.
   - Point out Run A: **Devon Brooks** gets his email immediately (`sent`) while WhatsApp hits `fail_temporary` (`pending`, `retry_count=1`, `retry_after=+2s`).
   - Point out Run B after backoff: WhatsApp recovers and sends once; `notification_attempts` shows `1: failed_temporary` then `2: sent`.
6. **Scenario 5 — Course rescheduled before send (3:10–4:05)** — Press Enter.
   - Show **Elena Gomez**'s course starts at `+2h` (email `sent`, WhatsApp pending after temp error), is postponed to `+8h` (trigger resets retries; worker claims **0** rows), then moved earlier to `+3h` (`Europe/London`).
   - Point out WhatsApp sends once with the **new** start time in the message body and monotonic attempt numbers (`1: failed_temporary`, `2: sent`).

## Optional Follow-up Commands (for Q&A / Live Change)
- Inspect or requeue ambiguous deliveries stuck in `needs_review`:
  ```powershell
  python -m notifier.review_cli list
  python -m notifier.review_cli requeue <notification-id> --confirmed-not-delivered
  ```
- Run the real background worker continuously (separate Email & WhatsApp loops, polling every 10s):
  ```powershell
  python -m notifier.worker
  ```
- Run the full automated test suite (no `PYTHONPATH` required):
  ```powershell
  python -m pytest -v
  ```
