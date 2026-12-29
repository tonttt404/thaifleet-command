const STRIP_REQ_HEADERS = new Set([
  'host',
  'cf-connecting-ip',
  'cf-ipcountry',
  'cf-ray',
  'cf-visitor',
  'cf-worker',
  'cdn-loop',
  'x-forwarded-for',
  'x-forwarded-host',
  'x-forwarded-proto',
  'x-real-ip',
]);

async function getLiveOrigin(request, env) {
  try {
    const assetUrl = new URL('/live_public_url.txt', request.url);
    const res = await env.ASSETS.fetch(new Request(assetUrl.toString()));
    if (!res.ok) return '';
    const txt = (await res.text()).trim().replace(/\/+$/, '');
    if (txt.startsWith('https://') && txt.includes('.trycloudflare.com')) {
      return txt;
    }
  } catch {}
  return '';
}

async function serveOfflineFallback(request, env) {
  const url = new URL(request.url);
  if (url.pathname.startsWith('/api/')) {
    return new Response(
      JSON.stringify({
        status: 'booting',
        detail: 'คอมพิวเตอร์เซิร์ฟเวอร์กำลังเปิดระบบ กรุณารอสักครู่แล้วลองใหม่',
      }),
      {
        status: 503,
        headers: {
          'Content-Type': 'application/json; charset=utf-8',
          'Cache-Control': 'no-store',
        },
      }
    );
  }
  const fallbackUrl = new URL('/index.html', request.url);
  const resp = await env.ASSETS.fetch(new Request(fallbackUrl.toString()));
  const headers = new Headers(resp.headers);
  headers.set('Cache-Control', 'no-store');
  return new Response(resp.body, { status: 200, headers });
}

export default {
  async fetch(request, env, ctx) {
    const reqUrl = new URL(request.url);

    // 1. Keep /live_public_url.txt directly served from Pages static assets for Android APK auto-sync
    if (reqUrl.pathname === '/live_public_url.txt') {
      const resp = await env.ASSETS.fetch(request);
      const h = new Headers(resp.headers);
      h.set('Cache-Control', 'no-store');
      h.set('Access-Control-Allow-Origin', '*');
      return new Response(resp.body, { status: resp.status, headers: h });
    }

    const liveOrigin = await getLiveOrigin(request, env);
    if (!liveOrigin) {
      return serveOfflineFallback(request, env);
    }

    const targetUrl = liveOrigin + reqUrl.pathname + reqUrl.search;

    // 2. Transparent WebSocket proxy (wss://roman-try.pages.dev/ws/live -> wss://*.trycloudflare.com/ws/live)
    const upgrade = (request.headers.get('Upgrade') || '').toLowerCase();
    if (upgrade === 'websocket') {
      const wsHeaders = new Headers();
      for (const [k, v] of request.headers.entries()) {
        if (!STRIP_REQ_HEADERS.has(k.toLowerCase())) {
          wsHeaders.set(k, v);
        }
      }
      wsHeaders.set('X-Forwarded-Host', reqUrl.host);
      wsHeaders.set('X-Forwarded-Proto', 'https');
      try {
        return await fetch(targetUrl, {
          method: request.method,
          headers: wsHeaders,
        });
      } catch {
        return new Response('Upstream WebSocket offline', {
          status: 503,
          headers: { 'Cache-Control': 'no-store' },
        });
      }
    }

    // 3. Transparent HTTP/HTTPS reverse proxy (keeps roman-try.pages.dev in browser address bar!)
    const outHeaders = new Headers();
    for (const [k, v] of request.headers.entries()) {
      if (!STRIP_REQ_HEADERS.has(k.toLowerCase())) {
        outHeaders.set(k, v);
      }
    }
    outHeaders.set('X-Forwarded-Host', reqUrl.host);
    outHeaders.set('X-Forwarded-Proto', 'https');

    const method = request.method.toUpperCase();
    const init = {
      method,
      headers: outHeaders,
      redirect: 'manual',
    };
    if (method !== 'GET' && method !== 'HEAD') {
      init.body = request.body;
    }

    let upstream;
    try {
      upstream = await fetch(targetUrl, init);
    } catch {
      return serveOfflineFallback(request, env);
    }

    // If Cloudflare Quick Tunnel is offline/rebooting (502/521/522/523/524/530), show clean Thai auto-retry screen
    if ([502, 521, 522, 523, 524, 530].includes(upstream.status)) {
      return serveOfflineFallback(request, env);
    }

    const respHeaders = new Headers(upstream.headers);
    const loc = respHeaders.get('location');
    if (loc && loc.startsWith(liveOrigin)) {
      respHeaders.set('location', reqUrl.origin + loc.slice(liveOrigin.length));
    }

    return new Response(upstream.body, {
      status: upstream.status,
      statusText: upstream.statusText,
      headers: respHeaders,
    });
  },
};
