export type BookingJob = {request_id:string;event_id:string};
export type BookingReceipt = BookingJob & {
  status:'queued'|'succeeded'|'failed';
  error:string|null;
  reservation_id:string|null;
};

class BookingRequestError extends Error {
  status:number;
  retryAfterMs:number;
  constructor(status:number, reason:string, retryAfterMs:number) {
    super(reason);
    this.status=status;
    this.retryAfterMs=retryAfterMs;
  }
}

export async function bookingRequest<T>(
  path:string, signal:AbortSignal, token='', method='GET', key=''
):Promise<T> {
  const headers:Record<string,string> = {};
  if(token) headers.Authorization = 'Bearer '+token;
  if(key) headers['Idempotency-Key'] = key;
  const timeout = AbortSignal.timeout(10000);
  const response = await fetch('/api/v1/bookings/'+path,{
    headers, method, signal:AbortSignal.any([signal,timeout]), cache:'no-store'
  });
  if(!response.ok) {
    const json = await response.json().catch(()=>({}));
    const delay = Number(response.headers.get('Retry-After'));
    throw new BookingRequestError(response.status,
      typeof json.detail==='string'?json.detail:'unavailable',
      Number.isFinite(delay) && delay>0 ? delay*1000 : 0);
  }
  return response.json();
}

// Keep only the logical operation key in memory. A timeout or a dropped reply
// cannot tell us whether the server committed, so retry the original key.
export async function submitHold(
  eventId:string, queued:boolean, keys:Map<string,string>, signal:AbortSignal, token:string
) {
  const key = keys.get(eventId) ?? crypto.randomUUID();
  keys.set(eventId,key);
  const path='events/'+eventId+(queued?'/reserve-async':'/reserve');
  if(queued)return bookingRequest<BookingReceipt>(path,signal,token,'POST',key);
  await bookingRequest(path,signal,token,'POST',key);
  return null;
}

function pause(ms:number, signal:AbortSignal) {
  return new Promise<void>((resolve,reject)=>{
    signal.throwIfAborted();
    const timer=setTimeout(()=>{
      signal.removeEventListener('abort',stop);
      resolve();
    },ms);
    function stop() {
      clearTimeout(timer);
      reject(signal.reason);
    }
    signal.addEventListener('abort',stop,{once:true});
  });
}

export async function pollBooking(requestId:string, token:string, signal:AbortSignal, wait=pause) {
  let minimum=0;
  // A stopped worker must not cause endless traffic. A manual refresh can
  // start another bounded poll of the original receipt without resubmitting it.
  for(const interval of [500,1000,2000,4000,5000,6000,7000,8000]) {
    await wait(Math.max(minimum,interval),signal);
    minimum=0;
    try {
      const receipt=await bookingRequest<BookingReceipt>('requests/'+requestId,signal,token);
      if(receipt.status!=='queued')return receipt;
    } catch(e) {
      signal.throwIfAborted();
      if(e instanceof BookingRequestError) {
        if(e.status!==429 && e.status<500)throw e;
        minimum=e.retryAfterMs;
      }
    }
  }
  return null;
}
