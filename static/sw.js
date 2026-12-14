// Curly Line service worker — app shell for the family PWA.
// Network-FIRST for navigations so families always get the latest app on any connection;
// the cache is only an offline fallback (never strands anyone on a stale page).
// API and provisioning are never cached.
const CACHE = 'curly-shell-v2';  // v2 2026-09-05: light manifest colors
const SHELL = ['/', '/manifest.json', '/icon-192.png', '/icon-512.png'];

self.addEventListener('install', e => {
  self.skipWaiting();
  e.waitUntil(caches.open(CACHE).then(c => c.addAll(SHELL).catch(() => {})));
});

self.addEventListener('activate', e => {
  e.waitUntil(
    caches.keys()
      .then(ks => Promise.all(ks.filter(k => k !== CACHE).map(k => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', e => {
  const req = e.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.pathname.startsWith('/api/') || url.pathname.startsWith('/provision')) return; // live data — pass through

  if (req.mode === 'navigate') {
    // Network-first: always try the network; cache the shell as offline fallback only.
    e.respondWith(
      fetch(req)
        .then(r => { const rc = r.clone(); caches.open(CACHE).then(c => c.put('/', rc)); return r; })
        .catch(() => caches.match('/').then(m => m || caches.match(req)))
    );
    return;
  }
  // Static assets (icons, manifest): cache-first, fall back to network.
  e.respondWith(
    caches.match(req).then(m => m || fetch(req).then(r => {
      if (r.ok) { const rc = r.clone(); caches.open(CACHE).then(c => c.put(req, rc)); }
      return r;
    }))
  );
});
