# Cloudflare → Render origin protection

The browser sends requests to `https://hkpetmap.com/api/v1/...`. The Worker
overwrites `X-HKPetMap-Origin-Token` with its `ORIGIN_SHARED_SECRET` secret binding
before forwarding to the fixed Render origin over HTTPS. Caller-supplied values
are never trusted. Upstream redirects are returned without following them with
the credential. This value must never be a `VITE_` variable or browser asset.

The backend checks the same secret using constant-time comparison before CORS,
rate limiting, JSON parsing, database access or model calls. A configured secret
enables the check on any host. Render's automatic `RENDER=true` also requires it:
missing configuration returns 503, and a missing/wrong credential returns 403.
For another production host set `ORIGIN_AUTH_REQUIRED=true`. Local development
without either setting remains supported.

Only `GET`/`HEAD /api/v1/health` bypass origin authentication. This endpoint has
no database/model dependency and returns only a fixed application health object.
If Render uses an HTTP health check, set **Settings → Health Check Path** to
`/api/v1/health`; TCP health checks also remain supported. Private trace and
conversation APIs still require their existing `TRACE_ADMIN_TOKEN` in addition
to the Worker credential. The origin credential is not user authentication and
does not replace Cloudflare rules, endpoint rate limits or model concurrency caps.

## First rollout

1. Generate a cryptographically random secret of at least 32 ASCII characters.
   Keep it in a password manager or a local mode-0600 file outside Git. Do not
   print it in a terminal recording or paste it in a chat.
2. From `frontend/`, use `npx wrangler secret put ORIGIN_SHARED_SECRET` and supply
   it at the prompt. Deploy the Worker with `npm run build && npx wrangler deploy`.
   The old backend ignores the added header, so this ordering remains compatible.
3. In the Render **web service** Environment (not the Postgres service), set
   `ORIGIN_SHARED_SECRET` to the identical value. Set `ORIGIN_AUTH_REQUIRED=true`
   explicitly if desired. Save this before deploying the protected backend.
4. Deploy the backend. Confirm that the public site's uncached catalog and a
   normal chat work, direct origin API requests return 403, the public health
   endpoint returns 200, and oversized uploads return 413 at the Worker.

For rotation, coordinate both sides or temporarily accept current/next secrets
in a dedicated rotation change; overwriting one side alone will interrupt API
requests. Never disable origin authentication as the normal rotation procedure.

## Bounded request bodies

Both the Worker and backend reject declared oversized bodies before consuming
them. They also count actual streamed bytes, rejecting at the first chunk that
exceeds the limit, even without Content-Length or with a falsely small value.
No rejected body reaches JSON/Pydantic parsing. Compressed request bodies return
415; malformed Content-Length returns 400. Rejections are `private, no-store`.

The Worker cap is 1,048,576 bytes (1 MiB). Backend `MAX_REQUEST_BODY_BYTES` defaults
to the same value; keep these aligned for production. The cap accommodates the
current 8,000-character question plus eight history messages, including Unicode.
Accepted request bodies are bounded in memory before forwarding/dispatching;
responses, including Agent SSE, continue streaming without buffering.

## Checks

```sh
python -m pytest backend/tests/test_origin_security.py backend/tests/test_request_security.py
cd frontend
node --test scripts/*.test.mjs
npm run build
```

## Client identity and a shared sliding quota

The Worker replaces `X-HKPetMap-Client-IP` with the incoming Cloudflare
`CF-Connecting-IP`. Backend rate limiting trusts this field only after origin
credential verification. Missing/malformed identities on authenticated traffic
return 400. Local development uses the socket client address and ignores the
custom header. Arbitrary X-Forwarded-For and session IDs never select the quota.
IPv4/IPv6 are canonicalized; IPv4-mapped IPv6 shares the IPv4 identity.

Chat, chat SSE, Plan and nearby prefill share one hashed-IP quota. The defaults
remain 20 accepted requests before model downgrade and 60 accepted requests per
rolling 60 seconds before rejection. Endpoint switching cannot reset the quota.
This is per IP: users behind one NAT share a quota; it is not account identity.

Redis uses an atomic Lua sliding log: Redis TIME, prune expired scores, count,
check the hard limit, then insert one unique accepted request and refresh expiry.
Rejected requests neither insert a record nor extend expiry. Retry-After is based
on the oldest surviving accepted request. A separate key namespace prevents old
fixed-window string values from conflicting with new sorted sets. Success and
validation responses include quota limit/remaining headers; rejection is 429.

On a Redis failure/timeout the same sliding-log algorithm runs in bounded memory,
with monotonic time and expiry. **That fallback is per process only**; processes
and instances do not share it, and state is not reconciled on Redis recovery.
It provides degraded protection, not a strict cluster-wide limit during outages.
The existing short Redis deadline and retry cooldown keep outages from causing
an unbounded wait. Memory capacity eviction can also discard old quota state.
