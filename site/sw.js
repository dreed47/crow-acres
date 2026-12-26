// Change VERSION whenever any file in site/ changes. Installed copies then
// download everything again, and the game offers to load it. Put what is new in
// news.json, with the same version number: the update card shows it.
const VERSION = '28';
const PREFIX = 'crow-acres-cache-';
const CACHE = PREFIX + VERSION;
const FILES = [
  './',
  'manifest.webmanifest',
  'news.json',
  'icons/icon-180.png',
  'icons/icon-192.png',
  'icons/icon-512.png',
  'fonts/nunito.woff2',
];

self.addEventListener('install', event => {
  // cache: 'reload' skips the browser's HTTP cache, so a new version never stores old files.
  event.waitUntil(
    caches.open(CACHE)
      .then(cache => cache.addAll(FILES.map(url => new Request(url, { cache: 'reload' }))))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', event => {
  event.waitUntil(
    caches.keys()
      .then(keys => Promise.all(keys.filter(k => k.startsWith(PREFIX) && k !== CACHE).map(k => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', event => {
  const { request } = event, url = new URL(request.url);
  if (request.method !== 'GET' || url.origin !== location.origin) return;
  if (/^\/manage(\.html)?$/.test(url.pathname)) return; // not part of the game, always comes from the server
  const wanted = request.mode === 'navigate' ? './' : request;
  event.respondWith(
    caches.open(CACHE).then(cache => cache.match(wanted)).then(hit => hit || fetch(request))
  );
});
