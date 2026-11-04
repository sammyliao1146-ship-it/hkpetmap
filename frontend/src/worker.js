import {isBlockedProbe} from './request-security.js';
import {boundedRequestBody, ORIGIN_HEADER, rejectedRequest} from './origin-security.js';

const API_ORIGIN = "https://hkpetmap.onrender.com";
const PUBLIC_TTLS = new Map([
  ["/api/v1/catalog", 300],
  ["/api/v1/data-version", 30],
  ["/api/v1/activities", 60],
  ["/api/v1/parking", 30],
]);

function browserResponse(response, request) {
  const etag = response.headers.get("ETag");
  const validators = (request.headers.get("If-None-Match") || "").split(",").map(v => v.trim().replace(/^W\//, ""));
  if (etag && (validators.includes(etag) || validators.includes("*"))) {
    return new Response(null, {status:304, headers:response.headers});
  }
  return response;
}

function measuredResponse(response, state) {
  const result = new Response(response.body, response);
  result.headers.set('X-HKPetMap-Cache', state);
  return result;
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    if (isBlockedProbe(url.pathname)) {
      return new Response('Not found', {status:404, headers:{
        'Cache-Control':'private, no-store', 'X-Content-Type-Options':'nosniff',
        'Content-Type':'text/plain; charset=utf-8',
      }});
    }
    if (url.pathname === "/api/v1" || url.pathname.startsWith("/api/v1/")) {
      if (!env.ORIGIN_SHARED_SECRET || env.ORIGIN_SHARED_SECRET.length < 32) {
        return rejectedRequest(503, 'Origin protection is not configured');
      }
      let body;
      try { body = await boundedRequestBody(request); }
      catch (error) {
        if (error instanceof Response) return error;
        return rejectedRequest(400, 'Unable to read request body');
      }
      const upstream = new URL(request.url);
      upstream.protocol = "https:";
      upstream.hostname = new URL(API_ORIGIN).hostname;
      upstream.port = "";
      const ttl = PUBLIC_TTLS.get(url.pathname);
      const eligible = request.method === "GET" && ttl &&
        !request.headers.has("Authorization") && !request.headers.has("Cookie") &&
        !url.searchParams.has("latitude") && !url.searchParams.has("longitude");
      const key = new Request(url.toString(), {method:"GET"});
      if (eligible) {
        const cached = await caches.default.match(key);
        if (cached) return measuredResponse(browserResponse(cached, request), 'HIT');
      }
      const headers = new Headers(request.headers);
      // Always replace caller input. This credential never appears in browser code.
      headers.set(ORIGIN_HEADER, env.ORIGIN_SHARED_SECRET);
      // Cloudflare supplies CF-Connecting-IP; never preserve a caller's custom
      // identity header. Backend trusts this only after checking the origin key.
      const clientIP = request.headers.get('CF-Connecting-IP');
      headers.delete('X-HKPetMap-Client-IP');
      if (clientIP) headers.set('X-HKPetMap-Client-IP', clientIP);
      const response = await fetch(new Request(upstream, {
        method:request.method, headers, body, redirect:'manual', signal:request.signal,
      }));
      const policy = response.headers.get("Cache-Control") || "";
      if (eligible && response.status === 200 &&
          response.headers.get("Content-Type")?.includes("application/json") &&
          !response.headers.has("Set-Cookie") && !/private|no-store/i.test(policy)) {
        const copy = new Response(response.clone().body, response);
        copy.headers.set("Cache-Control", `public, max-age=${ttl}`);
        copy.headers.delete("X-Request-ID"); // Never reuse an origin request ID for a different request.
        ctx.waitUntil(caches.default.put(key, copy).catch(() => {}));
      }
      return measuredResponse(response, eligible ? 'MISS' : 'BYPASS');
    }
    return env.ASSETS.fetch(request);
  },
};
