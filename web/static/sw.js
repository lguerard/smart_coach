// Smart Coach minimal Service Worker:
// - Stale-while-revalidate for /static/* assets
// - Network-first (cache fallback) ONLY for /seance so workouts work offline
// - Strict network-only bypass for sensitive health data, photos, reports, auth, and chat

const CACHE_NAME = 'smartcoach-v3';   // v3 : Lumen, les fichiers Carbon en cache sont purgés

self.addEventListener('install', (event) => {
  self.skipWaiting();
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => cache.addAll([
      '/static/theme.css',
      '/static/manifest.json',
      '/static/icon-192.png',
    ]).catch(() => {}))
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then((keys) => Promise.all(
      keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k))
    )).then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;

  const p = url.pathname;
  if (
    p.startsWith('/body')
    || p.startsWith('/rapport-medical')
    || p.startsWith('/assistant')
    || p.startsWith('/login')
    || p.startsWith('/signup')
    || p.startsWith('/settings')
    || p.startsWith('/data')
  ) {
    return;
  }

  if (p.startsWith('/static/')) {
    event.respondWith(
      caches.open(CACHE_NAME).then((cache) => cache.match(req).then((cached) => {
        const fetched = fetch(req).then((resp) => {
          if (resp && resp.ok) cache.put(req, resp.clone());
          return resp;
        }).catch(() => cached);
        return cached || fetched;
      }))
    );
    return;
  }

  if (p === '/seance') {
    event.respondWith(
      fetch(req).then((resp) => {
        if (resp && resp.ok) {
          const copy = resp.clone();
          caches.open(CACHE_NAME).then((c) => c.put(req, copy));
        }
        return resp;
      }).catch(() => caches.match(req).then((cached) => cached || Response.error()))
    );
  }
});
