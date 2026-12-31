CREATE SCHEMA IF NOT EXISTS petmap;

CREATE TABLE IF NOT EXISTS petmap.members (
    id uuid PRIMARY KEY,
    token_hash bytea UNIQUE NOT NULL,
    revoked_at timestamptz
);

-- Only platform-managed sessions. Never import external registration links as inventory.
CREATE TABLE IF NOT EXISTS petmap.events (
    id uuid PRIMARY KEY,
    title text NOT NULL CHECK(length(btrim(title)) BETWEEN 1 AND 140),
    venue text NOT NULL CHECK(length(btrim(venue)) BETWEEN 1 AND 200),
    opens_at timestamptz NOT NULL,
    starts_at timestamptz NOT NULL CHECK(starts_at > opens_at),
    capacity int NOT NULL CHECK(capacity BETWEEN 1 AND 100000),
    remaining int NOT NULL CHECK(remaining BETWEEN 0 AND capacity),
    revision bigint NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS petmap.reservations (
    id uuid PRIMARY KEY,
    member_id uuid NOT NULL REFERENCES petmap.members,
    event_id uuid NOT NULL REFERENCES petmap.events,
    request_key uuid NOT NULL,
    status text NOT NULL CHECK(status IN ('pending','confirmed','cancelled','expired')),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    expires_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE(member_id,request_key)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_seat ON petmap.reservations(event_id,member_id)
    WHERE status IN ('pending','confirmed');
CREATE INDEX IF NOT EXISTS pending_timeout ON petmap.reservations(expires_at)
    WHERE status = 'pending';
CREATE INDEX IF NOT EXISTS account_history ON petmap.reservations(member_id,created_at DESC);

-- Keep the canonical event in Postgres until the consumer commits its effect.
CREATE TABLE IF NOT EXISTS petmap.outbox (
    id uuid PRIMARY KEY,
    reservation_id uuid NOT NULL REFERENCES petmap.reservations,
    status text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    due_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    attempts int NOT NULL DEFAULT 0,
    failures int NOT NULL DEFAULT 0,
    last_error text,
    delivered_at timestamptz,
    dead_at timestamptz,
    UNIQUE(reservation_id,status)
);
-- One token per processing attempt, shared by all copies of a re-published event.
-- NULL means the relay has yet to dispatch it, or the attempt is finished.
ALTER TABLE petmap.outbox ADD COLUMN IF NOT EXISTS delivery_id uuid;
CREATE INDEX IF NOT EXISTS pending_messages ON petmap.outbox(due_at)
    WHERE delivered_at IS NULL AND dead_at IS NULL;
CREATE INDEX IF NOT EXISTS dead_messages ON petmap.outbox(dead_at)
    WHERE dead_at IS NOT NULL;

CREATE TABLE IF NOT EXISTS petmap.inbox (
    message_id uuid PRIMARY KEY REFERENCES petmap.outbox(id),
    member_id uuid NOT NULL REFERENCES petmap.members,
    reservation_id uuid NOT NULL REFERENCES petmap.reservations,
    status text NOT NULL,
    occurred_at timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS account_inbox ON petmap.inbox(member_id,occurred_at DESC);
