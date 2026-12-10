/* v5.3.9: page scripts that look at the page's own boxes run again after a button swaps the page in place
 * (window.ftPage.add(fn): fn(signal) runs now and after every swap; listeners on document get {signal: signal} so the
 * old ones go away). */
window.ftPage = (function () {
  var fns = [], ctl = null;
  return {
    add: function (fn) { fns.push(fn); },
    run: function () {
      if (ctl) ctl.abort();
      ctl = window.AbortController ? new AbortController() : null;
      var sig = ctl ? ctl.signal : undefined;
      fns.forEach(function (fn) { try { fn(sig); } catch (e) { if (window.console) console.error(e); } });
    }
  };
})();

/* Freight Tracker v4: live updates + small helpers.
 * The server sends an event on /events whenever data changes; every part of the page marked
 * id="live" (and the menu badges) then reloads itself in place, without a full page refresh.
 */
(function () {
  'use strict';

  // Don't refresh while you are typing, choosing in a list, or have ticked boxes in the live area.
  window.ftIdle = function () {
    var live = document.getElementById('live');
    if (!live) return false;
    var a = document.activeElement;
    if (a && live.contains(a) && /^(INPUT|SELECT|TEXTAREA)$/.test(a.tagName) && !(a.form && a.form.dataset.sending)) return false;
    if (live.querySelector('input[type=checkbox][name=load_id]:checked')) return false;
    if (live.querySelector('.sa-on')) return false;   // v4.6.6: picking loads to send - keep the ticks
    if (live.querySelector('details[open].keep-open')) return false;
    if (live.querySelector('tr.row-panel:not([hidden])')) return false;     // v5.3.13: a panel under a row is open (Unassigned…)
    if (live.querySelector('details.row-menu[open]')) return false;         // v5.3.13: a ⋮ menu is open (a refresh would close it)
    // a split form, a pickup confirm or a search list is open: wait until it is closed
    // (a form that was just sent doesn't count: the refresh after it has to go through)
    if (live.querySelector('.split-form:not([hidden]):not([data-sending]), .pickup-confirm:not([hidden]):not([data-sending]), .empty-form:not([hidden]):not([data-sending]), .away-form:not([hidden]):not([data-sending]), .loc-form:not([hidden]):not([data-sending]), .park-form:not([hidden]):not([data-sending])')) return false;
    if (document.querySelector('.combo-pop:not([hidden])')) return false;
    if (a && a.id === 'gsearch') return false;            // v4.8.6: typing in the search box - refresh after
    return true;
  };

  // v5.3.20: at most one refresh every few seconds (a burst of changes = one refresh), and a refresh that was held back
  // (a list, ⋮ menu or panel was open) comes as soon as it's closed
  var timer = null, lastRefresh = 0, held = false, GAP = 2500;
  function refreshSoon(delay) {
    clearTimeout(timer);
    var wait = Math.max(delay || 400, lastRefresh + GAP - Date.now());
    timer = setTimeout(function () {
      lastRefresh = Date.now();
      var live = document.getElementById('live');
      if (live && !window.ftIdle()) held = true;
      if (window.htmx) htmx.trigger(document.body, 'refresh');
      // v5.3.12: the live part brings the menu numbers along; a page without one (Settlements, Factoring, BOLs…) or one
      // that waits (you're typing) asks for the menu by itself
      if (!live || !window.ftIdle()) refreshNav();
    }, wait);
  }
  window.ftRefreshSoon = refreshSoon;
  setInterval(function () {
    if (held && document.getElementById('live') && window.ftIdle()) { held = false; refreshSoon(0); }
  }, 800);
  // v5.3.21 (owner): a live refresh changes ONLY what changed. The page keeps the last server copy of #live (taken before
  // the page's scripts touch it: pickers, opened panels); a refresh compares the new server copy with that one, and every
  // part whose server HTML is the same is not touched at all - a driver picked but not sent yet, an open list, the
  // scroll, an open row all stay. A changed part is replaced (only that part), a new row is put in, a gone row taken out.
  // When the page doesn't line up with the copy (a script rebuilt a part), that part is replaced whole, as before.
  var snap = null, pending = null, touched = [];
  function serverCopy(html) { var t = document.createElement('template'); t.innerHTML = html; return t.content.firstElementChild; }
  function takeSnap() {
    var l = document.getElementById('live');
    snap = l ? { el: l, html: serverCopy(l.outerHTML) } : null;
  }
  window.ftLiveSnap = takeSnap;
  takeSnap();                                   // app.js runs before the pickers are built (DOMContentLoaded)
  function ownText(el) {
    var t = '';
    for (var n = el.firstChild; n; n = n.nextSibling) if (n.nodeType === 3) t += n.nodeValue;
    return t.replace(/\s+/g, ' ').trim();          // the spaces between rows don't count (a row taken out leaves more)
  }
  function keyOf(el) { return el.id || el.getAttribute('data-key') || ''; }
  function kidsOf(el) { return Array.prototype.slice.call(el.children); }
  function putIn(nS) { var n = document.importNode(nS, true); touched.push(n); return n; }
  function swapOne(live, nS) { var n = putIn(nS); live.replaceWith(n); return n; }
  function attrsTo(live, oS, nS) {
    Array.prototype.forEach.call(nS.attributes, function (a) { if (oS.getAttribute(a.name) !== a.value) live.setAttribute(a.name, a.value); });
    Array.prototype.forEach.call(oS.attributes, function (a) { if (!nS.hasAttribute(a.name)) live.removeAttribute(a.name); });
  }
  function firstPick(sel) { var o = sel.querySelector('option[selected]') || sel.querySelector('option'); return o ? o.value : ''; }
  // a dropdown whose choices changed on the server (drivers who need a load go first…): the choices are put in, a choice
  // you made and haven't sent stays (when it's still there), the picker shows it
  function patchSelect(live, oS, nS) {
    var mine = live.value, picked = mine !== firstPick(oS);
    attrsTo(live, oS, nS);
    live.innerHTML = nS.innerHTML;
    if (picked && Array.prototype.some.call(live.options, function (o) { return o.value === mine; })) live.value = mine;
    var c = live.closest('.combo-sel');
    if (c) selSync(c);
    return live;
  }
  // the page's element for a server one: a dropdown made into a picker sits inside its .combo-sel box
  function inPage(e, o) { return (o.tagName === 'SELECT' && e.classList.contains('combo-sel')) ? e.querySelector('select.sel-native') || e : e; }
  function patch(live, oS, nS) {
    if (oS.outerHTML === nS.outerHTML) return live;                       // same on the server: not touched
    if (live.tagName === 'SELECT' && oS.tagName === 'SELECT' && nS.tagName === 'SELECT') return patchSelect(live, oS, nS);
    if (live.tagName !== nS.tagName || oS.tagName !== nS.tagName || ownText(oS) !== ownText(nS)) return swapOne(live, nS);
    var box = kidsOf(live), ok = kidsOf(oS), nk = kidsOf(nS);
    var lk = box.length === ok.length ? box.map(function (e, i) { return inPage(e, ok[i]); }) : box;
    if (lk.length !== ok.length || lk.some(function (e, i) { return e.tagName !== ok[i].tagName || keyOf(e) !== keyOf(ok[i]); })) {
      return swapOne(live, nS);                                           // a script rebuilt it: the whole part, as before
    }
    attrsTo(live, oS, nS);
    var byKey = {}, used = [], cur = 0;
    ok.forEach(function (e, i) { var k = keyOf(e); if (k && !(k in byKey)) byKey[k] = i; });
    var plan = nk.map(function (n) {
      var k = keyOf(n), m = -1;
      if (k) { if (k in byKey && !used[byKey[k]]) m = byKey[k]; }
      else {
        var h = n.outerHTML;
        for (var i = cur; i < ok.length; i++) if (!used[i] && !keyOf(ok[i]) && ok[i].outerHTML === h) { m = i; break; }
        if (m < 0 && cur < ok.length && !used[cur] && !keyOf(ok[cur]) && ok[cur].tagName === n.tagName) m = cur;
      }
      if (m >= 0) { used[m] = true; cur = m + 1; }
      return [n, m];
    });
    var out = plan.map(function (p) {
      if (p[1] < 0) return putIn(p[0]);
      var r = patch(lk[p[1]], ok[p[1]], p[0]);
      return r === lk[p[1]] ? box[p[1]] : r;                              // a picker: its box moves, not the select
    });
    box.forEach(function (e, i) { if (!used[i]) e.remove(); });
    var prev = null;
    out.forEach(function (el) {
      var here = prev ? prev.nextElementSibling : live.firstElementChild;
      if (here !== el) live.insertBefore(el, prev ? prev.nextSibling : live.firstChild);
      prev = el;
    });
    return live;
  }
  window.ftLivePatch = function (live, oS, nS) { touched = []; var top = patch(live, oS, nS); return { top: top, touched: touched }; };
  function navFrom(doc) {                        // the menu numbers that came with the refresh (pills only)
    ['side-badges', 'nav-badges'].forEach(function (id) {
      var mine = document.getElementById(id), fresh = doc.getElementById(id);
      if (!mine || !fresh) return;
      mine.querySelectorAll('a[href]').forEach(function (a) {
        var b = fresh.querySelector('a[href="' + a.getAttribute('href') + '"]');
        if (!b) return;
        var p = a.querySelector('.pill'), q = b.querySelector('.pill');
        if (q) { q = document.importNode(q, true); if (p) p.replaceWith(q); else a.appendChild(q); }
        else if (p) p.remove();
      });
    });
  }
  // a refresh that was already on its way when you opened a list / ⋮ menu / panel doesn't land on it (5.3.20)
  document.addEventListener('htmx:beforeSwap', function (e) {
    var d = e.detail || {};
    if (d.ftSoft || d.ftMorph || !d.elt || d.elt.id !== 'live') return;
    if (!window.ftIdle()) { d.shouldSwap = false; held = true; return; }
    if (!d.shouldSwap || typeof d.serverResponse !== 'string') return;
    var doc, nl;
    try { doc = new DOMParser().parseFromString(d.serverResponse, 'text/html'); nl = doc.getElementById('live'); } catch (x) { return; }
    if (!nl) return;
    var live = document.getElementById('live');
    if (!snap || snap.el !== live || !live || !live.isConnected) { pending = nl; return; }   // no copy yet: the whole part
    d.shouldSwap = false;
    touched = [];
    var top;
    try { top = patch(live, snap.html, nl); } catch (x) { pending = nl; d.shouldSwap = true; return; }
    snap = { el: top, html: nl };
    navFrom(doc);
    if (!touched.length) return;
    touched.forEach(function (n) { if (window.htmx && n.isConnected) htmx.process(n); });
    try {
      top.dispatchEvent(new CustomEvent('htmx:afterSwap', { bubbles: true, detail: { target: top, elt: top, ftMorph: true } }));
    } catch (x) { /* old browser */ }
  }, true);
  document.addEventListener('htmx:afterSwap', function (e) {
    var d = e.detail || {};
    if (pending && !d.ftMorph && !d.ftSoft) {
      var l = document.getElementById('live');
      if (l) snap = { el: l, html: pending };
      pending = null;
    }
  }, true);
  // v5.3.12: only the numbers (pills) of the menu items are put in place - what is highlighted and the search box stay
  var navBusy = false;
  function refreshNav() {
    if (navBusy || !window.fetch) return;
    navBusy = true;
    fetch('/nav', { credentials: 'same-origin', cache: 'no-store' })
      .then(function (r) { return r.ok ? r.text() : null; })
      .then(function (h) {
        if (!h) return;
        var doc = new DOMParser().parseFromString(h, 'text/html');
        ['side-badges', 'nav-badges'].forEach(function (id) {
          var mine = document.getElementById(id), fresh = doc.getElementById(id);
          if (!mine || !fresh) return;
          mine.querySelectorAll('a[href]').forEach(function (a) {
            var b = fresh.querySelector('a[href="' + a.getAttribute('href') + '"]');
            if (!b) return;
            var p = a.querySelector('.pill'), q = b.querySelector('.pill');
            if (q) { q = document.importNode(q, true); if (p) p.replaceWith(q); else a.appendChild(q); }
            else if (p) p.remove();
          });
        });
      })
      .catch(function () { /* offline: next change */ })
      .then(function () { navBusy = false; });
  }
  window.ftRefreshNav = refreshNav;

  function connect() {
    if (!window.EventSource || document.body.dataset.live !== '1') return;   // LIVE_UPDATES off in .env
    var dot = document.getElementById('live-dot');
    var es = new EventSource('/events');
    es.addEventListener('open', function () { if (dot) dot.classList.add('on'); });
    es.addEventListener('change', function (e) {
      try { document.dispatchEvent(new CustomEvent('ft-change', { detail: e.data || '' })); } catch (x) { /* old browser */ }
      refreshSoon(500);
    });
    es.addEventListener('error', function () { if (dot) dot.classList.remove('on'); });   // the browser reconnects by itself
  }

  // Toast messages sent by the server after a button press (HX-Trigger: {"toast": "..."}).
  function toast(msg, kind) {
    var box = document.getElementById('toasts');
    if (!box || !msg) return;
    var el = document.createElement('div');
    el.className = 'toast ' + (kind || 'ok');
    el.textContent = msg;
    box.appendChild(el);
    var stay = kind === 'error' ? 10000 : (kind === 'warn' ? 6000 : 3500);   // problems stay long enough to read
    el.addEventListener('click', function () { el.remove(); });
    setTimeout(function () { el.classList.add('out'); }, stay);
    setTimeout(function () { el.remove(); }, stay + 500);
  }
  window.ftToast = toast;

  // ---- smooth open / close (skipped when the computer asks for less motion)
  var calm = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  var EASE = 'cubic-bezier(.2,.7,.2,1)';
  function grow(el) {
    if (calm || !el || !el.animate) return;
    var h = el.scrollHeight;
    el.style.overflow = 'hidden';
    var a = el.animate([{ height: '0px', opacity: 0 }, { height: h + 'px', opacity: 1 }], { duration: 300, easing: EASE });
    a.onfinish = a.oncancel = function () { el.style.overflow = ''; };
  }
  function shrink(el, then) {
    if (calm || !el || !el.animate) { then(); return; }
    var h = el.offsetHeight;
    el.style.overflow = 'hidden';
    var a = el.animate([{ height: h + 'px', opacity: 1 }, { height: '0px', opacity: 0 }], { duration: 220, easing: 'cubic-bezier(.4,0,.6,1)' });
    a.onfinish = function () { el.style.overflow = ''; then(); };
  }
  function slideIn(el) {
    if (calm || !el || !el.animate) return;
    el.animate([{ opacity: 0, transform: 'translateX(-10px)' }, { opacity: 1, transform: 'none' }], { duration: 240, easing: 'ease-out' });
  }
  window.ftGrow = grow;

  // ---- search pickers (.combo): a button that opens a search box + a list; the choice goes into a hidden input
  function comboPop(c) { return c.querySelector('.combo-pop'); }
  function place(c) {
    var p = comboPop(c), r = c.querySelector('.combo-btn').getBoundingClientRect();
    // v4.9.2: a dropdown's list is as wide as its box - wider when its choices have a grey line or a tag
    var minW = !c.classList.contains('combo-sel') ? 380 : c.dataset.rich ? 340 : 200;
    var w = Math.min(Math.max(r.width, minW), window.innerWidth - 16), left = Math.min(r.left, window.innerWidth - w - 8);
    p.style.width = w + 'px'; p.style.left = Math.max(8, left) + 'px';
    var below = window.innerHeight - r.bottom;
    if (below < 320 && r.top > below) { p.style.top = ''; p.style.bottom = (window.innerHeight - r.top + 4) + 'px'; }
    else { p.style.bottom = ''; p.style.top = (r.bottom + 4) + 'px'; }
  }
  function fill(c) {
    var list = c.querySelector('.combo-list');
    if (c.classList.contains('combo-sel')) { selFill(c); return; }     // v4.9.2: built fresh from its <select> each time
    if (list.dataset.filled) return;
    var t = document.getElementById('combo-' + c.dataset.source);
    if (t) list.insertBefore(t.content.cloneNode(true), list.querySelector('.combo-none'));
    var v = c.querySelector('input[type=hidden]').value;
    list.querySelectorAll('.combo-opt').forEach(function (o) { o.setAttribute('aria-selected', o.dataset.value === v ? 'true' : 'false'); });
    list.dataset.filled = '1';
  }
  function filter(c) {
    var q = c.querySelector('.combo-q').value.trim().toLowerCase(), n = 0;
    c.querySelectorAll('.combo-opt').forEach(function (o) {
      var on = !q || (o.dataset.search || '').indexOf(q) >= 0;
      o.hidden = !on; if (on) n++;
    });
    c.querySelector('.combo-none').hidden = n > 0;
  }
  function closeCombo(c, focusBtn) {
    var p = comboPop(c);
    if (!p || p.hidden) return;
    p.hidden = true;
    c.querySelector('.combo-btn').setAttribute('aria-expanded', 'false');
    if (focusBtn) c.querySelector('.combo-btn').focus();
  }
  function closeAllCombos(except) {
    document.querySelectorAll('.combo').forEach(function (c) { if (c !== except) closeCombo(c); });
  }
  function openCombo(c) {
    closeAllCombos(c);
    fill(c);
    var p = comboPop(c), q = c.querySelector('.combo-q');
    q.value = ''; filter(c);
    p.hidden = false; place(c);
    c.querySelector('.combo-btn').setAttribute('aria-expanded', 'true');
    if (!calm && p.animate) p.animate([{ opacity: 0, transform: 'translateY(-4px)' }, { opacity: 1, transform: 'none' }], { duration: 150, easing: 'ease-out' });
    var on = c.querySelector('.combo-opt[aria-selected="true"]');
    if (on) on.scrollIntoView({ block: 'nearest' });                  // the chosen one is in view
    if (!q.hidden) { q.focus(); return; }
    // a short list (no search box): the chosen one gets the focus
    on = on || c.querySelector('.combo-opt');
    if (on) on.focus({ preventScroll: true });
  }
  function pick(c, o) {
    if (c.classList.contains('combo-sel')) { selPick(c, o); return; }
    c.querySelector('input[type=hidden]').value = o.dataset.value;
    c.querySelectorAll('.combo-opt').forEach(function (x) { x.setAttribute('aria-selected', x === o ? 'true' : 'false'); });
    var txt = o.querySelector('.o-txt');
    c.querySelector('.combo-val').innerHTML = '';
    var strong = document.createElement('strong'); strong.textContent = txt.querySelector('strong').textContent;
    var sub = document.createElement('span'); sub.className = 'sub'; sub.textContent = ' ' + txt.querySelector('.sub').textContent;
    c.querySelector('.combo-val').append(strong, sub);
    c.querySelector('.combo-btn').title = (strong.textContent + sub.textContent).trim();   // v5.3.14: all of it on hover
    c.classList.remove('invalid');
    closeCombo(c, true);
    var f = c.closest('form');
    if (c.dataset.autosubmit && f) { if (f.requestSubmit) f.requestSubmit(); else f.submit(); }
  }

  // ---- v4.9.2 board BS: every <select> opens the picker list (a search box when it has more than 7 choices).
  // The real <select> stays inside (hidden) and keeps the value, so forms, filters, data-autosubmit and onchange work as
  // before. <option data-sub="grey line" data-tag="Paid" data-tone="ok|amber|gray|blue"> adds the second line and the tag;
  // driver / truck dropdowns get theirs from /pickers.json. <select data-native> stays the browser's own.
  var SEL_SEARCH = 7, selInfo = null, selInfoAsked = false, measure = null;
  var CHEV = '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 9l6 6 6-6"/></svg>';
  function selKind(sel) {
    var n = sel.name || '';
    return /^(driver|driver_id)$/.test(n) ? 'drivers' : /^truck_id$/.test(n) ? 'trucks' : '';
  }
  function selAskInfo() {
    if (selInfoAsked) return;
    selInfoAsked = true;
    fetch('/pickers.json', { credentials: 'same-origin' }).then(function (r) { return r.ok ? r.json() : null; })
      .then(function (j) { selInfo = j || {}; }).catch(function () { selInfo = {}; });
  }
  function selText(sel) {
    var o = sel.options[sel.selectedIndex];
    return o ? o.textContent.trim() : '';
  }
  function selWidth(sel) {
    // as wide as its longest choice, like the browser's own dropdown
    try {
      measure = measure || document.createElement('canvas').getContext('2d');
      measure.font = '400 ' + (window.innerWidth <= 700 ? 16 : 14) + 'px ' + getComputedStyle(document.body).fontFamily;
      var w = 0;
      for (var i = 0; i < sel.options.length; i++) w = Math.max(w, measure.measureText(sel.options[i].textContent.trim()).width);
      return Math.ceil(w) + 44;
    } catch (e) { return 120; }
  }
  function selSync(c) {
    var sel = c.querySelector('select.sel-native'), b = c.querySelector('.combo-btn');
    if (!sel) return;
    c.querySelector('.combo-val').textContent = selText(sel);
    b.disabled = sel.disabled;
    c.hidden = sel.hidden;
    c.classList.toggle('preloaded', sel.classList.contains('preloaded'));
  }
  function selFill(c) {
    var sel = c.querySelector('select.sel-native'), list = c.querySelector('.combo-list'), none = list.querySelector('.combo-none');
    list.querySelectorAll('.combo-opt').forEach(function (o) { o.remove(); });
    var info = (selInfo && selInfo[selKind(sel)]) || {}, rich = false;
    Array.prototype.forEach.call(sel.options, function (op, i) {
      if (op.hidden) return;
      var x = info[op.value] || {}, sub = op.getAttribute('data-sub') || x.sub || '', tag = op.getAttribute('data-tag') || x.tag || '';
      var tone = op.getAttribute('data-tone') || x.tone || 'gray';
      var b = document.createElement('button');
      b.type = 'button'; b.className = 'combo-opt'; b.setAttribute('role', 'option');
      b.dataset.value = op.value; b.dataset.index = i; b.disabled = op.disabled;
      b.dataset.search = (op.textContent + ' ' + sub + ' ' + tag).toLowerCase();
      b.setAttribute('aria-selected', i === sel.selectedIndex ? 'true' : 'false');
      var t = document.createElement('span'); t.className = 'o-txt';
      var st = document.createElement('strong'); st.textContent = op.textContent.trim(); t.appendChild(st);
      if (sub) { var sp = document.createElement('span'); sp.className = 'sub'; sp.textContent = sub; t.appendChild(sp); }
      if (sub || tag) rich = true;
      b.appendChild(t);
      if (tag) { var tg = document.createElement('span'); tg.className = 'o-tag ' + tone; tg.textContent = tag; b.appendChild(tg); }
      list.insertBefore(b, none);
    });
    if (rich) c.dataset.rich = '1'; else delete c.dataset.rich;
  }
  function selPick(c, o) {
    var sel = c.querySelector('select.sel-native'), i = +o.dataset.index;
    closeCombo(c, true);
    c.classList.remove('invalid');
    if (sel.selectedIndex === i) return;
    sel.selectedIndex = i;
    selSync(c);
    sel.dispatchEvent(new Event('input', { bubbles: true }));
    sel.dispatchEvent(new Event('change', { bubbles: true }));
  }
  function enhanceSelect(sel) {
    if (sel.dataset.picker || sel.multiple || sel.hasAttribute('data-native') || (sel.size && sel.size > 1) || sel.closest('.combo')) return;
    sel.dataset.picker = '1';
    var c = document.createElement('div');
    c.className = 'combo combo-sel';
    c.style.setProperty('--sel-w', selWidth(sel) + 'px');
    var label = sel.getAttribute('aria-label') || '';
    if (!label && sel.labels && sel.labels[0]) {          // the label's own words, not the choices inside it
      Array.prototype.forEach.call(sel.labels[0].childNodes, function (n) { if (n.nodeType === 3) label += n.textContent; });
      label = label.trim();
    }
    label = label || sel.name;
    c.innerHTML = '<button type="button" class="combo-btn" aria-haspopup="listbox" aria-expanded="false"><span class="combo-val"></span>' + CHEV + '</button>' +
      '<div class="combo-pop" hidden><input type="search" class="combo-q" autocomplete="off"><div class="combo-list" role="listbox"><p class="combo-none" hidden>Nothing matches</p></div></div>';
    var b = c.querySelector('.combo-btn'), q = c.querySelector('.combo-q');
    b.setAttribute('aria-label', label);
    c.querySelector('.combo-list').setAttribute('aria-label', label);
    var many = sel.options.length > SEL_SEARCH;
    q.hidden = !many;
    q.placeholder = selKind(sel) === 'drivers' ? 'Search driver or truck #…' : selKind(sel) === 'trucks' ? 'Search truck #…' : 'Search…';
    q.setAttribute('aria-label', q.placeholder);
    q.setAttribute('form', 'ft-no-form');                 // not sent with the form, Enter in it doesn't send the form
    sel.parentNode.insertBefore(c, sel);
    c.insertBefore(sel, c.querySelector('.combo-pop'));
    sel.classList.add('sel-native');
    sel.tabIndex = -1;
    sel.setAttribute('aria-hidden', 'true');
    if (sel.id) { b.id = 'pk-' + sel.id; }
    selSync(c);
    if (selKind(sel)) selAskInfo();
  }
  function enhanceAll(root) {
    if (!root || !root.querySelectorAll) return;
    if (root.matches && root.matches('select')) enhanceSelect(root);
    root.querySelectorAll('select').forEach(enhanceSelect);
  }
  window.ftPickers = enhanceAll;

  document.addEventListener('DOMContentLoaded', function () {
    enhanceAll(document.body);
    // pages that redraw parts of themselves (live refresh, panels): new dropdowns get the picker too;
    // a dropdown switched off / hidden by its page (Deduction / Bonus kind…) does the same to its picker
    new MutationObserver(function (muts) {
      muts.forEach(function (m) {
        if (m.type === 'childList') m.addedNodes.forEach(function (n) { if (n.nodeType === 1) enhanceAll(n); });
        else if (m.target.matches && m.target.matches('select.sel-native')) selSync(m.target.closest('.combo-sel'));
      });
    }).observe(document.body, { childList: true, subtree: true, attributes: true, attributeFilter: ['disabled', 'hidden', 'class'] });
    // the picker's own search box is not part of the page's form: its typing never sends or changes a form
    document.addEventListener('change', function (e) {
      if (e.target.matches && e.target.matches('.combo-q')) e.stopPropagation();
    }, true);
    // the value changed some other way (a script, a form reset): the box shows it
    document.body.addEventListener('change', function (e) {
      if (e.target.matches && e.target.matches('select.sel-native')) selSync(e.target.closest('.combo-sel'));
    }, true);
    document.addEventListener('reset', function (e) {
      setTimeout(function () { e.target.querySelectorAll('.combo-sel').forEach(selSync); }, 0);
    }, true);
    // a <label for="…"> click or the browser's "fill this in" lands on the hidden select: open the picker instead
    document.addEventListener('focusin', function (e) {
      if (e.target.matches && e.target.matches('select.sel-native')) { var c = e.target.closest('.combo-sel'); if (c) c.querySelector('.combo-btn').focus(); }
    });
    document.addEventListener('invalid', function (e) {
      if (e.target.matches && e.target.matches('select.sel-native')) { var c = e.target.closest('.combo-sel'); if (c) { c.classList.add('invalid'); } }
    }, true);
  });

  document.addEventListener('DOMContentLoaded', function () {
    connect();
    document.body.addEventListener('toast', function (e) {
      var d = e.detail || {};
      toast(d.value || d.msg || (typeof d === 'string' ? d : ''), d.kind);
    });
    // after a button/select inside a live part was used, let the live part refresh again
    // a split / confirm form that is being sent no longer holds back the page refresh
    document.body.addEventListener('htmx:beforeRequest', function (e) {
      var f = e.detail && e.detail.elt;
      if (f && f.matches && f.matches('.split-form, .pickup-confirm, .empty-form, .away-form')) { f.dataset.sending = '1'; closeAllCombos(); }
    });
    document.body.addEventListener('htmx:afterRequest', function (e) {
      var f = e.detail && e.detail.elt;
      if (f && f.dataset && f.dataset.sending) delete f.dataset.sending;
      var a = document.activeElement;
      if (a && e.detail && e.detail.elt && e.detail.elt.contains(a)) a.blur();
    });
    document.body.addEventListener('htmx:responseError', function () {
      toast('That did not work — reload the page and try again.', 'error');
    });
    // Load rows (<details>): only one open at a time, and an open row stays open when the list refreshes.
    document.body.addEventListener('toggle', function (e) {
      var d = e.target;
      if (!(d.matches && d.matches('details.ev') && d.open)) return;
      document.querySelectorAll('details.ev[open]').forEach(function (o) {
        if (o !== d) shrink(o.querySelector('.ev-panel'), function () { o.open = false; });
      });
      if (!window.__ftRestoring) grow(d.querySelector('.ev-panel'));
      window.__ftOpen = d.getAttribute('data-key');
    }, true);
    // closing a row slides it shut instead of snapping
    document.body.addEventListener('click', function (e) {
      var sm = e.target.closest && e.target.closest('details.ev > summary');
      if (!sm || e.target.closest('a')) return;
      var d = sm.parentElement;
      if (!d.open || calm) return;
      e.preventDefault();
      window.__ftOpen = null;
      shrink(d.querySelector('.ev-panel'), function () { d.open = false; });
    });
    // [data-reveal] shows / hides a box (e.g. "Driver picked up trailer…" before a preloaded load is Loaded)
    document.body.addEventListener('click', function (e) {
      var b = e.target.closest && e.target.closest('[data-reveal]');
      if (!b) return;
      var id = b.getAttribute('data-reveal'), box = document.getElementById(id);
      if (!box) return;
      var opener = document.querySelector('.split-btn[data-reveal="' + id + '"]');
      // buttons like "Show history" say what they will do next
      document.querySelectorAll('[data-reveal="' + id + '"][data-open-text]').forEach(function (t) {
        var willOpen = box.hidden;
        t.setAttribute('aria-expanded', willOpen ? 'true' : 'false');
        var sp = t.querySelector('span') || t;
        sp.textContent = willOpen ? t.dataset.openText : t.dataset.closedText;
      });
      if (box.hidden) {
        box.hidden = false;
        if (opener) opener.hidden = true;
        grow(box);
        var i = box.querySelector('input[type=date], input[name=handoff]'); if (i) i.focus();
      } else {
        closeAllCombos();
        shrink(box, function () { box.hidden = true; if (opener) { opener.hidden = false; opener.focus(); } });
      }
    });
    // Week by driver: a bar opens its panel under the driver's line (one at a time).
    // how: 'grow' / 'shrink' (animated), 'swap' (fade the new one in, same lane), or nothing (instant)
    function openBar(bar, on, how) {
      var p = document.getElementById(bar.getAttribute('data-panel'));
      if (!p) return;
      bar.setAttribute('aria-expanded', on ? 'true' : 'false');
      if (on) { p.hidden = false; if (how === 'grow') grow(p); else if (how === 'swap') slideIn(p.firstElementChild); }
      else if (how === 'shrink') shrink(p, function () { if (bar.getAttribute('aria-expanded') !== 'true') p.hidden = true; });
      else p.hidden = true;
    }
    document.body.addEventListener('click', function (e) {
      var bar = e.target.closest && e.target.closest('button.bar[data-panel]');
      if (!bar) return;
      var on = bar.getAttribute('aria-expanded') !== 'true';
      var lane = bar.closest('.lane'), sameLane = false;
      closeAllCombos();
      document.querySelectorAll('button.bar[aria-expanded="true"]').forEach(function (b) {
        if (b === bar) return;
        var same = b.closest('.lane') === lane;
        if (same && on) sameLane = true;
        openBar(b, false, same && on ? '' : 'shrink');
      });
      openBar(bar, on, on ? (sameLane ? 'swap' : 'grow') : 'shrink');
      window.__ftBar = on ? bar.getAttribute('data-key') : null;
    });
    document.body.addEventListener('htmx:beforeSwap', function () {
      var o = document.querySelector('details.ev[open]');
      window.__ftOpen = o ? o.getAttribute('data-key') : null;
    });
    document.body.addEventListener('htmx:afterSwap', function () {
      // a load that was just split (12 -> 12-1) or joined back (12-1 -> 12) stays open
      function sameLoad(sel, key) {
        return document.querySelector(sel + '[data-key="' + key + '"]') ||
               document.querySelector(sel + '[data-key="' + key + '-1"]') ||
               document.querySelector(sel + '[data-key="' + key.replace(/-[12]$/, '') + '"]');
      }
      if (window.__ftOpen) {
        var d = sameLoad('details.ev', window.__ftOpen);
        if (d) { window.__ftRestoring = true; d.open = true; setTimeout(function () { window.__ftRestoring = false; }, 0); }
      }
      if (window.__ftBar) {
        var b = sameLoad('button.bar', window.__ftBar);
        if (b) { openBar(b, true); window.__ftBar = b.getAttribute('data-key'); }
      }
    });
    // Rows that just changed get a short highlight.
    document.body.addEventListener('htmx:afterSwap', function (e) {
      if (e.detail && e.detail.target && e.detail.target.id === 'live') {
        var seen = window.__ftSeen || {};
        e.detail.target.querySelectorAll('[data-sig]').forEach(function (row) {
          var k = row.getAttribute('data-key'), sig = row.getAttribute('data-sig');
          if (seen[k] && seen[k] !== sig) row.classList.add('changed');
          seen[k] = sig;
        });
        window.__ftSeen = seen;
      }
    });
    document.querySelectorAll('[data-sig]').forEach(function (row) {
      (window.__ftSeen = window.__ftSeen || {})[row.getAttribute('data-key')] = row.getAttribute('data-sig');
    });
    // <select data-autosubmit> submits its form when changed (preloaded trailer etc.);
    // a [data-tick-all] checkbox ticks every load on the page.
    document.body.addEventListener('change', function (e) {
      var t = e.target;
      if (t && t.matches && t.matches('.away-form input[name=not_sure]')) {   // "not sure when he's back" clears the date
        var bo = t.form.querySelector('input[name=back_on]');
        if (bo) { bo.disabled = t.checked; if (t.checked) bo.value = ''; }
        return;
      }
      if (t && t.matches && t.matches('[data-tick-all]')) {
        document.querySelectorAll('input[name=load_id]').forEach(function (b) { b.checked = t.checked; });
        return;
      }
      if (t && t.matches && t.matches('select[data-autosubmit], input[type=checkbox][data-autosubmit], input[type=file][data-autosubmit]') && t.form) {
        if (t.form.requestSubmit) t.form.requestSubmit(); else t.form.submit();
      }
      // v4.3.6: a date box with data-autosubmit (shipper list) - only once a full date is picked
      if (t && t.matches && t.matches('input[type=date][data-autosubmit]') && t.form && /^(19|20)\d\d-\d\d-\d\d$/.test(t.value || '')) {
        if (t.form.requestSubmit) t.form.requestSubmit(); else t.form.submit();
      }
    });

    // calendar: a day shows its loads in the side panel (no page reload)
    document.body.addEventListener('click', function (e) {
      var day = e.target.closest && e.target.closest('[data-cal-day]');
      if (!day) return;
      var key = day.getAttribute('data-cal-day');
      document.querySelectorAll('[data-cal-day]').forEach(function (b) {
        var on = b === day; b.classList.toggle('sel', on); b.setAttribute('aria-pressed', on ? 'true' : 'false');
      });
      var panel = document.querySelector('[data-cal-panel="' + key + '"]') || document.querySelector('[data-cal-panel="empty"]');
      document.querySelectorAll('[data-cal-panel]').forEach(function (p) { p.hidden = p !== panel; });
      if (panel && panel.getAttribute('data-cal-panel') === 'empty') {
        var t = document.getElementById('cal-empty-title'); if (t) t.textContent = day.getAttribute('aria-label').split(',')[0];
      }
      if (panel && panel.animate && !calm) panel.animate([{ opacity: 0, transform: 'translateX(8px)' }, { opacity: 1, transform: 'none' }], { duration: 180, easing: 'ease-out' });
      window.__ftCalDay = key;
    });
    document.body.addEventListener('htmx:afterSwap', function () {
      if (!window.__ftCalDay) return;
      var d = document.querySelector('[data-cal-day="' + window.__ftCalDay + '"]');
      if (d) d.click();
    });

    // v4.3 Preloads: a card opens its panel below the days (no page reload)
    function openPre(key, scroll) {
      var panel = document.querySelector('[data-pre-panel="' + key + '"]');
      document.querySelectorAll('[data-pre]').forEach(function (b) {
        var on = b.getAttribute('data-pre') === key && !!panel; b.classList.toggle('sel', on); b.setAttribute('aria-pressed', on ? 'true' : 'false');
      });
      document.querySelectorAll('[data-pre-panel]').forEach(function (p) { p.hidden = p !== panel; });
      if (!panel) return;
      if (scroll) {
        var r = panel.getBoundingClientRect();
        if (r.top < 60 || r.bottom > window.innerHeight) panel.scrollIntoView({ behavior: calm ? 'auto' : 'smooth', block: 'nearest' });
        if (panel.animate && !calm) panel.animate([{ opacity: 0, transform: 'translateY(-6px)' }, { opacity: 1, transform: 'none' }], { duration: 180, easing: 'ease-out' });
      }
      window.__ftPre = key;
    }
    document.body.addEventListener('click', function (e) {
      var c = e.target.closest && e.target.closest('[data-pre]');
      if (!c) return;
      var key = c.getAttribute('data-pre');
      if (window.__ftPre === key && c.classList.contains('sel')) {   // second click closes it
        document.querySelectorAll('[data-pre-panel]').forEach(function (p) { p.hidden = true; });
        c.classList.remove('sel'); c.setAttribute('aria-pressed', 'false'); window.__ftPre = null; return;
      }
      openPre(key, true);
    });
    document.body.addEventListener('htmx:afterSwap', function () { if (window.__ftPre) openPre(window.__ftPre, false); });
    // "Set location": the free-text place only when "Other place…" is chosen
    function locOther(sel) {
      var f = sel.closest('form'), o = f && f.querySelector('.loc-other');
      if (o) o.hidden = sel.value !== 'other';
    }
    document.body.addEventListener('change', function (e) { if (e.target.matches && e.target.matches('[data-loc-place]')) locOther(e.target); });
    document.querySelectorAll('[data-loc-place]').forEach(locOther);
    document.body.addEventListener('htmx:afterSwap', function () { document.querySelectorAll('[data-loc-place]').forEach(locOther); });

    // v4.4.1 Fleet -> Map, full page: markers + search + filters + truck card + list panel + full screen.
    // Everything comes from the list items (.fm-item data-*), which refresh every minute.
    var fmap = null, fmarks = {}, fsel = null, ffilter = 'all';
    function fmItems() { return Array.prototype.slice.call(document.querySelectorAll('.fm-item')); }
    function fmShown(it) {
      var t = it.getAttribute('data-tone');
      if (ffilter === 'all') return t !== 'park' && t !== 'off';
      if (ffilter === 'park') return t === 'park' || t === 'off';
      return t === ffilter;
    }
    // v4.3.4: pins show the truck #, the driver's short name, or both - remembered on this computer
    function fmPinMode() {
      var m = null;
      try { m = window.localStorage.getItem('ftPinMode'); } catch (e) { m = null; }
      if (!m) m = window.__ftPinMode || 'name';
      return (m === 'unit' || m === 'both') ? m : 'name';
    }
    function fmPinButtons() {
      var m = fmPinMode();
      document.querySelectorAll('[data-fm-pins]').forEach(function (b) {
        var on = b.getAttribute('data-fm-pins') === m; b.classList.toggle('on', on); b.setAttribute('aria-pressed', on ? 'true' : 'false');
      });
    }
    document.addEventListener('click', function (e) {
      var b = e.target.closest && e.target.closest('[data-fm-pins]');
      if (!b) return;
      window.__ftPinMode = b.getAttribute('data-fm-pins');
      try { window.localStorage.setItem('ftPinMode', window.__ftPinMode); } catch (err) { /* private window: keep it for this visit */ }
      fmPinButtons(); fleetMap();
    });
    function fleetMap() {
      fmPinButtons();
      var el = document.getElementById('fleet-map');
      if (!el || !window.L) return;
      if (!fmap) {
        fmap = L.map(el, { zoomControl: false });
        L.control.zoom({ position: 'topleft' }).addTo(fmap);
        L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', { maxZoom: 18, attribution: '&copy; OpenStreetMap' }).addTo(fmap);
      }
      Object.keys(fmarks).forEach(function (k) { fmap.removeLayer(fmarks[k]); });
      fmarks = {};
      var pts = [];
      fmItems().forEach(function (it) {
        it.hidden = !fmShown(it);
        var lat = parseFloat(it.getAttribute('data-lat')), lng = parseFloat(it.getAttribute('data-lng'));
        if (isNaN(lat) || isNaN(lng) || it.hidden) return;
        var u = it.getAttribute('data-unit'), tone = it.getAttribute('data-tone') || 'stop';
        var sh = it.getAttribute('data-short') || '', full = it.getAttribute('data-driver') || '';
        var mode = fmPinMode(), txt = (mode === 'unit' || !sh) ? u : (mode === 'name' ? sh : sh + ' · ' + u);
        var b = document.createElement('b'); b.textContent = txt; if (mode !== 'unit' && sh) b.className = 'nm';
        var icon = L.divIcon({ className: 'fm-pin ' + tone + (fsel === u ? ' sel' : ''), html: '<span></span>' + b.outerHTML, iconSize: [14, 14], iconAnchor: [7, 7] });
        var m = L.marker([lat, lng], { icon: icon, title: (full ? full + ' · ' : '') + 'truck ' + u, riseOnHover: true }).addTo(fmap);
        m.on('click', function () { pickTruck(u, false); });
        fmarks[u] = m; pts.push([lat, lng]);
      });
      if (!fmap.__fitted) {
        if (pts.length) fmap.fitBounds(pts, { padding: [70, 70], maxZoom: 9 }); else fmap.setView([39.5, -98.5], 4);
        fmap.__fitted = true;
      }
      var title = document.getElementById('fm-list-title');
      if (title) title.textContent = fmItems().filter(function (i) { return !i.hidden; }).length + ' trucks';
      if (fsel) pickTruck(fsel, false, true);
    }
    function fmSet(card, cls, text) { var e = card.querySelector(cls); if (e) e.textContent = text || ''; return e; }
    function pickTruck(u, pan, quiet) {
      var it = document.querySelector('.fm-item[data-unit="' + u + '"]'), card = document.getElementById('fm-card');
      if (!it || !card) return;
      fsel = u;
      fmItems().forEach(function (r) { r.classList.toggle('sel', r === it); });
      Object.keys(fmarks).forEach(function (k) { var el = fmarks[k].getElement && fmarks[k].getElement(); if (el) el.classList.toggle('sel', k === u); });
      var g = function (a) { return it.getAttribute('data-' + a) || ''; };
      fmSet(card, '.fm-c-unit', u);
      var eld = fmSet(card, '.fm-c-eld', g('eld')); eld.hidden = !g('eld'); eld.className = 'eld-tag fm-c-eld ' + (g('eld') === 'GTG' ? 'logitex' : g('eld').toLowerCase());
      var st = fmSet(card, '.fm-c-st', g('status')); st.className = 'fm-st fm-c-st ' + (g('tone') === 'move' ? 'move' : (g('tone') === 'stop' ? 'stop' : 'grey'));
      var drv = fmSet(card, '.fm-c-driver', g('driver') || 'no driver'); drv.href = g('driver-id') ? '/drivers/' + g('driver-id') : '#';
      fmSet(card, '.fm-c-place', g('place')); fmSet(card, '.fm-c-odo', g('odo')); fmSet(card, '.fm-c-fuel', g('fuel')); fmSet(card, '.fm-c-seen', g('seen'));
      fmSet(card, '.fm-c-load', g('load'));
      var lg = card.querySelector('.fm-c-log');
      if (lg) {
        lg.hidden = !g('hos-st') && !g('hos-d'); lg.className = 'fm-c-log ' + g('hos-level');
        fmSet(card, '.fm-c-hst', g('hos-st') || 'Hours'); fmSet(card, '.fm-c-hsince', g('hos-since'));
        fmSet(card, '.fm-c-hd', g('hos-d')); fmSet(card, '.fm-c-hs', g('hos-s')); fmSet(card, '.fm-c-hc', g('hos-c')); fmSet(card, '.fm-c-hb', g('hos-b'));
        var dot = card.querySelector('.fm-c-dot'); if (dot) dot.className = 'fm-c-dot ' + (g('hos-st') || '').toLowerCase().replace(' ', '-');
      }
      var wn = fmSet(card, '.fm-c-warn', g('warn') ? '⚠ ' + g('warn') : ''); if (wn) { wn.hidden = !g('warn'); wn.className = 'fm-c-warn hos-warn ' + g('warn-level'); }
      var lb = card.querySelector('.fm-c-loadbtn'); lb.hidden = !g('load-id'); lb.href = '/loads/' + g('load-id');
      var db_ = card.querySelector('.fm-c-drvbtn'); db_.hidden = !g('driver-id'); db_.href = '/drivers/' + g('driver-id');
      var f = document.getElementById('fm-park');
      if (f && f.getAttribute('data-for') !== u) { f.hidden = true; }
      if (f) {
        f.action = '/trucks/' + g('truck') + '/park'; f.setAttribute('data-for', u);
        f.querySelector('[name=next]').value = '/fleet/map?sel=' + encodeURIComponent(u);
        var parked = g('tone') === 'park' || g('tone') === 'off';
        document.getElementById('fm-back-btn').hidden = !parked;
        document.getElementById('fm-back-btn').textContent = g('tone') === 'off' ? 'Turn on' : 'Back now';
      }
      card.hidden = false;
      if (pan && fmarks[u] && fmap) fmap.setView(fmarks[u].getLatLng(), Math.max(fmap.getZoom(), 8));
      if (!quiet) { var q = document.getElementById('fm-q'); if (q) q.value = ''; fmResults(''); }
    }
    function fmResults(text) {
      var box = document.getElementById('fm-results');
      if (!box) return;
      text = (text || '').trim().toLowerCase();
      box.innerHTML = '';
      if (!text) { box.hidden = true; return; }
      var hits = fmItems().filter(function (it) { return it.getAttribute('data-search').indexOf(text) >= 0; }).slice(0, 8);
      hits.forEach(function (it) {
        var b = document.createElement('button');
        b.type = 'button'; b.className = 'fm-res'; b.setAttribute('role', 'option');
        b.innerHTML = '<strong class="mono"></strong><span><span class="d"></span><span class="p small muted"></span></span><span class="s small"></span>';
        b.querySelector('strong').textContent = it.getAttribute('data-unit');
        b.querySelector('.d').textContent = it.getAttribute('data-driver') || 'no driver';
        b.querySelector('.p').textContent = it.getAttribute('data-place') || '';
        b.querySelector('.s').textContent = it.getAttribute('data-status');
        b.addEventListener('click', function () {
          var u = it.getAttribute('data-unit'), tone = it.getAttribute('data-tone');
          if (!fmShown(it)) setFilter(tone === 'park' || tone === 'off' ? tone : 'all');
          pickTruck(u, true);
        });
        box.appendChild(b);
      });
      if (!hits.length) box.innerHTML = '<p class="small muted" style="margin:0;padding:10px 12px">Nothing matches</p>';
      box.hidden = false;
    }
    function setFilter(k) {
      ffilter = k === 'off' ? 'park' : k;
      document.querySelectorAll('[data-fm-filter]').forEach(function (b) {
        var on = b.getAttribute('data-fm-filter') === ffilter; b.classList.toggle('on', on); b.setAttribute('aria-pressed', on ? 'true' : 'false');
      });
      fleetMap();
    }
    if (document.getElementById('fm-page')) {
      document.body.classList.add('fm-full-page');
      var q = document.getElementById('fm-q');
      q.addEventListener('input', function () { fmResults(q.value); });
      q.addEventListener('keydown', function (e) {
        if (e.key === 'Enter') { var first = document.querySelector('#fm-results .fm-res'); if (first) first.click(); }
        if (e.key === 'Escape') { q.value = ''; fmResults(''); }
      });
      document.addEventListener('click', function (e) { if (!e.target.closest('.fm-search')) fmResults(''); });
      document.querySelectorAll('[data-fm-filter]').forEach(function (b) {
        b.addEventListener('click', function () {
          var k = b.getAttribute('data-fm-filter');
          setFilter(k);
          if (k === 'park') { document.getElementById('fm-list').hidden = false; document.getElementById('fm-list-btn').setAttribute('aria-expanded', 'true'); }
        });
      });
      document.getElementById('fm-list-btn').addEventListener('click', function () {
        var l = document.getElementById('fm-list'); l.hidden = !l.hidden; this.setAttribute('aria-expanded', l.hidden ? 'false' : 'true');
        this.textContent = l.hidden ? '☰ List' : 'Hide list';
      });
      document.getElementById('fm-close').addEventListener('click', function () {
        document.getElementById('fm-card').hidden = true; fsel = null;
        fmItems().forEach(function (r) { r.classList.remove('sel'); });
        Object.keys(fmarks).forEach(function (k) { var el = fmarks[k].getElement && fmarks[k].getElement(); if (el) el.classList.remove('sel'); });
      });
      document.getElementById('fm-park-btn').addEventListener('click', function () { var f = document.getElementById('fm-park'); f.hidden = !f.hidden; });
      document.body.addEventListener('click', function (e) {
        var it = e.target.closest && e.target.closest('.fm-item');
        if (it) pickTruck(it.getAttribute('data-unit'), true);
      });
      var page = document.getElementById('fm-page'), fb = document.getElementById('fm-full-btn');
      fb.addEventListener('click', function () {
        if (document.fullscreenElement) { document.exitFullscreen(); return; }
        if (page.requestFullscreen) page.requestFullscreen(); else page.classList.toggle('fm-fake-full');
      });
      document.addEventListener('fullscreenchange', function () {
        fb.textContent = document.fullscreenElement ? '⤡ Exit full screen' : '⤢ Full screen';
        setTimeout(function () { if (fmap) fmap.invalidateSize(); }, 150);
      });
      window.addEventListener('resize', function () { if (fmap) fmap.invalidateSize(); });
      fleetMap();
      var want = new URLSearchParams(location.search).get('sel');
      if (want) {
        var it0 = document.querySelector('.fm-item[data-unit="' + want + '"]');
        if (it0 && !fmShown(it0)) setFilter(it0.getAttribute('data-tone'));
        pickTruck(want, true, true);
      }
      document.body.addEventListener('htmx:afterSwap', function () { fleetMap(); });
    }

    // search pickers
    document.body.addEventListener('click', function (e) {
      var t = e.target;
      var btn = t.closest && t.closest('.combo-btn');
      if (btn) { var c = btn.closest('.combo'); if (comboPop(c).hidden) openCombo(c); else closeCombo(c); return; }
      var o = t.closest && t.closest('.combo-opt');
      if (o) { pick(o.closest('.combo'), o); return; }
      if (!(t.closest && t.closest('.combo-pop'))) closeAllCombos();
    });
    document.body.addEventListener('input', function (e) {
      if (e.target.matches && e.target.matches('.combo-q')) filter(e.target.closest('.combo'));
    });
    document.body.addEventListener('keydown', function (e) {
      var c = e.target.closest && e.target.closest('.combo');
      if (!c) return;
      var vis = Array.prototype.filter.call(c.querySelectorAll('.combo-opt'), function (o) { return !o.hidden; });
      var i = vis.indexOf(document.activeElement);
      if (e.key === 'Escape') { if (!comboPop(c).hidden) { e.preventDefault(); closeCombo(c, true); } }
      else if (e.key === 'ArrowDown' && !comboPop(c).hidden) { e.preventDefault(); (vis[i + 1] || vis[0] || e.target).focus(); }
      else if (e.key === 'ArrowUp' && !comboPop(c).hidden) { e.preventDefault(); if (i <= 0) c.querySelector('.combo-q').focus(); else vis[i - 1].focus(); }
      else if (e.key === 'Enter' && e.target.matches('.combo-q')) { e.preventDefault(); if (vis.length === 1) pick(c, vis[0]); else if (vis[0]) vis[0].focus(); }
      else if (e.key === 'ArrowDown' && e.target.matches('.combo-btn')) { e.preventDefault(); openCombo(c); }
    });
    window.addEventListener('resize', function () { closeAllCombos(); });
    document.addEventListener('scroll', function (e) {
      if (e.target.closest && e.target.closest('.combo-list')) return;
      document.querySelectorAll('.combo').forEach(function (c) { if (!comboPop(c).hidden) place(c); });
    }, true);
    // a required picker with nothing chosen stops the form (before htmx sends it)
    document.addEventListener('submit', function (e) {
      var bad = Array.prototype.find.call(e.target.querySelectorAll('.combo[data-required]'), function (c) {
        return !c.querySelector('input[type=hidden]').value;
      });
      if (!bad) return;
      e.preventDefault(); e.stopImmediatePropagation();
      bad.classList.add('invalid');
      openCombo(bad);
      toast('Pick one from the list first.', 'warn');
    }, true);
  });
})();

