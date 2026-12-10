/* v5.3.0 driver app notifications (Web Push). The server can't read what the phone does, so the app tells it: how it was
   opened (Home Screen / browser), which phone, whether notifications are allowed. iPhone: notifications only work when the
   app is opened from the Home Screen icon - in Safari the app shows how to add it instead of the button. */
(function () {
  var body = document.body;
  if (!body || !body.classList.contains('dapp')) return;
  var viewAs = !!document.querySelector('.dapp-viewas');
  var ua = navigator.userAgent || '';
  var ios = /iPhone|iPad|iPod/.test(ua) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
  var android = /Android/.test(ua);
  var platform = ios ? 'iPhone' : (android ? 'Android' : 'Computer');
  var standalone = (window.matchMedia && window.matchMedia('(display-mode: standalone)').matches) || navigator.standalone === true;
  var supported = 'serviceWorker' in navigator && 'PushManager' in window && 'Notification' in window && window.isSecureContext;
  var perm = supported ? Notification.permission : 'unsupported';
  var DISMISS = 'ft-push-offer-dismissed';

  function post(url, data) {
    return fetch(url, {method: 'POST', credentials: 'same-origin', headers: {'Content-Type': 'application/json'},
                       body: JSON.stringify(data || {})}).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (j) {
        if (!r.ok) throw new Error(j.error || ('Something went wrong (' + r.status + ')'));
        return j;
      });
    });
  }
  function reg() {
    return navigator.serviceWorker.register('/sw.js', {scope: '/'}).then(function () { return navigator.serviceWorker.ready; });
  }
  function current() {
    if (!supported) return Promise.resolve(null);
    return reg().then(function (r) { return r.pushManager.getSubscription(); }).catch(function () { return null; });
  }
  function key(s) {
    var pad = '='.repeat((4 - s.length % 4) % 4), b = atob((s + pad).replace(/-/g, '+').replace(/_/g, '/'));
    var out = new Uint8Array(b.length);
    for (var i = 0; i < b.length; i++) out[i] = b.charCodeAt(i);
    return out;
  }
  function stateOf(sub) {
    if (ios && !standalone) return 'homescreen';
    if (!supported) return 'unsupported';
    if (sub && perm === 'granted') return 'on';
    if (perm === 'denied') return 'blocked';
    return 'off';
  }
  function show(st) {
    document.querySelectorAll('[data-push-state]').forEach(function (el) {
      el.hidden = el.getAttribute('data-push-state').split(' ').indexOf(st) < 0;
    });
  }
  function msg(t, bad) {
    document.querySelectorAll('[data-push-msg]').forEach(function (el) { el.textContent = t || ''; el.hidden = !t; el.classList.toggle('bad', !!bad); });
  }
  function report() {
    if (viewAs) return Promise.resolve({});
    return post('/d/push/state', {mode: standalone ? 'home' : 'browser', platform: platform, perm: perm}).catch(function () { return {}; });
  }

  function turnOn() {
    msg('');
    if (!supported) { show(stateOf(null)); return; }
    // iPhone: the permission question must come straight from the tap
    Notification.requestPermission().then(function (p) {
      perm = p;
      if (p !== 'granted') {
        report();
        show(stateOf(null));
        throw new Error(p === 'denied' ? '' : 'Tap "Allow" when the phone asks.');
      }
      return fetch('/d/push/key', {credentials: 'same-origin'}).then(function (r) { return r.json(); });
    }).then(function (k) {
      return reg().then(function (r) { return r.pushManager.subscribe({userVisibleOnly: true, applicationServerKey: key(k.key)}); });
    }).then(function (sub) {
      return post('/d/push/subscribe', {sub: sub.toJSON(), platform: platform});
    }).then(function () {
      report();
      if (document.querySelector('[data-push-reload]')) location.reload();
      else { show('on'); msg('Notifications are on ✓'); }
    }).catch(function (e) { if (e && e.message) msg(e.message, true); });
  }

  document.addEventListener('click', function (e) {
    var t = e.target.closest && e.target.closest('[data-push-turn-on], [data-push-test], [data-push-dismiss]');
    if (!t || viewAs) return;
    if (t.hasAttribute('data-push-turn-on')) { e.preventDefault(); turnOn(); }
    else if (t.hasAttribute('data-push-test')) {
      e.preventDefault(); msg('Sending…');
      post('/d/push/test').then(function () { msg('Sent - it shows on this phone in a few seconds.'); })
        .catch(function (x) { msg(x.message, true); });
    } else if (t.hasAttribute('data-push-dismiss')) {
      try { localStorage.setItem(DISMISS, '1'); } catch (x) { /* private mode */ }
      var box = t.closest('[data-push-offer]');
      if (box) box.hidden = true;
    }
  });

  current().then(function (sub) {
    var st = stateOf(sub);
    show(st);
    report().then(function (r) {
      var offer = document.querySelector('[data-push-offer]');
      if (!offer) return;
      var dismissed = false;
      try { dismissed = localStorage.getItem(DISMISS) === '1'; } catch (x) { /* private mode */ }
      // the Today card: once (or again when the office pressed "Remind him"); in Safari on iPhone: the Home Screen steps
      offer.hidden = viewAs || !((st === 'off' && (!dismissed || (r && r.remind))) || st === 'homescreen');
    });
  });
})();
