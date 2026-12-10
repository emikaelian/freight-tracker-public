/* v5.0 Face ID / Touch ID sign-in (passkeys) and the recovery-code Copy button. */
(function () {
  'use strict';
  function b64uToBuf(s) {
    s = s.replace(/-/g, '+').replace(/_/g, '/');
    while (s.length % 4) s += '=';
    var bin = atob(s), out = new Uint8Array(bin.length);
    for (var i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
    return out.buffer;
  }
  function bufToB64u(b) {
    var bytes = new Uint8Array(b), s = '';
    for (var i = 0; i < bytes.length; i++) s += String.fromCharCode(bytes[i]);
    return btoa(s).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
  }
  function post(url, body) {
    return fetch(url, {method: 'POST', credentials: 'same-origin',
      headers: {'Content-Type': 'application/json', 'Accept': 'application/json'},
      body: body ? JSON.stringify(body) : '{}'})
      .then(function (r) { return r.json().then(function (j) { if (!r.ok) throw new Error(j.error || 'Something went wrong.'); return j; }); });
  }
  function credJSON(c) {
    var r = c.response, o = {id: c.id, rawId: bufToB64u(c.rawId), type: c.type, clientExtensionResults: c.getClientExtensionResults ? c.getClientExtensionResults() : {}, response: {
      clientDataJSON: bufToB64u(r.clientDataJSON)}};
    if (r.attestationObject) {
      o.response.attestationObject = bufToB64u(r.attestationObject);
      if (r.getTransports) o.response.transports = r.getTransports();
    } else {
      o.response.authenticatorData = bufToB64u(r.authenticatorData);
      o.response.signature = bufToB64u(r.signature);
      if (r.userHandle) o.response.userHandle = bufToB64u(r.userHandle);
    }
    if (c.authenticatorAttachment) o.authenticatorAttachment = c.authenticatorAttachment;
    return o;
  }
  function showErr(msg) {
    var el = document.querySelector('[data-passkey-error]');
    if (el) { el.textContent = msg; el.hidden = !msg; } else if (msg) { alert(msg); }
  }
  if ('serviceWorker' in navigator && window.isSecureContext && document.body && document.body.classList.contains('login-page')) {
    window.addEventListener('load', function () { navigator.serviceWorker.register('/sw.js', {scope: '/'}).catch(function () {}); });
  }
  var supported = !!(window.PublicKeyCredential && navigator.credentials && window.isSecureContext);
  // v5.0.1: Face ID only on phones and tablets - a touch screen (finger, not mouse) with its own face / fingerprint sensor.
  // A narrow window on a computer is not a phone; Macs with Touch ID don't get it either.
  var touch = !!(window.matchMedia && window.matchMedia('(pointer: coarse)').matches && navigator.maxTouchPoints > 0);

  function show(sel) { document.querySelectorAll(sel).forEach(function (el) { el.hidden = false; }); }
  document.addEventListener('DOMContentLoaded', function () {
    // v5.1 driver invite: opened inside Gmail / Facebook / another app's browser -> Face ID can't be set up there
    var hint = document.querySelector('[data-inapp-hint]');
    if (hint && (!supported || /GSA\/|FBAN|FBAV|Instagram|LinkedInApp|GmailApp|; wv\)/i.test(navigator.userAgent))) hint.hidden = false;
    if (!touch) return;                                   // computer: nothing about Face ID is shown
    show('[data-phone-only]:not([data-passkey-only])');   // the Face ID card on My account
    if (!supported) { show('[data-passkey-unsupported]'); return; }
    PublicKeyCredential.isUserVerifyingPlatformAuthenticatorAvailable()
      .then(function (ok) { if (ok) show('[data-passkey-only]'); else show('[data-passkey-unsupported]'); })
      .catch(function () { show('[data-passkey-only]'); });
  });

  document.addEventListener('click', function (e) {
    var t = e.target.closest ? e.target.closest('[data-passkey-login], [data-passkey-add], [data-copy-codes], [data-invite-setup]') : null;
    if (!t) return;
    if (t.hasAttribute('data-copy-codes')) {
      navigator.clipboard && navigator.clipboard.writeText(t.getAttribute('data-copy-codes')).then(function () { t.textContent = 'Copied ✓'; });
      return;
    }
    e.preventDefault();
    showErr('');
    t.disabled = true;
    if (t.hasAttribute('data-invite-setup')) {             // v5.1: the driver's invite link -> his Face ID
      var base = '/invite/' + encodeURIComponent(t.getAttribute('data-invite-setup'));
      if (!supported) { t.disabled = false; var h = document.querySelector('[data-inapp-hint]'); if (h) h.hidden = false; return; }
      post(base + '/options').then(function (o) {
        o.challenge = b64uToBuf(o.challenge);
        o.user.id = b64uToBuf(o.user.id);
        (o.excludeCredentials || []).forEach(function (c) { c.id = b64uToBuf(c.id); });
        return navigator.credentials.create({publicKey: o});
      }).then(function (c) { return post(base + '/finish', credJSON(c)); })
        .then(function (j) { location.href = j.next || '/d/welcome'; })
        .catch(function (err) {
          t.disabled = false;
          if (err && err.name === 'NotAllowedError') { showErr('Face ID was cancelled - tap the button to try again.'); return; }
          var h = document.querySelector('[data-inapp-hint]'); if (h && err && err.name === 'SecurityError') h.hidden = false;
          showErr(err && err.message ? err.message : 'Face ID couldn\'t be set up.');
        });
    } else if (t.hasAttribute('data-passkey-login')) {
      post('/passkey/login/options').then(function (o) {
        o.challenge = b64uToBuf(o.challenge);
        (o.allowCredentials || []).forEach(function (c) { c.id = b64uToBuf(c.id); });
        return navigator.credentials.get({publicKey: o});
      }).then(function (c) { return post('/passkey/login/finish', credJSON(c)); })
        .then(function (j) { location.href = j.next || '/today'; })
        .catch(function (err) {
          t.disabled = false;
          if (err && err.name === 'NotAllowedError') return;          // cancelled
          showErr(err && err.message ? err.message : 'Face ID didn\'t work.');
        });
    } else {
      post('/passkey/register/options').then(function (o) {
        o.challenge = b64uToBuf(o.challenge);
        o.user.id = b64uToBuf(o.user.id);
        (o.excludeCredentials || []).forEach(function (c) { c.id = b64uToBuf(c.id); });
        return navigator.credentials.create({publicKey: o});
      }).then(function (c) { return post('/passkey/register/finish', credJSON(c)); })
        .then(function () { location.reload(); })
        .catch(function (err) {
          t.disabled = false;
          if (err && err.name === 'NotAllowedError') return;
          if (err && err.name === 'InvalidStateError') { showErr('Face ID is already set up on this device.'); return; }
          showErr(err && err.message ? err.message : 'Face ID couldn\'t be added.');
        });
    }
  });
})();
