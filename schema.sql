-- ─────────────────────────────────────────────────────────────
-- Announcements
-- ─────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS announcements (
    id UUID PRIMARY KEY,

    title TEXT NOT NULL,
    content TEXT NOT NULL,
    content_category TEXT,

    -- UTC timestamps, timezone-aware
    send_at TIMESTAMPTZ NOT NULL,
    end_at TIMESTAMPTZ NOT NULL,

    -- scheduled | sent | closed
    state TEXT NOT NULL CHECK (state IN ('scheduled', 'sent', 'closed')),

    -- Whether users can interact (buttons enabled)
    reactable BOOLEAN NOT NULL,

    -- Discord message IDs (snowflakes)
    message_id BIGINT,
    dashboard_message_id BIGINT,

    -- Pagination state for admin dashboard
    dashboard_page INTEGER NOT NULL DEFAULT 0,

    -- Calendar date of the ride this announcement is for (nullable). When set,
    -- drivers assigned to that (ride_date, content_category) in
    -- availability_assignments are auto-registered when the announcement is sent.
    ride_date DATE
);

-- ─────────────────────────────────────────────────────────────
-- Ride Entries
-- ─────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS ride_entries (
    announcement_id UUID NOT NULL
        REFERENCES announcements(id)
        ON DELETE CASCADE,

    -- Discord user ID (snowflake)
    user_id BIGINT NOT NULL,

    school TEXT NOT NULL,
    role TEXT NOT NULL,

    -- Only meaningful for drivers
    seats INTEGER CHECK (seats >= 0),

    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    phone TEXT NOT NULL,
    info TEXT,
    row_num INTEGER NOT NULL DEFAULT 1,

    -- TRUE when this driver row was created by the availability→announcement
    -- pipeline (not a manual signup). Only such rows are auto-withdrawn when
    -- assignments change.
    auto_assigned BOOLEAN NOT NULL DEFAULT FALSE,

    -- Sunday Service only: what this person does after service.
    -- 'F' = going to food, 'R' = returning to campus, 'N' = no preference.
    -- NULL when not asked.
    after_service TEXT CHECK (after_service IN ('F', 'R', 'N')),

    PRIMARY KEY (announcement_id, user_id)
);

-- ─────────────────────────────────────────────────────────────
-- Saved Information
-- ─────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS saved_info (
    -- Discord user ID (snowflake)
    user_id BIGINT NOT NULL,

    role TEXT NOT NULL,

    -- Only meaningful for drivers
    seats INTEGER CHECK (seats >= 0),

    phone TEXT NOT NULL,

    PRIMARY KEY (user_id)
);

