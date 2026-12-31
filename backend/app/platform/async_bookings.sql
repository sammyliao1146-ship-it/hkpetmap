-- A 202 acknowledges a durable request, not an allocation. Workers claim these
-- rows inside the same transaction that writes a reservation and its outbox row.
CREATE TABLE IF NOT EXISTS petmap.booking_requests (
    id uuid PRIMARY KEY,
    event_id uuid NOT NULL REFERENCES petmap.events(id),
    member_id uuid NOT NULL REFERENCES petmap.members(id),
    request_key uuid NOT NULL,
    status text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','succeeded','failed')),
    reservation_id uuid REFERENCES petmap.reservations(id),
    error text,
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    due_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    deadline timestamptz NOT NULL,
    UNIQUE (member_id,request_key),
    CHECK (
        (status='queued' AND reservation_id IS NULL AND error IS NULL)
        OR (status='succeeded' AND reservation_id IS NOT NULL AND error IS NULL)
        OR (status='failed' AND reservation_id IS NULL AND error IS NOT NULL)
    )
);
CREATE UNIQUE INDEX IF NOT EXISTS one_queued_booking
    ON petmap.booking_requests(member_id,event_id) WHERE status='queued';
CREATE INDEX IF NOT EXISTS queued_booking_due
    ON petmap.booking_requests(due_at,id) WHERE status='queued';