/* v4.3.5: shipper list - copy as an email table, save Ref #, Excel with what's typed, print */
(function () {
  function slRows() {
    var t = document.getElementById('sl-table');
    if (!t) return [];
    return Array.prototype.map.call(t.querySelectorAll('tbody tr'), function (tr) {
      return Array.prototype.map.call(tr.children, function (td) {
        var inp = td.querySelector('input');
        if (inp) return inp.value.trim();
        var a = td.querySelector('a'); return (a ? a.textContent : td.textContent).trim().replace(/\s+/g, ' ');
      });
    });
  }
  function esc(s) { return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;'); }
  var HEAD = ['#', 'Load #', 'Ref #', 'Stops', 'Driver', 'Phone', 'Truck / Trailer', 'Preload/ETA'];
  function slHtml(rows) {
    var td = 'style="border:1px solid #9ca3af;padding:4px 8px;font-family:Arial,sans-serif;font-size:13px"';
    var th = 'style="border:1px solid #9ca3af;padding:4px 8px;background:#e5e7eb;text-align:left;font-family:Arial,sans-serif;font-size:13px"';
    return '<table style="border-collapse:collapse"><tr>' + HEAD.map(function (h) { return '<th ' + th + '>' + esc(h) + '</th>'; }).join('') + '</tr>' +
      rows.map(function (r) { return '<tr>' + r.map(function (c) { return '<td ' + td + '>' + esc(c) + '</td>'; }).join('') + '</tr>'; }).join('') + '</table>';
  }
  function slText(rows) { return [HEAD].concat(rows).map(function (r) { return r.join('\t'); }).join('\n'); }
  function say(m) { var e = document.getElementById('sl-msg'); if (e) e.textContent = m; }
  document.addEventListener('click', function (e) {
    var b = e.target.closest && e.target.closest('#sl-copy, #sl-print');
    if (!b) return;
    if (b.id === 'sl-print') { window.print(); return; }
    var rows = slRows(), html = slHtml(rows), text = slText(rows);
    var done = function () { b.textContent = '✓ Copied — paste into the email'; say('Copied ' + rows.length + ' loads as a table.'); setTimeout(function () { b.textContent = 'Copy table'; }, 4000); };
    var fallback = function () {
      var box = document.createElement('div'); box.contentEditable = 'true'; box.style.position = 'fixed'; box.style.left = '-9999px';
      box.innerHTML = html; document.body.appendChild(box);
      var rg = document.createRange(); rg.selectNodeContents(box); var sel = window.getSelection(); sel.removeAllRanges(); sel.addRange(rg);
      var ok = false; try { ok = document.execCommand('copy'); } catch (err) { ok = false; }
      sel.removeAllRanges(); box.remove();
      if (ok) done(); else say('Copy did not work in this browser — use Excel instead.');
    };
    if (navigator.clipboard && window.ClipboardItem) {
      navigator.clipboard.write([new ClipboardItem({ 'text/html': new Blob([html], { type: 'text/html' }), 'text/plain': new Blob([text], { type: 'text/plain' }) })])
        .then(done, fallback);
    } else { fallback(); }
  });
  document.addEventListener('submit', function (e) {
    if (e.target.id === 'sl-mail') {      // v4.6.6: the table as you see it goes in the email
      document.getElementById('sl-mail-rows').value = JSON.stringify(slRows());
      var sb = e.target.querySelector('button.primary'); if (sb) { sb.disabled = true; sb.textContent = 'Sending…'; }
      return;
    }
    if (e.target.id !== 'sl-xlsx-form') return;
    document.getElementById('sl-xlsx-rows').value = JSON.stringify(slRows());
  });
  // v4.6.6: ✉ Email to shipper - the email opens under the table, with a preview of what the shipper gets
  function mailPreview() {
    var f = document.getElementById('sl-mail'); if (!f || f.hidden) return;
    var g = function (id) { return document.getElementById(id); };
    g('sl-prev-subj').textContent = g('sl-mail-subj').value;
    var cc = g('sl-mail-cc') ? g('sl-mail-cc').value.trim() : '', bcc = g('sl-mail-bcc') ? g('sl-mail-bcc').value.trim() : '';
    g('sl-prev-who').textContent = 'To ' + g('sl-mail-to').value.trim() + (cc ? ' · Cc ' + cc : '') + (bcc ? ' · Bcc ' + bcc + ' (hidden)' : '');
    g('sl-prev-msg').textContent = g('sl-mail-msg').value;
    g('sl-prev-table').innerHTML = slHtml(slRows());
    g('sl-prev-xlsx').hidden = !g('sl-mail-xlsx').checked;
    var to = g('sl-mail-to'), saved = to.getAttribute('data-saved') || '', box = f.querySelector('.sl-save-to');
    if (box) box.hidden = !saved || to.value.trim() === saved;
  }
  function mailOpen(on) {
    var f = document.getElementById('sl-mail'), b = document.getElementById('sl-mail-open');
    if (!f) return;
    f.hidden = !on; if (b) b.setAttribute('aria-expanded', on ? 'true' : 'false');
    if (on) { mailPreview(); var to = document.getElementById('sl-mail-to'); (to && !to.value ? to : f.querySelector('button.primary')).focus(); f.scrollIntoView({ block: 'nearest', behavior: 'smooth' }); }
  }
  document.addEventListener('click', function (e) {
    if (!e.target.closest) return;
    if (e.target.closest('#sl-mail-open')) { var f = document.getElementById('sl-mail'); mailOpen(f && f.hidden); }
    else if (e.target.closest('[data-open-mail]')) mailOpen(true);
    else if (e.target.closest('#sl-mail-cancel')) mailOpen(false);
    else if (e.target.closest('.sl-ccbcc-btn')) {
      var bx = document.querySelector('.sl-ccbcc'); if (bx) { bx.hidden = false; e.target.closest('.sl-ccbcc-btn').hidden = true; var ci = document.getElementById('sl-mail-cc'); if (ci) ci.focus(); }
    }
  });
  document.addEventListener('input', function (e) { if (e.target.closest && (e.target.closest('#sl-mail') || e.target.closest('#sl-table'))) mailPreview(); });
  document.addEventListener('change', function (e) { if (e.target.id === 'sl-mail-xlsx') mailPreview(); });
  if (location.hash === '#sl-mail') mailOpen(true);
  document.addEventListener('change', function (e) {
    var inp = e.target;
    if (!inp.classList || !inp.classList.contains('sl-ref') || !inp.getAttribute('data-save')) return;
    var fd = new FormData(); fd.append('ref', inp.value);
    fetch(inp.getAttribute('data-save'), { method: 'POST', body: fd, credentials: 'same-origin' })
      .then(function (r) { inp.classList.toggle('saved', r.ok); say(r.ok ? 'Ref # saved.' : 'Could not save the Ref #.'); });
  });
})();

// v4.4.0: BOLs to review — the count updates by itself (every 20 s), with a sound / browser notification
// for a new one, and "(2) Freight Tracker" in the tab title so you notice it in another tab.
(function () {
  var body = document.body;
  if (!body || body.getAttribute('data-bols') === null) return;
  var KEY_SOUND = 'ftBolSound';
  window.__ftBaseTitle = window.__ftBaseTitle || document.title.replace(/^\(\d+\) /, '');
  var count = parseInt(body.getAttribute('data-bols') || '0', 10) || 0, lastId = null, lastTg = null;
  function store(k, v) { try { if (v === undefined) return localStorage.getItem(k); localStorage.setItem(k, v); } catch (e) { return null; } }
  function soundOn() { return store(KEY_SOUND) !== '0'; }
  function beep() {
    try {
      var C = window.AudioContext || window.webkitAudioContext; if (!C) return;
      var ctx = new C(), o = ctx.createOscillator(), g = ctx.createGain();
      o.type = 'sine'; o.frequency.value = 880; g.gain.value = 0.0001;
      o.connect(g); g.connect(ctx.destination); o.start();
      g.gain.exponentialRampToValueAtTime(0.25, ctx.currentTime + 0.02);
      o.frequency.setValueAtTime(1175, ctx.currentTime + 0.15);
      g.gain.exponentialRampToValueAtTime(0.0001, ctx.currentTime + 0.45);
      o.stop(ctx.currentTime + 0.5);
    } catch (e) { /* no sound */ }
  }
  function paintTg(n) {   // v4.5.3: drivers waiting for Telegram approval (Settings in the menu, Today's attention bar)
    document.querySelectorAll('[data-tg-pill]').forEach(function (p) { p.textContent = n; p.hidden = !n; });
    document.querySelectorAll('[data-tg-count]').forEach(function (p) { p.textContent = n; });
  }
  var all = parseInt(body.getAttribute('data-bols-all') || '0', 10) || 0;
  function paint(n) {
    window.__ftBolN = n;
    if (window.ftTitle) window.ftTitle(); else document.title = (n ? '(' + n + ') ' : '') + window.__ftBaseTitle;
    // v4.9.0: the menu shows everything on the BOLs page (to review + waiting for BOL); the tab title and Today: to review
    document.querySelectorAll('[data-bol-pill]').forEach(function (p) { p.textContent = all; p.hidden = !all; });
    document.querySelectorAll('[data-bol-count]').forEach(function (p) { p.textContent = n; });
  }
  function notify(text, title, tag) {
    if (soundOn()) beep();
    if (window.Notification && Notification.permission === 'granted' && document.hidden) {
      try { new Notification(title || 'New BOL to review', { body: text || '', tag: tag || 'ft-bol' }); } catch (e) { /* ignore */ }
    }
  }
  function check() {
    fetch('/bols/count', { credentials: 'same-origin', cache: 'no-store' }).then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) {
        if (!d) return;
        if (lastId !== null && d.last && d.last > lastId) {
          notify(d.text);
          // on the BOL page a new one appears in the list (if nothing is being typed there)
          var list = document.getElementById('bol-list');
          if (list && list.getAttribute('data-tab') === 'review' && !document.querySelector('.bol-row form:not([hidden]) input:focus')) {
            setTimeout(function () { if (window.ftSoft) window.ftSoft.reload(); else location.reload(); }, 600);   // v5.3.10: in place
          }
        }
        lastId = d.last || 0; count = d.n; if (d.all !== undefined) all = d.all; paint(count);
        var tg = d.tg || 0;
        if (lastTg !== null && tg > lastTg) notify(d.tg_text, 'Driver waiting for Telegram approval', 'ft-tg');
        lastTg = tg; paintTg(tg);
      }).catch(function () { /* offline: try again later */ });
  }
  paint(count);
  check();
  setInterval(check, 20000);
  document.addEventListener('visibilitychange', function () { if (!document.hidden) check(); });
  window.ftPage.add(function () {          // v5.3.10: the BOLs page's Sound / notifications boxes (again after a swap)
    var snd = document.getElementById('bol-sound');
    if (snd) {
      snd.checked = soundOn();
      snd.addEventListener('change', function () { store(KEY_SOUND, snd.checked ? '1' : '0'); if (snd.checked) beep(); });
    }
    var nb = document.getElementById('bol-notify');
    if (nb && window.Notification && Notification.permission === 'default') {
      nb.hidden = false;
      nb.addEventListener('click', function () {
        Notification.requestPermission().then(function (p) { nb.hidden = true; if (p === 'granted') beep(); });
      });
    }
  });
  document.addEventListener('ft:swapped', function () { paint(count); });
})();

