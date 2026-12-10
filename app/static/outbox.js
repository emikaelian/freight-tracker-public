/* v5.2 driver app outbox: a BOL / document that couldn't be sent (no signal) waits on the phone (IndexedDB) and is
   sent by itself when the app is open and online again. Each send has its own id (ref), so the server never saves it twice. */
(function () {
  'use strict';
  var DB = 'ft-outbox', STORE = 'sends';
  function open() {
    return new Promise(function (res, rej) {
      if (!window.indexedDB) { rej(new Error('no storage')); return; }
      var r = indexedDB.open(DB, 1);
      r.onupgradeneeded = function () { r.result.createObjectStore(STORE, {keyPath: 'ref'}); };
      r.onsuccess = function () { res(r.result); };
      r.onerror = function () { rej(r.error); };
    });
  }
  function tx(mode, fn) {
    return open().then(function (db) {
      return new Promise(function (res, rej) {
        var t = db.transaction(STORE, mode), st = t.objectStore(STORE), out = fn(st);
        t.oncomplete = function () { res(out && out.result !== undefined ? out.result : out); };
        t.onerror = function () { rej(t.error); };
      });
    });
  }
  function all() { return tx('readonly', function (st) { return st.getAll(); }).catch(function () { return []; }); }
  function put(item) { return tx('readwrite', function (st) { st.put(item); }); }
  function del(ref) { return tx('readwrite', function (st) { st.delete(ref); }); }

  // one send: fields {name: value} + files [{name, blob}] -> {ok} / {keep: reason} / {drop: message}
  function post(item) {
    var fd = new FormData();
    Object.keys(item.fields || {}).forEach(function (k) { fd.append(k, item.fields[k]); });
    (item.files || []).forEach(function (f) { fd.append('pages', f.blob, f.name); });
    return fetch(item.url, {method: 'POST', body: fd, credentials: 'same-origin', headers: {'Accept': 'application/json'}})
      .then(function (r) {
        if (r.redirected && /\/d\/login/.test(r.url)) return {keep: 'signin'};
        var ct = r.headers.get('content-type') || '';
        if (ct.indexOf('json') < 0) return {keep: r.status >= 500 ? 'server' : 'signin'};
        return r.json().then(function (j) {
          if (r.ok && j.ok) return {ok: true};
          if (r.status === 401) return {keep: 'signin'};
          if (r.status >= 500) return {keep: 'server'};
          return {drop: j.error || 'It was refused.'};
        });
      })
      .catch(function () { return {keep: 'offline'}; });
  }

  var busy = false;
  function flush() {
    if (busy) return Promise.resolve();
    busy = true;
    return all().then(function (items) {
      return items.reduce(function (p, it) {
        return p.then(function () {
          if (it.err) return;                       // refused before: shown with Delete, not retried
          return post(it).then(function (res) {
            if (res.ok) return del(it.ref);
            if (res.drop) { it.err = res.drop; return put(it); }
            it.why = res.keep;
          });
        });
      }, Promise.resolve());
    }).then(show, show).then(function () { busy = false; }, function () { busy = false; });
  }

  function show() {
    return all().then(function (items) {
      var box = document.getElementById('dapp-outbox');
      if (!box) return;
      if (!items.length) { box.hidden = true; box.innerHTML = ''; return; }
      var bad = items.filter(function (i) { return i.err; }), wait = items.length - bad.length;
      var signin = items.some(function (i) { return i.why === 'signin'; });
      var html = '';
      if (wait) {
        html += '<div class="dapp-ob-row"><span>📶 <strong>' + wait + ' waiting to send</strong> · ' +
          (signin ? 'sign in again to send' : 'they go by themselves when you have signal') + '</span>' +
          '<button type="button" class="dapp-ob-btn" data-ob-send>Send now</button></div>';
      }
      bad.forEach(function (i) {
        html += '<div class="dapp-ob-row bad"><span><strong>' + esc(i.label || 'A scan') + '</strong> wasn\'t accepted: ' + esc(i.err) +
          '</span><button type="button" class="dapp-ob-btn" data-ob-del="' + esc(i.ref) + '">Delete</button></div>';
      });
      box.innerHTML = html;
      box.hidden = false;
    });
  }
  function esc(s) { return String(s).replace(/[&<>"']/g, function (c) { return {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]; }); }

  document.addEventListener('click', function (e) {
    var b = e.target.closest && e.target.closest('[data-ob-send], [data-ob-del]');
    if (!b) return;
    if (b.hasAttribute('data-ob-del')) { del(b.getAttribute('data-ob-del')).then(show); return; }
    b.disabled = true; b.textContent = 'Sending…';
    flush().then(function () { location.reload(); });
  });
  window.addEventListener('online', flush);
  document.addEventListener('visibilitychange', function () { if (document.visibilityState === 'visible') flush(); });
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', flush); else flush();

  window.FTOutbox = {put: put, post: post, flush: flush, all: all, show: show};
})();
