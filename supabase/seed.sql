-- seed.sql
-- Fictional sample data only. No real names, emails, or phone numbers.
-- Uses reserved example domains (@example.com / @example.test) and North American
-- fictional 555-01xx phone numbers.

INSERT INTO public.campaigns (id, name)
VALUES
    ('11111111-1111-4111-8111-111111111101', 'Spring Drone Pilot Bootcamp'),
    ('11111111-1111-4111-8111-111111111102', 'Autonomous Flight Foundations')
ON CONFLICT (id) DO NOTHING;

INSERT INTO public.courses (id, campaign_id, name, description, start_at, timezone)
VALUES
    (
        '22222222-2222-4222-8222-222222222201',
        '11111111-1111-4111-8111-111111111101',
        'BVLOS Flight Operations 101',
        'Hands-on mission planning, airspace rules, and safety checklists for beyond-visual-line-of-sight flights.',
        now() + interval '3 days',
        'Asia/Kolkata'
    ),
    (
        '22222222-2222-4222-8222-222222222202',
        '11111111-1111-4111-8111-111111111101',
        'Aerial Mapping Workshop',
        'Photogrammetry fundamentals, flight grid design, and generating orthomosaic maps from drone imagery.',
        now() + interval '2 hours',
        'America/New_York'
    ),
    (
        '22222222-2222-4222-8222-222222222203',
        '11111111-1111-4111-8111-111111111102',
        'Autonomous Waypoint Lab',
        'Build and simulate repeatable autonomous waypoint missions with geofencing and failsafe triggers.',
        now() + interval '5 hours',
        'Europe/London'
    )
ON CONFLICT (id) DO NOTHING;

-- Inserting leads automatically triggers pending welcome notifications
-- on both 'email' and 'whatsapp' channels.
INSERT INTO public.leads (id, course_id, first_name, last_name, email, phone_number, is_enrolled)
VALUES
    (
        '33333333-3333-4333-8333-333333333301',
        '22222222-2222-4222-8222-222222222201',
        'Aarav',
        'Mehta',
        'aarav.mehta@example.com',
        '+15550100101',
        true
    ),
    (
        '33333333-3333-4333-8333-333333333302',
        '22222222-2222-4222-8222-222222222201',
        'Maya',
        'Rao',
        'maya.rao@example.com',
        '+15550100102',
        false
    ),
    (
        '33333333-3333-4333-8333-333333333303',
        '22222222-2222-4222-8222-222222222202',
        'Liam',
        'Chen',
        'liam.chen@example.com',
        '+15550100103',
        true
    ),
    (
        '33333333-3333-4333-8333-333333333304',
        '22222222-2222-4222-8222-222222222202',
        'Sofia',
        'Patel',
        'sofia.patel@example.com',
        '+15550100104',
        false
    ),
    (
        '33333333-3333-4333-8333-333333333305',
        '22222222-2222-4222-8222-222222222203',
        'Noah',
        'Brooks',
        NULL,
        '+15550100105',
        true
    ),
    (
        '33333333-3333-4333-8333-333333333306',
        '22222222-2222-4222-8222-222222222203',
        'Priya',
        'Nair',
        'priya.nair@example.test',
        'not-a-phone',
        true
    )
ON CONFLICT (id) DO NOTHING;