// v4.4.0: [data-copy="input-id"] copies that box (e.g. the driver's Telegram link)
document.addEventListener('click', function (e) {
  var b = e.target.closest && e.target.closest('[data-copy]');
  if (!b) return;
  var inp = document.getElementById(b.getAttribute('data-copy'));
  if (!inp) return;
  var done = function () { var t = b.textContent; b.textContent = 'Copied ✓'; setTimeout(function () { b.textContent = t; }, 1500); };
  if (navigator.clipboard && window.isSecureContext) navigator.clipboard.writeText(inp.value).then(done, function () { inp.select(); document.execCommand('copy'); done(); });
  else { inp.select(); document.execCommand('copy'); done(); }
});

// v4.5.0: "select all" checkbox [data-check-all="ids"] + "N selected" ([data-sel-count]) on the Factoring page
document.addEventListener('change', function (e) {
  var t = e.target;
  if (!t || t.type !== 'checkbox') return;
  var form = t.form; if (!form) return;
  var all = form.querySelector('[data-check-all]');
  if (!all) return;
  var name = all.getAttribute('data-check-all');
  var boxes = form.querySelectorAll('input[type=checkbox][name="' + name + '"]');
  if (t === all) boxes.forEach(function (b) { b.checked = all.checked; });
  var n = 0; boxes.forEach(function (b) { if (b.checked) n++; b.closest('tr') && b.closest('tr').classList.toggle('sel', b.checked); });
  all.checked = n && n === boxes.length; all.indeterminate = n > 0 && n < boxes.length;
  var c = form.querySelector('[data-sel-count]'); if (c) c.textContent = n + ' selected';
});

