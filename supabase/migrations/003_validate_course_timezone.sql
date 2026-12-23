-- 003_validate_course_timezone.sql
-- Reject invalid IANA time zone names when inserting or updating public.courses.
-- Uses Postgres's built-in pg_timezone_names catalog and raises check_violation.

CREATE OR REPLACE FUNCTION public.validate_course_timezone()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_timezone_names
        WHERE name = NEW.timezone
    ) THEN
        RAISE EXCEPTION 'Invalid IANA time zone: %', NEW.timezone
            USING ERRCODE = 'check_violation',
                  COLUMN = 'timezone';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER trg_courses_validate_timezone
    BEFORE INSERT OR UPDATE OF timezone ON public.courses
    FOR EACH ROW
    EXECUTE FUNCTION public.validate_course_timezone();
