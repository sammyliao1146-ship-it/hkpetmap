export const MAX_REQUEST_BODY_BYTES = 1_048_576;
export const ORIGIN_HEADER = 'X-HKPetMap-Origin-Token';

export function rejectedRequest(status, detail) {
  return Response.json({detail}, {status, headers:{
    'Cache-Control':'private, no-store', 'X-Content-Type-Options':'nosniff',
  }});
}

// Consume a bounded request, never a response: SSE must stay streamed.
export async function boundedRequestBody(request) {
  const length = request.headers.get('Content-Length');
  if (length !== null) {
    if (!/^\d+$/.test(length)) throw rejectedRequest(400, 'Invalid Content-Length');
    const declared = length.replace(/^0+/, '') || '0';
    const maximum = String(MAX_REQUEST_BODY_BYTES);
    if (declared.length > maximum.length || (declared.length === maximum.length && declared > maximum)) {
      throw rejectedRequest(413, 'Request body too large');
    }
  }
  const encoding = request.headers.get('Content-Encoding');
  if (encoding && encoding.trim().toLowerCase() !== 'identity') {
    throw rejectedRequest(415, 'Compressed request bodies are not supported');
  }
  if (!request.body) return undefined;
  const reader = request.body.getReader();
  let buffer = new Uint8Array(0);
  let size = 0;
  try {
    while (true) {
      const {value, done} = await reader.read();
      if (done) break;
      if (size + value.byteLength > MAX_REQUEST_BODY_BYTES) {
        void reader.cancel().catch(() => {});
        throw rejectedRequest(413, 'Request body too large');
      }
      if (size + value.byteLength > buffer.byteLength) {
        const grown = new Uint8Array(Math.min(MAX_REQUEST_BODY_BYTES,
          Math.max(size + value.byteLength, buffer.byteLength * 2, 8192)));
        grown.set(buffer.subarray(0, size)); buffer = grown;
      }
      buffer.set(value, size); size += value.byteLength;
    }
  } finally { reader.releaseLock(); }
  return buffer.subarray(0, size);
}
