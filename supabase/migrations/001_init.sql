-- 001_init.sql
-- Initial schema for the Course Lead Notification Agent.
-- Includes assignment tables (campaigns, courses, leads), queue/state table
-- (notifications), audit log (notification_attempts), triggers, indexes, and RLS.

-- Ensure pgcrypto/gen_random_uuid is available (built into Postgres 13+ / Supabase).
CREATE EXTENSION IF NOT EXISTS pgcrypto;

-- ---------------------------------------------------------------------------
-- Core domain tables
-- ---------------------------------------------------------------------------

CREATE TABLE public.campaigns (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name text NOT NULL CHECK (btrim(name) <> ''),
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE public.courses (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    campaign_id uuid NOT NULL REFERENCES public.campaigns(id) ON DELETE CASCADE,
    name text NOT NULL CHECK (btrim(name) <> ''),
    description text NOT NULL DEFAULT '',
    start_at timestamptz NOT NULL,
    timezone text NOT NULL CHECK (btrim(timezone) <> ''),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE public.leads (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    course_id uuid NOT NULL REFERENCES public.courses(id) ON DELETE CASCADE,
    first_name text NOT NULL CHECK (btrim(first_name) <> ''),
    last_name text NOT NULL DEFAULT '',
    -- Nullable and unvalidated at the DB layer so Scenario 7 rows can be ingested
    -- and handled cleanly per channel by the worker.
    email text,
    phone_number text,
    is_enrolled boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- ---------------------------------------------------------------------------
-- Notification queue & state table
-- ---------------------------------------------------------------------------

CREATE TABLE public.notifications (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    lead_id uuid NOT NULL REFERENCES public.leads(id) ON DELETE CASCADE,
    type text NOT NULL CHECK (type IN ('welcome', 'reminder')),
    channel text NOT NULL CHECK (channel IN ('email', 'whatsapp')),
    status text NOT NULL DEFAULT 'pending' CHECK (
        status IN (
            'pending',
            'sending',
            'sent',
            'failed_permanent',
            'skipped',
            'needs_review'
        )
    ),
    retry_count integer NOT NULL DEFAULT 0 CHECK (retry_count >= 0),
    -- Populated only for exponential backoff after a temporary error.
    -- Never stores (start_at - 4 hours); due reminders are evaluated dynamically.
    retry_after timestamptz,
    skip_reason text,
    last_error text,
    provider_message_id text,
    locked_at timestamptz,
    locked_by text,
    sent_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_notifications_lead_type_channel UNIQUE (lead_id, type, channel),
    CONSTRAINT chk_notifications_skip_reason CHECK (
        status <> 'skipped'
        OR (skip_reason IS NOT NULL AND btrim(skip_reason) <> '')
    )
);

-- ---------------------------------------------------------------------------
-- Separate append-only audit log of every attempt / decision
-- ---------------------------------------------------------------------------

CREATE TABLE public.notification_attempts (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    notification_id uuid NOT NULL REFERENCES public.notifications(id) ON DELETE CASCADE,
    lead_id uuid NOT NULL REFERENCES public.leads(id) ON DELETE CASCADE,
    notification_type text NOT NULL CHECK (notification_type IN ('welcome', 'reminder')),
    channel text NOT NULL CHECK (channel IN ('email', 'whatsapp')),
    attempt_number integer NOT NULL CHECK (attempt_number >= 1),
    status text NOT NULL CHECK (
        status IN (
            'sent',
            'failed_temporary',
            'failed_permanent',
            'skipped',
            'needs_review'
        )
    ),
    attempted_at timestamptz NOT NULL DEFAULT now(),
    error text,
    provider_message_id text,
    worker_id text
);

-- ---------------------------------------------------------------------------
-- Indexes
-- ---------------------------------------------------------------------------

CREATE INDEX idx_courses_start_at ON public.courses (start_at);

CREATE INDEX idx_leads_course_enrolled
    ON public.leads (course_id)
    WHERE is_enrolled = true;

CREATE INDEX idx_notifications_pending_claim
    ON public.notifications (type, retry_after, created_at)
    WHERE status = 'pending';

CREATE INDEX idx_notifications_stale_sending
    ON public.notifications (locked_at)
    WHERE status = 'sending';

CREATE INDEX idx_notification_attempts_notification
    ON public.notification_attempts (notification_id, attempt_number);

CREATE INDEX idx_notification_attempts_lead
    ON public.notification_attempts (lead_id, attempted_at DESC);

-- ---------------------------------------------------------------------------
-- Trigger functions
-- ---------------------------------------------------------------------------

-- Maintain updated_at only when the UPDATE did not explicitly supply a new value.
-- This preserves explicit timestamps passed by injected-clock tests.
CREATE OR REPLACE FUNCTION public.touch_updated_at()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF NEW.updated_at IS NOT DISTINCT FROM OLD.updated_at THEN
        NEW.updated_at := now();
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER trg_courses_touch_updated_at
    BEFORE UPDATE ON public.courses
    FOR EACH ROW
    EXECUTE FUNCTION public.touch_updated_at();

CREATE TRIGGER trg_leads_touch_updated_at
    BEFORE UPDATE ON public.leads
    FOR EACH ROW
    EXECUTE FUNCTION public.touch_updated_at();

CREATE TRIGGER trg_notifications_touch_updated_at
    BEFORE UPDATE ON public.notifications
    FOR EACH ROW
    EXECUTE FUNCTION public.touch_updated_at();

-- Requirement 1: On lead insert, create one pending welcome notification per channel.
-- Applies to every new lead regardless of enrollment status or course start time.
CREATE OR REPLACE FUNCTION public.enqueue_welcome_notifications()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = ''
AS $$
BEGIN
    INSERT INTO public.notifications (lead_id, type, channel, status)
    VALUES
        (NEW.id, 'welcome', 'email', 'pending'),
        (NEW.id, 'welcome', 'whatsapp', 'pending')
    ON CONFLICT (lead_id, type, channel) DO NOTHING;

    RETURN NEW;
END;
$$;

CREATE TRIGGER trg_leads_enqueue_welcome
    AFTER INSERT ON public.leads
    FOR EACH ROW
    EXECUTE FUNCTION public.enqueue_welcome_notifications();

-- Reset retry state on pending reminders when a course's start_at changes.
-- All attempt history in public.notification_attempts is intentionally preserved.
-- Re-opening skipped reminders ('course_already_started' / 'not_enrolled') is
-- handled by the scheduler relative to its injected/current clock.
CREATE OR REPLACE FUNCTION public.reset_pending_reminders_on_reschedule()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = ''
AS $$
BEGIN
    IF NEW.start_at IS DISTINCT FROM OLD.start_at THEN
        UPDATE public.notifications AS n
        SET retry_count = 0,
            retry_after = NULL,
            last_error = NULL
        FROM public.leads AS l
        WHERE n.lead_id = l.id
          AND l.course_id = NEW.id
          AND n.type = 'reminder'
          AND n.status = 'pending';
    END IF;

    RETURN NEW;
END;
$$;

CREATE TRIGGER trg_courses_reset_pending_reminders
    AFTER UPDATE OF start_at ON public.courses
    FOR EACH ROW
    EXECUTE FUNCTION public.reset_pending_reminders_on_reschedule();

-- ---------------------------------------------------------------------------
-- Row Level Security (deny-by-default for anon / authenticated Data API roles)
-- Worker connects server-side with Postgres / service_role privileges.
-- ---------------------------------------------------------------------------

ALTER TABLE public.campaigns ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.courses ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.leads ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.notifications ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.notification_attempts ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE
    public.campaigns,
    public.courses,
    public.leads,
    public.notifications,
    public.notification_attempts
FROM anon, authenticated;
