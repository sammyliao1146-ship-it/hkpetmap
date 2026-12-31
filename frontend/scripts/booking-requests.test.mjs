import test from 'node:test';
import assert from 'node:assert/strict';
import {pollBooking,submitHold} from '../src/api/booking-requests.ts';

function mockFetch(t,impl) {
  const original=globalThis.fetch;
  globalThis.fetch=impl;
  t.after(()=>{globalThis.fetch=original;});
}
const receipt={event_id:'event',request_id:'job',status:'queued',reservation_id:null,error:null};

test('a lost receipt is retried with the original key; synchronous holds keep their route',async t=>{
  const keys=new Map(), signal=new AbortController().signal;
  const calls=[];
  mockFetch(t,async (url,options)=>{
    calls.push([url,options.headers['Idempotency-Key']]);
    assert.equal(options.headers.Authorization,'Bearer member-code');
    assert.equal(options.method,'POST');
    assert.equal(options.cache,'no-store');
    if(calls.length===1)throw new DOMException('Timed out','TimeoutError');
    return Response.json(receipt);
  });
  await assert.rejects(submitHold('event',true,keys,signal,'member-code'),{name:'TimeoutError'});
  assert.deepEqual(await submitHold('event',true,keys,signal,'member-code'),receipt);
  assert.equal(await submitHold('other',false,keys,signal,'member-code'),null);
  assert.deepEqual(calls[0],calls[1]);
  assert.ok(calls[0][1]);
  assert.equal(calls[0][0],'/api/v1/bookings/events/event/reserve-async');
  assert.equal(calls[2][0],'/api/v1/bookings/events/other/reserve');
  assert.notEqual(calls[0][1],calls[2][1]);
});

test('receipt polling honors Retry-After, backs off, and stops on a terminal result',async t=>{
  const delays=[], signal=new AbortController().signal;
  const terminal={...receipt,status:'succeeded',reservation_id:'seat'};
  const responses=[Response.json(receipt),Response.json({detail:'rate_limited'},{status:429,headers:{'Retry-After':'5'}}),
                   Response.json(terminal)];
  mockFetch(t,async (url,options)=>{
    assert.equal(url,'/api/v1/bookings/requests/job');
    assert.equal(options.method,'GET');
    return responses.shift();
  });
  assert.deepEqual(await pollBooking('job','code',signal,ms=>delays.push(ms)),terminal);
  assert.deepEqual(delays,[500,1000,5000]);
});

test('polling stops on failure, has a bounded wait, and can be aborted on unmount',async t=>{
  const ctrl=new AbortController(), waits=[];
  let state={...receipt,status:'failed',error:'queue_timeout'};
  mockFetch(t,async ()=>Response.json(state));
  assert.equal((await pollBooking('job','code',ctrl.signal,()=>{})).error,'queue_timeout');
  state=receipt;
  assert.equal(await pollBooking('job','code',ctrl.signal,ms=>waits.push(ms)),null);
  assert.equal(waits.length,8);
  const pending=pollBooking('job','code',ctrl.signal);
  ctrl.abort();
  await assert.rejects(pending,{name:'AbortError'});
});