// v4.5.0: left menu — » / « shows or hides the names (remembered on this computer); "/" jumps to the search box
(function () {
  var b = document.getElementById('side-toggle');
  if (b) b.addEventListener('click', function () {
    var on = document.documentElement.classList.toggle('side-open');
    try { localStorage.setItem('ftSideOpen', on ? '1' : '0'); } catch (e) { /* ignore */ }
  });
  document.addEventListener('keydown', function (e) {
    var cmdK = (e.key === 'k' || e.key === 'K') && (e.metaKey || e.ctrlKey) && !e.altKey;   // v4.8: ⌘K / Ctrl+K anywhere
    if (!cmdK && (e.key !== '/' || e.ctrlKey || e.metaKey || e.altKey)) return;
    var t = e.target, tag = (t && t.tagName) || '';
    if (!cmdK && (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || (t && t.isContentEditable))) return;
    var s = document.getElementById('gsearch'); if (!s) return;
    e.preventDefault(); s.focus(); s.select();
  });
})();

// v4.5.0: menus (⋯ More, Show) close when you click elsewhere; [data-open="id"] opens a <details> box
document.addEventListener('click', function (e) {
  document.querySelectorAll('details.more-menu[open], details.show-menu[open]').forEach(function (d) {
    if (!d.contains(e.target) || (e.target.closest && e.target.closest('.more-pop a, .more-pop button'))) d.open = false;
  });
  var o = e.target.closest && e.target.closest('[data-open]');
  if (o) { var box = document.getElementById(o.getAttribute('data-open')); if (box && box.tagName === 'DETAILS') box.open = true; }
});

// v4.5.1: the app name in the top bar opens / closes the menu (computer: names on / off; phone: a drawer)
(function () {
  var b = document.getElementById('brand-toggle'), bd = document.getElementById('side-backdrop');
  if (!b) return;
  var phone = function () { return window.matchMedia('(max-width: 760px)').matches; };
  b.addEventListener('click', function () {
    var h = document.documentElement;
    if (phone()) {
      var on = h.classList.toggle('side-drawer');
      if (bd) bd.hidden = !on;
      b.setAttribute('aria-expanded', on ? 'true' : 'false');
    } else {
      var open = h.classList.toggle('side-open');
      try { localStorage.setItem('ftSideOpen', open ? '1' : '0'); } catch (e) { /* ignore */ }
      b.setAttribute('aria-expanded', open ? 'true' : 'false');
    }
  });
  if (bd) bd.addEventListener('click', function () { document.documentElement.classList.remove('side-drawer'); bd.hidden = true; });
})();

