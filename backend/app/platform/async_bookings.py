"""Optional burst intake. PostgreSQL owns both durable work and seat allocation.

The Redis ticket only limits admission. A worker holds one queue row lock through
the booking transaction, so a crash either commits the complete result or makes
the request claimable again. There is no external side effect inside that transaction.
"""
import logging
from uuid import uuid4

from backend.app.observability.metrics import inc, observe
from backend.app.platform.bookings import BookingError, _allocate, _existing, _lock_key

log = logging.getLogger(__name__)
DEADLINE_SECONDS = 30
MAX_ATTEMPTS = 5


def _view(row):
    return {'request_id': row['id'], **{k: row[k] for k in (
        'event_id', 'status', 'reservation_id', 'error', 'created_at', 'updated_at')}}


async def request_status(bookings, request_id, member):
    pool = await bookings.db.get()
    row = await pool.fetchrow("""
        SELECT * FROM petmap.booking_requests WHERE id=$1 AND member_id=$2
    """, request_id, member)
    if not row:
        raise BookingError('request_not_found', 404)
    return _view(row)


async def enqueue(bookings, event, member, key):
    pool = await bookings.db.get()
    job_id = uuid4()
    inventory = bookings.inventory
    ticket, state = await inventory.acquire(
        event, pool, ticket=job_id.hex, lease_ms=DEADLINE_SECONDS * 1000)
    retain_ticket = False
    refresh = None
    try:
        async with pool.acquire() as conn, conn.transaction():
            await _lock_key(conn, member, key)
            prior = await conn.fetchrow("""
                SELECT * FROM petmap.booking_requests WHERE member_id=$1 AND request_key=$2
            """, member, key)
            if prior:
                if prior['event_id'] != event:
                    raise BookingError('key_used_for_another_event')
                return _view(prior)
            previous, stock = await _existing(conn, member, event, key)
            # If a previous synchronous attempt succeeded but its response was lost,
            # return a stable receipt linked to the same reservation, never a new debit.
            if not previous:
                if not stock['opened']:
                    raise BookingError('not_open')
                if not stock['remaining']:
                    raise BookingError('sold_out')
                if state is None:
                    raise BookingError('booking_queue_unavailable', 503)
                if state != 1:
                    if state == 0:
                        refresh = stock
                    raise BookingError('seats_in_flight', 429)
            row = await conn.fetchrow("""
                INSERT INTO petmap.booking_requests(
                    id,event_id,member_id,request_key,status,reservation_id,deadline)
                VALUES ($1,$2,$3,$4,$5,$6,clock_timestamp()+make_interval(secs=>$7))
                ON CONFLICT DO NOTHING RETURNING *
            """, job_id, event, member, key, 'succeeded' if previous else 'queued',
                previous['id'] if previous else None, DEADLINE_SECONDS)
            if not row:
                raise BookingError('already_queued')
        retain_ticket = row['status'] == 'queued'
        inc('booking_async_admission', outcome=row['status'])
        return _view(row)
    finally:
        # Each admission has a distinct ticket. A duplicate submit can release
        # only its own ticket. A process crash is covered by the lease timeout.
        if not retain_ticket and (state == 1 or refresh is not None):
            await inventory.publish(event, refresh, ticket)


async def _process_one(bookings, pool):
    stock = None
    async with pool.acquire() as conn, conn.transaction():
        job = await conn.fetchrow("""
            SELECT j.*, m.revoked_at, j.deadline<=clock_timestamp() AS timed_out
            FROM petmap.booking_requests j JOIN petmap.members m ON j.member_id=m.id
            WHERE j.status='queued' AND j.due_at<=now()
            ORDER BY j.due_at,j.id LIMIT 1 FOR UPDATE OF j SKIP LOCKED
        """)
        if not job:
            return False
        reservation_id = None
        error = None
        try:
            # Rolling back this savepoint also compensates a debit when the
            # outbox write or the reservation's unique constraint fails.
            async with conn.transaction():
                if job['timed_out']:
                    raise BookingError('queue_timeout')
                if job['revoked_at'] is not None:
                    raise BookingError('member_revoked')
                result, updated = await _allocate(
                    conn, job['event_id'], job['member_id'], job['request_key'], job=job)
            stock = updated
            reservation_id = result['id']
        except BookingError as exc:
            error = exc.code
        except Exception as exc:
            # CancelledError escapes, rolling back the outer transaction. If
            # the DB is unavailable, the retry update rolls back as well.
            log.warning('queued_booking_attempt_failed (%s)', type(exc).__name__)
            if job['attempts'] + 1 < MAX_ATTEMPTS:
                await conn.execute("""
                    UPDATE petmap.booking_requests SET attempts=attempts+1, updated_at=clock_timestamp(),
                        due_at=least(deadline,clock_timestamp()+make_interval(secs=>$2))
                    WHERE id=$1
                """, job['id'], 2 ** job['attempts'])
                inc('booking_async_processing', outcome='retry')
                return True
            error = 'processing_failed'
        status = 'failed' if error else 'succeeded'
        duration = await conn.fetchval("""
            UPDATE petmap.booking_requests
            SET status=$2,reservation_id=$3,error=$4,attempts=attempts+1,updated_at=clock_timestamp()
            WHERE id=$1 RETURNING extract(epoch FROM updated_at-created_at)::float8
        """, job['id'], status, reservation_id, error)
    # Redis might be down or the lease might already have expired. Only the
    # committed database revision can change the mirror. Never increment here.
    await bookings.inventory.publish(job['event_id'], stock, job['id'].hex)
    inc('booking_async_processing', outcome=error or status)
    observe('booking_async_completion_seconds', duration, outcome=status)
    return True


async def process_queue(bookings, limit):
    pool = await bookings.db.get()
    processed = 0
    while processed < limit and await _process_one(bookings, pool):
        processed += 1
    return processed
