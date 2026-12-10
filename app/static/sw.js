/* v5.0 Freight Tracker service worker: lets phones install the app (Add to Home Screen) and opens it fast.
   It keeps only the app's own files (/static/...) - never pages or data, so nothing private is stored on the phone. */
var CACHE = 'ft-static-5.4.8';
var VENDOR = 'ft-vendor';      // v5.2: big files that rarely change (the scanner's OpenCV, ~11 MB) - kept across app versions
var SHELL = ['/static/style.css?v=5.4.8', '/static/app.js?v=5.4.8', '/static/ptr.js?v=5.4.8', '/static/vendor/htmx.min.js?v=2.0.11',
             '/static/passkey.js?v=5.4.8', '/static/icons/icon-192.png'];

self.addEventListener('install', function (e) {
  e.waitUntil(caches.open(CACHE).then(function (c) { return c.addAll(SHELL); }).then(function () { return self.skipWaiting(); }));
});

self.addEventListener('activate', function (e) {
  e.waitUntil(caches.keys().then(function (keys) {
    return Promise.all(keys.filter(function (k) { return k !== CACHE && k !== VENDOR; }).map(function (k) { return caches.delete(k); }));
  }).then(function () { return self.clients.claim(); }));
});

var OFFLINE = '<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">' +
  '<title>No connection</title><body style="font-family:system-ui;padding:40px 24px;text-align:center;color:#111827">' +
  '<h1 style="color:#1e3a8a">No connection</h1><p>Freight Tracker needs the internet. It opens again as soon as you have signal.</p>' +
  '<p><button onclick="location.reload()" style="font:inherit;padding:10px 18px;border-radius:8px;border:0;background:#1e3a8a;color:#fff">Try again</button></p></body>';

self.addEventListener('fetch', function (e) {
  var req = e.request;
  if (req.method !== 'GET') return;
  var url = new URL(req.url);
  if (url.origin !== location.origin) return;
  if (url.pathname.indexOf('/static/vendor/opencv/') === 0 || url.pathname.indexOf('/static/vendor/doccorner/') === 0) {
    // the scanner (OpenCV + the page-finding network): downloaded once, kept across app versions
    e.respondWith(caches.open(VENDOR).then(function (c) {
      return c.match(req).then(function (hit) {
        return hit || fetch(req).then(function (res) { if (res.ok) c.put(req, res.clone()); return res; });
      });
    }));
    return;
  }
  if (url.pathname.indexOf('/static/') === 0) {            // the app's own files: from the phone, else download once
    e.respondWith(caches.match(req).then(function (hit) {
      return hit || fetch(req).then(function (res) {
        if (res.ok && url.search) { var copy = res.clone(); caches.open(CACHE).then(function (c) { c.put(req, copy); }); }
        return res;
      });
    }));
    return;
  }
  if (req.mode === 'navigate') {                          // pages: always fresh from the server; a note when offline
    e.respondWith(fetch(req).catch(function () {
      return new Response(OFFLINE, {headers: {'Content-Type': 'text/html; charset=utf-8'}});
    }));
  }
});


/* v5.3.2 notifications: show what the server sent, open the right page when it's tapped */
self.addEventListener('push', function (e) {
  var d = {};
  try { d = e.data ? e.data.json() : {}; } catch (x) { d = {title: 'Freight', body: e.data ? e.data.text() : ''}; }
  e.waitUntil(self.registration.showNotification(d.title || 'Freight', {
    body: d.body || '', tag: d.tag || undefined, data: {url: d.url || '/d/today'},
    icon: '/static/icons/icon-192.png', badge: '/static/icons/icon-192.png'
  }));
});

self.addEventListener('notificationclick', function (e) {
  e.notification.close();
  var url = (e.notification.data && e.notification.data.url) || '/d/today';
  e.waitUntil(self.clients.matchAll({type: 'window', includeUncontrolled: true}).then(function (ws) {
    for (var i = 0; i < ws.length; i++) {
      var w = ws[i];
      if (new URL(w.url).origin === location.origin && 'focus' in w) {
        return w.focus().then(function (f) { return (f && f.navigate) ? f.navigate(url) : self.clients.openWindow(url); });
      }
    }
    return self.clients.openWindow(url);
  }));
});