// v4.5.3: suggestions under the search box while you type (↑ ↓ to pick, Enter to open, Esc to close)
(function () {
  var inp = document.getElementById('gsearch');
  if (!inp || !window.fetch) return;
  var form = inp.closest('form');
  var box = document.createElement('div');
  box.className = 'gs-pop'; box.id = 'gs-pop'; box.setAttribute('role', 'listbox'); box.hidden = true;
  form.appendChild(box);
  inp.setAttribute('role', 'combobox'); inp.setAttribute('aria-autocomplete', 'list');
  inp.setAttribute('aria-controls', 'gs-pop'); inp.setAttribute('aria-expanded', 'false');
  var items = [], sel = -1, timer = null, seq = 0, shownFor = null;
  var HEAD = { do: 'Do', page: 'Pages', load: 'Loads', driver: 'Drivers', truck: 'Trucks', trailer: 'Trailers' };
  function esc(s) { return String(s == null ? '' : s).replace(/[&<>"]/g, function (c) { return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]; }); }
  function hl(text, q) {
    var t = String(text || ''), i = q ? t.toLowerCase().indexOf(q.toLowerCase()) : -1;
    if (i < 0) return esc(t);
    return esc(t.slice(0, i)) + '<mark>' + esc(t.slice(i, i + q.length)) + '</mark>' + esc(t.slice(i + q.length));
  }
  function place() {
    // v4.8.1: the box is in the side menu (it scrolls and would cut the list) - the list floats over the page instead
    var r = form.getBoundingClientRect(), top = Math.round(r.bottom + 6);
    if (window.matchMedia('(max-width: 760px)').matches) {
      // v5.0.1 phone: the list sits inside the menu drawer, as wide as the search box (style.css), and stops above the
      // keyboard - the visual viewport is the part of the screen the keyboard leaves free
      var vv = window.visualViewport, bottom = vv ? vv.offsetTop + vv.height : window.innerHeight;
      box.style.top = ''; box.style.left = ''; box.style.width = '';
      box.style.maxHeight = Math.max(160, Math.round(bottom - top - 10)) + 'px';
      return;
    }
    box.style.top = top + 'px';
    box.style.maxHeight = Math.max(200, window.innerHeight - top - 12) + 'px';
    var w = Math.min(480, window.innerWidth - r.left - 16);
    box.style.left = Math.round(r.left) + 'px';
    box.style.width = Math.max(r.width, w) + 'px';
  }
  window.addEventListener('resize', function () { if (!box.hidden) place(); });
  window.addEventListener('scroll', function () { if (!box.hidden) place(); }, true);
  if (window.visualViewport) window.visualViewport.addEventListener('resize', function () { if (!box.hidden) place(); });  // keyboard opens / closes
  var hideTimer = null, blurTimer = null;
  function open() {
    place();
    // v4.8.5: a close that was still fading out is cancelled (typing again right after it used to make the list vanish)
    clearTimeout(hideTimer); clearTimeout(blurTimer);
    var closing = box.classList.contains('gs-out');
    box.classList.remove('gs-out');
    if (!box.hidden && !closing) return;
    box.hidden = false; inp.setAttribute('aria-expanded', 'true');
    void box.offsetWidth; box.classList.add('gs-in');
  }
  function close() {
    if (box.hidden || box.classList.contains('gs-out')) return;
    inp.setAttribute('aria-expanded', 'false'); inp.removeAttribute('aria-activedescendant');
    box.classList.remove('gs-in'); box.classList.add('gs-out');
    clearTimeout(hideTimer);
    hideTimer = setTimeout(function () { if (box.classList.contains('gs-out')) { box.hidden = true; box.classList.remove('gs-out'); } }, 140);
  }
  function mark(i) {
    sel = i;
    box.querySelectorAll('.gs-item').forEach(function (a, n) { a.classList.toggle('on', n === i); a.setAttribute('aria-selected', n === i ? 'true' : 'false'); });
    var a = document.getElementById('gs-' + i);
    if (a) { inp.setAttribute('aria-activedescendant', a.id); a.scrollIntoView({ block: 'nearest' }); }
  }
  function render(q, list) {
    items = list; sel = -1; shownFor = q;
    if (!list.length) { close(); return; }
    var html = '', last = null;
    list.forEach(function (it, i) {
      if (it.kind !== last && HEAD[it.kind]) html += '<div class="gs-head">' + HEAD[it.kind] + '</div>';
      if (it.kind === 'all') html += '<div class="gs-sep"></div>';
      last = it.kind;
      html += '<a class="gs-item k-' + it.kind + '" role="option" id="gs-' + i + '" href="' + esc(it.url) + '">' +
        '<span class="gs-kind">' + ({ do: '→', page: '↗', load: 'Load', driver: 'Driver', truck: 'Truck', trailer: 'Trailer', all: 'All' }[it.kind] || '') + '</span>' +
        '<span class="gs-main"><span class="gs-label">' + (it.kind === 'all' ? esc(it.label) : hl(it.label, q)) + '</span>' +
        (it.sub ? '<span class="gs-sub">' + hl(it.sub, q.length >= 2 ? q : '') + '</span>' : '') + '</span>' +
        (it.status ? '<span class="gs-st s-' + esc(it.status) + '">' + esc(it.status.replace('_', ' ')) + '</span>' : '') + '</a>';
    });
    box.innerHTML = html;
    open();
    if (list[0] && list[0].kind !== 'all') mark(0);   // v4.6.3: Enter opens the top suggestion (e.g. the driver you typed)
  }
  function ask() {
    var q = inp.value.trim();
    if (!q) { close(); items = []; shownFor = null; return; }
    var my = ++seq;
    box.classList.add('gs-busy');
    fetch('/search/suggest?q=' + encodeURIComponent(q), { credentials: 'same-origin', cache: 'no-store' })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) { if (d && my === seq && inp.value.trim() === q) render(q, d.items || []); })
      .catch(function () { /* offline: Enter still searches */ })
      .then(function () { if (my === seq) box.classList.remove('gs-busy'); });
  }
  inp.addEventListener('input', function () { clearTimeout(timer); timer = setTimeout(ask, 140); });
  inp.addEventListener('focus', function () {
    clearTimeout(blurTimer);
    if (inp.value.trim() && items.length && shownFor === inp.value.trim()) open(); else if (inp.value.trim()) ask();
  });
  inp.addEventListener('keydown', function (e) {
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      if (box.hidden) { if (items.length) open(); else ask(); return; }
      e.preventDefault();
      var n = items.length; if (!n) return;
      mark(e.key === 'ArrowDown' ? (sel + 1) % n : (sel <= 0 ? n - 1 : sel - 1));
    } else if (e.key === 'Enter') {
      if (!box.hidden && sel >= 0 && items[sel]) { e.preventDefault(); location.href = items[sel].url; }
    } else if (e.key === 'Escape') {
      if (!box.hidden) { e.preventDefault(); close(); } else { inp.blur(); }
    }
  });
  box.addEventListener('mousedown', function (e) { e.preventDefault(); });   // keep the focus in the box while clicking
  box.addEventListener('mousemove', function (e) {
    var a = e.target.closest && e.target.closest('.gs-item'); if (!a) return;
    var i = parseInt(a.id.slice(3), 10); if (i !== sel) mark(i);
  });
  inp.addEventListener('blur', function () { clearTimeout(blurTimer); blurTimer = setTimeout(function () { if (document.activeElement !== inp) close(); }, 150); });
  document.addEventListener('click', function (e) { if (!form.contains(e.target)) close(); });
})();

// v4.5.3: smoother menu: the phone drawer slides out again when it closes
(function () {
  var bd = document.getElementById('side-backdrop'), b = document.getElementById('brand-toggle');
  if (!bd || !b) return;
  var h = document.documentElement;
  function shut(e) {
    if (!h.classList.contains('side-drawer')) return;
    if (e) { e.stopImmediatePropagation(); }
    if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) { h.classList.remove('side-drawer'); bd.hidden = true; return; }
    h.classList.add('drawer-closing');
    setTimeout(function () { h.classList.remove('side-drawer', 'drawer-closing'); bd.hidden = true; b.setAttribute('aria-expanded', 'false'); }, 200);
  }
  bd.addEventListener('click', shut, true);
  b.addEventListener('click', function (e) {
    if (window.matchMedia('(max-width: 760px)').matches && h.classList.contains('side-drawer')) shut(e);
  }, true);
  document.addEventListener('keydown', function (e) { if (e.key === 'Escape') shut(); });
})();


// ======================================================================= v4.6.0: chat with drivers
(function () {
  var body = document.body;
  if (body.getAttribute('data-chat') !== '1' || !window.fetch) return;
  window.__ftBaseTitle = window.__ftBaseTitle || document.title.replace(/^\(\d+\) /, '');
  window.ftTitle = function () {
    var n = (window.__ftBolN || 0) + (window.__ftMsgN || 0);
    document.title = (n ? '(' + n + ') ' : '') + window.__ftBaseTitle;
  };
  var KEY = 'ftMsgSound';
  function store(k, v) { try { if (v === undefined) return localStorage.getItem(k); localStorage.setItem(k, v); } catch (e) { return null; } }
  function soundOn() { return store(KEY) !== '0'; }
  function tone(freqs, vol, len) {
    try {
      var C = window.AudioContext || window.webkitAudioContext; if (!C) return;
      var ctx = new C(), t = ctx.currentTime;
      freqs.forEach(function (f, i) {
        var o = ctx.createOscillator(), g = ctx.createGain(), s0 = t + i * len;
        o.type = 'triangle'; o.frequency.value = f; g.gain.value = 0.0001;
        o.connect(g); g.connect(ctx.destination); o.start(s0);
        g.gain.exponentialRampToValueAtTime(vol, s0 + 0.02);
        g.gain.exponentialRampToValueAtTime(0.0001, s0 + len * 0.9);
        o.stop(s0 + len);
      });
    } catch (e) { /* no sound */ }
  }
  function ding(urgent) {
    if (!soundOn()) return;
    if (urgent) tone([988, 740, 988, 740, 988], 0.5, 0.18); else tone([660, 990], 0.22, 0.16);
  }
  function esc(t) { return String(t == null ? '' : t).replace(/[&<>"]/g, function (c) { return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]; }); }

  // ---- an open chat (Messages page or the load page): new messages appear by themselves
  var box = document.getElementById('chat-msgs');      // v5.3.10: looked up again after a swap (ftPage below)
  function atBottom() { return !box || box.scrollHeight - box.scrollTop - box.clientHeight < 80; }
  function toBottom() { if (box) box.scrollTop = box.scrollHeight; }
  toBottom();
  var busy = false;
  function pullFeed() {
    if (!box || busy) return Promise.resolve();
    busy = true;
    var d = box.getAttribute('data-driver'), last = box.getAttribute('data-last') || '0', load = box.getAttribute('data-load') || '';
    return fetch('/messages/' + d + '/feed?after=' + last + (load ? '&load=' + load : '') + '&read=' + (document.hidden ? 0 : 1),
                 { credentials: 'same-origin', cache: 'no-store' })
      .then(function (r) { var id = r.headers.get('X-Last-Id'); return r.ok ? r.text().then(function (h) { return [h, id]; }) : null; })
      .then(function (res) {
        if (!res || !res[0].trim()) return;
        var stick = atBottom();
        var em = box.querySelector('.chat-empty'); if (em) em.remove();
        var tmp = document.createElement('div'); tmp.innerHTML = res[0];
        Array.prototype.slice.call(tmp.children).forEach(function (el) {
          if (!box.querySelector('.cm[data-id="' + el.getAttribute('data-id') + '"]')) { el.classList.add('cm-new'); box.appendChild(el); }
        });
        if (res[1]) box.setAttribute('data-last', res[1]);
        if (stick) toBottom();
      })
      .catch(function () { /* offline: next time */ })
      .then(function () { busy = false; });
  }
  setInterval(function () { if (box && !document.hidden) pullFeed(); }, 3000);
  document.addEventListener('visibilitychange', function () { if (box && !document.hidden) pullFeed(); });
  // sending without leaving the page
  window.ftPage.add(function () {
  var nbox = document.getElementById('chat-msgs');
  if (nbox !== box) { box = nbox; busy = false; toBottom(); }
  document.querySelectorAll('form[data-chat-form]').forEach(function (f) {
    var ta = f.querySelector('textarea[name=text]'), fi = f.querySelector('input[type=file]'), fn = f.querySelector('.chat-file-name');
    if (ta) ta.addEventListener('keydown', function (e) {
      if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); if (f.requestSubmit) f.requestSubmit(); else f.submit(); }
    });
    if (ta) ta.addEventListener('input', function () { ta.style.height = 'auto'; ta.style.height = Math.min(ta.scrollHeight, 160) + 'px'; });
    if (fi && fn) fi.addEventListener('change', function () {
      fn.hidden = !fi.files.length; fn.textContent = fi.files.length ? '📎 ' + fi.files[0].name + ' — press Send' : '';
    });
    f.addEventListener('submit', function (e) {
      e.preventDefault();
      var sub = e.submitter, fd;
      try { fd = new FormData(f, sub); } catch (x) { fd = new FormData(f); if (sub && sub.name) fd.append(sub.name, sub.value); }
      if (!(fd.get('text') || '').trim() && !fd.get('quick') && !(fi && fi.files.length)) { if (ta) ta.focus(); return; }
      var btns = f.querySelectorAll('button'); btns.forEach(function (b) { b.disabled = true; });
      fetch(f.action, { method: 'POST', body: fd, credentials: 'same-origin', headers: { 'X-FT-Fetch': '1' } })
        .then(function (r) { return r.json().catch(function () { return { ok: r.ok }; }); })
        .then(function (j) {
          if (j && j.ok) { if (ta) { ta.value = ''; ta.style.height = ''; } if (fi) { fi.value = ''; if (fn) fn.hidden = true; } }
          else if (window.ftToast) window.ftToast((j && j.error) || 'Not sent', 'error');
          return pullFeed();
        })
        .catch(function () { if (window.ftToast) window.ftToast('Not sent - check the connection', 'error'); })
        .then(function () { btns.forEach(function (b) { b.disabled = false; }); if (ta) ta.focus(); toBottom(); });
    });
  });
  });

  // ---- any page: counts, pop-up with Reply, sound, notification
  var last = parseInt(body.getAttribute('data-chat-last') || '0', 10) || 0;
  window.__ftMsgN = parseInt(body.getAttribute('data-msgs') || '0', 10) || 0;
  window.ftTitle();
  var pops = document.createElement('div'); pops.className = 'chat-pops'; pops.setAttribute('aria-live', 'polite');
  document.body.appendChild(pops);
  function paint(d) {
    window.__ftMsgN = d.n || 0; window.ftTitle();
    document.querySelectorAll('[data-msg-pill]').forEach(function (p) { p.textContent = d.n; p.hidden = !d.n; });
    document.querySelectorAll('[data-chat-late]').forEach(function (p) { p.textContent = d.unanswered; });
  }
  function popup(d) {
    var el = document.createElement('div');
    el.className = 'chat-pop' + (d.urgent ? ' urgent' : '');
    el.setAttribute('role', d.urgent ? 'alert' : 'status');
    el.innerHTML = '<div class="cp-head"><strong>' + (d.urgent ? '🚨 ' : '💬 ') + esc(d.name) + (d.load ? ' · load ' + esc(d.load) : '') +
      (d.urgent ? ' · URGENT' : '') + '</strong><button type="button" class="cp-x" aria-label="Close">×</button></div>' +
      '<div class="cp-text">' + esc(d.text) + '</div>' +
      '<form class="cp-reply"><input name="text" placeholder="Reply…" aria-label="Reply to ' + esc(d.name) + '" autocomplete="off">' +
      '<button class="btn small primary">Send</button><a class="btn small" href="/messages?d=' + d.driver_id + '">Open</a></form>';
    pops.insertBefore(el, pops.firstChild);
    while (pops.children.length > 3) pops.removeChild(pops.lastChild);
    function close() { el.classList.add('cp-out'); setTimeout(function () { el.remove(); }, 180); }
    el.querySelector('.cp-x').addEventListener('click', close);
    el.querySelector('form').addEventListener('submit', function (e) {
      e.preventDefault();
      var inp = el.querySelector('input'), t = inp.value.trim(); if (!t) { inp.focus(); return; }
      var fd = new FormData(); fd.append('text', t);
      fetch('/messages/' + d.driver_id + '/send', { method: 'POST', body: fd, credentials: 'same-origin', headers: { 'X-FT-Fetch': '1' } })
        .then(function (r) { return r.json(); })
        .then(function (j) {
          if (j.ok) { el.querySelector('.cp-text').textContent = 'Sent ✓'; el.querySelector('form').remove(); setTimeout(close, 1200); check(); }
          else { el.querySelector('.cp-text').textContent = j.error || 'Not sent'; }
        }).catch(function () { el.querySelector('.cp-text').textContent = 'Not sent - check the connection'; });
    });
  }
  function refreshList() {   // Messages page: the conversation list (newest first, unread counts)
    var list = document.querySelector('.chat-list');
    if (!list) return;
    fetch(location.pathname + location.search, { credentials: 'same-origin', cache: 'no-store' })
      .then(function (r) { return r.ok ? r.text() : null; })
      .then(function (h) {
        if (!h) return;
        var doc = new DOMParser().parseFromString(h, 'text/html'), nl = doc.querySelector('.chat-list');
        if (!nl) return;
        var inp = list.querySelector('input'), had = inp && document.activeElement === inp;
        list.querySelectorAll('.chat-conv, p').forEach(function (x) { x.remove(); });
        nl.querySelectorAll('.chat-conv, p').forEach(function (x) { list.appendChild(document.importNode(x, true)); });
        if (had) inp.focus();
      }).catch(function () { /* next time */ });
  }
  var checking = false;
  function check() {
    if (checking) return; checking = true;
    fetch('/messages/count', { credentials: 'same-origin', cache: 'no-store' })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) {
        if (!d) return;
        if (d.last > last) {
          var here = box && String(d.driver_id) === box.getAttribute('data-driver') && !document.hidden && !box.getAttribute('data-load');
          if (here) { pullFeed(); }
          else {
            popup(d); ding(d.urgent);
            if (window.Notification && Notification.permission === 'granted' && document.hidden) {
              try { new Notification((d.urgent ? 'URGENT · ' : '') + d.name, { body: d.text || '', tag: 'ft-chat' }); } catch (e) { /* ignore */ }
            }
            if (box) pullFeed();
          }
        }
        if (d.last > last) refreshList();
        last = Math.max(last, d.last || 0);
        paint(d);
      })
      .catch(function () { /* offline */ })
      .then(function () { checking = false; });
  }
  setInterval(function () { if (!document.hidden || !window.Notification || Notification.permission === 'granted') check(); }, 5000);
  document.addEventListener('ft-change', function (e) { if (String(e.detail || '').indexOf('chat_messages') >= 0) { check(); pullFeed(); } });
  document.addEventListener('visibilitychange', function () { if (!document.hidden) check(); });
  // Settings → Messages: sound + browser notifications on this computer
  window.ftPage.add(function () {
    var snd = document.getElementById('msg-sound');
    if (snd) { snd.checked = soundOn(); snd.addEventListener('change', function () { store(KEY, snd.checked ? '1' : '0'); if (snd.checked) ding(false); }); }
    var nb = document.getElementById('msg-notify');
    if (nb && window.Notification && Notification.permission === 'default') {
      nb.hidden = false;
      nb.addEventListener('click', function () { Notification.requestPermission().then(function () { nb.hidden = true; }); });
    }
  });
  // ---- v4.6.6: send many loads in one click (Today / Tomorrow lists on the Today page)
  (function () {
    function sec(el) { return el && el.closest('.sa-sec'); }
    function boxes(s) { return Array.prototype.slice.call(s.querySelectorAll('input.sa-box')); }
    function count(s) {
      var n = boxes(s).filter(function (b) { return b.checked; }).length;
      var t = s.querySelector('.sa-n'), b = s.querySelector('.sa-send');
      if (t) t.textContent = n + ' selected';
      if (b) { b.textContent = 'Send ' + n + ' load' + (n === 1 ? '' : 's') + ' to drivers'; b.disabled = !n; }
      boxes(s).forEach(function (x) { var d = x.closest('details, .sa-row, .ws-row'); if (d) d.classList.toggle('sa-picked', x.checked); });
    }
    function pickTodo(s) { boxes(s).forEach(function (b) { b.checked = b.getAttribute('data-todo') === '1'; }); count(s); }
    document.addEventListener('click', function (e) {
      var t = e.target;
      if (!t || !t.closest) return;
      var box = t.closest('.sa-pick');
      if (box) {          // the checkbox lives in the row's summary: tick it without opening the row
        if (t.matches('input.sa-box')) return;      // the box itself: the browser ticks it (count on 'change')
        e.preventDefault();                          // the space around it: tick it here, don't open the row
        var b = box.querySelector('input.sa-box');
        if (b) { b.checked = !b.checked; count(sec(b)); }
        return;
      }
      var s = sec(t);
      if (!s) return;
      if (t.closest('.sa-go')) { s.classList.add('sa-on'); pickTodo(s); }
      else if (t.closest('.sa-stop')) { s.classList.remove('sa-on'); boxes(s).forEach(function (b) { b.checked = false; }); count(s); if (window.htmx) htmx.trigger(document.body, 'refresh'); }
      else if (t.closest('.sa-all')) { pickTodo(s); }
    });
    document.addEventListener('change', function (e) {
      var b = e.target;
      if (b && b.matches && b.matches('input.sa-box')) count(sec(b));
    });
    // v4.6.9: Send goes to the server in the background - the page stays, rows show "sending…" then ✓ by themselves
    document.addEventListener('submit', function (e) {
      var f = e.target;
      if (!f || !f.classList || !f.classList.contains('sa-bar')) return;
      if (!window.fetch || !window.FormData) return;          // old browser: the normal way (page reloads)
      e.preventDefault();
      var s = sec(f), b = f.querySelector('.sa-send');
      var picked = boxes(s).filter(function (x) { return x.checked; });
      if (!picked.length) return;
      if (b) { b.disabled = true; b.textContent = 'Starting…'; }
      var fd = new FormData(f);
      fetch(f.action, { method: 'POST', body: fd, credentials: 'same-origin', headers: { 'X-Background': '1' } })
        .then(function (r) { if (!r.ok) throw new Error('HTTP ' + r.status); return r.json(); })
        .then(function (job) {
          picked.forEach(function (x) {
            var d = x.closest('details, .sa-row, .ws-row'), tags = d && d.querySelector('.tags, .sa-st, .ws-del');
            if (tags && !tags.querySelector('.sa-going')) {
              var old = tags.querySelector('.sa-sent'); if (old) old.remove();
              var sp = document.createElement('span'); sp.className = 'sa-sent sa-going'; sp.textContent = '📨 sending…';
              tags.insertBefore(sp, tags.firstChild);
            }
            x.checked = false;
          });
          s.classList.remove('sa-on'); count(s);
          var n = job.total;
          if (window.ftToast) ftToast('Sending ' + n + ' load' + (n === 1 ? '' : 's') + ' in the background — you can keep working.' +
            (job.skipped && job.skipped.length ? ' (' + job.skipped.length + ' already being sent)' : ''));
          follow(job.id);
        })
        .catch(function () {                                   // couldn't start it in the background: the normal way
          f.dataset.sending = '1'; HTMLFormElement.prototype.submit.call(f);
        });
    });
    function follow(id) {
      try { sessionStorage.setItem('ftSendJob', id); } catch (x) { /* private window */ }
      var tick = function () {
        fetch('/loads/send-many/' + id, { credentials: 'same-origin' })
          .then(function (r) { if (r.status === 404) return null; return r.json(); })
          .then(function (j) {
            if (!j) { try { sessionStorage.removeItem('ftSendJob'); } catch (x) {} return; }
            if (!j.done) { setTimeout(tick, 1500); return; }
            try { sessionStorage.removeItem('ftSendJob'); } catch (x) {}
            var p = j.problems || [];
            if (window.ftToast) {
              ftToast('Sent ' + j.sent + ' load' + (j.sent === 1 ? '' : 's') + (p.length ? ' · ' + p.length + ' problem' + (p.length === 1 ? '' : 's') : ' · 0 problems') + '.', p.length ? 'warn' : 'ok');
              p.slice(0, 3).forEach(function (m) { ftToast(m, 'error'); });
              if (p.length > 3) ftToast('…and ' + (p.length - 3) + ' more — those rows show 📨 failed (point at it for why).', 'error');
            }
            if (window.htmx) htmx.trigger(document.body, 'refresh');
          })
          .catch(function () { setTimeout(tick, 4000); });
      };
      setTimeout(tick, 1200);
    }
    try { var running = sessionStorage.getItem('ftSendJob'); if (running) follow(running); } catch (x) { /* ignore */ }
  })();

})();

