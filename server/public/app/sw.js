/* Wathiq service worker mx82f8nc */
const CACHE = 'wathiq-mx82f8nc';
const RUNTIME = 'wathiq-runtime';
const PRECACHE = ["./","./assets/index-ClW8ZCzo.js","./assets/PlanEditor-BaaWAcA3.js","./assets/ibm-plex-sans-arabic-arabic-400-normal-CyU-ddYS.woff2","./assets/ibm-plex-sans-arabic-arabic-500-normal-C4MQITzh.woff2","./assets/ibm-plex-sans-arabic-arabic-600-normal-0pRdybE_.woff2","./assets/ibm-plex-sans-arabic-arabic-700-normal-DrtBj6UE.woff2","./assets/ibm-plex-sans-arabic-latin-400-normal-Bo5KPYvw.woff2","./assets/ibm-plex-sans-arabic-latin-500-normal-Cd6jVIg7.woff2","./assets/ibm-plex-sans-arabic-latin-600-normal-KrqB56Mw.woff2","./assets/ibm-plex-sans-arabic-latin-700-normal-BzSf6GNr.woff2","./assets/index-kPaNrha4.css","./assets/nearby.worker-YfkRQowF.js","./manifest.webmanifest","./icons/icon-192.png","./icons/icon-512.png","./geo/index.json","./geo/city-3.json"];
// Map data may come from another site (CORS); it is cached the same way.
const GEO = "https://azoz50507.github.io/wathiq/geo/";
self.addEventListener('install', (e) => {
  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(PRECACHE)).then(() => self.skipWaiting()));
});
self.addEventListener('activate', (e) => {
  e.waitUntil(caches.keys().then((keys) => Promise.all(keys.filter((k) => k !== CACHE && k !== RUNTIME).map((k) => caches.delete(k)))).then(() => self.clients.claim()));
});
self.addEventListener('fetch', (e) => {
  const req = e.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  const remoteGeo = !!GEO && req.url.startsWith(GEO);
  if (url.origin !== location.origin && !remoteGeo) return;
  const scope = new URL(self.registration.scope);
  if (!remoteGeo && !url.pathname.startsWith(scope.pathname)) return;
  if (req.mode === 'navigate') {
    e.respondWith(fetch(req).catch(() => caches.match('./', { ignoreSearch: true }).then((r) => r || caches.match(scope.pathname))));
    return;
  }
  if (url.pathname.endsWith('/meta.json')) {
    // map data version: always ask the network first (weekly updates), fall back to the cached copy offline
    e.respondWith(fetch(req).then(async (res) => {
      if (res.ok) (await caches.open(RUNTIME)).put(req, res.clone());
      return res;
    }).catch(() => caches.match(req).then((hit) => hit || Response.error())));
    return;
  }
  if (url.pathname.includes('/geo/')) {
    e.respondWith(caches.match(req).then(async (hit) => {
      if (hit) return hit;
      const res = await fetch(req);
      if (res.ok) (await caches.open(RUNTIME)).put(req, res.clone());
      return res;
    }));
    return;
  }
  e.respondWith(caches.match(req).then((hit) => hit || fetch(req)));
});
