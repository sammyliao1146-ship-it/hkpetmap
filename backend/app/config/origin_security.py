"""Reject unauthenticated origin traffic and oversized bodies before JSON parsing."""
import hmac
import logging

from starlette.responses import JSONResponse

from backend.app.config.settings import Settings

ORIGIN_HEADER = b'x-hkpetmap-origin-token'


class OriginSecurityMiddleware:
    def __init__(self, app, settings: Settings, api_prefix: str):
        self.app = app
        self.secret = settings.origin_shared_secret.encode('utf-8')
        self.required = settings.origin_auth_required or bool(self.secret)
        self.limit = settings.max_request_body_bytes
        self.health_path = api_prefix + '/health'
        if self.required and not self.secret:
            logging.getLogger('hkpet.security').error('Origin protection requires ORIGIN_SHARED_SECRET; protected requests will return 503')

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)

        async def reject(status, detail):
            response = JSONResponse({'detail': detail}, status_code=status, headers={
                'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff',
            })
            await response(scope, receive, send)

        headers = scope.get('headers', [])
        # Only the existing, dependency-free liveness endpoint is public.
        health = scope['path'] == self.health_path and scope['method'] in {'GET', 'HEAD'}
        if self.required and not health:
            if not self.secret:
                return await reject(503, 'Origin protection is not configured')
            supplied = [v for k, v in headers if k.lower() == ORIGIN_HEADER]
            if len(supplied) != 1 or not hmac.compare_digest(supplied[0], self.secret):
                return await reject(403, 'Forbidden')

        scope.setdefault('state', {})['trusted_origin'] = self.required and not health

        lengths = [v for k, v in headers if k.lower() == b'content-length']
        if lengths:
            if len(lengths) != 1 or not lengths[0] or not lengths[0].isdigit():
                return await reject(400, 'Invalid Content-Length')
            # Compare decimal strings first so pathological digit counts never reach int().
            declared = lengths[0].lstrip(b'0') or b'0'
            maximum = str(self.limit).encode()
            if len(declared) > len(maximum) or (len(declared) == len(maximum) and declared > maximum):
                return await reject(413, 'Request body too large')
        encodings = [v.lower().strip() for k, v in headers if k.lower() == b'content-encoding']
        if any(v != b'identity' for v in encodings):
            return await reject(415, 'Compressed request bodies are not supported')

        # Bound actual bytes as well: Content-Length can be absent or misleading.
        # Buffer at most the limit before entering FastAPI/Pydantic. Response/SSE
        # streaming is untouched. Never drain a rejected, unbounded upload.
        body = bytearray()
        size = 0
        while True:
            message = await receive()
            if message['type'] == 'http.disconnect':
                return
            chunk = message.get('body', b'')
            size += len(chunk)
            if size > self.limit:
                return await reject(413, 'Request body too large')
            body.extend(chunk)
            if not message.get('more_body', False):
                break
        body = bytes(body)
        replayed = False

        async def replay():
            nonlocal replayed
            if not replayed:
                replayed = True
                return {'type': 'http.request', 'body': body, 'more_body': False}
            return await receive()

        return await self.app(scope, replay, send)