// v4.6.14: the ⋮ menu floats over the page (placed next to its button, flips up near the bottom of the screen)
(function () {
  function place(d) {
    var pop = d.querySelector('.row-menu-pop'), btn = d.querySelector('summary');
    if (!pop || !btn) return;
    var r = btn.getBoundingClientRect(), w = pop.offsetWidth, h = pop.offsetHeight;
    var left = Math.max(8, Math.min(r.right - w, window.innerWidth - w - 8));
    var top = r.bottom + 4;
    if (top + h > window.innerHeight - 8 && r.top - h - 4 > 8) top = r.top - h - 4;
    pop.style.left = left + 'px';
    pop.style.top = top + 'px';
  }
  document.addEventListener('toggle', function (e) {
    var d = e.target;
    if (!d.matches || !d.matches('details.row-menu') || !d.open) return;
    document.querySelectorAll('details.row-menu[open]').forEach(function (o) { if (o !== d) o.open = false; });
    place(d);
  }, true);
  function closeAll() { document.querySelectorAll('details.row-menu[open]').forEach(function (o) { o.open = false; }); }
  window.addEventListener('resize', closeAll);
  document.addEventListener('scroll', function (e) {
    if (e.target.closest && e.target.closest('.row-menu-pop')) return;
    closeAll();
  }, true);
  document.addEventListener('keydown', function (e) { if (e.key === 'Escape') closeAll(); });
})();

// v4.6.13: settlement ⋮ menu -> Edit numbers / Add layover / Move open a panel right under the load's line
(function () {
  document.addEventListener('click', function (e) {
    var t = e.target;
    // a click outside an open ⋮ menu closes it
    document.querySelectorAll('details.row-menu[open]').forEach(function (d) { if (!d.contains(t)) d.open = false; });
    var b = t.closest && t.closest('[data-panel]');
    if (!b) return;
    var row = document.getElementById(b.getAttribute('data-panel'));
    if (!row) return;
    e.preventDefault();
    var show = b.getAttribute('data-show') || 'edit';
    var menu = b.closest('details.row-menu');
    if (menu) menu.open = false;
    var same = !row.hidden && row.dataset.on === show && !menu;    // Cancel / the same choice again closes it
    document.querySelectorAll('tr.rp-open').forEach(function (r) { r.classList.remove('rp-open'); });
    document.querySelectorAll('tr.row-panel').forEach(function (r) { r.hidden = true; });
    if (same) return;
    row.hidden = false;
    row.dataset.on = show;
    var owner = b.closest('tr');                 // the load's line (its layover lines sit between it and the panel)
    if (owner && !owner.classList.contains('row-panel')) owner.classList.add('rp-open');
    row.querySelectorAll('[data-part]').forEach(function (p) { p.hidden = p.getAttribute('data-part') !== show; });
    var sel = b.getAttribute('data-focus') === 'extra' ? '.rp-extras input[name=amount]' : '[data-part="' + show + '"] input:not([type=hidden]):not([type=radio])';
    var f = row.querySelector(sel);
    if (f) f.focus();
  });
})();

// v4.8: phone - "More" and the search button open the menu drawer (the search box is in the menu)
(function () {
  var h = document.documentElement, bd = document.getElementById('side-backdrop');
  function openDrawer(focus) {
    h.classList.add('side-drawer'); if (bd) bd.hidden = false;
    if (focus) { var s = document.getElementById('gsearch'); if (s) setTimeout(function () { s.focus(); }, 60); }
  }
  document.addEventListener('click', function (e) {
    var m = e.target.closest && e.target.closest('[data-more-menu], [data-focus-search]');
    if (!m) return;
    e.preventDefault();
    if (window.matchMedia('(max-width: 760px)').matches) openDrawer(m.hasAttribute('data-focus-search'));
    else { var s = document.getElementById('gsearch'); if (s) s.focus(); }
  });
})();

// v4.8: ＋ menus - Cancel closes, a click outside closes, one open at a time; Deduction / Bonus switch shows its fields
(function () {
  function closePlus(except) {
    document.querySelectorAll('details.plus-menu[open]').forEach(function (d) { if (d !== except) d.open = false; });
  }
  document.addEventListener('click', function (e) {
    var t = e.target;
    var c = t.closest && t.closest('[data-close-menu]');
    if (c) { e.preventDefault(); var d = c.closest('details'); if (d) d.open = false; return; }
    var inside = t.closest && t.closest('details.plus-menu');
    closePlus(inside);
    // a [data-reveal] button inside a ⋮ menu closes the menu
    var r = t.closest && t.closest('.row-menu-pop [data-reveal], .more-pop [data-reveal]');   // v5.3.15: the load page's ⋯ too
    if (r) { var m = r.closest('details.row-menu, details.more-menu'); if (m) m.open = false; }
  });
  document.addEventListener('keydown', function (e) { if (e.key === 'Escape') closePlus(null); });
  document.addEventListener('toggle', function (e) {
    var d = e.target;
    if (!d.matches || !d.matches('details.plus-menu') || !d.open) return;
    var f = d.querySelector('.plus-pop input:not([type=hidden]):not([type=radio]):not([disabled]):not(.combo-q), .plus-pop .combo-btn:not([disabled]), .plus-pop select:not(.sel-native)');
    if (f) setTimeout(function () { f.focus(); }, 30);
  }, true);
  function syncKind(form) {
    var k = (form.querySelector('input[name=kind]:checked') || {}).value;
    form.querySelectorAll('[data-for-kind]').forEach(function (el) {
      var on = el.getAttribute('data-for-kind') === k;
      el.hidden = !on;
      el.querySelectorAll('input, select').forEach(function (i) { i.disabled = !on; });
      if (el.matches('input, select')) el.disabled = !on;
    });
  }
  document.addEventListener('change', function (e) {
    var f = e.target.closest && e.target.closest('[data-kind-form]');
    if (f && e.target.name === 'kind') syncKind(f);
  });
  window.ftPage.add(function () { document.querySelectorAll('[data-kind-form]').forEach(syncKind); });
  // v5.3.13: Unassigned → "It's not a new load…": A document / The same load shows its own fields and button
  function syncWhat(form) {
    var w = (form.querySelector('input[name=what]:checked') || {}).value;
    form.querySelectorAll('[data-for-what]').forEach(function (el) { el.hidden = el.getAttribute('data-for-what') !== w; });
  }
  document.addEventListener('change', function (e) {
    var f = e.target.closest && e.target.closest('[data-what-form]');
    if (f && e.target.name === 'what') syncWhat(f);
  });
  window.ftPage.add(function () { document.querySelectorAll('[data-what-form]').forEach(syncWhat); });
})();

// v4.8: the back link remembers where you came from ("← Settlements · week 43 · Elliot Harlow").
// Every page says what it is in <meta name="ft-here">; a click on a link inside the app saves this page; a detail page
// (load, driver, a fuel report) shows "← <that page>" instead of its default back link.
(function () {
  var here = (document.querySelector('meta[name="ft-here"]') || {}).content || document.title;
  function save() {
    try { sessionStorage.setItem('ftBack', JSON.stringify({ url: location.pathname + location.search, label: here })); } catch (e) { /* ignore */ }
  }
  document.addEventListener('click', function (e) {
    var a = e.target.closest && e.target.closest('a[href]');
    if (!a || a.target === '_blank' || e.metaKey || e.ctrlKey || e.shiftKey) return;
    var u; try { u = new URL(a.href, location.href); } catch (err) { return; }
    if (u.origin !== location.origin || u.pathname === location.pathname || a.hasAttribute('data-back')) return;
    save();
  }, true);
  window.ftPage.add(function () {
    here = (document.querySelector('meta[name="ft-here"]') || {}).content || document.title;
    var b = document.querySelector('a.back-link[data-back]');
    if (!b) return;
    var got = null;
    try { got = JSON.parse(sessionStorage.getItem('ftBack') || 'null'); } catch (e) { got = null; }
    if (got && got.url && got.url.split('?')[0] !== location.pathname) {
      b.href = got.url;
      b.textContent = '← ' + got.label;
    }
    b.hidden = false;
  });
})();

// v4.8: Loads - a click on a row opens the load on the side (links, ⋮ and buttons in the row work as before)
window.ftPage.add(function (signal) {          // v5.3.10: again after a swap
  var box = document.getElementById('peek');
  if (!box) return;
  var o = signal ? {signal: signal} : false;
  var inner = box.querySelector('.peek-in'), on = null;
  function close() { box.hidden = true; if (on) on.classList.remove('peek-on'); on = null; }
  document.addEventListener('click', function (e) {
    if (e.target.closest('[data-peek-close]')) { close(); return; }
    var tr = e.target.closest('tr[data-peek]');
    if (!tr || e.target.closest('a, button, details, input, select, label')) return;
    if (on === tr && !box.hidden) { close(); return; }
    if (on) on.classList.remove('peek-on');
    on = tr; tr.classList.add('peek-on');
    inner.innerHTML = '<p class="muted">Loading…</p>'; box.hidden = false;
    fetch(tr.getAttribute('data-peek'), { credentials: 'same-origin' }).then(function (r) { return r.text(); })
      .then(function (h) { if (on === tr) inner.innerHTML = h; })
      .catch(function () { inner.innerHTML = '<p class="muted">Couldn\'t load it — open the load instead.</p>'; });
  }, o);
  document.addEventListener('keydown', function (e) { if (e.key === 'Escape' && !box.hidden) close(); }, o);
});

// v4.8: BOLs - a click on a BOL shows it next to the list
window.ftPage.add(function (signal) {          // v5.3.10: again after a swap
  var pv = document.getElementById('bol-pv');
  if (!pv) return;
  var o = signal ? {signal: signal} : false;
  var f = document.getElementById('bol-pv-f'), t = document.getElementById('bol-pv-t'), o = document.getElementById('bol-pv-open'),
      none = document.getElementById('bol-pv-none'), on = null;
  function show(row) {
    var a = row.querySelector('a.bol-thumb');
    if (on) on.classList.remove('pv-on');
    on = row; row.classList.add('pv-on');
    var title = row.querySelector('.bol-title');
    t.textContent = title ? title.textContent.replace(/\s+/g, ' ').trim() : 'Preview';
    if (!a) { f.hidden = true; none.hidden = false; none.textContent = 'Marked received without a file.'; o.hidden = true; return; }
    var href = a.getAttribute('href');
    f.hidden = false; none.hidden = true; o.hidden = false; o.href = href;
    f.src = href + (href.indexOf('?') < 0 ? '?' : '&') + 'preview=1';
  }
  document.addEventListener('click', function (e) {
    var row = e.target.closest('article.bol-row');
    if (!row || e.target.closest('a, button, form, select, input, label, details')) return;
    show(row);
  }, o);
  var first = document.querySelector('article.bol-row');
  if (first && window.matchMedia('(min-width: 1100px)').matches) show(first);
});