-- ─────────────────────────────────────────────────────────────
-- Monthly Driver Availability & Assignment
-- ─────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS availability_polls (
    id UUID PRIMARY KEY,

    -- 'YYYY-MM' (Eastern)
    month TEXT NOT NULL,

    -- Discord message ID (snowflake) in ADMIN_CHANNEL_ID: the live admin
    -- message — availability list, then the driving schedule once assigned
    admin_message_id BIGINT,

    -- open | assigned | closed
    state TEXT NOT NULL DEFAULT 'open'
        CHECK (state IN ('open', 'assigned', 'closed')),

    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- One availability poll per calendar month, ever.
CREATE UNIQUE INDEX IF NOT EXISTS uq_availability_polls_month
    ON availability_polls (month);

-- One driver-facing availability dropdown message per school, each in that
-- school's own channel.
CREATE TABLE IF NOT EXISTS availability_poll_messages (
    poll_id UUID NOT NULL
        REFERENCES availability_polls(id)
        ON DELETE CASCADE,
    school TEXT NOT NULL,
    channel_id BIGINT NOT NULL,
    message_id BIGINT NOT NULL,
    PRIMARY KEY (poll_id, school)
);

CREATE TABLE IF NOT EXISTS availability_occurrences (
    poll_id UUID NOT NULL
        REFERENCES availability_polls(id)
        ON DELETE CASCADE,

    ride_date DATE NOT NULL,

    -- F = Friday PM, S = Sunday Service
    ride_type TEXT NOT NULL CHECK (ride_type IN ('F', 'S')),

    -- Comma-separated schools this ride's dropdown option is shown to and
    -- assigned for (e.g. 'GT,Emory', 'GT', 'Emory'). Set per Sunday from the
    -- host campus on /availability_create; Fridays default to all schools.
    schools TEXT NOT NULL DEFAULT 'GT,Emory',

    PRIMARY KEY (poll_id, ride_date, ride_type)
);

CREATE TABLE IF NOT EXISTS availability_entries (
    poll_id UUID NOT NULL
        REFERENCES availability_polls(id)
        ON DELETE CASCADE,

    -- Discord user ID (snowflake)
    user_id BIGINT NOT NULL,

    ride_date DATE NOT NULL,
    ride_type TEXT NOT NULL,
    school TEXT NOT NULL,

    PRIMARY KEY (poll_id, user_id, ride_date, ride_type)
);

CREATE TABLE IF NOT EXISTS availability_assignments (
    poll_id UUID NOT NULL
        REFERENCES availability_polls(id)
        ON DELETE CASCADE,

    -- Discord user ID (snowflake)
    user_id BIGINT NOT NULL,

    ride_date DATE NOT NULL,
    ride_type TEXT NOT NULL,
    school TEXT NOT NULL,

    -- 'auto' or an admin display name
    assigned_by TEXT NOT NULL DEFAULT 'auto',

    PRIMARY KEY (poll_id, user_id, ride_date, ride_type)
);

-- "Every Friday" / "Every Sunday": pre-ticks those days in each new month's
-- availability form until the driver unticks it.
CREATE TABLE IF NOT EXISTS driver_recurring (
    user_id BIGINT NOT NULL,
    ride_type TEXT NOT NULL CHECK (ride_type IN ('F', 'S')),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (user_id, ride_type)
);

-- ─────────────────────────────────────────────────────────────
-- Server members (for the admin website, which can't see Discord)
-- Kept current by the bot: full refresh on startup, then member events.
-- People who leave stay with in_server = FALSE so old rosters keep names.
-- ─────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS members (
    -- Discord user ID (snowflake)
    user_id      BIGINT PRIMARY KEY,
    display_name TEXT NOT NULL,
    username     TEXT NOT NULL,
    -- 'GT' | 'Emory' | 'GSU' from their school role; NULL if none
    school       TEXT,
    in_server    BOOLEAN NOT NULL DEFAULT TRUE,
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ─────────────────────────────────────────────────────────────
-- Rider → driver pairings (admin website only; never shown in
-- Discord or the Sheet). Written by the website, not the bot.
-- Cascades: a withdrawn rider loses their pairing; a withdrawn
-- driver's riders become unpaired.
-- ─────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS ride_pairings (
    announcement_id UUID   NOT NULL,
    rider_id        BIGINT NOT NULL,
    driver_id       BIGINT NOT NULL,
    -- website admin username
    assigned_by     TEXT   NOT NULL,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (announcement_id, rider_id),
    FOREIGN KEY (announcement_id, rider_id)
        REFERENCES ride_entries (announcement_id, user_id) ON DELETE CASCADE,
    FOREIGN KEY (announcement_id, driver_id)
        REFERENCES ride_entries (announcement_id, user_id) ON DELETE CASCADE
);

-- ─────────────────────────────────────────────────────────────
-- Weekly service series (Friday PM / Sunday Service)
-- ─────────────────────────────────────────────────────────────
-- Editable copies of service_templates.py (seeded from it on startup; edits
-- from the admin website live here). {date} and {poc} are filled in per week.
CREATE TABLE IF NOT EXISTS service_templates (
    type             TEXT NOT NULL CHECK (type IN ('F', 'SJ', 'SC', 'UR')),
    slot             TEXT NOT NULL CHECK (slot IN ('open', 'reminder', 'recap')),
    title            TEXT NOT NULL,
    body             TEXT NOT NULL,
    reactable        BOOLEAN NOT NULL,
    send_offset_days INTEGER NOT NULL,
    send_time        TEXT NOT NULL,   -- 'HH:MM' Eastern
    end_offset_days  INTEGER NOT NULL,
    end_time         TEXT NOT NULL,   -- 'HH:MM' Eastern
    updated_by       TEXT,
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (type, slot)
);

-- Per section: is the weekly series created automatically, and (Sunday)
-- which template it uses by default. Off until turned on from the website.
CREATE TABLE IF NOT EXISTS weekly_settings (
    section      TEXT PRIMARY KEY CHECK (section IN ('F', 'S', 'E')),
    enabled      BOOLEAN NOT NULL DEFAULT FALSE,
    default_type TEXT NOT NULL CHECK (default_type IN ('F', 'SJ', 'SC', 'UR'))
);
INSERT INTO weekly_settings (section, enabled, default_type) VALUES
    ('F', FALSE, 'F'), ('S', FALSE, 'SC')
ON CONFLICT (section) DO NOTHING;

-- One row per section per ride date, whether made automatically or by hand.
-- A skipped week keeps its row so the automation doesn't recreate it.
CREATE TABLE IF NOT EXISTS service_weeks (
    id         UUID PRIMARY KEY,
    section    TEXT NOT NULL CHECK (section IN ('F', 'S', 'E')),
    ride_date  DATE NOT NULL,
    type       TEXT NOT NULL CHECK (type IN ('F', 'SJ', 'SC', 'UR')),
    poc        TEXT,                -- NULL = not set yet (shown as TBD)
    status     TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'skipped')),
    created_by TEXT NOT NULL,       -- 'auto' or who made it
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (section, ride_date)
);

-- ─────────────────────────────────────────────────────────────
-- Performance Indexes
-- (single-column poll_id / announcement_id lookups are already served by the
--  leftmost column of each table's composite PRIMARY KEY)
-- ─────────────────────────────────────────────────────────────
CREATE INDEX IF NOT EXISTS idx_announcements_state_send
    ON announcements (state, send_at);

CREATE INDEX IF NOT EXISTS idx_announcements_end_at
    ON announcements (end_at);

CREATE INDEX IF NOT EXISTS idx_avail_assign_ride
    ON availability_assignments (ride_date, ride_type);

CREATE INDEX IF NOT EXISTS idx_ride_pairings_driver
    ON ride_pairings (announcement_id, driver_id);

-- ─────────────────────────────────────────────────────────────
-- Migrations for pre-existing databases (idempotent)
--
-- The columns below also live in the CREATE TABLE bodies above (for fresh
-- installs), but CREATE TABLE IF NOT EXISTS is a no-op when the table already
-- exists, so existing databases need these explicit ADD COLUMNs.
-- ─────────────────────────────────────────────────────────────
ALTER TABLE announcements
    ADD COLUMN IF NOT EXISTS ride_date DATE;

-- Which weekly series (and which of its 3 posts) an announcement belongs to
ALTER TABLE announcements
    ADD COLUMN IF NOT EXISTS service_week_id UUID REFERENCES service_weeks(id) ON DELETE SET NULL;
ALTER TABLE announcements
    ADD COLUMN IF NOT EXISTS series_slot TEXT CHECK (series_slot IN ('open', 'reminder', 'recap'));

ALTER TABLE ride_entries
    ADD COLUMN IF NOT EXISTS auto_assigned BOOLEAN NOT NULL DEFAULT FALSE;

ALTER TABLE ride_entries
    ADD COLUMN IF NOT EXISTS after_service TEXT CHECK (after_service IN ('F', 'R', 'N'));

-- Widen the after_service check to allow 'N' (no preference)
ALTER TABLE ride_entries DROP CONSTRAINT IF EXISTS ride_entries_after_service_check;
ALTER TABLE ride_entries
    ADD CONSTRAINT ride_entries_after_service_check CHECK (after_service IN ('F', 'R', 'N'));

ALTER TABLE availability_occurrences
    ADD COLUMN IF NOT EXISTS schools TEXT NOT NULL DEFAULT 'GT,Emory';

-- ─────────────────────────────────────────────────────────────
-- One-time cleanup of superseded columns / indexes (idempotent)
-- ─────────────────────────────────────────────────────────────
ALTER TABLE availability_polls       DROP COLUMN IF EXISTS channel_message_id;
ALTER TABLE availability_entries     DROP COLUMN IF EXISTS updated_at;
ALTER TABLE availability_assignments DROP COLUMN IF EXISTS updated_at;

-- admin_availability_message_id was merged into admin_message_id. Carry any
-- old id over; the column is left in place (unused) for a safe rollback.
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM information_schema.columns
             WHERE table_name = 'availability_polls'
               AND column_name = 'admin_availability_message_id') THEN
    UPDATE availability_polls
       SET admin_message_id = COALESCE(admin_message_id, admin_availability_message_id);
  END IF;
END $$;

DROP INDEX IF EXISTS idx_ride_entries_announcement;
DROP INDEX IF EXISTS idx_avail_occurrences_poll;
DROP INDEX IF EXISTS idx_avail_entries_poll;
DROP INDEX IF EXISTS idx_avail_assign_poll;

-- A ride cancelled after its post went out keeps the post (marked cancelled,
-- buttons removed) so people who signed up can see what happened.
ALTER TABLE announcements
    ADD COLUMN IF NOT EXISTS cancelled_at TIMESTAMPTZ;
ALTER TABLE announcements
    ADD COLUMN IF NOT EXISTS cancelled_by TEXT;
ALTER TABLE announcements
    ADD COLUMN IF NOT EXISTS cancel_reason TEXT;

-- Special Events weekly series (Upper Room, Saturdays): widen the checks on
-- databases made before it existed, then add its settings row.
ALTER TABLE service_templates DROP CONSTRAINT IF EXISTS service_templates_type_check;
ALTER TABLE service_templates ADD CONSTRAINT service_templates_type_check
    CHECK (type IN ('F', 'SJ', 'SC', 'UR'));
ALTER TABLE weekly_settings DROP CONSTRAINT IF EXISTS weekly_settings_section_check;
ALTER TABLE weekly_settings ADD CONSTRAINT weekly_settings_section_check
    CHECK (section IN ('F', 'S', 'E'));
ALTER TABLE weekly_settings DROP CONSTRAINT IF EXISTS weekly_settings_default_type_check;
ALTER TABLE weekly_settings ADD CONSTRAINT weekly_settings_default_type_check
    CHECK (default_type IN ('F', 'SJ', 'SC', 'UR'));
ALTER TABLE service_weeks DROP CONSTRAINT IF EXISTS service_weeks_section_check;
ALTER TABLE service_weeks ADD CONSTRAINT service_weeks_section_check
    CHECK (section IN ('F', 'S', 'E'));
ALTER TABLE service_weeks DROP CONSTRAINT IF EXISTS service_weeks_type_check;
ALTER TABLE service_weeks ADD CONSTRAINT service_weeks_type_check
    CHECK (type IN ('F', 'SJ', 'SC', 'UR'));
INSERT INTO weekly_settings (section, enabled, default_type) VALUES ('E', FALSE, 'UR')
ON CONFLICT (section) DO NOTHING;
