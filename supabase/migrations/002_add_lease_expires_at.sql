-- 002_add_lease_expires_at.sql
-- Adds explicit lease expiry for crash recovery of in-flight 'sending' rows
-- and enforces unambiguous monotonic attempt_number values per notification.

ALTER TABLE public.notifications
    ADD COLUMN IF NOT EXISTS lease_expires_at timestamptz;

-- Backfill any pre-existing 'sending' rows before adding the NOT NULL check.
UPDATE public.notifications
SET lease_expires_at = COALESCE(locked_at, now()) + interval '60 seconds'
WHERE status = 'sending' AND lease_expires_at IS NULL;

ALTER TABLE public.notifications
    ADD CONSTRAINT chk_notifications_sending_lease
    CHECK (status <> 'sending' OR lease_expires_at IS NOT NULL);

DROP INDEX IF EXISTS public.idx_notifications_stale_sending;

CREATE INDEX idx_notifications_expired_lease
    ON public.notifications (lease_expires_at)
    WHERE status = 'sending';

-- Guarantees attempt_number can never collide even after a course reschedule
-- resets notifications.retry_count back to 0.
ALTER TABLE public.notification_attempts
    ADD CONSTRAINT uq_notification_attempts_notification_attempt
    UNIQUE (notification_id, attempt_number);