/* v5.0: installable web app - the service worker only keeps the app's own files (see /static/sw.js) */
if ('serviceWorker' in navigator && window.isSecureContext) {
  window.addEventListener('load', function () { navigator.serviceWorker.register('/sw.js', {scope: '/'}).catch(function () {}); });
}


/* v5.2.5 Factoring: tick boxes + bar, and My order (drag ⋮⋮ on a computer, ▲▼ on the phone) */
window.ftPage.add(function (signal) {
  var tbl = document.querySelector('table.fact-table[data-fact-tab]');
  if (!tbl) return;
  var on = signal ? {signal: signal} : false;
  var bar = document.querySelector('[data-fact-bar]'), all = tbl.querySelector('.fsel-all');
  var money = function (v) { return '$' + v.toFixed(2).replace(/\B(?=(\d{3})+(?!\d))/g, ','); };
  function boxes() { return Array.prototype.slice.call(tbl.querySelectorAll('input.fsel')); }
  function update() {
    var n = 0, sum = 0, bs = boxes();
    bs.forEach(function (b) {
      var tr = b.closest('tr');
      tr.classList.toggle('sel', b.checked);
      if (b.checked) { n++; sum += parseFloat(tr.getAttribute('data-amount')) || 0; }
    });
    if (bar) {
      bar.hidden = !n;
      bar.querySelector('[data-fact-n]').textContent = n;
      bar.querySelector('[data-fact-sum]').textContent = money(sum);
    }
    if (all) { all.checked = n > 0 && n === bs.length; all.indeterminate = n > 0 && n < bs.length; }
  }
  tbl.addEventListener('change', function (e) {
    if (e.target === all) boxes().forEach(function (b) { b.checked = all.checked; });
    if (e.target === all || e.target.classList.contains('fsel')) update();
  });
  var clr = document.querySelector('[data-fact-clear]');
  if (clr) clr.addEventListener('click', function () { boxes().forEach(function (b) { b.checked = false; }); update(); });
  update();                                   // the browser may keep ticks after Back

  // v5.3.2: dragging works in any order; when the list was sorted by a column it becomes My order (the page reloads)
  var mine = tbl.hasAttribute('data-mine');
  var tab = tbl.getAttribute('data-fact-tab');
  function rows() { return Array.prototype.slice.call(tbl.querySelectorAll('tr.fact-row')); }
  function ids() { return rows().map(function (r) { return r.getAttribute('data-id'); }); }
  function place(tr, ref, after) {               // a load's row + its panel row move together
    var panel = document.getElementById('fm-' + tr.getAttribute('data-id'));
    var anchor = after ? (document.getElementById('fm-' + ref.getAttribute('data-id')) || ref).nextSibling : ref;
    ref.parentNode.insertBefore(tr, anchor);
    if (panel) tr.parentNode.insertBefore(panel, tr.nextSibling);
  }
  function save(was) {
    var now = ids();
    if (now.join(',') === was.join(',')) return;
    var fd = new FormData();
    fd.append('tab', tab); fd.append('was', was.join(',')); fd.append('ids', now.join(',')); fd.append('ajax', '1');
    if (!mine) fd.append('mine', '1');
    fetch('/factoring/order', {method: 'POST', body: fd, credentials: 'same-origin'}).then(function (r) {
      if (!r.ok) throw new Error(r.status);
      if (!mine) window.ftSoft.reload();          // v5.3.9: the list is redrawn in place (My order)
    }).catch(function () { window.ftToast('The new order was not saved - check the connection and try again.', 'error'); window.ftSoft.reload(); });
  }
  // ▲▼ (phone)
  tbl.addEventListener('click', function (e) {
    var b = e.target.closest && e.target.closest('[data-fmove]');
    if (!b) return;
    var tr = b.closest('tr.fact-row'), list = rows(), i = list.indexOf(tr), d = +b.getAttribute('data-fmove');
    var other = list[i + d];
    if (!other) return;
    var was = ids();
    place(tr, other, d > 0);
    save(was);
    tr.scrollIntoView({block: 'nearest'});
  });
  // drag ⋮⋮ (pointer events: mouse and touch pen alike)
  var drag = null;
  tbl.addEventListener('pointerdown', function (e) {
    var g = e.target.closest && e.target.closest('.fgrip');
    if (!g || e.button !== 0) return;
    e.preventDefault();
    drag = {tr: g.closest('tr.fact-row'), was: ids(), target: null, after: false};
    drag.tr.classList.add('lifted');
    document.body.style.cursor = 'grabbing';
  });
  function clearMarks() { rows().forEach(function (r) { r.classList.remove('drop-before', 'drop-after'); }); }
  document.addEventListener('pointermove', function (e) {
    if (!drag) return;
    var el = document.elementFromPoint(e.clientX, e.clientY), tr = el && el.closest && el.closest('tr.fact-row');
    clearMarks();
    if (!tr || tr === drag.tr || !tbl.contains(tr)) { drag.target = null; return; }
    var r = tr.getBoundingClientRect(), after = e.clientY > r.top + r.height / 2;
    drag.target = tr; drag.after = after;
    tr.classList.add(after ? 'drop-after' : 'drop-before');
  }, on);
  document.addEventListener('pointerup', function () {
    if (!drag) return;
    var d = drag; drag = null;
    clearMarks(); d.tr.classList.remove('lifted'); document.body.style.cursor = '';
    if (d.target) { place(d.tr, d.target, d.after); save(d.was); }
  }, on);
});

/* v5.3.4 / v5.3.5 Settlements: tick drivers' open checks (left list) → Send & pay / Mark paid; drag ⋮⋮ = My order */
window.ftPage.add(function (signal) {
  var on = signal ? {signal: signal} : false;
  var money = function (v) { return '$' + v.toFixed(2).replace(/\B(?=(\d{3})+(?!\d))/g, ','); };
  var list = document.querySelector('.settle-list'), bar = document.querySelector('[data-drv-bar]');
  if (list && bar) {
    var all = list.querySelector('.dsel-all');
    var boxes = function () { return Array.prototype.slice.call(list.querySelectorAll('input.dsel')); };
    var picked = function () { return boxes().filter(function (b) { return b.checked; }); };
    var update = function () {
      var p = picked(), sum = 0;
      p.forEach(function (b) { sum += parseFloat(b.getAttribute('data-check')) || 0; });
      boxes().forEach(function (b) { b.closest('.drv-line').classList.toggle('sel', b.checked); });
      bar.hidden = !p.length;
      bar.querySelectorAll('[data-drv-n]').forEach(function (x) { x.textContent = p.length; });
      bar.querySelector('[data-drv-s]').textContent = p.length === 1 ? '' : 's';
      bar.querySelector('[data-drv-sum]').textContent = money(sum);
      if (all) { all.checked = p.length > 0 && p.length === boxes().length; all.indeterminate = p.length > 0 && p.length < boxes().length; }
    };
    list.addEventListener('change', function (e) {
      if (e.target === all) boxes().forEach(function (b) { b.checked = all.checked; });
      if (e.target === all || e.target.classList.contains('dsel')) update();
    });
    bar.querySelector('[data-drv-clear]').addEventListener('click', function () { boxes().forEach(function (b) { b.checked = false; }); update(); });
    bar.addEventListener('click', function (e) {          // asks once, naming what's unusual
      var b = e.target.closest && e.target.closest('[data-drv-go]');
      if (!b) return;
      var p = picked(), send = b.getAttribute('data-drv-go') === 'send';
      var cnt = function (f) { return p.filter(f).length; };
      var nf = cnt(function (x) { return x.getAttribute('data-nofuel') === '1'; });
      var wt = cnt(function (x) { return +x.getAttribute('data-wait') > 0; });
      var nr = send ? cnt(function (x) { return x.getAttribute('data-reach') === '0'; }) : 0;
      var notes = [];
      if (nf) notes.push(nf + ' with no fuel lines');
      if (wt) notes.push(wt + ' with loads still waiting for a BOL');
      if (nr) notes.push(nr + " can't be reached (no Telegram / email) - not sent = not marked paid");
      var msg = (send ? 'Send ' : 'Mark paid ') + p.length + ' check' + (p.length === 1 ? '' : 's') +
        (send ? ' to the drivers and mark them paid' : ' without sending') + ' · ' + bar.querySelector('[data-drv-sum]').textContent + '?' +
        (notes.length ? '\n\n' + notes.join('\n') : '');
      if (!confirm(msg)) e.preventDefault();
    });
    update();
  }

  var tbl = document.querySelector('table.rev-table');
  var form = document.getElementById('rev-sortf');
  if (!tbl || !form) return;
  // drag ⋮⋮: the new order is saved (My order) and the page reloads
  var action = form.getAttribute('action').replace(/\/sort$/, '/order');
  var drag = null;
  function rows() { return Array.prototype.slice.call(tbl.querySelectorAll('tr.rev-row')); }
  function clearMarks() { rows().forEach(function (r) { r.classList.remove('drop-before', 'drop-after'); }); }
  tbl.addEventListener('pointerdown', function (e) {
    var g = e.target.closest && e.target.closest('.fgrip');
    if (!g || e.button !== 0) return;
    e.preventDefault();
    drag = {tr: g.closest('tr.rev-row'), target: null, after: false};
    drag.tr.classList.add('lifted');
    document.body.style.cursor = 'grabbing';
  });
  document.addEventListener('pointermove', function (e) {
    if (!drag) return;
    var el = document.elementFromPoint(e.clientX, e.clientY), tr = el && el.closest && el.closest('tr.rev-row');
    clearMarks();
    if (!tr || tr === drag.tr || !tbl.contains(tr)) { drag.target = null; return; }
    var r = tr.getBoundingClientRect(), after = e.clientY > r.top + r.height / 2;
    drag.target = tr; drag.after = after;
    tr.classList.add(after ? 'drop-after' : 'drop-before');
  }, on);
  document.addEventListener('pointerup', function () {
    if (!drag) return;
    var d = drag; drag = null;
    clearMarks(); d.tr.classList.remove('lifted'); document.body.style.cursor = '';
    if (!d.target) return;
    var keys = rows().map(function (r) { return r.getAttribute('data-key'); });
    var me = d.tr.getAttribute('data-key');
    keys.splice(keys.indexOf(me), 1);
    keys.splice(keys.indexOf(d.target.getAttribute('data-key')) + (d.after ? 1 : 0), 0, me);
    var fd = new FormData(); fd.append('items', keys.join(',')); fd.append('ajax', '1');
    fetch(action, {method: 'POST', body: fd, credentials: 'same-origin'}).then(function (r) { return r.json(); })
      .then(function (j) { if (!j.ok) throw new Error('not saved'); window.ftSoft.reload(); })      // v5.3.9: redrawn in place
      .catch(function () { window.ftToast('The new order was not saved - check the connection and try again.', 'error'); window.ftSoft.reload(); });
  }, on);
});

/* v5.3.9: buttons work without reloading the page (owner, 11/04 - "option 2").
 * On a page whose <main> has data-soft, a form that changes something is sent in the background; the server does
 * exactly what it did before and draws the page as before; only <main> (+ the menu counts) is put in place of the old
 * one - the scroll stays, a message shows. Links between the page's own views (data-soft="/settlements /settlements/totals")
 * open the same way. Not here: forms with data-hard / target / hx-*, files (.pdf, .xlsx, a zip comes back as a download),
 * pages without data-soft (they open normally). The rules and numbers stay on the server only. */
(function () {
  'use strict';
  var busy = false, busyTimer = null;
  function soft() { return document.querySelector('main[data-soft]'); }
  function paths(m) { return ((m && m.getAttribute('data-soft')) || '').split(/\s+/).filter(Boolean); }
  function isFile(u) { return /\.(pdf|xlsx|xls|csv|zip)$/i.test(u.pathname); }
  function setBusy(on) {
    busy = on;
    clearTimeout(busyTimer);
    if (on) busyTimer = setTimeout(function () { document.documentElement.classList.add('ft-busy'); }, 250);
    else document.documentElement.classList.remove('ft-busy');
  }
  function stash(msgs) { try { sessionStorage.setItem('ftToasts', JSON.stringify(msgs)); } catch (e) { /* ignore */ } }
  function flashes(root) {
    return Array.prototype.map.call(root.querySelectorAll(':scope > .flash'), function (f) {
      return {msg: f.textContent.trim(), kind: f.classList.contains('error') ? 'error' : (f.classList.contains('warn') ? 'warn' : 'ok')};
    });
  }
  // boxes that scroll inside the page (the drivers list, wide tables) keep their place too
  var KEEP = '.drv-scroll, .table-scroll, [data-keep-scroll]';

  // v5.3.10: scripts already on the page (a <script src> runs once); a page's own <script> blocks run again after a swap
  var loaded = {};
  document.querySelectorAll('script[src]').forEach(function (sc) { loaded[sc.src] = true; });
  function addScript(src) {
    return new Promise(function (ok) {
      if (loaded[src]) { ok(); return; }
      var sc = document.createElement('script');
      sc.src = src; sc.onload = sc.onerror = function () { loaded[src] = true; ok(); };
      document.head.appendChild(sc);
    });
  }
  function headAssets(doc) {          // what the new page needs in <head> (e.g. the map's style and script)
    doc.head.querySelectorAll('link[rel=stylesheet]').forEach(function (l) {
      var href = new URL(l.getAttribute('href'), location.href).href;
      var have = Array.prototype.some.call(document.querySelectorAll('link[rel=stylesheet]'), function (x) { return x.href === href; });
      if (!have) { var n = document.createElement('link'); n.rel = 'stylesheet'; n.href = href; document.head.appendChild(n); }
    });
    return Array.prototype.reduce.call(doc.head.querySelectorAll('script[src]'), function (p, sc) {
      return p.then(function () { return addScript(new URL(sc.getAttribute('src'), location.href).href); });
    }, Promise.resolve());
  }
  function runScripts(root) {          // in order; an inline one waits for the <script src> before it
    return Array.prototype.reduce.call(root.querySelectorAll('script'), function (p, old) {
      return p.then(function () {
        if (old.src) return addScript(old.src);
        var sc = document.createElement('script');
        sc.textContent = old.textContent;
        old.replaceWith(sc);            // a new script element runs when it is put in
      });
    }, Promise.resolve());
  }
  function htmxEvent(name, el) {        // the code that keeps open rows / panels after a live refresh does the same here
    try { document.body.dispatchEvent(new CustomEvent(name, {bubbles: true, detail: {target: el, elt: el, ftSoft: true}})); } catch (e) { /* old browser */ }
  }
  function scrolls(m) { return Array.prototype.map.call(m.querySelectorAll(KEEP), function (el) { return [el.scrollTop, el.scrollLeft]; }); }

  function swap(html, url, how) {
    var doc = new DOMParser().parseFromString(html, 'text/html');
    var nm = doc.querySelector('main');
    if (!nm || !nm.hasAttribute('data-soft')) {      // another kind of page (sign-in, a load…): open it normally
      if (nm) stash(flashes(nm));
      location.assign(url);
      return;
    }
    var old = soft() || document.querySelector('main');
    var y = window.scrollY, x = window.scrollX, inner = scrolls(old);
    var msgs = flashes(nm);
    return headAssets(doc).then(function () {
    document.querySelectorAll('details.row-menu[open], details.plus-menu[open]').forEach(function (d) { d.open = false; });
    htmxEvent('htmx:beforeSwap', old);
    nm.querySelectorAll('script').forEach(function (sc) { sc.type = 'text/x-ft-wait'; });   // not run by the parser copy
    old.replaceWith(nm);
    if (window.ftLiveSnap) window.ftLiveSnap();         // v5.3.21: the new page's live part, before its pickers are built
    nm.querySelectorAll('script[type="text/x-ft-wait"]').forEach(function (sc) { sc.removeAttribute('type'); });
    ['side-badges', 'nav-badges'].forEach(function (id) {
      var a = document.getElementById(id), b = doc.getElementById(id);
      if (a && b) a.innerHTML = b.innerHTML;
    });
    document.body.classList.toggle('compact', doc.body.classList.contains('compact'));   // v5.3.11: Settings → Compact
    var here = doc.querySelector('meta[name="ft-here"]'), mine = document.querySelector('meta[name="ft-here"]');
    if (here && mine) mine.content = here.content;
    window.__ftBaseTitle = doc.title.replace(/^\(\d+\) /, '');
    if (window.ftTitle) window.ftTitle(); else document.title = doc.title;
    var u = new URL(url, location.href);
    if (u.pathname + u.search !== location.pathname + location.search) {
      if (how === 'link') history.pushState({ftSoft: 1}, '', u.pathname + u.search);
      else history.replaceState({ftSoft: 1}, '', u.pathname + u.search);
    }
    if (how === 'link') window.scrollTo(0, 0);
    else {
      window.scrollTo(x, y);
      var k = nm.querySelectorAll(KEEP);
      inner.forEach(function (p, i) { if (k[i]) { k[i].scrollTop = p[0]; k[i].scrollLeft = p[1]; } });
    }
    if (window.htmx) htmx.process(nm);
    return runScripts(nm).then(function () {
    window.ftPage.run();
    htmxEvent('htmx:afterSwap', nm);
    // the message is on the page as before; scrolled down, it also pops up
    if (how !== 'link') msgs.forEach(function (m, i) {
      var f = nm.querySelectorAll(':scope > .flash')[i];
      if (!f || f.getBoundingClientRect().bottom < 0) window.ftToast(m.msg, m.kind);
    });
    try { document.dispatchEvent(new CustomEvent('ft:swapped')); } catch (e) { /* old browser */ }
    });
    });
  }

  function download(r) {
    var cd = r.headers.get('content-disposition') || '', name = 'download';
    var m = /filename\*=UTF-8''([^;]+)/i.exec(cd) || /filename="?([^";]+)"?/i.exec(cd);
    if (m) { try { name = decodeURIComponent(m[1]); } catch (e) { name = m[1]; } }
    return r.blob().then(function (b) {
      var a = document.createElement('a');
      a.href = URL.createObjectURL(b); a.download = name;
      document.body.appendChild(a); a.click();
      setTimeout(function () { URL.revokeObjectURL(a.href); a.remove(); }, 4000);
    });
  }

  // v5.3.23: "check the connection" only when the request never reached the server; a refused one says so
  function refused(status) {
    window.ftToast(status === 403 ? "You don't have access to do that."
      : status === 422 ? 'Not saved - the page sent the form without its fields. Reload the page and try again.'
      : 'That did not work - nothing was saved (error ' + status + '). Try again.', 'error');
  }
  function go(url, opts, how) {
    setBusy(true);
    var NET = {};
    return fetch(url, Object.assign({credentials: 'same-origin', headers: {'X-FT-Soft': '1'}}, opts || {}))
      .catch(function () { throw NET; })
      .then(function (r) {
        var ct = r.headers.get('content-type') || '';
        if (ct.indexOf('text/html') < 0) {
          if (!r.ok) { refused(r.status); return; }
          return download(r);
        }
        return r.text().then(function (h) {
          if (!r.ok && !/<main[^>]*data-soft/.test(h)) { refused(r.status); return; }
          return swap(h, r.url || url, how);
        });
      })
      .catch(function (e) {
        if (e === NET) window.ftToast('Not saved - check the connection and try again.', 'error');
        else { if (window.console) console.error(e); window.ftToast('Saved, but the page did not update - reload it to see the change.', 'warn'); }
      })
      .then(function () { setBusy(false); });
  }

  window.ftSoft = {
    // redraw this page in place (after a drag saved the order…); a page without data-soft reloads
    reload: function () { if (soft()) return go(location.href, {}, 'reload'); location.reload(); },
    go: go
  };

  // forms
  window.addEventListener('submit', function (e) {         // on window = after the page's own checks (confirm…)
    var m = soft(), f = e.target, sub = e.submitter || null;
    if (e.defaultPrevented || !m || !f || f.tagName !== 'FORM') return;
    if (!m.contains(f) && !(sub && m.contains(sub))) return;           // the search box in the menu…
    if (f.hasAttribute('data-hard') || (sub && sub.hasAttribute('data-hard')) || f.hasAttribute('hx-post') || f.hasAttribute('hx-get')) return;
    if ((f.getAttribute('target') || '') || (sub && sub.getAttribute('formtarget'))) return;
    var method = ((sub && sub.getAttribute('formmethod')) || f.getAttribute('method') || 'get').toLowerCase();
    var u = new URL((sub && sub.getAttribute('formaction')) || f.getAttribute('action') || location.href, location.href);
    if (u.origin !== location.origin || isFile(u)) return;
    var fd;
    try { fd = sub ? new FormData(f, sub) : new FormData(f); }
    catch (x) { fd = new FormData(f); if (sub && sub.name) fd.append(sub.name, sub.value); }
    if (method === 'get') {
      if (paths(m).indexOf(u.pathname) < 0 && u.pathname !== location.pathname) return;
      e.preventDefault();
      if (busy) return;
      u.search = new URLSearchParams(fd).toString();
      go(u.href, {}, 'link');
      return;
    }
    if (method !== 'post') return;
    e.preventDefault();
    if (busy) return;                                       // one at a time: no double sends
    var btns = Array.prototype.filter.call(f.elements, function (el) { return el.type === 'submit' && !el.disabled; });
    btns.forEach(function (b) { b.disabled = true; });
    go(u.href, {method: 'POST', body: fd}, 'form').then(function () {
      btns.forEach(function (b) { if (document.contains(b)) b.disabled = false; });
    });
  });

  // links between the page's own views (another driver, week, tab)
  document.addEventListener('click', function (e) {
    var m = soft();
    if (!m || e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    var a = e.target.closest && e.target.closest('a[href]');
    if (!a || !m.contains(a) || a.target || a.hasAttribute('download') || a.hasAttribute('data-hard')) return;
    var u; try { u = new URL(a.href, location.href); } catch (x) { return; }
    if (u.origin !== location.origin || isFile(u)) return;
    if (u.pathname === location.pathname && u.search === location.search && u.hash) return;     // #anchor on this page
    if (paths(m).indexOf(u.pathname) < 0) return;
    e.preventDefault();
    if (busy) return;
    go(u.href, {}, 'link');
  });
  window.addEventListener('popstate', function () {
    if (soft()) go(location.href, {}, 'back'); else location.reload();
  });

  // a message carried over from a page that opened normally
  try {
    var t = JSON.parse(sessionStorage.getItem('ftToasts') || '[]');
    sessionStorage.removeItem('ftToasts');
    t.forEach(function (m) { window.ftToast(m.msg, m.kind); });
  } catch (e) { /* ignore */ }

  window.ftPage.run();
})();

