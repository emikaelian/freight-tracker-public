/* v5.0.1 pull down to refresh (moved to its own file in 5.1 - the office pages and the driver app both use it) */
// v5.0.1: pull down to refresh - only in the home-screen app on a phone (Safari has its own; computers never get it).
// Only from the very top of the page, never while the menu, a picker, the search list or a pop-up is open, never from
// inside a box that scrolls by itself. Pull past the mark and let go -> the whole page loads again (fresh data, and a new
// app version right after an update).
(function () {
  var h = document.documentElement;
  var standalone = (window.matchMedia && window.matchMedia('(display-mode: standalone)').matches) || window.navigator.standalone === true;
  var touch = window.matchMedia && window.matchMedia('(pointer: coarse)').matches;
  if (!standalone || !touch || !('ontouchstart' in window)) return;
  h.classList.add('ptr-on');
  var MARK = 70, MAX = 110;
  var el = document.createElement('div');
  el.className = 'ptr'; el.setAttribute('aria-hidden', 'true');
  el.innerHTML = '<span class="ptr-ico"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" ' +
    'stroke-linecap="round" stroke-linejoin="round"><path d="M12 5v14M6 13l6 6 6-6"/></svg></span><span class="ptr-txt">Pull to refresh</span>';
  document.body.appendChild(el);
  var txt = el.querySelector('.ptr-txt'), ico = el.querySelector('.ptr-ico');
  var startY = null, pull = 0, busy = false;

  function pageTop() { return (document.scrollingElement || h).scrollTop <= 0; }
  function blocked(t) {
    if (h.classList.contains('side-drawer')) return true;
    if (document.querySelector('.gs-pop:not([hidden]), .combo-pop:not([hidden]), dialog[open], details[open] > .more-pop, ' +
                               'details[open] > .menu-pop, details[open] > .plus-pop, details[open] > .show-pop')) return true;
    if (t.closest && t.closest('input, textarea, select, [contenteditable], .ptr-skip')) return true;
    for (var n = t; n && n !== document.body; n = n.parentElement) {     // a box that scrolls by itself and isn't at its top
      if (n.scrollHeight > n.clientHeight + 2 && n.scrollTop > 0) {
        var oy = getComputedStyle(n).overflowY;
        if (oy === 'auto' || oy === 'scroll') return true;
      }
    }
    return false;
  }
  function draw(p) {
    var y = Math.min(p, MAX) - 80;
    el.classList.remove('ptr-back');
    el.style.transform = 'translate(-50%, ' + y + 'px)';
    el.style.opacity = Math.min(1, p / 40);
    var ready = p >= MARK;
    el.classList.toggle('ptr-ready', ready);
    txt.textContent = ready ? 'Release to refresh' : 'Pull to refresh';
  }
  function back() {
    el.classList.add('ptr-back');
    el.style.transform = 'translate(-50%, -80px)'; el.style.opacity = '0';
    el.classList.remove('ptr-ready');
  }
  document.addEventListener('touchstart', function (e) {
    if (busy || e.touches.length !== 1 || !pageTop() || blocked(e.target)) { startY = null; return; }
    startY = e.touches[0].clientY; pull = 0;
  }, { passive: true });
  document.addEventListener('touchmove', function (e) {
    if (startY === null) return;
    var dy = e.touches[0].clientY - startY;
    if (dy <= 0 || !pageTop()) { if (pull) back(); startY = null; pull = 0; return; }
    pull = dy * 0.5;                                   // resistance: the indicator moves half as far as the finger
    draw(pull);
  }, { passive: true });
  function end() {
    if (startY === null) return;
    startY = null;
    if (pull >= MARK) {
      busy = true;
      el.classList.add('ptr-go'); el.classList.remove('ptr-ready');
      ico.innerHTML = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" ' +
        'stroke-linecap="round"><path d="M21 12a9 9 0 1 1-3-6.7"/></svg>';
      txt.textContent = 'Refreshing…';
      el.style.transform = 'translate(-50%, ' + (MARK - 80) + 'px)';
      setTimeout(function () { location.reload(); }, 60);
    } else if (pull) back();
    pull = 0;
  }
  document.addEventListener('touchend', end, { passive: true });
  document.addEventListener('touchcancel', function () { startY = null; if (pull) back(); pull = 0; }, { passive: true });
})();
