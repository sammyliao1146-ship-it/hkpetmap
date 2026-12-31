"""Member-scoped booking operations. Administrative mutations live in the operator CLI."""
import hashlib
from typing import Literal
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from backend.app.config.dependencies import get_container
from backend.app.platform.bookings import BookingError
from backend.app.platform.geo import nearby

router = APIRouter(tags=['HK Pet Map platform'])
auth = HTTPBearer(auto_error=False)


@router.get('/geo/nearby')
async def geo_nearby(latitude: float = Query(ge=-90,le=90,allow_inf_nan=False),
                     longitude: float = Query(ge=-180,le=180,allow_inf_nan=False),
                     category: str = Query('',max_length=60),
                     radius_m: float = Query(1000,gt=0,le=50000,allow_inf_nan=False),
                     limit: int = Query(30,ge=1,le=100), c=Depends(get_container)):
    return await nearby(c.platform_db if c.settings.postgis_enabled else None,
                        c.pets, latitude, longitude, category, radius_m, limit)


async def service(c=Depends(get_container)):
    if not c.platform_db.url:
        raise HTTPException(503,'booking_disabled')
    try:
        yield c.bookings
    except BookingError as exc:
        delay = {429:'1', 503:'3'}.get(exc.status)
        raise HTTPException(exc.status, exc.code,
                            headers={'Retry-After':delay} if delay else None) from exc
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError) as exc:
        raise HTTPException(503,'booking_unavailable',headers={'Retry-After':'3'}) from exc


def accepts_queued_bookings(c):
    return getattr(getattr(c, 'settings', None), 'async_bookings_enabled', False)


async def member(credentials: HTTPAuthorizationCredentials | None = Depends(auth),
                 bookings=Depends(service), c=Depends(get_container)):
    token = credentials.credentials if credentials else ''
    if len(token)==43:
        pool = await bookings.db.get()
        who = await pool.fetchval("""
            SELECT id FROM petmap.members WHERE token_hash=$1 AND revoked_at IS NULL
        """, hashlib.sha256(token.encode()).digest())
        if who:
            decision = await c.cache.admit('booking:member:'+str(who), 60, 90)
            if not decision.allowed:
                raise HTTPException(429,'rate_limited',headers={'Retry-After':str(decision.retry_after)})
            return who
    raise HTTPException(401,'invalid_member_code',headers={'WWW-Authenticate':'Bearer'})


@router.get('/bookings/events')
async def events(c=Depends(get_container)):
    if not c.platform_db.url:
        return {'enabled':False,'items':[]}
    try:
        result = {'enabled':True,'items':await c.bookings.events()}
        if accepts_queued_bookings(c):
            result['async_enabled'] = True
        return result
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError) as exc:
        raise HTTPException(503,'booking_unavailable') from exc


@router.get('/bookings/me')
async def my_reservations(who=Depends(member), bookings=Depends(service), c=Depends(get_container)):
    pool = await bookings.db.get()
    messages = await pool.fetch("""
        SELECT message_id,reservation_id,status,occurred_at FROM petmap.inbox
        WHERE member_id=$1 ORDER BY occurred_at DESC LIMIT 50
    """,who)
    result = {'notifications':[dict(r) for r in messages]}
    if accepts_queued_bookings(c):
        # Restore pending receipts after a tab reload or a lost 202. Read these
        # before history so a concurrent commit cannot hide both receipt and hold.
        queued = await pool.fetch("""
            SELECT id AS request_id,event_id FROM petmap.booking_requests
            WHERE member_id=$1 AND status='queued' ORDER BY created_at LIMIT 100
        """, who)
        result['queued'] = [dict(r) for r in queued]
    result['items'] = await bookings.history(who)
    return result


@router.post('/bookings/events/{event_id}/reserve')
async def reserve(event_id: UUID, idempotency_key: UUID=Header(),
                  who=Depends(member), bookings=Depends(service)):
    return await bookings.reserve(event_id,who,idempotency_key)


@router.post('/bookings/events/{event_id}/reserve-async', status_code=202)
async def queue_reservation(event_id: UUID, idempotency_key: UUID=Header(),
                            who=Depends(member), bookings=Depends(service), c=Depends(get_container)):
    """Accept a request for processing. Only a successful result allocates a hold."""
    if not accepts_queued_bookings(c):
        raise HTTPException(503, 'async_booking_disabled')
    return await bookings.enqueue(event_id, who, idempotency_key)


@router.get('/bookings/requests/{request_id}')
async def reservation_result(request_id: UUID, who=Depends(member), bookings=Depends(service)):
    """Results remain readable when new queue intake is disabled."""
    return await bookings.request_status(request_id, who)


@router.post('/bookings/reservations/{reservation_id}/{action}')
async def change(reservation_id: UUID, action: Literal['confirm','cancel'],
                 who=Depends(member), bookings=Depends(service)):
    return await bookings.transition(reservation_id,who,action)