// v5.3.23: a search box with data-row-filter="#table" hides the table's rows (tr[data-q]) that don't match - Fleet → Trucks / Trailers
(function () {
  function run(box) {
    var t = document.querySelector(box.getAttribute('data-row-filter'));
    if (!t) return;
    var words = box.value.toLowerCase().trim().split(/\s+/).filter(Boolean), shown = 0, rows = t.querySelectorAll('tr[data-q]');
    rows.forEach(function (r) {
      var q = r.getAttribute('data-q') || '', hit = words.every(function (w) { return q.indexOf(w) >= 0; });
      r.hidden = !hit;
      if (hit) shown++;
      var p = r.nextElementSibling;
      if (!hit && p && p.classList.contains('row-panel')) { p.hidden = true; r.classList.remove('rp-open'); }
    });
    var none = t.querySelector('tr.fl-none');
    if (none) none.hidden = !(rows.length && !shown);
  }
  document.addEventListener('input', function (e) {
    var b = e.target.closest && e.target.closest('[data-row-filter]');
    if (b) run(b);
  });
  document.addEventListener('ft:swapped', function () {           // a search typed before a Save keeps filtering
    document.querySelectorAll('[data-row-filter]').forEach(function (b) { if (b.value) run(b); });
  });
})();

// v5.4.0: Factoring → ⋮ → 📤 Send to OTR - the box is fetched into the load's panel row; with "check the files before
// sending" on, Send waits until every ticked file was opened (👁 Open); 🔎 Find MC asks FMCSA and "Use this" saves the MC
(function () {
  function bodyOf(el) { return el.closest('[data-otr-body]'); }
  function gate(body) {
    var box = body && body.querySelector('.otr-box');
    if (!box) return;
    var send = box.querySelector('[data-otr-send]'), need = box.getAttribute('data-otr-check') === '1', left = 0, ticked = 0;
    box.querySelectorAll('input[name=file]').forEach(function (cb) {
      if (!cb.checked) return;
      ticked++;
      var a = box.querySelector('[data-otr-open="' + cb.value + '"]');
      if (need && a && !a.classList.contains('opened')) left++;
    });
    if (send && !send.hasAttribute('data-hard')) send.disabled = !ticked || left > 0;
    var l = box.querySelector('[data-otr-left]');
    if (l) l.textContent = !ticked ? 'Tick a file to send.' : (left ? left + ' file' + (left > 1 ? 's' : '') + ' still to open.' : '');
  }
  function load(body, url) {
    body.innerHTML = '<p class="small muted">Loading…</p>';
    body.setAttribute('data-src', url);
    var sep = url.indexOf('?') < 0 ? '?' : '&';
    fetch(url + sep + 'next=' + encodeURIComponent(location.pathname + location.search), {credentials: 'same-origin'})
      .then(function (r) { return r.text(); })
      .then(function (h) { body.innerHTML = h; gate(body); })
      .catch(function () { body.innerHTML = '<p class="small bad-text">Not loaded - check the connection and open it again.</p>'; });
  }
  document.addEventListener('click', function (e) {
    var t = e.target;
    var opener = t.closest && t.closest('[data-otr-box]');
    if (opener) {
      var row = document.getElementById(opener.getAttribute('data-panel')), body = row && row.querySelector('[data-otr-body]');
      if (body) setTimeout(function () { if (!row.hidden) load(body, opener.getAttribute('data-otr-box')); }, 0);
      return;
    }
    var o = t.closest && t.closest('[data-otr-open]');
    if (o) { o.classList.add('opened'); o.textContent = '👁 Opened ✓'; gate(bodyOf(o)); return; }
    var f = t.closest && t.closest('[data-otr-find], [data-otr-find-go]');
    if (f) {
      e.preventDefault();
      var b = bodyOf(f), res = b && b.querySelector('[data-otr-results]');
      if (!res) return;
      var url = f.getAttribute('data-otr-find') || f.getAttribute('data-otr-find-go');
      if (f.hasAttribute('data-otr-find')) {
        res.hidden = false;
        res.innerHTML = '<div class="inline-form"><label class="grow">Broker name<input data-otr-q></label>' +
          '<button type="button" class="btn small" data-otr-find-go="' + url + '">Search</button></div><div data-otr-list></div>';
        res.querySelector('[data-otr-q]').value = f.getAttribute('data-q') || '';
      }
      find(res, url);
      return;
    }
    var u = t.closest && t.closest('[data-otr-use]');
    if (u) {
      e.preventDefault();
      var bd = bodyOf(u), fd = new URLSearchParams();
      fd.append('mc', u.getAttribute('data-mc') || ''); fd.append('dot', u.getAttribute('data-dot') || '');
      fd.append('legal_name', u.getAttribute('data-legal') || ''); fd.append('address', u.getAttribute('data-addr') || '');
      fd.append('phone', u.getAttribute('data-phone') || '');
      u.disabled = true;
      fetch(u.getAttribute('data-otr-use'), {method: 'POST', credentials: 'same-origin', body: fd})
        .then(function (r) {
          if (!r.ok) throw new Error(r.status);
          if (bd && bd.getAttribute('data-src')) load(bd, bd.getAttribute('data-src'));   // the MC is saved: box again (with the broker check)
        })
        .catch(function () { u.disabled = false; if (window.ftToast) window.ftToast('Not saved - try again.', 'error'); });
    }
  });
  function find(res, url) {
    var q = (res.querySelector('[data-otr-q]').value || '').trim(), list = res.querySelector('[data-otr-list]');
    if (q.length < 2) { list.innerHTML = '<p class="small muted">Type at least 2 letters of the name.</p>'; return; }
    list.innerHTML = '<p class="small muted">Looking it up in the FMCSA registry…</p>';
    fetch(url + '?q=' + encodeURIComponent(q), {credentials: 'same-origin'})
      .then(function (r) { return r.text(); }).then(function (h) { list.innerHTML = h; })
      .catch(function () { list.innerHTML = '<p class="small bad-text">FMCSA didn\'t answer - check the connection.</p>'; });
  }
  document.addEventListener('keydown', function (e) {          // Enter in the box never sends by accident
    if (e.key !== 'Enter' || !e.target.matches || !e.target.matches('.otr-form input')) return;
    e.preventDefault();
    if (e.target.matches('[data-otr-q]')) {
      var res = e.target.closest('[data-otr-results]'), go = res && res.querySelector('[data-otr-find-go]');
      if (go) find(res, go.getAttribute('data-otr-find-go'));
    }
  });
  document.addEventListener('change', function (e) {
    if (e.target.matches && e.target.matches('.otr-box input[name=file]')) gate(bodyOf(e.target));
  });
})();

// v5.4.2 (owner 11/28): work done in the background (sending settlements). A bar while it runs, on every page; a notice
// that stays until you close it when it's done (what was sent, what wasn't and why). /jobs/mine is asked when a page opens
// and every 3 s while something runs; closing a notice = POST /jobs/<id>/seen.
(function () {
  var box = document.getElementById('jobs');
  if (!box || !window.fetch) return;
  var timer = null, wasRunning = {};
  function esc(t) { return String(t == null ? '' : t).replace(/[&<>"]/g, function (c) { return {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[c]; }); }
  function link(j, x) { return j.week ? '/settlements?week=' + j.week + '&driver=' + x.id : '#'; }
  function render(d) {
    var html = '';
    (d.running || []).forEach(function (j) {
      html += '<div class="job-bar"><span class="job-spin" aria-hidden="true"></span><span>📨 ' + esc(j.title) + ' - <strong>' + j.done +
        ' of ' + j.total + '</strong> done…</span><span class="job-meter"><i style="width:' + Math.round(100 * j.done / Math.max(1, j.total)) + '%"></i></span></div>';
    });
    (d.finished || []).forEach(function (j) {
      var bad = j.bad.length || j.state === 'stopped';
      html += '<div class="job-note ' + (bad ? 'bad' : 'ok') + '" data-job="' + esc(j.id) + '">' +
        '<button type="button" class="job-x" data-job-x="' + esc(j.id) + '" aria-label="Close">✕</button>' +
        '<strong>' + (j.state === 'stopped' ? '⚠ Sending stopped (the app restarted)' : (bad ? '⚠ ' : '✓ ') + j.ok + ' of ' + j.total +
          (j.total === 1 ? ' check' : ' checks') + ' sent and marked paid') + '</strong>' +
        '<div class="small muted">' + esc(j.title.replace(/^Sending /, '')) + '</div>' +
        j.bad.map(function (x) { return '<div class="job-line">✗ <a href="' + link(j, x) + '">' + esc(x.name) + '</a>: ' + esc(x.text) + '</div>'; }).join('') +
        (j.state === 'stopped' && j.left.length ? '<div class="job-line">Not sent: ' + j.left.length + ' - open Settlements and check the ones not marked paid.</div>' : '') +
        '</div>';
    });
    box.innerHTML = html;
    box.hidden = !html;
  }
  function poll() {
    clearTimeout(timer);
    fetch('/jobs/mine', {credentials: 'same-origin', headers: {'Accept': 'application/json'}})
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) {
        if (!d) return;
        render(d);
        var now = {};
        (d.running || []).forEach(function (j) { now[j.id] = 1; });
        var ended = Object.keys(wasRunning).some(function (k) { return !now[k]; });
        wasRunning = now;
        if (ended && /^\/settlements/.test(location.pathname) && window.ftSoft) window.ftSoft.reload();   // Paid / Sent tags
        if ((d.running || []).length) timer = setTimeout(poll, 3000);
      })
      .catch(function () { timer = setTimeout(poll, 10000); });
  }
  document.addEventListener('click', function (e) {
    var x = e.target.closest && e.target.closest('[data-job-x]');
    if (!x) return;
    var id = x.getAttribute('data-job-x'), n = x.closest('.job-note');
    if (n) n.remove();
    if (!box.children.length) box.hidden = true;
    fetch('/jobs/' + encodeURIComponent(id) + '/seen', {method: 'POST', credentials: 'same-origin'});
  });
  document.addEventListener('ft:swapped', poll);        // a send started from an in-place button
  window.ftJobs = {poll: poll};
  poll();
})();

// v5.4.3 (owner 11/30): New load - OTR's broker check for the broker MC # (typed, or filled in from the PDF).
// The answer shows under the field; the server reuses a check from the last 12 hours.
(function () {
  function ask(inp) {
    var box = inp.parentNode.querySelector('[data-otr-mc-ans]');
    if (!box) return;
    var mc = (inp.value || '').replace(/\D/g, '');
    if (!mc) { box.textContent = ''; box.className = 'small otr-mc-ans'; delete inp.dataset.asked; return; }
    if (inp.dataset.asked === mc) return;
    inp.dataset.asked = mc;
    box.className = 'small otr-mc-ans muted';
    box.textContent = 'Asking OTR…';
    fetch('/brokers/otr-mc?mc=' + encodeURIComponent(mc), {credentials: 'same-origin', headers: {'Accept': 'application/json'}})
      .then(function (r) { return r.json(); })
      .then(function (j) {
        if (inp.dataset.asked !== mc) return;
        var tone = {approved: 'ok', call: 'warn', not: 'bad'}[j.status] || 'muted';
        var icon = {approved: '✓ ', call: '⚠ ', not: '✕ '}[j.status] || '';
        box.className = 'small otr-mc-ans otr-' + tone;
        box.textContent = j.word ? icon + j.word + (j.broker ? ' · ' + j.broker : '') + (j.message ? ' · ' + j.message : '') : (j.message || '');
      })
      .catch(function () {
        if (inp.dataset.asked !== mc) return;
        delete inp.dataset.asked;
        box.className = 'small otr-mc-ans muted';
        box.textContent = "Couldn't ask OTR - check the connection.";
      });
  }
  document.addEventListener('change', function (e) {
    if (e.target && e.target.matches && e.target.matches('[data-otr-mc]')) ask(e.target);
  });
  window.ftPage.add(function () {
    document.querySelectorAll('[data-otr-mc]').forEach(function (i) { if (i.value) ask(i); });
  });
})();
