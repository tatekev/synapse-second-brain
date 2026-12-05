/* Synapse service worker: app shell cache + offline capture queue.
   Thoughts you type with no signal are queued and posted the moment you're back. */
// v2 (2026-10-08): never cache public share pages or login links. Bumping the name makes
// activate delete every older cache (including any /s/ pages synapse-v1 stored).
// v3 (2026-11-09): new name only, so browsers pick up the index.html share-button fix.
const CACHE = 'synapse-v3';
const SHELL = ['/', '/icon.svg', '/manifest.webmanifest'];

// Straight to the network, never stored, never answered from cache:
//  /s/<id>    public share pages: a revoked link must 404 immediately, even in the owner's browser
//  /auth/<t>  one-time login links: must always hit the server so the cookie gets set
//  /api/.../share and /api/export: share state must be live; the export zip is a full copy of the brain
const NEVER_CACHE = [/^\/s\//, /^\/auth\//, /^\/api\/(notes|outputs)\/\d+\/share$/, /^\/api\/export$/];
const neverCache = url => url.origin === self.location.origin && NEVER_CACHE.some(re => re.test(url.pathname));

self.addEventListener('install', e => {
  e.waitUntil(caches.open(CACHE).then(c => c.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener('activate', e => {
  // delete every cache that is not exactly the current one
  e.waitUntil(caches.keys().then(keys =>
    Promise.all(keys.filter(k => k !== CACHE).map(k => caches.delete(k)))
  ).then(() => self.clients.claim()));
});

self.addEventListener('fetch', e => {
  const url = new URL(e.request.url);
  if (e.request.method !== 'GET') return;
  if (neverCache(url)) return;  // no respondWith: the browser goes to the network as if no SW existed
  if (url.pathname.startsWith('/api/')) {
    // network-first, fall back to last good response (only successful responses are kept)
    e.respondWith(
      fetch(e.request).then(r => {
        if (r.ok) {
          const copy = r.clone();
          caches.open(CACHE).then(c => c.put(e.request, copy));
        }
        return r;
      }).catch(() => caches.match(e.request))
    );
    return;
  }
  e.respondWith(
    caches.match(e.request).then(hit => hit || fetch(e.request).then(r => {
      if (r.ok && url.origin === location.origin) {
        const copy = r.clone();
        caches.open(CACHE).then(c => c.put(e.request, copy));
      }
      return r;
    }).catch(() => caches.match('/')))
  );
});
