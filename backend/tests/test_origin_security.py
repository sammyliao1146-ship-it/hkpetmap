import asyncio
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from backend.app.config.middleware import register_middleware
from backend.app.config.settings import Settings, get_settings

SECRET = 'test-origin-secret-' + 's' * 40
HEADER = 'x-hkpetmap-origin-token'


def app_for(**overrides):
    app = FastAPI()
    settings = Settings(api_key='', model='test', base_url='', cors_origins=[], **overrides)
    register_middleware(app, settings, '/api/v1')
    reached = []

    @app.api_route('/api/v1/{path:path}', methods=['GET', 'POST', 'HEAD'])
    async def endpoint(path: str, request: Request):
        reached.append(path)
        return {'bytes': len(await request.body())}

    return app, reached


def test_origin_auth_blocks_direct_spoofed_duplicate_and_preflight_requests():
    app, reached = app_for(origin_shared_secret=SECRET)
    with TestClient(app) as client:
        for headers in ({}, {HEADER:'forged'}, {'Origin':'https://hkpetmap.com'},
                        {'Origin':'https://evil.example'},
                        [(HEADER,SECRET),(HEADER,SECRET)]):
            response = client.post('/api/v1/assistant/chat', content='{}', headers=headers)
            assert response.status_code == 403
            assert response.headers['cache-control'] == 'private, no-store'
            assert SECRET not in response.text
        assert client.options('/api/v1/assistant/chat', headers={
            'Origin':'https://hkpetmap.com', 'Access-Control-Request-Method':'POST',
        }).status_code == 403
        assert not reached
        assert client.post('/api/v1/assistant/chat', content='{}', headers={HEADER:SECRET}).status_code == 200
        assert reached == ['assistant/chat']
        assert client.get('/docs').status_code == 403
        assert client.get('/openapi.json').status_code == 403


def test_only_exact_get_head_health_is_public_and_missing_production_secret_fails_closed():
    app, reached = app_for(origin_auth_required=True)
    with TestClient(app) as client:
        for method in ('get','head'):
            assert getattr(client,method)('/api/v1/health').status_code == 200
        for path in ('/api/v1/health/','/api/v1/health/extra','/api/v1/catalog','/docs'):
            assert client.get(path).status_code == 503
        assert client.post('/api/v1/health',json={}).status_code == 503
        assert reached == ['health','health']


def test_render_requires_origin_auth_by_default(monkeypatch):
    monkeypatch.setenv('RENDER','true')
    monkeypatch.delenv('ORIGIN_AUTH_REQUIRED',raising=False)
    get_settings.cache_clear()
    try:
        assert get_settings().origin_auth_required is True
    finally:
        get_settings.cache_clear()
    assert SECRET not in repr(Settings(api_key='',model='',base_url='',cors_origins=[],origin_shared_secret=SECRET))


def test_local_development_and_valid_json_remain_supported():
    app, reached = app_for(max_request_body_bytes=32)
    with TestClient(app) as client:
        response = client.post('/api/v1/plans',json={'hello':'world'})
        assert response.status_code == 200
        assert response.json()['bytes'] <= 32
        assert client.post('/api/v1/plans',content=b'x'*32).status_code == 200
        assert client.post('/api/v1/plans',content=b'x'*33).status_code == 413
        assert client.post('/api/v1/plans',content=b'zip',headers={'Content-Encoding':'gzip'}).status_code == 415
    assert len(reached) == 2


async def invoke(app, chunks, headers=()):
    consumed, messages = [], []
    iterator=iter(chunks)
    async def receive():
        try:
            chunk=next(iterator)
        except StopIteration:
            # BaseHTTPMiddleware listens for disconnect after sending the body.
            await asyncio.Event().wait()
        consumed.append(len(chunk))
        return {'type':'http.request','body':chunk,'more_body':True}
    async def send(message):messages.append(message)
    await app({'type':'http','asgi':{'version':'3.0'},'method':'POST',
               'path':'/api/v1/plans','raw_path':b'/api/v1/plans','query_string':b'',
               'headers':list(headers),'scheme':'https','http_version':'1.1',
               'server':('test',443),'client':('127.0.0.1',1)},receive,send)
    return next(m['status'] for m in messages if m['type']=='http.response.start'),consumed


@pytest.mark.parametrize('headers', [[],[(b'content-length',b'1')]])
def test_chunked_or_misdeclared_body_is_rejected_before_route_and_stops_reading(headers):
    app,reached=app_for(max_request_body_bytes=16)
    status,consumed=asyncio.run(invoke(app,[b'a'*8,b'b'*9,b'never-read'],headers))
    assert status == 413 and consumed == [8,9] and not reached


@pytest.mark.parametrize('length', [b'17',b'9'*5000])
def test_declared_oversize_is_rejected_without_reading_any_bytes(length):
    app,reached=app_for(max_request_body_bytes=16)
    status,consumed=asyncio.run(invoke(app,[b'never-read'],[(b'content-length',length)]))
    assert status == 413 and not consumed and not reached


@pytest.mark.parametrize('lengths', [[b'-1'],[b'x'],[b'1',b'1'],[b'']])
def test_invalid_lengths_are_rejected_without_reading(lengths):
    app,_=app_for()
    status,consumed=asyncio.run(invoke(app,[b'never-read'],[(b'content-length',v) for v in lengths]))
    assert status == 400 and not consumed


def test_unauthenticated_origin_is_rejected_without_reading_body():
    app,reached=app_for(origin_shared_secret=SECRET,max_request_body_bytes=16)
    status,consumed=asyncio.run(invoke(app,[b'never-read']))
    assert status == 403 and not consumed and not reached
