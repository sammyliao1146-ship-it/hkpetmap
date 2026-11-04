import test from 'node:test';
import assert from 'node:assert/strict';
import worker from '../src/worker.js';
import {MAX_REQUEST_BODY_BYTES, ORIGIN_HEADER} from '../src/origin-security.js';

const env={ORIGIN_SHARED_SECRET:'test-origin-worker-secret-'.repeat(3)};
const ctx={waitUntil(){}};
const url='https://hkpetmap.com/api/v1/assistant/chat/stream';

test('Worker replaces forged credentials, preserves admin authorization, and keeps SSE streamed',async()=>{
  let upstream;
  const stream=new TransformStream();
  globalThis.fetch=async request=>{upstream=request;return new Response(stream.readable,{headers:{'Content-Type':'text/event-stream'}})};
  const response=await worker.fetch(new Request(url,{method:'POST',headers:{[ORIGIN_HEADER]:'forged',Authorization:'Bearer admin','CF-Connecting-IP':'203.0.113.9','X-HKPetMap-Client-IP':'198.51.100.1'},body:'{"message":"plan"}'}),env,ctx);
  assert.equal(upstream.headers.get(ORIGIN_HEADER),env.ORIGIN_SHARED_SECRET);
  assert.equal(upstream.headers.get('Authorization'),'Bearer admin');
  assert.equal(await upstream.text(),'{"message":"plan"}');
  assert.equal(upstream.headers.get('X-HKPetMap-Client-IP'),'203.0.113.9');
  assert.equal(upstream.redirect,'manual');
  assert.equal(response.headers.get('Content-Type'),'text/event-stream');
  const writer=stream.writable.getWriter();
  const reader=response.body.getReader();
  const first=reader.read();
  await writer.write(new TextEncoder().encode('data: first\n\n'));
  assert.match(new TextDecoder().decode((await first).value),/first/);
  await writer.close();
});

test('missing Worker secret fails closed without an origin fetch',async()=>{
  globalThis.fetch=async()=>assert.fail('origin must not be called');
  const result=await worker.fetch(new Request(url),{},ctx);
  assert.equal(result.status,503);
  assert.equal(result.headers.get('Cache-Control'),'private, no-store');
});

test('declared oversize is rejected before reading or forwarding',async()=>{
  globalThis.fetch=async()=>assert.fail('origin must not be called');
  const result=await worker.fetch(new Request(url,{method:'POST',headers:{'Content-Length':String(MAX_REQUEST_BODY_BYTES+1)},body:'small'}),env,ctx);
  assert.equal(result.status,413);
});

test('chunked and falsely small declared bodies stop at the byte limit without forwarding',async()=>{
  globalThis.fetch=async()=>assert.fail('origin must not be called');
  for(const headers of [{},{'Content-Length':'1'}]){
    let cancelled=false;
    const body=new ReadableStream({start(c){c.enqueue(new Uint8Array(MAX_REQUEST_BODY_BYTES));c.enqueue(new Uint8Array(1));},cancel(){cancelled=true}});
    const result=await worker.fetch(new Request(url,{method:'POST',headers,body,duplex:'half'}),env,ctx);
    assert.equal(result.status,413);assert.ok(cancelled);
    assert.equal(result.headers.get('Cache-Control'),'private, no-store');
  }
});

test('exact limit passes and compressed uploads fail before forwarding',async()=>{
  let calls=0;
  globalThis.fetch=async r=>{calls++;assert.equal((await r.arrayBuffer()).byteLength,MAX_REQUEST_BODY_BYTES);return Response.json({ok:true})};
  const valid=await worker.fetch(new Request(url,{method:'POST',body:new Uint8Array(MAX_REQUEST_BODY_BYTES)}),env,ctx);
  assert.equal(valid.status,200);assert.equal(calls,1);
  const compressed=await worker.fetch(new Request(url,{method:'POST',headers:{'Content-Encoding':'gzip'},body:'compressed'}),env,ctx);
  assert.equal(compressed.status,415);assert.equal(calls,1);
});
