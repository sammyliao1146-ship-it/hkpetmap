"""One model turn leases an IP slot. Each outbound provider call spends RPM and TPM."""
import asyncio
import math
from contextlib import asynccontextmanager
from uuid import uuid4

from fastapi import HTTPException
from redis.exceptions import RedisError

from backend.app.observability.metrics import inc

# Only Redis time is authoritative across API replicas. Expired holders include crashed processes.
_LEASE = """
local t = redis.call('TIME')
local now = t[1] * 1000 + math.floor(t[2] / 1000)
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[1]) then return 0 end
redis.call('ZADD', KEYS[1], now + tonumber(ARGV[2]), ARGV[3])
if redis.call('PTTL', KEYS[1]) < tonumber(ARGV[2]) then
    redis.call('PEXPIRE', KEYS[1], ARGV[2])
end
return 1
"""

# Both budgets share one hash. Rejection never spends the other bucket. Settlement
# may leave a negative TPM balance when a provider uses more than the estimate.
_BUCKETS = """
local t = redis.call('TIME')
local now = t[1] * 1000 + math.floor(t[2] / 1000)
local rpm, tpm = tonumber(ARGV[1]), tonumber(ARGV[2])
local cost, settle = tonumber(ARGV[3]), tonumber(ARGV[4])
local state = redis.call('HMGET', KEYS[1], 'ts', 'requests', 'tokens')
local elapsed = math.max(0, now - (tonumber(state[1]) or now)) / 60000
local r = math.min(rpm, (tonumber(state[2]) or rpm) + elapsed * rpm)
local b = math.min(tpm, (tonumber(state[3]) or tpm) + elapsed * tpm)
local wait = 0
if settle == 0 then
    if rpm > 0 and r < 1 then wait = (1-r)*60/rpm end
    if tpm > 0 and b < cost then wait = math.max(wait, (cost-b)*60/tpm) end
    if wait > 0 then return math.ceil(wait) end
    if rpm > 0 then r = r - 1 end
end
if tpm > 0 then b = math.min(tpm, b - cost) end
redis.call('HSET', KEYS[1], 'ts', now, 'requests', r, 'tokens', b)
redis.call('EXPIRE', KEYS[1], 120 + math.ceil(math.max(0,-b)*60/math.max(1,tpm)))
return 0
"""


def refusal(reason, seconds=1):
    inc('llm_requests', outcome=reason)
    status = 429 if reason in {'quota', 'busy'} else 503
    return HTTPException(status, 'Model capacity temporarily unavailable. Please try again later.',
                         headers={'Retry-After': str(max(1, math.ceil(seconds)))})


class ModelQuota:
    def __init__(self, cache, settings):
        self.cache = cache
        self.redis = getattr(cache, 'client', None)
        self.settings = settings
        self.local = {}

    async def _eval(self, script, key, *args):
        if self.redis is None:
            raise OSError('Redis unavailable')
        async with asyncio.timeout(.15):
            return int(await self.redis.eval(script, 1, self.cache._key(key), *args))

    @asynccontextmanager
    async def lease(self, identity):
        s = self.settings
        # Mirror even remote holders locally, so losing Redis cannot double the local cap.
        active = self.local.get(identity, 0)
        if active >= s.llm_per_ip:
            raise refusal('busy')
        self.local[identity] = active + 1
        key, token = 'llm:active:v1:' + identity, uuid4().hex
        acquired = False
        try:
            try:
                acquired = bool(await self._eval(_LEASE, key, s.llm_per_ip,
                                math.ceil((s.agent_request_timeout_seconds + 5) * 1000), token))
            except (OSError, TimeoutError, RedisError) as exc:
                if s.llm_rpm or s.llm_tpm:
                    raise refusal('unavailable', 3) from exc
                inc('redis_fallback')
            else:
                if not acquired:
                    raise refusal('busy')
            yield
        finally:
            left = self.local[identity] - 1
            if left:
                self.local[identity] = left
            else:
                del self.local[identity]
            if acquired:
                try:
                    async with asyncio.timeout(.15):
                        await self.redis.zrem(self.cache._key(key), token)
                except (OSError, TimeoutError, RedisError):
                    inc('llm_lease_cleanup_errors')  # The Redis TTL bounds a failed release.

    async def charge(self, cost, *, settle=False):
        s = self.settings
        if not (s.llm_rpm or s.llm_tpm) or (settle and (not s.llm_tpm or cost == 0)):
            return
        if not settle and s.llm_tpm and cost > s.llm_tpm:
            inc('llm_requests', outcome='quota')
            raise HTTPException(429, 'This request exceeds the model token budget. Reduce the input size.')
        try:
            wait = await self._eval(_BUCKETS, 'llm:budget:v1', s.llm_rpm, s.llm_tpm, cost, int(settle))
        except (OSError, TimeoutError, RedisError) as exc:
            if settle:
                inc('llm_settlement_errors')
                return  # Keep the reservation. Never discard an already paid-for answer.
            raise refusal('unavailable', 3) from exc
        if wait:
            raise refusal('quota', wait)
